#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <linux/filter.h>
#include <linux/if_ether.h>
#include <linux/if_packet.h>
#include <net/if.h>
#include <netinet/ip.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define MAX_PROBE 256u
#define MAX_RST_PER_TICK 5000u

#define RING_BLOCK_SIZE 65536u
#define RING_FRAME_SIZE 2048u
#define RING_BLOCK_NR 64u
#define RING_RETIRE_MS 20u
#define TX_BATCH_MAX 512

#define FIN_GRACE_SEC 4u
#define DEFAULT_IDLE_MAX_SEC 180u
#define STATS_INTERVAL_SEC 30u
#define STATS_FILE_INTERVAL_SEC 5u
#define DEFAULT_STATS_PATH "/run/xforwarder/dsr_ct_sync_stats.json"
#define PORT_CHECK_INTERVAL_SEC 5u

#define SLOT_EMPTY 0u
#define SLOT_ACTIVE 1u
#define SLOT_CLOSING 2u

struct flow_slot {
    uint32_t peer_ip;
    uint32_t local_ip;
    uint32_t isn_next;
    uint32_t peer_ack;
    uint32_t last_ts;
    uint16_t peer_port;
    uint16_t local_port;
    uint8_t state;
    uint8_t has_ack;
    uint8_t pad[2];
};

struct file_sig {
    uint8_t valid;
    time_t mtime_sec;
    long mtime_nsec;
    ino_t ino;
    off_t size;
};

static struct flow_slot *table = NULL;
static uint32_t table_size = 524288u;
static uint32_t table_mask = 524287u;
static uint32_t max_active_slots = 262144u;
static uint32_t idle_max_sec = DEFAULT_IDLE_MAX_SEC;
static uint32_t port_local_ip[65536];
static uint32_t active_slots = 0;

static uint64_t stat_tracked_synack = 0;
static uint64_t stat_synced_rst = 0;
static uint64_t stat_synced_fin = 0;
static uint64_t stat_synced_idle = 0;
static uint64_t stat_dropped_full = 0;
static uint64_t stat_rx_drops = 0;
static uint64_t stat_tx_errors = 0;

static void write_stats_json(const char *stats_path) {
    if (!stats_path || !stats_path[0]) return;
    char tmp_path[512];
    int n = snprintf(tmp_path, sizeof(tmp_path), "%s.tmp", stats_path);
    if (n < 0 || (size_t)n >= sizeof(tmp_path)) return;
    FILE *fp = fopen(tmp_path, "w");
    if (!fp) return;
    fprintf(
        fp,
        "{\"tracked_synack\":%llu,\"synced_on_rst\":%llu,\"synced_on_fin\":%llu,"
        "\"synced_on_idle\":%llu,\"active_slots\":%u,\"dropped_full\":%llu,"
        "\"rx_drops\":%llu,\"tx_err\":%llu,\"idle_sec\":%u,"
        "\"table_size\":%u,\"pid\":%ld,\"ts\":%lld}\n",
        (unsigned long long)stat_tracked_synack,
        (unsigned long long)stat_synced_rst,
        (unsigned long long)stat_synced_fin,
        (unsigned long long)stat_synced_idle,
        active_slots,
        (unsigned long long)stat_dropped_full,
        (unsigned long long)stat_rx_drops,
        (unsigned long long)stat_tx_errors,
        idle_max_sec,
        table_size,
        (long)getpid(),
        (long long)time(NULL)
    );
    fclose(fp);
    rename(tmp_path, stats_path);
}

static volatile sig_atomic_t running = 1;
static int tx_sock = -1;
static uint32_t fallback_local_ip_n = 0;
static uint16_t pkt_ip_id = 1;

static uint8_t tx_pkts[TX_BATCH_MAX][40];
static struct sockaddr_in tx_addrs[TX_BATCH_MAX];
static struct iovec tx_iovs[TX_BATCH_MAX];
static struct mmsghdr tx_hdrs[TX_BATCH_MAX];
static unsigned int tx_count = 0;

static void on_sig(int sig) {
    (void)sig;
    running = 0;
}

static inline uint32_t mono_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint32_t)ts.tv_sec;
}

static uint32_t detect_auto_table_size(void) {
    FILE *fp = fopen("/proc/meminfo", "r");
    if (!fp) return 524288u;
    unsigned long mem_kb = 0;
    char line[128];
    while (fgets(line, sizeof(line), fp)) {
        if (sscanf(line, "MemTotal: %lu kB", &mem_kb) == 1) {
            break;
        }
    }
    fclose(fp);
    unsigned long mem_mb = mem_kb / 1024ul;
    if (mem_mb >= 6000ul) return 2097152u;
    if (mem_mb >= 2000ul) return 1048576u;
    return 524288u;
}

static inline uint32_t hash_key(uint32_t peer_ip, uint16_t peer_port, uint16_t local_port) {
    uint64_t x = ((uint64_t)peer_ip << 32) | ((uint64_t)peer_port << 16) | (uint64_t)local_port;
    x ^= x >> 33;
    x *= 0xff51afd7ed558ccdULL;
    x ^= x >> 33;
    x *= 0xc4ceb9fe1a85ec53ULL;
    x ^= x >> 33;
    return (uint32_t)x;
}

static inline uint32_t csum_add(const void *buf, size_t len, uint32_t sum) {
    const uint8_t *p = (const uint8_t *)buf;
    while (len > 1) {
        uint16_t word;
        memcpy(&word, p, 2);
        sum += word;
        p += 2;
        len -= 2;
    }
    if (len == 1) {
        uint16_t tail = 0;
        memcpy(&tail, p, 1);
        sum += tail;
    }
    return sum;
}

static inline uint16_t csum_fold(uint32_t sum) {
    while (sum >> 16) {
        sum = (sum & 0xffffu) + (sum >> 16);
    }
    return (uint16_t)(~sum);
}

static void init_tx_batch(void) {
    memset(tx_addrs, 0, sizeof(tx_addrs));
    memset(tx_hdrs, 0, sizeof(tx_hdrs));
    for (unsigned int i = 0; i < TX_BATCH_MAX; i++) {
        tx_addrs[i].sin_family = AF_INET;
        tx_iovs[i].iov_base = tx_pkts[i];
        tx_iovs[i].iov_len = 40;
        tx_hdrs[i].msg_hdr.msg_name = &tx_addrs[i];
        tx_hdrs[i].msg_hdr.msg_namelen = sizeof(struct sockaddr_in);
        tx_hdrs[i].msg_hdr.msg_iov = &tx_iovs[i];
        tx_hdrs[i].msg_hdr.msg_iovlen = 1;
    }
}

static void flush_tx_batch(void) {
    unsigned int off = 0;
    while (off < tx_count) {
        int sent = sendmmsg(tx_sock, &tx_hdrs[off], tx_count - off, 0);
        if (sent < 0) {
            if (errno == EINTR) continue;
            stat_tx_errors += (uint64_t)(tx_count - off);
            break;
        }
        if (sent == 0) {
            stat_tx_errors += (uint64_t)(tx_count - off);
            break;
        }
        off += (unsigned int)sent;
    }
    tx_count = 0;
}

static void emit_sync_rst(
    uint32_t local_ip_n,
    uint32_t peer_ip_n,
    uint16_t peer_port,
    uint16_t local_port,
    uint32_t reply_seq
) {
    uint8_t *pkt = tx_pkts[tx_count];
    memset(pkt, 0, 40);

    struct iphdr *ip = (struct iphdr *)pkt;
    struct tcphdr *tcp = (struct tcphdr *)(pkt + 20);

    ip->version = 4;
    ip->ihl = 5;
    ip->tos = 0;
    ip->tot_len = htons(40);
    ip->id = htons(pkt_ip_id++);
    ip->frag_off = htons(IP_DF);
    ip->ttl = 64;
    ip->protocol = IPPROTO_TCP;
    ip->saddr = local_ip_n;
    ip->daddr = peer_ip_n;
    ip->check = csum_fold(csum_add(ip, 20, 0));

    tcp->source = htons(local_port);
    tcp->dest = htons(peer_port);
    tcp->seq = htonl(reply_seq);
    tcp->ack_seq = 0;
    tcp->doff = 5;
    tcp->rst = 1;
    tcp->window = 0;

    uint8_t pseudo[12];
    uint16_t tcp_len_n = htons(20);
    memcpy(pseudo, &local_ip_n, 4);
    memcpy(pseudo + 4, &peer_ip_n, 4);
    pseudo[8] = 0;
    pseudo[9] = IPPROTO_TCP;
    memcpy(pseudo + 10, &tcp_len_n, 2);

    uint32_t psum = csum_add(pseudo, sizeof(pseudo), 0);
    psum = csum_add(tcp, 20, psum);
    tcp->check = csum_fold(psum);

    tx_addrs[tx_count].sin_addr.s_addr = peer_ip_n;
    tx_count++;
    if (tx_count >= TX_BATCH_MAX) {
        flush_tx_batch();
    }
}

/* Emit RST with client's highest ACK and (if different) upstream-strict ISN+1. */
static void sync_close(const struct flow_slot *s, uint32_t local_ip_n) {
    if (s->has_ack) {
        emit_sync_rst(local_ip_n, s->peer_ip, s->peer_port, s->local_port, s->peer_ack);
    }
    if (!s->has_ack || s->peer_ack != s->isn_next) {
        emit_sync_rst(local_ip_n, s->peer_ip, s->peer_port, s->local_port, s->isn_next);
    }
}

static void table_upsert(
    uint32_t peer_ip,
    uint32_t local_ip,
    uint16_t peer_port,
    uint16_t local_port,
    uint32_t isn_next,
    uint32_t now
) {
    uint32_t idx = hash_key(peer_ip, peer_port, local_port) & table_mask;
    for (uint32_t step = 0; step < MAX_PROBE; step++) {
        uint32_t cur = (idx + step) & table_mask;
        struct flow_slot *s = &table[cur];
        if (s->state == SLOT_EMPTY) {
            if (active_slots >= max_active_slots) {
                stat_dropped_full++;
                return;
            }
            memset(s, 0, sizeof(*s));
            s->peer_ip = peer_ip;
            s->local_ip = local_ip;
            s->peer_port = peer_port;
            s->local_port = local_port;
            s->isn_next = isn_next;
            s->last_ts = now;
            s->state = SLOT_ACTIVE;
            active_slots++;
            stat_tracked_synack++;
            return;
        }
        if (s->peer_ip == peer_ip && s->peer_port == peer_port && s->local_port == local_port) {
            if (s->isn_next != isn_next) {
                s->isn_next = isn_next;
                s->peer_ack = 0;
                s->has_ack = 0;
                stat_tracked_synack++;
            }
            s->local_ip = local_ip;
            s->last_ts = now;
            s->state = SLOT_ACTIVE;
            return;
        }
    }
    stat_dropped_full++;
}

static int32_t table_find(uint32_t peer_ip, uint16_t peer_port, uint16_t local_port) {
    uint32_t idx = hash_key(peer_ip, peer_port, local_port) & table_mask;
    for (uint32_t step = 0; step < MAX_PROBE; step++) {
        uint32_t cur = (idx + step) & table_mask;
        struct flow_slot *s = &table[cur];
        if (s->state == SLOT_EMPTY) return -1;
        if (s->peer_ip == peer_ip && s->peer_port == peer_port && s->local_port == local_port) {
            return (int32_t)cur;
        }
    }
    return -1;
}

static void table_remove_at(uint32_t idx) {
    uint32_t i = idx;
    uint32_t j = i;
    for (uint32_t guard = 0; guard < table_size; guard++) {
        j = (j + 1u) & table_mask;
        if (table[j].state == SLOT_EMPTY) break;
        uint32_t k = hash_key(table[j].peer_ip, table[j].peer_port, table[j].local_port) & table_mask;
        if ((i < j && (k <= i || k > j)) || (i > j && (k <= i && k > j))) {
            table[i] = table[j];
            i = j;
        }
    }
    table[i].state = SLOT_EMPTY;
    if (active_slots > 0) active_slots--;
}

static int reload_ports_file(const char *ports_path, struct file_sig *sig) {
    struct stat st;
    if (stat(ports_path, &st) != 0) return -1;

#ifdef __linux__
    long cur_nsec = st.st_mtim.tv_nsec;
#else
    long cur_nsec = 0;
#endif
    if (sig->valid &&
        sig->mtime_sec == st.st_mtime &&
        sig->mtime_nsec == cur_nsec &&
        sig->ino == st.st_ino &&
        sig->size == st.st_size) {
        return 0;
    }

    FILE *fp = fopen(ports_path, "r");
    if (!fp) return -1;

    uint32_t next_map[65536];
    memset(next_map, 0, sizeof(next_map));
    int count = 0;
    char line[128];
    while (fgets(line, sizeof(line), fp)) {
        char *nl = strchr(line, '\n');
        if (nl) *nl = '\0';
        char *cr = strchr(line, '\r');
        if (cr) *cr = '\0';
        if (!line[0] || line[0] == '#') continue;

        uint32_t lip = 0;
        long p = 0;
        char *sp = strchr(line, ' ');
        if (sp) {
            *sp = '\0';
            const char *port_tok = sp + 1;
            while (*port_tok == ' ' || *port_tok == '\t') port_tok++;
            if (inet_pton(AF_INET, line, &lip) != 1 || lip == 0) continue;
            p = strtol(port_tok, NULL, 10);
        } else {
            if (fallback_local_ip_n == 0) continue;
            lip = fallback_local_ip_n;
            p = strtol(line, NULL, 10);
        }
        if (p >= 1 && p <= 65535 && p != 22) {
            if (next_map[p] == 0) count++;
            next_map[p] = lip;
        }
    }
    fclose(fp);
    memcpy(port_local_ip, next_map, sizeof(port_local_ip));
    sig->valid = 1;
    sig->mtime_sec = st.st_mtime;
    sig->mtime_nsec = cur_nsec;
    sig->ino = st.st_ino;
    sig->size = st.st_size;
    fprintf(stdout, "[PORTS] Loaded %d active nftables_dsr_synack ports\n", count);
    fflush(stdout);
    return 0;
}

static void process_packet(const uint8_t *buf, ssize_t len, uint8_t pkttype, uint32_t now) {
    if (len < (ssize_t)(sizeof(struct ethhdr) + sizeof(struct iphdr) + sizeof(struct tcphdr))) return;
    const struct ethhdr *eth = (const struct ethhdr *)buf;
    if (eth->h_proto != htons(ETH_P_IP)) return;

    const struct iphdr *ip = (const struct iphdr *)(buf + sizeof(struct ethhdr));
    if (ip->version != 4 || ip->ihl < 5 || ip->protocol != IPPROTO_TCP) return;
    size_t ip_hlen = (size_t)ip->ihl * 4u;
    if (len < (ssize_t)(sizeof(struct ethhdr) + ip_hlen + sizeof(struct tcphdr))) return;
    if ((ntohs(ip->frag_off) & 0x1fffu) != 0) return;

    const struct tcphdr *tcp = (const struct tcphdr *)((const uint8_t *)ip + ip_hlen);
    uint8_t doff_words = (uint8_t)(((const uint8_t *)tcp)[12] >> 4);
    if (doff_words < 5) return;
    uint8_t flags = ((const uint8_t *)tcp)[13];

    if (pkttype == PACKET_OUTGOING) {
        if ((flags & 0x12u) != 0x12u) return;
        uint16_t lport = ntohs(tcp->source);
        uint32_t expected_lip = port_local_ip[lport];
        if (expected_lip == 0 || ip->saddr != expected_lip) return;
        uint16_t pport = ntohs(tcp->dest);
        uint32_t isn_next = ntohl(tcp->seq) + 1u;
        table_upsert(ip->daddr, expected_lip, pport, lport, isn_next, now);
    } else {
        if (pkttype != PACKET_HOST || (flags & 0x15u) == 0) return;
        uint16_t lport = ntohs(tcp->dest);
        uint32_t expected_lip = port_local_ip[lport];
        if (expected_lip == 0 || ip->daddr != expected_lip) return;
        uint16_t pport = ntohs(tcp->source);
        int32_t pos = table_find(ip->saddr, pport, lport);
        if (pos < 0) return;
        struct flow_slot *s = &table[pos];
        if (s->local_ip != expected_lip) {
            table_remove_at((uint32_t)pos);
            return;
        }
        if (flags & 0x04u) {
            table_remove_at((uint32_t)pos);
            stat_synced_rst++;
            return;
        }
        if (flags & 0x10u) {
            uint32_t cli_ack = ntohl(tcp->ack_seq);
            if (!s->has_ack || (int32_t)(cli_ack - s->peer_ack) > 0) {
                s->peer_ack = cli_ack;
                s->has_ack = 1;
            }
        }
        if (s->state == SLOT_ACTIVE) {
            s->last_ts = now;
            if (flags & 0x01u) {
                s->state = SLOT_CLOSING;
            }
        }
    }
}

int main(int argc, char **argv) {
    const char *iface = "eth0";
    const char *ip_str = "";
    const char *ports_path = "/run/xforwarder/dsr_synack_ports.txt";
    const char *stats_path = DEFAULT_STATS_PATH;
    uint32_t fwmark = 0x4273u;
    uint32_t req_slots = 0u;
    uint32_t req_idle = DEFAULT_IDLE_MAX_SEC;

    for (int i = 1; i < argc - 1; i++) {
        if (strcmp(argv[i], "--iface") == 0) iface = argv[++i];
        else if (strcmp(argv[i], "--ip") == 0) ip_str = argv[++i];
        else if (strcmp(argv[i], "--ports-file") == 0) ports_path = argv[++i];
        else if (strcmp(argv[i], "--stats-file") == 0) stats_path = argv[++i];
        else if (strcmp(argv[i], "--mark") == 0) fwmark = (uint32_t)strtoul(argv[++i], NULL, 0);
        else if (strcmp(argv[i], "--slots") == 0) req_slots = (uint32_t)strtoul(argv[++i], NULL, 0);
        else if (strcmp(argv[i], "--idle-sec") == 0) req_idle = (uint32_t)strtoul(argv[++i], NULL, 0);
    }

    if (req_idle < 60u) req_idle = 60u;
    if (req_idle > 86400u) req_idle = 86400u;
    idle_max_sec = req_idle;

    if (req_slots >= 65536u && req_slots <= 4194304u && (req_slots & (req_slots - 1u)) == 0u) {
        table_size = req_slots;
    } else {
        table_size = detect_auto_table_size();
    }
    table_mask = table_size - 1u;
    max_active_slots = table_size / 2u;
    uint32_t sweep_batch = table_size / 80u;
    if (sweep_batch < 1024u) sweep_batch = 1024u;

    if (ip_str[0]) {
        if (inet_pton(AF_INET, ip_str, &fallback_local_ip_n) != 1) {
            fprintf(stderr, "Invalid --ip: %s\n", ip_str);
            return 1;
        }
    }

    unsigned int ifindex = if_nametoindex(iface);
    if (ifindex == 0) {
        perror("if_nametoindex");
        return 1;
    }

    table = (struct flow_slot *)calloc(table_size, sizeof(struct flow_slot));
    if (!table) {
        perror("calloc");
        return 1;
    }

    init_tx_batch();

    struct file_sig ports_sig;
    memset(&ports_sig, 0, sizeof(ports_sig));
    reload_ports_file(ports_path, &ports_sig);

    tx_sock = socket(AF_INET, SOCK_RAW, IPPROTO_RAW);
    if (tx_sock < 0) {
        perror("socket tx");
        free(table);
        return 1;
    }
    int one = 1;
    if (setsockopt(tx_sock, IPPROTO_IP, IP_HDRINCL, &one, sizeof(one)) < 0) {
        perror("IP_HDRINCL");
        close(tx_sock);
        free(table);
        return 1;
    }
    if (setsockopt(tx_sock, SOL_SOCKET, SO_MARK, &fwmark, sizeof(fwmark)) < 0) {
        perror("SO_MARK");
        close(tx_sock);
        free(table);
        return 1;
    }
    if (setsockopt(tx_sock, SOL_SOCKET, SO_BINDTODEVICE, iface, (socklen_t)strlen(iface) + 1) < 0) {
        perror("SO_BINDTODEVICE");
        close(tx_sock);
        free(table);
        return 1;
    }
    int sndbuf = 2 * 1024 * 1024;
    setsockopt(tx_sock, SOL_SOCKET, SO_SNDBUF, &sndbuf, sizeof(sndbuf));

    int rx_sock = socket(AF_PACKET, SOCK_RAW, 0);
    if (rx_sock < 0) {
        perror("socket rx");
        close(tx_sock);
        free(table);
        return 1;
    }

    int tp_ver = TPACKET_V3;
    if (setsockopt(rx_sock, SOL_PACKET, PACKET_VERSION, &tp_ver, sizeof(tp_ver)) < 0) {
        perror("PACKET_VERSION");
        close(rx_sock);
        close(tx_sock);
        free(table);
        return 1;
    }

    struct tpacket_req3 req;
    memset(&req, 0, sizeof(req));
    req.tp_block_size = RING_BLOCK_SIZE;
    req.tp_block_nr = RING_BLOCK_NR;
    req.tp_frame_size = RING_FRAME_SIZE;
    req.tp_frame_nr = (RING_BLOCK_SIZE / RING_FRAME_SIZE) * RING_BLOCK_NR;
    req.tp_retire_blk_tov = RING_RETIRE_MS;
    if (setsockopt(rx_sock, SOL_PACKET, PACKET_RX_RING, &req, sizeof(req)) < 0) {
        perror("PACKET_RX_RING");
        close(rx_sock);
        close(tx_sock);
        free(table);
        return 1;
    }

    struct sock_filter bpf_code[] = {
        BPF_STMT(BPF_LD | BPF_H | BPF_ABS, 12),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 0x0800, 0, 13),
        BPF_STMT(BPF_LD | BPF_B | BPF_ABS, 23),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, IPPROTO_TCP, 0, 11),
        BPF_STMT(BPF_LD | BPF_H | BPF_ABS, 20),
        BPF_JUMP(BPF_JMP | BPF_JSET | BPF_K, 0x1fff, 9, 0),
        BPF_STMT(BPF_LDX | BPF_B | BPF_MSH, 14),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)(SKF_AD_OFF + SKF_AD_PKTTYPE)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, PACKET_OUTGOING, 0, 3),
        BPF_STMT(BPF_LD | BPF_B | BPF_IND, 27),
        BPF_STMT(BPF_ALU | BPF_AND | BPF_K, 0x12),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 0x12, 2, 3),
        BPF_STMT(BPF_LD | BPF_B | BPF_IND, 27),
        BPF_JUMP(BPF_JMP | BPF_JSET | BPF_K, 0x15, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, 128),
        BPF_STMT(BPF_RET | BPF_K, 0),
    };
    struct sock_fprog bpf_prog = {
        .len = (unsigned short)(sizeof(bpf_code) / sizeof(bpf_code[0])),
        .filter = bpf_code,
    };
    if (setsockopt(rx_sock, SOL_SOCKET, SO_ATTACH_FILTER, &bpf_prog, sizeof(bpf_prog)) < 0) {
        perror("SO_ATTACH_FILTER");
        close(rx_sock);
        close(tx_sock);
        free(table);
        return 1;
    }

    size_t ring_len = (size_t)req.tp_block_size * (size_t)req.tp_block_nr;
    uint8_t *ring = (uint8_t *)mmap(NULL, ring_len, PROT_READ | PROT_WRITE, MAP_SHARED, rx_sock, 0);
    if (ring == MAP_FAILED) {
        perror("mmap rx ring");
        close(rx_sock);
        close(tx_sock);
        free(table);
        return 1;
    }

    struct sockaddr_ll sll;
    memset(&sll, 0, sizeof(sll));
    sll.sll_family = AF_PACKET;
    sll.sll_protocol = htons(ETH_P_ALL);
    sll.sll_ifindex = (int)ifindex;
    if (bind(rx_sock, (struct sockaddr *)&sll, sizeof(sll)) < 0) {
        perror("bind rx");
        munmap(ring, ring_len);
        close(rx_sock);
        close(tx_sock);
        free(table);
        return 1;
    }

    signal(SIGINT, on_sig);
    signal(SIGTERM, on_sig);

    fprintf(stdout, "[START] xfwd-dsr-ct-sync listening on %s (fallback=%s), mark=0x%x, slots=%u, idle=%us\n",
            iface, ip_str[0] ? ip_str : "per-port", fwmark, table_size, idle_max_sec);
    fflush(stdout);
    write_stats_json(stats_path);

    struct pollfd pfd;
    pfd.fd = rx_sock;
    pfd.events = POLLIN;
    pfd.revents = 0;

    uint32_t block_idx = 0;
    uint32_t sweep_cursor = 0;
    uint32_t last_stats_ts = mono_sec();
    uint32_t last_stats_file_ts = last_stats_ts;
    uint32_t last_port_chk_ts = last_stats_ts;
    uint64_t last_sweep_ms = 0;

    while (running) {
        struct tpacket_block_desc *bd =
            (struct tpacket_block_desc *)(ring + (size_t)block_idx * RING_BLOCK_SIZE);
        if ((bd->hdr.bh1.block_status & TP_STATUS_USER) == 0) {
            pfd.revents = 0;
            poll(&pfd, 1, 50);
        }

        uint32_t now = mono_sec();
        for (uint32_t b = 0; b < RING_BLOCK_NR; b++) {
            bd = (struct tpacket_block_desc *)(ring + (size_t)block_idx * RING_BLOCK_SIZE);
            if ((bd->hdr.bh1.block_status & TP_STATUS_USER) == 0) {
                break;
            }
            __sync_synchronize();
            uint32_t num_pkts = bd->hdr.bh1.num_pkts;
            uint32_t off = bd->hdr.bh1.offset_to_first_pkt;
            for (uint32_t p = 0; p < num_pkts; p++) {
                if (off > RING_BLOCK_SIZE - (uint32_t)sizeof(struct tpacket3_hdr)) {
                    break;
                }
                const struct tpacket3_hdr *hdr = (const struct tpacket3_hdr *)((const uint8_t *)bd + off);
                if (hdr->tp_mac <= RING_BLOCK_SIZE - off &&
                    hdr->tp_snaplen <= RING_BLOCK_SIZE - off - hdr->tp_mac) {
                    const struct sockaddr_ll *sll_pkt =
                        (const struct sockaddr_ll *)((const uint8_t *)hdr + TPACKET_ALIGN(sizeof(*hdr)));
                    process_packet(
                        (const uint8_t *)hdr + hdr->tp_mac,
                        (ssize_t)hdr->tp_snaplen,
                        sll_pkt->sll_pkttype,
                        now
                    );
                }
                if (hdr->tp_next_offset == 0) {
                    break;
                }
                off += hdr->tp_next_offset;
            }
            bd->hdr.bh1.block_status = TP_STATUS_KERNEL;
            __sync_synchronize();
            block_idx = (block_idx + 1u) % RING_BLOCK_NR;
        }

        struct timespec ts_ms;
        clock_gettime(CLOCK_MONOTONIC, &ts_ms);
        uint64_t now_ms = (uint64_t)ts_ms.tv_sec * 1000ULL + (uint64_t)(ts_ms.tv_nsec / 1000000L);
        if (now_ms - last_sweep_ms >= 100ULL && active_slots > 0) {
            last_sweep_ms = now_ms;
            uint32_t sent_tick = 0;
            uint32_t checked = 0;
            while (checked < sweep_batch && sent_tick < MAX_RST_PER_TICK && active_slots > 0) {
                struct flow_slot *s = &table[sweep_cursor];
                int expire_fin = (s->state == SLOT_CLOSING && (now - s->last_ts) >= FIN_GRACE_SEC);
                int expire_idle = (s->state == SLOT_ACTIVE && (now - s->last_ts) >= idle_max_sec);
                if (expire_fin || expire_idle) {
                    uint32_t active_lip = port_local_ip[s->local_port];
                    if (active_lip != 0 && active_lip == s->local_ip) {
                        sync_close(s, active_lip);
                        if (expire_fin) stat_synced_fin++;
                        else stat_synced_idle++;
                        sent_tick++;
                    }
                    table_remove_at(sweep_cursor);
                    checked++;
                    continue;
                }
                sweep_cursor = (sweep_cursor + 1u) & table_mask;
                checked++;
            }
        }

        flush_tx_batch();

        if (now - last_port_chk_ts >= PORT_CHECK_INTERVAL_SEC) {
            last_port_chk_ts = now;
            reload_ports_file(ports_path, &ports_sig);
        }

        if (now - last_stats_file_ts >= STATS_FILE_INTERVAL_SEC) {
            last_stats_file_ts = now;
            struct tpacket_stats_v3 tp_st;
            socklen_t tp_len = (socklen_t)sizeof(tp_st);
            if (getsockopt(rx_sock, SOL_PACKET, PACKET_STATISTICS, &tp_st, &tp_len) == 0) {
                stat_rx_drops += (uint64_t)tp_st.tp_drops;
            }
            write_stats_json(stats_path);
        }

        if (now - last_stats_ts >= STATS_INTERVAL_SEC) {
            last_stats_ts = now;
            fprintf(stdout,
                    "[STATS] tracked_synack=%llu synced_on_rst=%llu synced_on_fin=%llu "
                    "synced_on_idle=%llu active_slots=%u dropped_full=%llu rx_drops=%llu tx_err=%llu\n",
                    (unsigned long long)stat_tracked_synack,
                    (unsigned long long)stat_synced_rst,
                    (unsigned long long)stat_synced_fin,
                    (unsigned long long)stat_synced_idle,
                    active_slots,
                    (unsigned long long)stat_dropped_full,
                    (unsigned long long)stat_rx_drops,
                    (unsigned long long)stat_tx_errors);
            fflush(stdout);
        }
    }

    flush_tx_batch();
    if (stats_path && stats_path[0]) {
        unlink(stats_path);
    }
    munmap(ring, ring_len);
    close(rx_sock);
    close(tx_sock);
    free(table);
    return 0;
}
