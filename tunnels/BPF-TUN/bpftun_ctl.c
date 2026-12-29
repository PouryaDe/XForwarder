#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#include "bpftun_common.h"

#define XF_BPF_MAP_LOOKUP_ELEM 1
#define XF_BPF_MAP_UPDATE_ELEM 2
#define XF_BPF_OBJ_GET         7
#define BPFTUN_MAX_POSSIBLE_CPUS 4096

static volatile sig_atomic_t g_stop = 0;

static void on_sig(int sig)
{
    (void)sig;
    g_stop = 1;
}

static int bpf_obj_get(const char *path)
{
    uint8_t attr[128];
    uint64_t ptr = (uint64_t)(uintptr_t)path;
    memset(attr, 0, sizeof(attr));
    memcpy(attr, &ptr, sizeof(ptr));
    return (int)syscall(__NR_bpf, XF_BPF_OBJ_GET, attr, (unsigned int)sizeof(attr));
}

static int bpf_map_lookup(int map_fd, const void *key, void *val)
{
    uint8_t attr[128];
    uint32_t fd = (uint32_t)map_fd;
    uint64_t kptr = (uint64_t)(uintptr_t)key;
    uint64_t vptr = (uint64_t)(uintptr_t)val;
    memset(attr, 0, sizeof(attr));
    memcpy(attr + 0, &fd, sizeof(fd));
    memcpy(attr + 8, &kptr, sizeof(kptr));
    memcpy(attr + 16, &vptr, sizeof(vptr));
    return (int)syscall(__NR_bpf, XF_BPF_MAP_LOOKUP_ELEM, attr, (unsigned int)sizeof(attr));
}

static int bpf_map_update(int map_fd, const void *key, const void *val, uint64_t flags)
{
    uint8_t attr[128];
    uint32_t fd = (uint32_t)map_fd;
    uint64_t kptr = (uint64_t)(uintptr_t)key;
    uint64_t vptr = (uint64_t)(uintptr_t)val;
    memset(attr, 0, sizeof(attr));
    memcpy(attr + 0, &fd, sizeof(fd));
    memcpy(attr + 8, &kptr, sizeof(kptr));
    memcpy(attr + 16, &vptr, sizeof(vptr));
    memcpy(attr + 24, &flags, sizeof(flags));
    return (int)syscall(__NR_bpf, XF_BPF_MAP_UPDATE_ELEM, attr, (unsigned int)sizeof(attr));
}

static void derive_psk_keys(const char *psk, uint64_t *k0, uint64_t *k1, uint32_t *spi)
{
    uint64_t s0 = 0x736f6d6570736575ULL;
    uint64_t s1 = 0x646f72616e646f6dULL;
    size_t len = strlen(psk);
    for (size_t i = 0; i < len; i++) {
        uint64_t b = (uint64_t)(uint8_t)psk[i];
        s0 = bpftun_mix64(s0 ^ (b << ((i & 7U) * 8U)) ^ (uint64_t)i);
        s1 = bpftun_mix64(s1 ^ (s0 >> 17) ^ (b * 0x9e3779b97f4a7c15ULL));
    }
    *k0 = s0 ? s0 : 0x1122334455667788ULL;
    *k1 = s1 ? s1 : 0x8877665544332211ULL;
    uint32_t raw_spi = (uint32_t)(bpftun_mix64(*k0 ^ *k1) & 0x0fffffffU) | 0x10000000U;
    *spi = htonl(raw_spi);
}

static int parse_mac(const char *str, uint8_t out[6])
{
    unsigned int b[6];
    if (!str || sscanf(str, "%2x:%2x:%2x:%2x:%2x:%2x", &b[0], &b[1], &b[2], &b[3], &b[4], &b[5]) != 6)
        return -1;
    for (int i = 0; i < 6; i++)
        out[i] = (uint8_t)b[i];
    return 0;
}

static uint8_t parse_carrier(const char *s)
{
    if (!s)
        return BPFTUN_CARRIER_ESP_SLIM;
    if (strcmp(s, "quic-udp") == 0)
        return BPFTUN_CARRIER_QUIC_UDP;
    if (strcmp(s, "fake-tcp") == 0)
        return BPFTUN_CARRIER_FAKE_TCP;
    return BPFTUN_CARRIER_ESP_SLIM;
}

static const char *arg_val(int argc, char **argv, const char *flag, const char *def)
{
    for (int i = 1; i + 1 < argc; i++) {
        if (strcmp(argv[i], flag) == 0)
            return argv[i + 1];
    }
    return def;
}

static int cmd_init_map(int argc, char **argv)
{
    const char *pin = arg_val(argc, argv, "--init-map", NULL);
    const char *carrier_str = arg_val(argc, argv, "--carrier", "esp-slim");
    const char *dir_str = arg_val(argc, argv, "--direction", "direct");
    const char *local_ip = arg_val(argc, argv, "--local-ip", "");
    const char *remote_ip = arg_val(argc, argv, "--remote-ip", "");
    const char *local_spoof = arg_val(argc, argv, "--local-spoof", "");
    const char *remote_spoof = arg_val(argc, argv, "--remote-spoof", "");
    const char *tun_mac = arg_val(argc, argv, "--tun-mac", "02:00:00:00:00:01");
    const char *wan_mac = arg_val(argc, argv, "--wan-mac", "02:00:00:00:00:02");
    const char *psk = arg_val(argc, argv, "--psk", "xfwd-bpftun");
    uint32_t wan_idx = (uint32_t)strtoul(arg_val(argc, argv, "--wan-ifindex", "0"), NULL, 10);
    uint32_t peer_idx = (uint32_t)strtoul(arg_val(argc, argv, "--peer-ifindex", "0"), NULL, 10);
    uint16_t port = (uint16_t)strtoul(arg_val(argc, argv, "--port", "8443"), NULL, 10);
    uint16_t client_port = (uint16_t)strtoul(arg_val(argc, argv, "--client-port", "0"), NULL, 10);
    uint8_t is_srv = (uint8_t)(atoi(arg_val(argc, argv, "--is-server", "0")) ? 1 : 0);

    if (!pin || !*local_ip || !*remote_ip || wan_idx == 0 || peer_idx == 0) {
        fprintf(stderr, "Missing required --init-map parameters\n");
        return 1;
    }

    int fd = bpf_obj_get(pin);
    if (fd < 0) {
        fprintf(stderr, "bpf_obj_get(%s) failed: %s\n", pin, strerror(errno));
        return 1;
    }

    struct bpftun_slot slot;
    memset(&slot, 0, sizeof(slot));
    slot.magic = BPFTUN_MAGIC;
    derive_psk_keys(psk, &slot.psk_k0, &slot.psk_k1, &slot.spi);

    struct in_addr addr;
    if (inet_pton(AF_INET, local_ip, &addr) != 1) {
        close(fd);
        return 1;
    }
    slot.local_ip = addr.s_addr;
    if (inet_pton(AF_INET, remote_ip, &addr) != 1) {
        close(fd);
        return 1;
    }
    slot.remote_ip = addr.s_addr;
    if (*local_spoof && strcmp(local_spoof, local_ip) != 0 && inet_pton(AF_INET, local_spoof, &addr) == 1)
        slot.local_spoof_ip = addr.s_addr;
    if (*remote_spoof && strcmp(remote_spoof, remote_ip) != 0 && inet_pton(AF_INET, remote_spoof, &addr) == 1)
        slot.remote_spoof_ip = addr.s_addr;

    slot.wan_ifindex = wan_idx;
    slot.peer_veth_ifindex = peer_idx;
    slot.wan_port = port;
    slot.client_port = client_port;
    slot.tx_seq = 0x10000U;
    slot.peer_seq = 0U;
    slot.carrier = parse_carrier(carrier_str);
    slot.ready = (slot.carrier == BPFTUN_CARRIER_FAKE_TCP) ? 0 : 1;
    slot.direction = (strcmp(dir_str, "reverse") == 0) ? BPFTUN_DIR_REVERSE : BPFTUN_DIR_DIRECT;
    slot.is_server = is_srv;

    if (parse_mac(tun_mac, slot.tun_mac) < 0 || parse_mac(wan_mac, slot.wan_mac) < 0) {
        close(fd);
        return 1;
    }

    uint32_t key = 0;
    if (bpf_map_update(fd, &key, &slot, 0) < 0) {
        fprintf(stderr, "bpf_map_update(%s) failed: %s\n", pin, strerror(errno));
        close(fd);
        return 1;
    }
    close(fd);
    return 0;
}

static int get_possible_cpus(void)
{
    int n = 0;
    FILE *fp = fopen("/sys/devices/system/cpu/possible", "r");
    if (fp) {
        char buf[512];
        if (fgets(buf, sizeof(buf), fp)) {
            if (!strchr(buf, '\n') && !feof(fp)) {
                fclose(fp);
                return -1;
            }
            int max_cpu = -1;
            const char *p = buf;
            while (*p) {
                while (*p == ' ' || *p == '\t' || *p == ',' || *p == '\n' || *p == '\r')
                    p++;
                if (!*p)
                    break;
                char *end = NULL;
                long a = strtol(p, &end, 10);
                if (end == p || a < 0 || a > (long)BPFTUN_MAX_POSSIBLE_CPUS * 16L) {
                    max_cpu = -1;
                    break;
                }
                long b = a;
                p = end;
                if (*p == '-') {
                    p++;
                    b = strtol(p, &end, 10);
                    if (end == p || b < a || b > (long)BPFTUN_MAX_POSSIBLE_CPUS * 16L) {
                        max_cpu = -1;
                        break;
                    }
                    p = end;
                }
                if (b >= BPFTUN_MAX_POSSIBLE_CPUS) {
                    fclose(fp);
                    return -1;
                }
                if ((int)b > max_cpu)
                    max_cpu = (int)b;
            }
            if (max_cpu >= 0)
                n = max_cpu + 1;
        }
        fclose(fp);
    }
    if (n <= 0) {
#ifdef _SC_NPROCESSORS_CONF
        long conf = sysconf(_SC_NPROCESSORS_CONF);
        if (conf > 0 && conf <= BPFTUN_MAX_POSSIBLE_CPUS)
            n = (int)conf;
        else
            return -1;
#else
        return -1;
#endif
    }
    if (n < 1 || n > BPFTUN_MAX_POSSIBLE_CPUS)
        return -1;
    return n;
}

static int derive_stat_pin_path(const char *slot_pin, char *out, size_t out_sz)
{
    if (!slot_pin || !out || out_sz == 0)
        return -1;
    const char *slash = strrchr(slot_pin, '/');
    const char *base = slash ? (slash + 1) : slot_pin;
    static const char prefix[] = "bpftun_sl_";
    size_t plen = sizeof(prefix) - 1;
    if (strncmp(base, prefix, plen) != 0 || base[plen] == '\0')
        return -1;
    size_t dir_len = (size_t)(base - slot_pin);
    if (dir_len >= out_sz)
        return -1;
    int written = snprintf(out, out_sz, "%.*sbpftun_st_%s", (int)dir_len, slot_pin, base + plen);
    if (written <= 0 || (size_t)written >= out_sz)
        return -1;
    return 0;
}

static int cmd_stats(int argc, char **argv)
{
    const char *pin = arg_val(argc, argv, "--stats", NULL);
    if (!pin)
        return 1;
    int fd = bpf_obj_get(pin);
    if (fd < 0)
        return 1;
    struct bpftun_slot slot;
    uint32_t key = 0;
    memset(&slot, 0, sizeof(slot));
    if (bpf_map_lookup(fd, &key, &slot) < 0) {
        close(fd);
        return 1;
    }
    close(fd);

    uint64_t tx_pkts = slot.tx_pkts;
    uint64_t tx_bytes = slot.tx_bytes;
    uint64_t rx_pkts = slot.rx_pkts;
    uint64_t rx_bytes = slot.rx_bytes;

    const char *stat_pin = arg_val(argc, argv, "--stat-map", NULL);
    char derived_stat[512];
    if (!stat_pin && derive_stat_pin_path(pin, derived_stat, sizeof(derived_stat)) == 0)
        stat_pin = derived_stat;

    if (stat_pin) {
        int stat_fd = bpf_obj_get(stat_pin);
        if (stat_fd >= 0) {
            int ncpus = get_possible_cpus();
            if (ncpus <= 0) {
                fprintf(stderr, "Failed to determine valid possible CPU count for %s\n", stat_pin);
                close(stat_fd);
                return 1;
            }
            struct bpftun_percpu_stats *percpu = calloc((size_t)ncpus, sizeof(*percpu));
            if (!percpu) {
                fprintf(stderr, "Out of memory allocating per-CPU stats buffer for %d CPUs\n", ncpus);
                close(stat_fd);
                return 1;
            }
            if (bpf_map_lookup(stat_fd, &key, percpu) < 0) {
                fprintf(stderr, "bpf_map_lookup(%s) failed: %s\n", stat_pin, strerror(errno));
                free(percpu);
                close(stat_fd);
                return 1;
            }
            tx_pkts = 0;
            tx_bytes = 0;
            rx_pkts = 0;
            rx_bytes = 0;
            for (int i = 0; i < ncpus; i++) {
                tx_pkts += percpu[i].tx_pkts;
                tx_bytes += percpu[i].tx_bytes;
                rx_pkts += percpu[i].rx_pkts;
                rx_bytes += percpu[i].rx_bytes;
            }
            free(percpu);
            close(stat_fd);
        }
    }

    printf(
        "{\"carrier\":%u,\"ready\":%u,\"tx_pkts\":%llu,\"tx_bytes\":%llu,"
        "\"rx_pkts\":%llu,\"rx_bytes\":%llu,\"tx_seq\":%u,\"peer_seq\":%u,\"client_port\":%u}\n",
        (unsigned)slot.carrier,
        (unsigned)slot.ready,
        (unsigned long long)tx_pkts,
        (unsigned long long)tx_bytes,
        (unsigned long long)rx_pkts,
        (unsigned long long)rx_bytes,
        (unsigned)slot.tx_seq,
        (unsigned)slot.peer_seq,
        (unsigned)slot.client_port
    );
    return 0;
}

static int send_all(int fd, const void *buf, size_t len)
{
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = send(fd, p + sent, len - sent, 0);
        if (n <= 0) {
            if (n < 0 && errno == EINTR)
                continue;
            return -1;
        }
        sent += (size_t)n;
    }
    return 0;
}

static int send_tls_client_hello(int fd, const char *sni)
{
    uint8_t buf[256];
    size_t sni_len = strlen(sni);
    if (sni_len == 0 || sni_len > 120)
        sni_len = 13;
    memset(buf, 0x41, sizeof(buf));
    size_t body_len = 64 + sni_len;
    buf[0] = 0x16;
    buf[1] = 0x03;
    buf[2] = 0x01;
    buf[3] = (uint8_t)((body_len >> 8) & 0xff);
    buf[4] = (uint8_t)(body_len & 0xff);
    buf[5] = 0x01;
    buf[6] = 0x00;
    buf[7] = (uint8_t)(((body_len - 4) >> 8) & 0xff);
    buf[8] = (uint8_t)((body_len - 4) & 0xff);
    buf[9] = 0x03;
    buf[10] = 0x03;
    memcpy(buf + 48, sni, sni_len);
    return send_all(fd, buf, 5 + body_len);
}

static int send_tls_server_hello(int fd)
{
    uint8_t buf[96];
    memset(buf, 0x52, sizeof(buf));
    buf[0] = 0x16;
    buf[1] = 0x03;
    buf[2] = 0x03;
    buf[3] = 0x00;
    buf[4] = 0x56;
    buf[5] = 0x02;
    buf[6] = 0x00;
    buf[7] = 0x00;
    buf[8] = 0x52;
    buf[9] = 0x03;
    buf[10] = 0x03;
    return send_all(fd, buf, 5 + 0x56);
}

static int send_sync_record(int fd, uint64_t k0, uint64_t k1)
{
    uint8_t rec[BPFTUN_SYNC_RECORD_LEN];
    memset(rec, 0, sizeof(rec));
    rec[0] = 0x17;
    rec[1] = 0x03;
    rec[2] = 0x03;
    rec[3] = 0x00;
    rec[4] = BPFTUN_SYNC_PAYLOAD_LEN;
    uint32_t m_be = htonl(BPFTUN_SYNC_MAGIC);
    uint32_t t_be = htonl(bpftun_sync_tag(k0, k1, BPFTUN_SYNC_MAGIC));
    uint64_t pad0 = bpftun_keystream64(k0, k1, (uint32_t)time(NULL), 1U);
    uint64_t pad1 = bpftun_keystream64(k1, k0, (uint32_t)getpid(), 2U);
    memcpy(rec + 5, &m_be, 4);
    memcpy(rec + 9, &t_be, 4);
    memcpy(rec + 13, &pad0, 8);
    memcpy(rec + 21, &pad1, 8);
    return send_all(fd, rec, sizeof(rec));
}

static void set_slot_ready_and_cport(int map_fd, uint8_t ready, uint16_t client_port)
{
    struct bpftun_slot slot;
    uint32_t key = 0;
    if (bpf_map_lookup(map_fd, &key, &slot) == 0) {
        slot.ready = ready;
        if (client_port != 0)
            slot.client_port = client_port;
        (void)bpf_map_update(map_fd, &key, &slot, 0);
    }
}

static int cmd_daemon(int argc, char **argv)
{
    const char *pin = arg_val(argc, argv, "--daemon", NULL);
    const char *local_ip = arg_val(argc, argv, "--local-ip", "0.0.0.0");
    const char *remote_ip = arg_val(argc, argv, "--remote-ip", "");
    const char *sni = arg_val(argc, argv, "--sni", "dl.google.com");
    const char *psk = arg_val(argc, argv, "--psk", "xfwd-bpftun");
    uint16_t port = (uint16_t)strtoul(arg_val(argc, argv, "--port", "4433"), NULL, 10);
    int is_srv = atoi(arg_val(argc, argv, "--is-server", "0")) ? 1 : 0;

    if (!pin)
        return 1;

    signal(SIGINT, on_sig);
    signal(SIGTERM, on_sig);
    signal(SIGPIPE, SIG_IGN);

    int map_fd = bpf_obj_get(pin);
    if (map_fd < 0) {
        fprintf(stderr, "daemon bpf_obj_get(%s) failed: %s\n", pin, strerror(errno));
        return 1;
    }

    uint64_t k0 = 0, k1 = 0;
    uint32_t spi = 0;
    derive_psk_keys(psk, &k0, &k1, &spi);

    if (is_srv) {
        int lfd = socket(AF_INET, SOCK_STREAM, 0);
        if (lfd < 0) {
            close(map_fd);
            return 1;
        }
        int one = 1;
        setsockopt(lfd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        struct sockaddr_in sa;
        memset(&sa, 0, sizeof(sa));
        sa.sin_family = AF_INET;
        sa.sin_port = htons(port);
        inet_pton(AF_INET, local_ip, &sa.sin_addr);
        if (bind(lfd, (struct sockaddr *)&sa, sizeof(sa)) < 0 || listen(lfd, 8) < 0) {
            fprintf(stderr, "fake-tcp server bind/listen failed: %s\n", strerror(errno));
            close(lfd);
            close(map_fd);
            return 1;
        }
        fcntl(lfd, F_SETFL, O_NONBLOCK);
        int active_cfd = -1;
        while (!g_stop) {
            struct sockaddr_in ca;
            socklen_t clen = sizeof(ca);
            int cfd = accept(lfd, (struct sockaddr *)&ca, &clen);
            if (cfd >= 0) {
                if (active_cfd >= 0)
                    close(active_cfd);
                active_cfd = cfd;
                set_slot_ready_and_cport(map_fd, 0, ntohs(ca.sin_port));
                struct timeval tv = {3, 0};
                setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
                uint8_t rbuf[512];
                if (recv(cfd, rbuf, sizeof(rbuf), 0) > 0) {
                    (void)send_tls_server_hello(cfd);
                    (void)recv(cfd, rbuf, sizeof(rbuf), 0);
                    (void)send_sync_record(cfd, k0, k1);
                }
            }
            {
                struct timespec ts = {0, 200000000L};
                nanosleep(&ts, NULL);
            }
        }
        if (active_cfd >= 0)
            close(active_cfd);
        close(lfd);
    } else {
        if (!*remote_ip) {
            close(map_fd);
            return 1;
        }
        int cfd = -1;
        while (!g_stop) {
            if (cfd < 0) {
                set_slot_ready_and_cport(map_fd, 0, 0);
                cfd = socket(AF_INET, SOCK_STREAM, 0);
                if (cfd >= 0) {
                    struct sockaddr_in ra;
                    memset(&ra, 0, sizeof(ra));
                    ra.sin_family = AF_INET;
                    ra.sin_port = htons(port);
                    inet_pton(AF_INET, remote_ip, &ra.sin_addr);
                    struct timeval tv = {4, 0};
                    setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
                    setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
                    if (connect(cfd, (struct sockaddr *)&ra, sizeof(ra)) == 0) {
                        struct sockaddr_in la;
                        socklen_t llen = sizeof(la);
                        uint16_t lport = 0;
                        if (getsockname(cfd, (struct sockaddr *)&la, &llen) == 0)
                            lport = ntohs(la.sin_port);
                        set_slot_ready_and_cport(map_fd, 0, lport);
                        if (send_tls_client_hello(cfd, sni) == 0) {
                            uint8_t rbuf[512];
                            if (recv(cfd, rbuf, sizeof(rbuf), 0) > 0) {
                                (void)send_sync_record(cfd, k0, k1);
                                (void)recv(cfd, rbuf, sizeof(rbuf), 0);
                            }
                        }
                    } else {
                        close(cfd);
                        cfd = -1;
                    }
                }
            } else {
                struct bpftun_slot slot;
                uint32_t key = 0;
                if (bpf_map_lookup(map_fd, &key, &slot) == 0 && !slot.ready) {
                    close(cfd);
                    cfd = -1;
                    continue;
                }
            }
            sleep(2);
        }
        if (cfd >= 0)
            close(cfd);
    }

    close(map_fd);
    return 0;
}

int main(int argc, char **argv)
{
    if (argc < 2) {
        fprintf(stderr, "Usage: %s --init-map|--stats|--daemon <pin_path> [opts]\n", argv[0]);
        return 1;
    }
    if (arg_val(argc, argv, "--init-map", NULL))
        return cmd_init_map(argc, argv);
    if (arg_val(argc, argv, "--stats", NULL))
        return cmd_stats(argc, argv);
    if (arg_val(argc, argv, "--daemon", NULL))
        return cmd_daemon(argc, argv);
    return 1;
}
