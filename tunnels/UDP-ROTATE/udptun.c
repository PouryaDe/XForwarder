#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/if.h>
#include <linux/if_tun.h>
#include <netinet/in.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define MAX_PKT 2048
#define HDR_LEN 10
#define MAGIC_VAL 0x5855
#define PKT_DATA 1
#define PKT_HB   2
/* 512-slot ring keeps ephemeral client sockets open >1s even at 10k+ pkts/s
 * so replies arriving on slow 240ms ECMP legs never hit a closed local port. */
#define SOCK_RING 512
#define SMALL_PKT_MAX 256
/* 4096-slot O(1) sequence ring prevents duplicate writes across 240ms RTT bursts. */
#define DEDUP_SZ 4096

static uint64_t g_psk_hash = 0x9e3779b97f4a7c15ULL;
static int g_epfd = -1;
static int g_tun_fd = -1;
static int g_is_client = 0;
static int g_obfs_xor = 1;
static int g_race_small = 2;
static uint64_t g_rotate_bytes = 24576;
static uint32_t g_rotate_pkts = 24;
static uint64_t g_rotate_ms = 1500;

static struct sockaddr_in g_peers[2];
static int g_peer_idx = 0;
static int g_peer_cnt = 0;

typedef struct {
    int fd;
    uint64_t bytes;
    uint32_t pkts;
    uint64_t created_ms;
} udp_slot_t;

static udp_slot_t g_ring[SOCK_RING];
static int g_cur = 0;
static int g_prev = -1;
static uint32_t g_rng_state = 0x12345678U;
static uint32_t g_tx_seq = 1;
static uint32_t g_dedup[DEDUP_SZ];

static uint64_t now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000ULL);
}

static uint32_t fast_rand32(void) {
    uint32_t x = g_rng_state;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    g_rng_state = x;
    return x;
}

static uint64_t splitmix64(uint64_t *state) {
    uint64_t z = (*state += 0x9e3779b97f4a7c15ULL);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}

static void fnv1a_psk(const char *psk) {
    uint64_t h = 14695981039346656037ULL;
    for (const unsigned char *p = (const unsigned char *)psk; *p; p++) {
        h ^= *p;
        h *= 1099511628211ULL;
    }
    g_psk_hash = h;
}

static void xor_crypt(uint8_t *buf, size_t len, uint32_t nonce) {
    if (!g_obfs_xor) return;
    uint64_t st = g_psk_hash ^ ((uint64_t)nonce * 0x9e3779b97f4a7c15ULL);
    size_t i = 0;
    while (i + 8 <= len) {
        uint64_t k = splitmix64(&st);
        uint64_t v;
        memcpy(&v, buf + i, 8);
        v ^= k;
        memcpy(buf + i, &v, 8);
        i += 8;
    }
    if (i < len) {
        uint64_t k = splitmix64(&st);
        uint8_t kb[8];
        memcpy(kb, &k, 8);
        for (size_t j = 0; i + j < len; j++) {
            buf[i + j] ^= kb[j];
        }
    }
}

static int set_nonblock(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0) return -1;
    return fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

static int open_tun(const char *ifname) {
    struct ifreq ifr;
    int fd = open("/dev/net/tun", O_RDWR);
    if (fd < 0) {
        perror("open /dev/net/tun");
        return -1;
    }
    memset(&ifr, 0, sizeof(ifr));
    ifr.ifr_flags = IFF_TUN | IFF_NO_PI;
    snprintf(ifr.ifr_name, IFNAMSIZ, "%s", ifname);
    if (ioctl(fd, TUNSETIFF, &ifr) < 0) {
        perror("TUNSETIFF");
        close(fd);
        return -1;
    }
    set_nonblock(fd);
    return fd;
}

static int make_udp_sock(int bind_port) {
    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) return -1;
    set_nonblock(fd);
    int buf = 1024 * 1024;
    setsockopt(fd, SOL_SOCKET, SO_RCVBUF, &buf, sizeof(buf));
    setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &buf, sizeof(buf));
    if (bind_port > 0) {
        int yes = 1;
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
        struct sockaddr_in addr;
        memset(&addr, 0, sizeof(addr));
        addr.sin_family = AF_INET;
        addr.sin_port = htons((uint16_t)bind_port);
        addr.sin_addr.s_addr = INADDR_ANY;
        if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
            perror("bind");
            close(fd);
            return -1;
        }
    }
    struct epoll_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.events = EPOLLIN;
    ev.data.fd = fd;
    if (epoll_ctl(g_epfd, EPOLL_CTL_ADD, fd, &ev) < 0) {
        perror("epoll_ctl add udp");
        close(fd);
        return -1;
    }
    return fd;
}

static void send_pkt_to(int fd, const struct sockaddr_in *dst, uint8_t type, uint32_t seq, const uint8_t *payload, size_t plen) {
    if (plen > MAX_PKT) return;
    uint8_t out[HDR_LEN + MAX_PKT];
    uint32_t nonce = fast_rand32();
    memcpy(out, &nonce, 4);
    out[4] = (uint8_t)(MAGIC_VAL >> 8);
    out[5] = (uint8_t)((MAGIC_VAL & 0xF0) | (type & 0x0F));
    memcpy(out + 6, &seq, 4);
    if (plen > 0 && payload != NULL) {
        memcpy(out + HDR_LEN, payload, plen);
    }
    xor_crypt(out + 4, 6 + plen, nonce);
    sendto(fd, out, HDR_LEN + plen, 0, (const struct sockaddr *)dst, sizeof(*dst));
}

static void rotate_client_socket(uint64_t now) {
    int next = (g_cur + 1) % SOCK_RING;
    if (g_ring[next].fd >= 0) {
        epoll_ctl(g_epfd, EPOLL_CTL_DEL, g_ring[next].fd, NULL);
        close(g_ring[next].fd);
        g_ring[next].fd = -1;
    }
    int nfd = make_udp_sock(0);
    if (nfd < 0) return;
    if (g_ring[g_cur].fd >= 0) g_prev = g_cur;
    g_ring[next].fd = nfd;
    g_ring[next].bytes = 0;
    g_ring[next].pkts = 0;
    g_ring[next].created_ms = now;
    g_cur = next;
    send_pkt_to(nfd, &g_peers[0], PKT_HB, 0, NULL, 0);
}

static void maybe_rotate(uint64_t now) {
    udp_slot_t *s = &g_ring[g_cur];
    if (s->fd < 0 || s->bytes >= g_rotate_bytes || s->pkts >= g_rotate_pkts || (now - s->created_ms) >= g_rotate_ms) {
        rotate_client_socket(now);
    }
}

static void record_peer(const struct sockaddr_in *src) {
    for (int i = 0; i < g_peer_cnt; i++) {
        if (g_peers[i].sin_addr.s_addr == src->sin_addr.s_addr && g_peers[i].sin_port == src->sin_port) {
            return;
        }
    }
    g_peers[g_peer_idx] = *src;
    g_peer_idx = (g_peer_idx + 1) & 1;
    if (g_peer_cnt < 2) g_peer_cnt++;
}

int main(int argc, char **argv) {
    const char *mode = NULL, *ifname = NULL, *remote_ip = NULL, *psk = "xfwd";
    int port = 8450;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--mode") && i + 1 < argc) mode = argv[++i];
        else if (!strcmp(argv[i], "--ifname") && i + 1 < argc) ifname = argv[++i];
        else if (!strcmp(argv[i], "--remote") && i + 1 < argc) remote_ip = argv[++i];
        else if (!strcmp(argv[i], "--port") && i + 1 < argc) port = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--psk") && i + 1 < argc) psk = argv[++i];
        else if (!strcmp(argv[i], "--rotate-bytes") && i + 1 < argc) {
            long v = atol(argv[++i]);
            if (v >= 1024 && v <= 1048576) g_rotate_bytes = (uint64_t)v;
        } else if (!strcmp(argv[i], "--rotate-pkts") && i + 1 < argc) {
            int v = atoi(argv[++i]);
            if (v >= 2 && v <= 1000) g_rotate_pkts = (uint32_t)v;
        } else if (!strcmp(argv[i], "--rotate-ms") && i + 1 < argc) {
            long v = atol(argv[++i]);
            if (v >= 100 && v <= 60000) g_rotate_ms = (uint64_t)v;
        } else if (!strcmp(argv[i], "--race-small") && i + 1 < argc) {
            int v = atoi(argv[++i]);
            g_race_small = (v >= 2) ? 2 : 1;
        } else if (!strcmp(argv[i], "--obfs") && i + 1 < argc) {
            const char *ov = argv[++i];
            g_obfs_xor = (!strcmp(ov, "none") || !strcmp(ov, "0")) ? 0 : 1;
        }
    }
    if (!mode || !ifname) {
        fprintf(stderr, "Usage: %s --mode client|server --ifname IF --port PORT --psk PSK [--remote IP]\n", argv[0]);
        return 1;
    }
    g_is_client = !strcmp(mode, "client");
    if (g_is_client && !remote_ip) {
        fprintf(stderr, "client requires --remote\n");
        return 1;
    }
    fnv1a_psk(psk);
    g_rng_state ^= (uint32_t)getpid() ^ (uint32_t)time(NULL);
    memset(g_dedup, 0, sizeof(g_dedup));

    g_epfd = epoll_create1(0);
    if (g_epfd < 0) { perror("epoll_create1"); return 1; }

    g_tun_fd = open_tun(ifname);
    if (g_tun_fd < 0) return 1;

    struct epoll_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.events = EPOLLIN;
    ev.data.fd = g_tun_fd;
    if (epoll_ctl(g_epfd, EPOLL_CTL_ADD, g_tun_fd, &ev) < 0) {
        perror("epoll_ctl tun");
        return 1;
    }

    for (int i = 0; i < SOCK_RING; i++) g_ring[i].fd = -1;

    if (g_is_client) {
        memset(&g_peers[0], 0, sizeof(g_peers[0]));
        g_peers[0].sin_family = AF_INET;
        g_peers[0].sin_port = htons((uint16_t)port);
        if (inet_pton(AF_INET, remote_ip, &g_peers[0].sin_addr) != 1) {
            fprintf(stderr, "invalid remote ip\n");
            return 1;
        }
        g_peer_cnt = 1;
        rotate_client_socket(now_ms());
        rotate_client_socket(now_ms());
        fprintf(stderr, "[INFO] udptun client -> %s:%d (ifname=%s, rot=%lluB/%upkts/%llums, race_small=%d, obfs=%s)\n",
                remote_ip, port, ifname, (unsigned long long)g_rotate_bytes, g_rotate_pkts,
                (unsigned long long)g_rotate_ms, g_race_small, g_obfs_xor ? "xor" : "none");
    } else {
        int sfd = make_udp_sock(port);
        if (sfd < 0) return 1;
        g_ring[0].fd = sfd;
        fprintf(stderr, "[INFO] udptun server listening 0.0.0.0:%d (ifname=%s, race_small=%d, obfs=%s)\n",
                port, ifname, g_race_small, g_obfs_xor ? "xor" : "none");
    }

    struct epoll_event events[64];
    uint8_t buf[HDR_LEN + MAX_PKT];
    while (1) {
        int nfds = epoll_wait(g_epfd, events, 64, 500);
        if (nfds < 0) {
            if (errno == EINTR) continue;
            perror("epoll_wait");
            break;
        }
        uint64_t now = now_ms();
        if (g_is_client) maybe_rotate(now);
        for (int i = 0; i < nfds; i++) {
            int fd = events[i].data.fd;
            if (fd == g_tun_fd) {
                for (;;) {
                    ssize_t n = read(g_tun_fd, buf, MAX_PKT);
                    if (n <= 0) break;
                    uint32_t seq = g_tx_seq++;
                    if (seq == 0) seq = g_tx_seq++;
                    if (g_is_client) {
                        maybe_rotate(now);
                        int ufd = g_ring[g_cur].fd;
                        if (ufd >= 0) {
                            send_pkt_to(ufd, &g_peers[0], PKT_DATA, seq, buf, (size_t)n);
                            g_ring[g_cur].bytes += (uint64_t)n;
                            g_ring[g_cur].pkts += 1;
                        }
                        if (g_race_small >= 2 && n <= SMALL_PKT_MAX && g_prev >= 0 && g_ring[g_prev].fd >= 0 && g_prev != g_cur) {
                            send_pkt_to(g_ring[g_prev].fd, &g_peers[0], PKT_DATA, seq, buf, (size_t)n);
                            g_ring[g_prev].bytes += (uint64_t)n;
                            g_ring[g_prev].pkts += 1;
                        }
                    } else if (g_peer_cnt > 0) {
                        int p0 = (g_peer_idx + 1) & 1;
                        if (g_peer_cnt == 1) p0 = 0;
                        send_pkt_to(g_ring[0].fd, &g_peers[p0], PKT_DATA, seq, buf, (size_t)n);
                        if (g_race_small >= 2 && n <= SMALL_PKT_MAX && g_peer_cnt == 2) {
                            int p1 = p0 ^ 1;
                            send_pkt_to(g_ring[0].fd, &g_peers[p1], PKT_DATA, seq, buf, (size_t)n);
                        }
                    }
                }
            } else {
                for (;;) {
                    struct sockaddr_in src;
                    socklen_t slen = sizeof(src);
                    ssize_t n = recvfrom(fd, buf, sizeof(buf), 0, (struct sockaddr *)&src, &slen);
                    if (n < HDR_LEN) break;
                    uint32_t nonce;
                    memcpy(&nonce, buf, 4);
                    xor_crypt(buf + 4, (size_t)(n - 4), nonce);
                    if (buf[4] != (uint8_t)(MAGIC_VAL >> 8) || (buf[5] & 0xF0) != (uint8_t)(MAGIC_VAL & 0xF0)) {
                        continue;
                    }
                    uint8_t ptype = buf[5] & 0x0F;
                    uint32_t seq;
                    memcpy(&seq, buf + 6, 4);
                    if (!g_is_client) {
                        record_peer(&src);
                    } else {
                        for (int k = 0; k < SOCK_RING; k++) {
                            if (g_ring[k].fd == fd) {
                                g_ring[k].bytes += (uint64_t)n;
                                g_ring[k].pkts += 1;
                                break;
                            }
                        }
                    }
                    if (ptype == PKT_DATA && n > HDR_LEN) {
                        uint32_t slot = seq & (DEDUP_SZ - 1);
                        if (seq != 0 && g_dedup[slot] == seq) {
                            continue;
                        }
                        g_dedup[slot] = seq;
                        ssize_t w = write(g_tun_fd, buf + HDR_LEN, (size_t)(n - HDR_LEN));
                        (void)w;
                    }
                }
            }
        }
    }
    return 0;
}
