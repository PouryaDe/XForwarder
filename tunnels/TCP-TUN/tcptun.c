/*
 * tcptun.c - Lightweight Multi-Stream L3 TUN-over-TCP Daemon for XManager
 *
 * Bridges a Linux TUN interface (IFF_TUN | IFF_NOPI) over 1..N persistent
 * TCP connections with:
 *   - 32-bit sequence-deduplicated multi-stream packet racing (--race / --race-small)
 *     so packet drops on one TCP stream are transparently masked by another
 *     healthy stream without waiting for TCP RTO.
 *   - Shallow queues (TCP_NOTSENT_LOWAT + 32KB TX buffer) to prevent bufferbloat.
 *   - 5-tuple flow hashing for data streams and dedicated ICMP lane support.
 *
 * Compile: gcc -O2 -Wall -Wextra -o tcptun tcptun.c
 */

#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/if.h>
#include <linux/if_tun.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define MAX_STREAMS 16
#define MAX_CONN 64
#define MAX_PKT_SIZE 65535
#define PKT_HDR_LEN 6 /* 2-byte length + 4-byte sequence */
#define RX_BUF_SIZE (128 * 1024)
#define TX_BUF_SIZE (32 * 1024)
#define NOTSENT_LOWAT_BYTES 16384
#define DEDUP_WIN 4096
#define DEDUP_WORDS (DEDUP_WIN / 64)
#define SMALL_PKT_THRESHOLD 256

#define AUTH_MAGIC "XMTUN2"
#define AUTH_MAGIC_LEN 6
#define MAX_PSK_LEN 64
#define AUTH_FRAME_LEN (AUTH_MAGIC_LEN + MAX_PSK_LEN)

typedef enum {
    MODE_SERVER = 0,
    MODE_CLIENT = 1
} run_mode_t;

typedef struct {
    int fd;
    int authed;
    int connecting;
    time_t last_attempt;

    uint8_t rx_buf[RX_BUF_SIZE];
    size_t rx_len;

    uint8_t tx_buf[TX_BUF_SIZE];
    size_t tx_head;
    size_t tx_tail;
} tcp_stream_t;

typedef struct {
    int initialized;
    uint32_t max_seq;
    uint64_t bitmap[DEDUP_WORDS];
} dedup_win_t;

static volatile sig_atomic_t g_running = 1;
static int g_epoll_fd = -1;
static int g_tun_fd = -1;
static int g_listen_fd = -1;
static run_mode_t g_mode = MODE_CLIENT;
static char g_ifname[IFNAMSIZ] = "tcptun1";
static char g_remote_ip[64] = "";
static int g_port = 443;
static int g_num_streams = 8;
static int g_race_data = 2;
static int g_race_small = 3;
static char g_psk[MAX_PSK_LEN] = "xmanager-default-psk";
static tcp_stream_t g_streams[MAX_CONN];
static dedup_win_t g_dedup;
static uint32_t g_tx_seq = 0;
static uint32_t g_rr_cursor = 0;

static void handle_sig(int sig) {
    (void)sig;
    g_running = 0;
}

static int set_nonblocking(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0) return -1;
    return fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

static void tune_tcp_socket(int fd) {
    int one = 1;
    int keepidle = 10;
    int keepintvl = 3;
    int keepcnt = 3;
    int lowat = NOTSENT_LOWAT_BYTES;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &one, sizeof(one));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPIDLE, &keepidle, sizeof(keepidle));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPINTVL, &keepintvl, sizeof(keepintvl));
    setsockopt(fd, IPPROTO_TCP, TCP_KEEPCNT, &keepcnt, sizeof(keepcnt));
#ifdef TCP_NOTSENT_LOWAT
    setsockopt(fd, IPPROTO_TCP, TCP_NOTSENT_LOWAT, &lowat, sizeof(lowat));
#else
    (void)lowat;
#endif
#ifdef TCP_THIN_LINEAR_TIMEOUTS
    setsockopt(fd, IPPROTO_TCP, TCP_THIN_LINEAR_TIMEOUTS, &one, sizeof(one));
#endif
#ifdef TCP_THIN_DUPACK
    setsockopt(fd, IPPROTO_TCP, TCP_THIN_DUPACK, &one, sizeof(one));
#endif
#ifdef TCP_QUICKACK
    setsockopt(fd, IPPROTO_TCP, TCP_QUICKACK, &one, sizeof(one));
#endif
}

static int epoll_mod(int fd, uint32_t events, void *ptr) {
    struct epoll_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.events = events;
    ev.data.ptr = ptr;
    return epoll_ctl(g_epoll_fd, EPOLL_CTL_MOD, fd, &ev);
}

static int epoll_add(int fd, uint32_t events, void *ptr) {
    struct epoll_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.events = events;
    ev.data.ptr = ptr;
    return epoll_ctl(g_epoll_fd, EPOLL_CTL_ADD, fd, &ev);
}

static int open_tun(const char *dev) {
    struct ifreq ifr;
    int fd = open("/dev/net/tun", O_RDWR);
    if (fd < 0) {
        perror("open /dev/net/tun");
        return -1;
    }
    memset(&ifr, 0, sizeof(ifr));
    ifr.ifr_flags = IFF_TUN | IFF_NO_PI;
    snprintf(ifr.ifr_name, IFNAMSIZ, "%s", dev);
    if (ioctl(fd, TUNSETIFF, (void *)&ifr) < 0) {
        perror("ioctl TUNSETIFF");
        close(fd);
        return -1;
    }
    if (set_nonblocking(fd) < 0) {
        perror("set_nonblocking tun");
        close(fd);
        return -1;
    }
    return fd;
}

static void dedup_reset(void) {
    memset(&g_dedup, 0, sizeof(g_dedup));
}

/* Returns 1 if packet is new and should be accepted, 0 if duplicate/stale */
static int dedup_check_and_mark(uint32_t seq) {
    if (!g_dedup.initialized) {
        g_dedup.initialized = 1;
        g_dedup.max_seq = seq;
        memset(g_dedup.bitmap, 0, sizeof(g_dedup.bitmap));
        uint32_t idx = seq & (DEDUP_WIN - 1);
        g_dedup.bitmap[idx >> 6] |= (1ULL << (idx & 63));
        return 1;
    }

    int32_t diff = (int32_t)(seq - g_dedup.max_seq);
    if (diff > 0) {
        if (diff >= DEDUP_WIN) {
            memset(g_dedup.bitmap, 0, sizeof(g_dedup.bitmap));
        } else {
            for (int32_t s = 1; s <= diff; s++) {
                uint32_t clr = g_dedup.max_seq + (uint32_t)s;
                uint32_t idx = clr & (DEDUP_WIN - 1);
                g_dedup.bitmap[idx >> 6] &= ~(1ULL << (idx & 63));
            }
        }
        g_dedup.max_seq = seq;
        uint32_t idx = seq & (DEDUP_WIN - 1);
        g_dedup.bitmap[idx >> 6] |= (1ULL << (idx & 63));
        return 1;
    }

    int32_t age = -diff;
    if (age >= DEDUP_WIN) {
        /* If peer restarted sequence counter near 1, re-sync */
        if (seq < 64 && g_dedup.max_seq > 128) {
            dedup_reset();
            return dedup_check_and_mark(seq);
        }
        return 0;
    }

    uint32_t idx = seq & (DEDUP_WIN - 1);
    uint64_t mask = 1ULL << (idx & 63);
    if (g_dedup.bitmap[idx >> 6] & mask) {
        return 0; /* Duplicate */
    }
    g_dedup.bitmap[idx >> 6] |= mask;
    return 1;
}

static void close_stream(tcp_stream_t *st) {
    if (st->fd >= 0) {
        epoll_ctl(g_epoll_fd, EPOLL_CTL_DEL, st->fd, NULL);
        close(st->fd);
        st->fd = -1;
    }
    st->authed = 0;
    st->connecting = 0;
    st->rx_len = 0;
    st->tx_head = 0;
    st->tx_tail = 0;
}

static int queue_tx(tcp_stream_t *st, const uint8_t *data, size_t len) {
    size_t used = st->tx_tail - st->tx_head;
    if (used + len > TX_BUF_SIZE) {
        if (st->tx_head > 0) {
            memmove(st->tx_buf, st->tx_buf + st->tx_head, used);
            st->tx_head = 0;
            st->tx_tail = used;
        }
        if (st->tx_tail + len > TX_BUF_SIZE) {
            return -1;
        }
    } else if (st->tx_tail + len > TX_BUF_SIZE) {
        memmove(st->tx_buf, st->tx_buf + st->tx_head, used);
        st->tx_head = 0;
        st->tx_tail = used;
    }
    memcpy(st->tx_buf + st->tx_tail, data, len);
    st->tx_tail += len;
    return 0;
}

static int flush_tx(tcp_stream_t *st) {
    while (st->tx_head < st->tx_tail) {
        ssize_t n = send(st->fd, st->tx_buf + st->tx_head, st->tx_tail - st->tx_head, MSG_NOSIGNAL);
        if (n > 0) {
            st->tx_head += (size_t)n;
        } else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            epoll_mod(st->fd, EPOLLIN | EPOLLOUT, st);
            return 0;
        } else {
            return -1;
        }
    }
    st->tx_head = 0;
    st->tx_tail = 0;
    epoll_mod(st->fd, EPOLLIN, st);
    return 0;
}

static void send_auth_frame(tcp_stream_t *st) {
    uint8_t frame[AUTH_FRAME_LEN];
    size_t psk_len = strnlen(g_psk, MAX_PSK_LEN - 1);
    memset(frame, 0, sizeof(frame));
    memcpy(frame, AUTH_MAGIC, AUTH_MAGIC_LEN);
    memcpy(frame + AUTH_MAGIC_LEN, g_psk, psk_len);
    queue_tx(st, frame, sizeof(frame));
    flush_tx(st);
}

static void client_connect_stream(tcp_stream_t *st) {
    struct sockaddr_in addr;
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return;

    set_nonblocking(fd);
    tune_tcp_socket(fd);

    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)g_port);
    if (inet_pton(AF_INET, g_remote_ip, &addr.sin_addr) != 1) {
        close(fd);
        return;
    }

    int rc = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    st->fd = fd;
    st->rx_len = 0;
    st->tx_head = 0;
    st->tx_tail = 0;
    st->last_attempt = time(NULL);

    if (rc == 0) {
        st->connecting = 0;
        st->authed = 1;
        epoll_add(fd, EPOLLIN, st);
        send_auth_frame(st);
    } else if (errno == EINPROGRESS) {
        st->connecting = 1;
        st->authed = 0;
        epoll_add(fd, EPOLLIN | EPOLLOUT, st);
    } else {
        close(fd);
        st->fd = -1;
    }
}

static int create_listener(int port) {
    struct sockaddr_in addr;
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return -1;

    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
#ifdef SO_REUSEPORT
    setsockopt(fd, SOL_SOCKET, SO_REUSEPORT, &one, sizeof(one));
#endif
    set_nonblocking(fd);

    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = INADDR_ANY;
    addr.sin_port = htons((uint16_t)port);

    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        perror("bind");
        close(fd);
        return -1;
    }
    if (listen(fd, 64) < 0) {
        perror("listen");
        close(fd);
        return -1;
    }
    return fd;
}

static uint32_t hash_ipv4_flow(const uint8_t *pkt, size_t len) {
    if (len < 20 || (pkt[0] >> 4) != 4) {
        return g_rr_cursor++;
    }
    uint8_t ihl = (uint8_t)((pkt[0] & 0x0F) * 4);
    uint8_t proto = pkt[9];
    uint32_t h = 2166136261u;
    for (int i = 12; i < 20; i++) {
        h ^= pkt[i];
        h *= 16777619u;
    }
    h ^= proto;
    h *= 16777619u;
    if ((proto == 6 || proto == 17) && len >= (size_t)(ihl + 4)) {
        for (int i = 0; i < 4; i++) {
            h ^= pkt[ihl + i];
            h *= 16777619u;
        }
    }
    return h;
}

static void handle_tun_read(void) {
    uint8_t buf[MAX_PKT_SIZE + PKT_HDR_LEN];
    for (;;) {
        ssize_t n = read(g_tun_fd, buf + PKT_HDR_LEN, MAX_PKT_SIZE);
        if (n < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK) break;
            break;
        }
        if (n == 0) break;

        int ready_idx[MAX_CONN];
        int ready_cnt = 0;
        for (int i = 0; i < MAX_CONN; i++) {
            if (g_streams[i].fd >= 0 && g_streams[i].authed) {
                ready_idx[ready_cnt++] = i;
            }
        }
        if (ready_cnt == 0) continue;

        uint32_t seq = ++g_tx_seq;
        uint16_t net_len = htons((uint16_t)n);
        uint32_t net_seq = htonl(seq);
        memcpy(buf, &net_len, 2);
        memcpy(buf + 2, &net_seq, 4);

        int copies = ((size_t)n <= SMALL_PKT_THRESHOLD) ? g_race_small : g_race_data;
        if (copies < 1) copies = 1;
        if (copies > ready_cnt) copies = ready_cnt;

        uint32_t h = hash_ipv4_flow(buf + PKT_HDR_LEN, (size_t)n);
        int base = (int)(h % (uint32_t)ready_cnt);
        for (int c = 0; c < copies; c++) {
            int sidx = ready_idx[(base + c) % ready_cnt];
            tcp_stream_t *st = &g_streams[sidx];
            if (queue_tx(st, buf, (size_t)n + PKT_HDR_LEN) == 0) {
                if (flush_tx(st) < 0) {
                    close_stream(st);
                }
            }
        }
    }
}

static void handle_stream_read(tcp_stream_t *st) {
    for (;;) {
        size_t avail = RX_BUF_SIZE - st->rx_len;
        if (avail == 0) {
            close_stream(st);
            return;
        }
        ssize_t n = recv(st->fd, st->rx_buf + st->rx_len, avail, 0);
        if (n < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK) break;
            close_stream(st);
            return;
        }
        if (n == 0) {
            close_stream(st);
            return;
        }
        st->rx_len += (size_t)n;

#ifdef TCP_QUICKACK
        int one = 1;
        setsockopt(st->fd, IPPROTO_TCP, TCP_QUICKACK, &one, sizeof(one));
#endif

        size_t offset = 0;
        if (!st->authed) {
            if (st->rx_len < AUTH_FRAME_LEN) {
                continue;
            }
            if (memcmp(st->rx_buf, AUTH_MAGIC, AUTH_MAGIC_LEN) != 0 ||
                strncmp((const char *)(st->rx_buf + AUTH_MAGIC_LEN), g_psk, MAX_PSK_LEN) != 0) {
                close_stream(st);
                return;
            }
            st->authed = 1;
            if (g_mode == MODE_SERVER) {
                int authed_cnt = 0;
                int oldest_idx = -1;
                for (int i = 0; i < MAX_CONN; i++) {
                    if (g_streams[i].fd >= 0 && g_streams[i].authed) {
                        authed_cnt++;
                        if (&g_streams[i] != st && oldest_idx < 0) {
                            oldest_idx = i;
                        }
                    }
                }
                if (authed_cnt > g_num_streams && oldest_idx >= 0) {
                    close_stream(&g_streams[oldest_idx]);
                }
            }
            offset = AUTH_FRAME_LEN;
        }

        while (st->rx_len - offset >= PKT_HDR_LEN) {
            uint16_t net_len;
            uint32_t net_seq;
            memcpy(&net_len, st->rx_buf + offset, 2);
            memcpy(&net_seq, st->rx_buf + offset + 2, 4);
            uint16_t pkt_len = ntohs(net_len);
            uint32_t seq = ntohl(net_seq);
            if (pkt_len == 0) {
                offset += PKT_HDR_LEN;
                continue;
            }
            if (st->rx_len - offset < (size_t)(PKT_HDR_LEN + pkt_len)) {
                break;
            }
            if (dedup_check_and_mark(seq)) {
                ssize_t wn = write(g_tun_fd, st->rx_buf + offset + PKT_HDR_LEN, pkt_len);
                (void)wn;
            }
            offset += PKT_HDR_LEN + pkt_len;
        }

        if (offset > 0) {
            size_t rem = st->rx_len - offset;
            if (rem > 0) {
                memmove(st->rx_buf, st->rx_buf + offset, rem);
            }
            st->rx_len = rem;
        }
    }
}

static void handle_accept(void) {
    for (;;) {
        struct sockaddr_in cli;
        socklen_t clen = sizeof(cli);
        int cfd = accept(g_listen_fd, (struct sockaddr *)&cli, &clen);
        if (cfd < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK) break;
            break;
        }
        set_nonblocking(cfd);
        tune_tcp_socket(cfd);

        int slot = -1;
        for (int i = 0; i < MAX_CONN; i++) {
            if (g_streams[i].fd < 0) {
                slot = i;
                break;
            }
        }
        if (slot < 0) {
            /* Only evict unauthenticated pending sockets, never live authed streams */
            for (int i = 0; i < MAX_CONN; i++) {
                if (g_streams[i].fd >= 0 && !g_streams[i].authed) {
                    slot = i;
                    close_stream(&g_streams[slot]);
                    break;
                }
            }
        }
        if (slot < 0) {
            close(cfd);
            continue;
        }
        tcp_stream_t *st = &g_streams[slot];
        st->fd = cfd;
        st->authed = 0;
        st->connecting = 0;
        st->rx_len = 0;
        st->tx_head = 0;
        st->tx_tail = 0;
        epoll_add(cfd, EPOLLIN, st);
    }
}

static void usage(const char *prog) {
    fprintf(stderr,
        "Usage: %s --mode <server|client> --ifname <tun> --port <port> "
        "[--remote <ip>] [--streams <1-16>] [--race <1-4>] [--race-small <1-6>] [--psk <secret>]\n",
        prog);
}

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--mode") == 0 && i + 1 < argc) {
            i++;
            g_mode = (strcmp(argv[i], "server") == 0) ? MODE_SERVER : MODE_CLIENT;
        } else if (strcmp(argv[i], "--ifname") == 0 && i + 1 < argc) {
            snprintf(g_ifname, sizeof(g_ifname), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--remote") == 0 && i + 1 < argc) {
            snprintf(g_remote_ip, sizeof(g_remote_ip), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--port") == 0 && i + 1 < argc) {
            g_port = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--streams") == 0 && i + 1 < argc) {
            g_num_streams = atoi(argv[++i]);
            if (g_num_streams < 1) g_num_streams = 1;
            if (g_num_streams > MAX_STREAMS) g_num_streams = MAX_STREAMS;
        } else if (strcmp(argv[i], "--race") == 0 && i + 1 < argc) {
            g_race_data = atoi(argv[++i]);
            if (g_race_data < 1) g_race_data = 1;
            if (g_race_data > MAX_STREAMS) g_race_data = MAX_STREAMS;
        } else if (strcmp(argv[i], "--race-small") == 0 && i + 1 < argc) {
            g_race_small = atoi(argv[++i]);
            if (g_race_small < 1) g_race_small = 1;
            if (g_race_small > MAX_STREAMS) g_race_small = MAX_STREAMS;
        } else if (strcmp(argv[i], "--psk") == 0 && i + 1 < argc) {
            snprintf(g_psk, sizeof(g_psk), "%s", argv[++i]);
        } else {
            usage(argv[0]);
            return 1;
        }
    }

    if (g_mode == MODE_CLIENT && g_remote_ip[0] == '\0') {
        fprintf(stderr, "Error: --remote is required in client mode\n");
        return 1;
    }

    signal(SIGINT, handle_sig);
    signal(SIGTERM, handle_sig);
    signal(SIGPIPE, SIG_IGN);

    dedup_reset();
    for (int i = 0; i < MAX_CONN; i++) {
        g_streams[i].fd = -1;
    }

    g_tun_fd = open_tun(g_ifname);
    if (g_tun_fd < 0) return 1;

    g_epoll_fd = epoll_create1(0);
    if (g_epoll_fd < 0) {
        perror("epoll_create1");
        return 1;
    }

    epoll_add(g_tun_fd, EPOLLIN, &g_tun_fd);

    if (g_mode == MODE_SERVER) {
        g_listen_fd = create_listener(g_port);
        if (g_listen_fd < 0) return 1;
        epoll_add(g_listen_fd, EPOLLIN, &g_listen_fd);
        fprintf(stderr, "[INFO] tcptun server listening on 0.0.0.0:%d (ifname=%s, streams=%d, race=%d/%d)\n",
                g_port, g_ifname, g_num_streams, g_race_data, g_race_small);
    } else {
        fprintf(stderr, "[INFO] tcptun client connecting to %s:%d (ifname=%s, streams=%d, race=%d/%d)\n",
                g_remote_ip, g_port, g_ifname, g_num_streams, g_race_data, g_race_small);
        for (int i = 0; i < g_num_streams; i++) {
            client_connect_stream(&g_streams[i]);
        }
    }

    struct epoll_event events[64];
    while (g_running) {
        int nfds = epoll_wait(g_epoll_fd, events, 64, 1000);
        if (nfds < 0) {
            if (errno == EINTR) continue;
            break;
        }
        for (int i = 0; i < nfds; i++) {
            void *ptr = events[i].data.ptr;
            uint32_t ev = events[i].events;

            if (ptr == &g_tun_fd) {
                if (ev & EPOLLIN) handle_tun_read();
            } else if (ptr == &g_listen_fd) {
                if (ev & EPOLLIN) handle_accept();
            } else {
                tcp_stream_t *st = (tcp_stream_t *)ptr;
                if (ev & (EPOLLERR | EPOLLHUP)) {
                    close_stream(st);
                    continue;
                }
                if (st->connecting && (ev & EPOLLOUT)) {
                    int err = 0;
                    socklen_t elen = sizeof(err);
                    if (getsockopt(st->fd, SOL_SOCKET, SO_ERROR, &err, &elen) < 0 || err != 0) {
                        close_stream(st);
                        continue;
                    }
                    st->connecting = 0;
                    st->authed = 1;
                    epoll_mod(st->fd, EPOLLIN, st);
                    send_auth_frame(st);
                }
                if (st->fd >= 0 && (ev & EPOLLIN)) {
                    handle_stream_read(st);
                }
                if (st->fd >= 0 && (ev & EPOLLOUT)) {
                    if (flush_tx(st) < 0) {
                        close_stream(st);
                    }
                }
            }
        }

        if (g_mode == MODE_CLIENT) {
            time_t now = time(NULL);
            for (int i = 0; i < g_num_streams; i++) {
                if (g_streams[i].fd < 0 && (now - g_streams[i].last_attempt) >= 2) {
                    client_connect_stream(&g_streams[i]);
                }
            }
        }
    }

    for (int i = 0; i < MAX_CONN; i++) {
        close_stream(&g_streams[i]);
    }
    if (g_listen_fd >= 0) close(g_listen_fd);
    if (g_tun_fd >= 0) close(g_tun_fd);
    if (g_epoll_fd >= 0) close(g_epoll_fd);
    return 0;
}
