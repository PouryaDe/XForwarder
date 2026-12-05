/*
 * tcptun.c - Lightweight Multi-Stream L3 TUN-over-TCP Daemon for XManager
 *
 * Bridges a Linux TUN interface (IFF_TUN | IFF_NO_PI) over 1..N persistent
 * TCP connections with:
 *   - 32-bit sequence-deduplicated multi-stream packet racing (--race / --race-small)
 *     so packet drops on one TCP stream are transparently masked by another
 *     healthy stream without waiting for TCP RTO.
 *   - Batched TUN-to-TCP coalescing and cached EPOLLOUT state to minimize
 *     send() and epoll_ctl() syscalls under load.
 *   - Optional make-before-break periodic stream rotation (--stream-ttl <sec>)
 *     so long-lived flows stay under upstream per-flow policer windows with --race 1.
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
#define MAX_PORTS 16
#define MAX_CONN 64
#define MAX_PKT_SIZE 65535
#define PKT_HDR_LEN 6 /* 2-byte length + 4-byte sequence */
#define RX_BUF_SIZE (128 * 1024)
#define TX_BUF_SIZE (64 * 1024)
#define TUN_BATCH_MAX 64
#define NOTSENT_LOWAT_BYTES 16384
#define TCP_USER_TIMEOUT_MS 10000
#define DEDUP_WIN 4096
#define DEDUP_WORDS (DEDUP_WIN / 64)
#define SMALL_PKT_THRESHOLD 256
#define DRAIN_GRACE_SECS 3
#define SERVER_EXCESS_GRACE_SECS 5
#define CONNECT_TIMEOUT_SECS 10
#define PORT_COOLDOWN_SECS 120
#define PORT_HIGH_RTT_US 350000U
#define OBFS_NONE 0
#define OBFS_XOR 1
#define OBFS_NONCE_LEN 16
#define ECMP_RTT_RATIO_PCT 155
#define ECMP_RTT_SLACK_US 40000U
#define ECMP_MIN_AGE_SECS 2
#define ECMP_REROLL_COOLDOWN 4
#define ECMP_MAX_REROLLS_PER_MIN 6

#define AUTH_MAGIC "XMTUN2"
#define AUTH_MAGIC_LEN 6
#define MAX_PSK_LEN 64
#define AUTH_FRAME_LEN (AUTH_MAGIC_LEN + MAX_PSK_LEN)

typedef enum {
    MODE_SERVER = 0,
    MODE_CLIENT = 1
} run_mode_t;

typedef struct {
    uint64_t state;
    uint64_t ks;
    int rem;
} obfs_ctx_t;

typedef struct {
    int fd;
    int authed;
    int connecting;
    int epoll_out_armed;
    int draining;
    int wr_shut;
    int slot_group;
    int port_idx;
    int slow_ecmp;
    int nonce_done;
    uint32_t rtt_us;
    uint64_t auth_seq;
    obfs_ctx_t tx_obfs;
    obfs_ctx_t rx_obfs;
    time_t last_attempt;
    time_t established_at;
    time_t rotate_at;
    time_t drain_started_at;

    uint8_t rx_buf[RX_BUF_SIZE];
    size_t rx_len;

    uint8_t tx_buf[TX_BUF_SIZE];
    size_t tx_head;
    size_t tx_tail;
} tcp_stream_t;

typedef struct {
    int initialized;
    uint32_t max_seq;
    int stale_streak;
    uint64_t bitmap[DEDUP_WORDS];
} dedup_win_t;

static volatile sig_atomic_t g_running = 1;
static int g_epoll_fd = -1;
static int g_tun_fd = -1;
static int g_listen_fds[MAX_PORTS];
static run_mode_t g_mode = MODE_CLIENT;
static char g_ifname[IFNAMSIZ] = "tcptun1";
static char g_local_ip[64] = "";
static char g_remote_ip[64] = "";
static int g_port = 443;
static int g_port_span = 1;
static int g_num_streams = 8;
static int g_race_data = 2;
static int g_race_small = 3;
static int g_stream_ttl = 0;
static int g_obfs_mode = OBFS_NONE;
static int g_ecmp_guard = 1;
static char g_psk[MAX_PSK_LEN] = "xmanager-default-psk";
static tcp_stream_t g_streams[MAX_CONN];
static time_t g_lane_last_attempt[MAX_STREAMS];
static time_t g_port_bad_until[MAX_PORTS];
static uint32_t g_port_cursor = 0;
static dedup_win_t g_dedup;
static uint32_t g_tx_seq = 0;
static uint32_t g_rr_cursor = 0;
static uint64_t g_auth_seq = 0;
static time_t g_server_excess_since = 0;
static time_t g_last_rtt_check = 0;
static time_t g_ecmp_win_start = 0;
static int g_ecmp_rerolls = 0;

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
#ifdef TCP_USER_TIMEOUT
    /* Bound stalled unacked Send-Q sockets instead of waiting 13-30m on tcp_retries2 (SO_KEEPALIVE pauses when Send-Q > 0). */
    int user_to = TCP_USER_TIMEOUT_MS;
    setsockopt(fd, IPPROTO_TCP, TCP_USER_TIMEOUT, &user_to, sizeof(user_to));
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

static void set_epoll_out(tcp_stream_t *st, int arm) {
    if (st->fd < 0 || st->epoll_out_armed == arm) return;
    if (epoll_mod(st->fd, arm ? (EPOLLIN | EPOLLOUT) : EPOLLIN, st) == 0) {
        st->epoll_out_armed = arm;
    }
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
        g_dedup.stale_streak = 0;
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
        g_dedup.stale_streak++;
        /* If peer restarted sequence counter (or re-synced cleanly), re-sync without blackholing post-restart traffic */
        if ((seq < 16384U && g_dedup.max_seq > 32768U) || g_dedup.stale_streak >= 128) {
            dedup_reset();
            return dedup_check_and_mark(seq);
        }
        return 0;
    }

    g_dedup.stale_streak = 0;
    uint32_t idx = seq & (DEDUP_WIN - 1);
    uint64_t mask = 1ULL << (idx & 63);
    if (g_dedup.bitmap[idx >> 6] & mask) {
        return 0; /* Duplicate */
    }
    g_dedup.bitmap[idx >> 6] |= mask;
    return 1;
}

static uint64_t obfs_mix64(uint64_t z) {
    z += 0x9e3779b97f4a7c15ULL;
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}

static uint64_t obfs_seed(const char *psk, const uint8_t *nonce, uint64_t dir_tag) {
    uint64_t h = 14695981039346656037ULL ^ dir_tag;
    size_t psk_len = strnlen(psk, MAX_PSK_LEN - 1);
    for (size_t i = 0; i < psk_len; i++) {
        h ^= (uint64_t)(uint8_t)psk[i];
        h *= 1099511628211ULL;
    }
    for (size_t i = 0; i < OBFS_NONCE_LEN; i++) {
        h ^= (uint64_t)nonce[i] + ((uint64_t)i << 8);
        h *= 1099511628211ULL;
    }
    return obfs_mix64(h);
}

static void obfs_ctx_init(obfs_ctx_t *ctx, const char *psk, const uint8_t *nonce, uint64_t dir_tag) {
    ctx->state = obfs_seed(psk, nonce, dir_tag);
    ctx->ks = 0;
    ctx->rem = 0;
}

static time_t monotonic_secs(void) {
#ifdef CLOCK_MONOTONIC
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) == 0) {
        return ts.tv_sec;
    }
#endif
    return time(NULL);
}

static void obfs_xor_inplace(obfs_ctx_t *ctx, uint8_t *buf, size_t len) {
    size_t i = 0;
#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
    while (i < len && ctx->rem > 0) {
        buf[i++] ^= (uint8_t)(ctx->ks & 0xFFU);
        ctx->ks >>= 8;
        ctx->rem--;
    }
    while (i + 8 <= len) {
        uint64_t w;
        ctx->state = obfs_mix64(ctx->state);
        memcpy(&w, buf + i, 8);
        w ^= ctx->state;
        memcpy(buf + i, &w, 8);
        i += 8;
    }
#endif
    for (; i < len; i++) {
        if (ctx->rem == 0) {
            ctx->state = obfs_mix64(ctx->state);
            ctx->ks = ctx->state;
            ctx->rem = 8;
        }
        buf[i] ^= (uint8_t)(ctx->ks & 0xFFU);
        ctx->ks >>= 8;
        ctx->rem--;
    }
}

static void fill_random_nonce(uint8_t *out, size_t len) {
    int ufd = open("/dev/urandom", O_RDONLY);
    size_t got = 0;
    if (ufd >= 0) {
        while (got < len) {
            ssize_t r = read(ufd, out + got, len - got);
            if (r <= 0) break;
            got += (size_t)r;
        }
        close(ufd);
    }
    if (got < len) {
        uint64_t s = obfs_mix64((uint64_t)time(NULL) ^ ((uint64_t)getpid() << 16) ^ (uint64_t)(++g_auth_seq));
        while (got < len) {
            s = obfs_mix64(s);
            out[got++] = (uint8_t)(s & 0xFFU);
        }
    }
}

static void close_stream(tcp_stream_t *st) {
    if (st->fd >= 0) {
        epoll_ctl(g_epoll_fd, EPOLL_CTL_DEL, st->fd, NULL);
        close(st->fd);
        st->fd = -1;
    }
    st->authed = 0;
    st->connecting = 0;
    st->epoll_out_armed = 0;
    st->draining = 0;
    st->wr_shut = 0;
    st->slot_group = -1;
    st->port_idx = -1;
    st->slow_ecmp = 0;
    st->nonce_done = 0;
    st->rtt_us = 0;
    st->auth_seq = 0;
    memset(&st->tx_obfs, 0, sizeof(st->tx_obfs));
    memset(&st->rx_obfs, 0, sizeof(st->rx_obfs));
    st->established_at = 0;
    st->rotate_at = 0;
    st->drain_started_at = 0;
    st->rx_len = 0;
    st->tx_head = 0;
    st->tx_tail = 0;
}

static void start_stream_drain(tcp_stream_t *st, time_t now) {
    if (st->fd < 0 || st->draining) return;
    st->draining = 1;
    st->drain_started_at = now;
    if (st->tx_head == st->tx_tail && !st->wr_shut) {
        shutdown(st->fd, SHUT_WR);
        st->wr_shut = 1;
    }
}

static int queue_tx_internal(tcp_stream_t *st, const uint8_t *data, size_t len, int mask) {
    if (st->tx_head == st->tx_tail) {
        st->tx_head = 0;
        st->tx_tail = 0;
    }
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
    if (mask) {
        obfs_xor_inplace(&st->tx_obfs, st->tx_buf + st->tx_tail, len);
    }
    st->tx_tail += len;
    return 0;
}

static int queue_tx(tcp_stream_t *st, const uint8_t *data, size_t len) {
    return queue_tx_internal(st, data, len, g_obfs_mode == OBFS_XOR);
}

static int flush_tx(tcp_stream_t *st) {
    while (st->tx_head < st->tx_tail) {
        ssize_t n = send(st->fd, st->tx_buf + st->tx_head, st->tx_tail - st->tx_head, MSG_NOSIGNAL);
        if (n > 0) {
            st->tx_head += (size_t)n;
        } else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            set_epoll_out(st, 1);
            return 0;
        } else {
            return -1;
        }
    }
    st->tx_head = 0;
    st->tx_tail = 0;
    set_epoll_out(st, 0);
    if (st->draining && !st->wr_shut) {
        shutdown(st->fd, SHUT_WR);
        st->wr_shut = 1;
    }
    return 0;
}

static void send_auth_frame(tcp_stream_t *st) {
    uint8_t frame[AUTH_FRAME_LEN];
    size_t psk_len = strnlen(g_psk, MAX_PSK_LEN - 1);
    memset(frame, 0, sizeof(frame));
    memcpy(frame, AUTH_MAGIC, AUTH_MAGIC_LEN);
    memcpy(frame + AUTH_MAGIC_LEN, g_psk, psk_len);

    uint64_t pad_seed = 0;
    if (g_obfs_mode == OBFS_XOR) {
        uint8_t nonce[OBFS_NONCE_LEN];
        fill_random_nonce(nonce, sizeof(nonce));
        memcpy(&pad_seed, nonce, sizeof(pad_seed));
        obfs_ctx_init(&st->tx_obfs, g_psk, nonce, 1ULL);
        obfs_ctx_init(&st->rx_obfs, g_psk, nonce, 2ULL);
        st->nonce_done = 1;
        if (queue_tx_internal(st, nonce, sizeof(nonce), 0) != 0) {
            close_stream(st);
            return;
        }
    }
    if (queue_tx(st, frame, sizeof(frame)) != 0) {
        return;
    }
    if (g_obfs_mode == OBFS_XOR) {
        uint64_t r = obfs_mix64(pad_seed ^ ((uint64_t)monotonic_secs() << 8) ^ (uint64_t)(uintptr_t)st);
        size_t pad_frames = (size_t)((r % 40U) + 1U);
        uint8_t pad[40 * PKT_HDR_LEN];
        for (size_t k = 0; k < pad_frames; k++) {
            r = obfs_mix64(r);
            pad[k * PKT_HDR_LEN + 0] = 0;
            pad[k * PKT_HDR_LEN + 1] = 0;
            pad[k * PKT_HDR_LEN + 2] = (uint8_t)(r & 0xFFU);
            pad[k * PKT_HDR_LEN + 3] = (uint8_t)((r >> 8) & 0xFFU);
            pad[k * PKT_HDR_LEN + 4] = (uint8_t)((r >> 16) & 0xFFU);
            pad[k * PKT_HDR_LEN + 5] = (uint8_t)((r >> 24) & 0xFFU);
        }
        (void)queue_tx(st, pad, pad_frames * PKT_HDR_LEN);
    }
    if (flush_tx(st) < 0) {
        close_stream(st);
    }
}

static time_t compute_rotate_deadline(time_t now, int lane, int staggered) {
    if (g_stream_ttl <= 0) return 0;
    int ttl = g_stream_ttl;
    if (staggered && g_num_streams > 1) {
        int step = ((lane + 1) * ttl) / g_num_streams;
        if (step < 3) step = 3;
        if (step > ttl) step = ttl;
        ttl = step;
    }
    if (ttl >= 10) {
        static uint64_t g_jitter_seq = 0;
        int spread = ttl / 5;
        uint64_t h = obfs_mix64((uint64_t)now ^ ((uint64_t)lane << 16) ^ (++g_jitter_seq));
        int delta = (int)(h % (uint64_t)(2 * spread + 1)) - spread;
        ttl += delta;
        if (ttl < 3) ttl = 3;
    }
    return now + ttl;
}

static void drain_other_lane_streams(tcp_stream_t *winner, time_t now) {
    if (winner->slot_group < 0) return;
    for (int i = 0; i < MAX_CONN; i++) {
        tcp_stream_t *s = &g_streams[i];
        if (s != winner && s->fd >= 0 && s->slot_group == winner->slot_group && !s->draining) {
            start_stream_drain(s, now);
        }
    }
}

static int find_free_slot(void) {
    for (int i = 0; i < MAX_CONN; i++) {
        if (g_streams[i].fd < 0) return i;
    }
    return -1;
}

static void mark_port_bad(int port_idx, time_t now) {
    if (g_mode != MODE_CLIENT || port_idx < 0 || port_idx >= g_port_span) return;
    g_port_bad_until[port_idx] = now + PORT_COOLDOWN_SECS;
}

static int pick_port_idx(time_t now, int avoid_idx) {
    if (g_port_span <= 1) return 0;
    uint32_t start = g_port_cursor++;
    int fallback_ok = -1;
    int earliest_idx = 0;
    time_t earliest_ts = g_port_bad_until[0];
    for (int off = 0; off < g_port_span; off++) {
        int idx = (int)((start + (uint32_t)off) % (uint32_t)g_port_span);
        if (g_port_bad_until[idx] <= now) {
            if (idx != avoid_idx) return idx;
            if (fallback_ok < 0) fallback_ok = idx;
        }
        if (g_port_bad_until[idx] < earliest_ts) {
            earliest_ts = g_port_bad_until[idx];
            earliest_idx = idx;
        }
    }
    if (fallback_ok >= 0) return fallback_ok;
    return earliest_idx;
}

static void client_connect_stream(int slot, int lane, int staggered, int avoid_port_idx) {
    struct sockaddr_in addr;
    time_t now = monotonic_secs();
    g_lane_last_attempt[lane] = now;

    int pidx = pick_port_idx(now, avoid_port_idx);
    int target_port = g_port + pidx;

    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return;

    set_nonblocking(fd);
    tune_tcp_socket(fd);

    if (g_local_ip[0] != '\0') {
        struct sockaddr_in laddr;
        memset(&laddr, 0, sizeof(laddr));
        laddr.sin_family = AF_INET;
        laddr.sin_port = 0;
        if (inet_pton(AF_INET, g_local_ip, &laddr.sin_addr) != 1 ||
            bind(fd, (struct sockaddr *)&laddr, sizeof(laddr)) < 0) {
            close(fd);
            return;
        }
    }

    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)target_port);
    if (inet_pton(AF_INET, g_remote_ip, &addr.sin_addr) != 1) {
        close(fd);
        return;
    }

    tcp_stream_t *st = &g_streams[slot];
    int rc = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    st->fd = fd;
    st->draining = 0;
    st->wr_shut = 0;
    st->slot_group = lane;
    st->port_idx = pidx;
    st->slow_ecmp = 0;
    st->nonce_done = 0;
    st->rtt_us = 0;
    st->rx_len = 0;
    st->tx_head = 0;
    st->tx_tail = 0;
    st->last_attempt = now;

    if (rc == 0) {
        st->connecting = 0;
        st->authed = 1;
        st->epoll_out_armed = 0;
        st->established_at = now;
        st->auth_seq = ++g_auth_seq;
        st->rotate_at = compute_rotate_deadline(now, lane, staggered);
        epoll_add(fd, EPOLLIN, st);
        send_auth_frame(st);
        if (st->fd >= 0) {
            drain_other_lane_streams(st, now);
        }
    } else if (errno == EINPROGRESS) {
        st->connecting = 1;
        st->authed = 0;
        st->epoll_out_armed = 1;
        st->rotate_at = 0;
        epoll_add(fd, EPOLLIN | EPOLLOUT, st);
    } else {
        mark_port_bad(pidx, now);
        close(fd);
        st->fd = -1;
        st->slot_group = -1;
        st->port_idx = -1;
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
    /* Spread non-TCP/UDP traffic (e.g. ICMP probes) across lanes rather than pinning all pings to one stream. */
    if (proto != 6 && proto != 17) {
        return g_rr_cursor++;
    }
    uint32_t h = 2166136261u;
    for (int i = 12; i < 20; i++) {
        h ^= pkt[i];
        h *= 16777619u;
    }
    h ^= proto;
    h *= 16777619u;
    if (len >= (size_t)(ihl + 4)) {
        for (int i = 0; i < 4; i++) {
            h ^= pkt[ihl + i];
            h *= 16777619u;
        }
    }
    return h;
}

/* Prefer the hashed lane when uncongested; otherwise spill to an idle sibling to avoid single-stream TX drops. */
static int pick_uncongested_pos(const int *ready_idx, int ready_cnt, int preferred) {
    for (int off = 0; off < ready_cnt; off++) {
        int pos = (preferred + off) % ready_cnt;
        const tcp_stream_t *st = &g_streams[ready_idx[pos]];
        if (st->fd >= 0 && !st->epoll_out_armed && st->tx_head == st->tx_tail) {
            return pos;
        }
    }
    return preferred;
}

static void handle_tun_read(void) {
    uint8_t buf[MAX_PKT_SIZE + PKT_HDR_LEN];
    int ready_idx[MAX_CONN];
    int ready_cnt = 0;
    int fast_cnt = 0;
    for (int i = 0; i < MAX_CONN; i++) {
        if (g_streams[i].fd >= 0 && g_streams[i].authed && !g_streams[i].draining && !g_streams[i].slow_ecmp) {
            fast_cnt++;
        }
    }
    for (int i = 0; i < MAX_CONN; i++) {
        if (g_streams[i].fd >= 0 && g_streams[i].authed && !g_streams[i].draining) {
            if (fast_cnt > 0 && g_streams[i].slow_ecmp) continue;
            ready_idx[ready_cnt++] = i;
        }
    }
    if (ready_cnt == 0) {
        /* Drain unread TUN queue only if no stream is available */
        while (read(g_tun_fd, buf, MAX_PKT_SIZE) > 0) {
        }
        return;
    }

    uint8_t dirty[MAX_CONN];
    memset(dirty, 0, sizeof(dirty));

    /* Coalesce queued frames per TUN epoll tick to amortize send() syscalls */
    for (int batch = 0; batch < TUN_BATCH_MAX && ready_cnt > 0; batch++) {
        ssize_t n = read(g_tun_fd, buf + PKT_HDR_LEN, MAX_PKT_SIZE);
        if (n <= 0) break;

        uint32_t seq = ++g_tx_seq;
        uint16_t net_len = htons((uint16_t)n);
        uint32_t net_seq = htonl(seq);
        memcpy(buf, &net_len, 2);
        memcpy(buf + 2, &net_seq, 4);

        int copies = ((size_t)n <= SMALL_PKT_THRESHOLD) ? g_race_small : g_race_data;
        if (copies < 1) copies = 1;
        if (copies > ready_cnt) copies = ready_cnt;

        uint32_t h = hash_ipv4_flow(buf + PKT_HDR_LEN, (size_t)n);
        int base = pick_uncongested_pos(ready_idx, ready_cnt, (int)(h % (uint32_t)ready_cnt));
        int any_closed = 0;

        for (int c = 0; c < copies; c++) {
            int sidx = ready_idx[(base + c) % ready_cnt];
            tcp_stream_t *st = &g_streams[sidx];
            if (st->fd < 0) continue;
            if (queue_tx(st, buf, (size_t)n + PKT_HDR_LEN) != 0) {
                /* TX buffer full: flush once then retry queuing */
                if (flush_tx(st) < 0) {
                    close_stream(st);
                    dirty[sidx] = 0;
                    any_closed = 1;
                    continue;
                }
                if (queue_tx(st, buf, (size_t)n + PKT_HDR_LEN) == 0) {
                    dirty[sidx] = 1;
                }
            } else {
                dirty[sidx] = 1;
                if ((st->tx_tail - st->tx_head) >= (TX_BUF_SIZE / 2)) {
                    if (flush_tx(st) < 0) {
                        close_stream(st);
                        any_closed = 1;
                    }
                    dirty[sidx] = 0;
                }
            }
        }
        /* Compact ready_idx if any stream closed mid-batch so subsequent packets reroute cleanly */
        if (any_closed) {
            int new_cnt = 0;
            for (int r = 0; r < ready_cnt; r++) {
                int sidx = ready_idx[r];
                if (g_streams[sidx].fd >= 0 && g_streams[sidx].authed && !g_streams[sidx].draining) {
                    ready_idx[new_cnt++] = sidx;
                }
            }
            ready_cnt = new_cnt;
        }
    }

    for (int i = 0; i < MAX_CONN; i++) {
        if (dirty[i] && g_streams[i].fd >= 0) {
            if (flush_tx(&g_streams[i]) < 0) {
                close_stream(&g_streams[i]);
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
            if (g_mode == MODE_CLIENT && !st->draining &&
                (errno == ETIMEDOUT || errno == ECONNRESET || errno == EHOSTUNREACH || errno == ENETUNREACH)) {
                mark_port_bad(st->port_idx, monotonic_secs());
            }
            close_stream(st);
            return;
        }
        if (n == 0) {
            close_stream(st);
            return;
        }
        size_t prev_len = st->rx_len;
        st->rx_len += (size_t)n;

        if (g_obfs_mode == OBFS_XOR) {
            if (!st->nonce_done) {
                if (st->rx_len < OBFS_NONCE_LEN) {
                    continue;
                }
                obfs_ctx_init(&st->rx_obfs, g_psk, st->rx_buf, 1ULL);
                obfs_ctx_init(&st->tx_obfs, g_psk, st->rx_buf, 2ULL);
                st->nonce_done = 1;
                size_t after_nonce = st->rx_len - OBFS_NONCE_LEN;
                if (after_nonce > 0) {
                    memmove(st->rx_buf, st->rx_buf + OBFS_NONCE_LEN, after_nonce);
                    obfs_xor_inplace(&st->rx_obfs, st->rx_buf, after_nonce);
                }
                st->rx_len = after_nonce;
            } else {
                obfs_xor_inplace(&st->rx_obfs, st->rx_buf + prev_len, (size_t)n);
            }
        }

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
            st->auth_seq = ++g_auth_seq;
            if (g_mode == MODE_SERVER) {
                time_t now = monotonic_secs();
                int active_cnt = 0;
                int oldest_idx = -1;
                uint64_t oldest_seq = UINT64_MAX;
                for (int i = 0; i < MAX_CONN; i++) {
                    if (g_streams[i].fd >= 0 && g_streams[i].authed && !g_streams[i].draining) {
                        active_cnt++;
                        if (&g_streams[i] != st && g_streams[i].auth_seq < oldest_seq) {
                            oldest_seq = g_streams[i].auth_seq;
                            oldest_idx = i;
                        }
                    }
                }
                /* Allow transient overlap during client make-before-break rotation so client FIN closes the exact lane */
                int hard_cap = (g_stream_ttl > 0) ? (g_num_streams * 2) : g_num_streams;
                if (active_cnt > hard_cap && oldest_idx >= 0) {
                    start_stream_drain(&g_streams[oldest_idx], now);
                } else if (active_cnt > g_num_streams && g_server_excess_since == 0) {
                    g_server_excess_since = now;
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

static void handle_accept(int lfd) {
    for (;;) {
        struct sockaddr_in cli;
        socklen_t clen = sizeof(cli);
        int cfd = accept(lfd, (struct sockaddr *)&cli, &clen);
        if (cfd < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK) break;
            break;
        }
        set_nonblocking(cfd);
        tune_tcp_socket(cfd);

        int slot = find_free_slot();
        if (slot < 0) {
            /* Evict draining or unauthenticated pending sockets before giving up */
            for (int i = 0; i < MAX_CONN; i++) {
                if (g_streams[i].fd >= 0 && g_streams[i].draining) {
                    slot = i;
                    close_stream(&g_streams[slot]);
                    break;
                }
            }
        }
        if (slot < 0) {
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
        st->epoll_out_armed = 0;
        st->draining = 0;
        st->wr_shut = 0;
        st->slot_group = -1;
        st->port_idx = -1;
        st->slow_ecmp = 0;
        st->nonce_done = 0;
        st->rtt_us = 0;
        st->auth_seq = 0;
        memset(&st->tx_obfs, 0, sizeof(st->tx_obfs));
        memset(&st->rx_obfs, 0, sizeof(st->rx_obfs));
        st->established_at = 0;
        st->rotate_at = 0;
        st->drain_started_at = 0;
        st->rx_len = 0;
        st->tx_head = 0;
        st->tx_tail = 0;
        epoll_add(cfd, EPOLLIN, st);
    }
}

static void refresh_stream_rtts(time_t now) {
    if (!g_ecmp_guard || g_mode != MODE_CLIENT || g_num_streams <= 1) return;
    if (now == g_last_rtt_check) return;
    g_last_rtt_check = now;

#ifdef TCP_INFO
    uint32_t best_rtt = 0;
    for (int i = 0; i < MAX_CONN; i++) {
        tcp_stream_t *st = &g_streams[i];
        if (st->fd < 0 || !st->authed || st->draining) continue;
        struct tcp_info ti;
        socklen_t len = (socklen_t)sizeof(ti);
        memset(&ti, 0, sizeof(ti));
        if (getsockopt(st->fd, IPPROTO_TCP, TCP_INFO, &ti, &len) == 0 && ti.tcpi_rtt > 0) {
            st->rtt_us = ti.tcpi_rtt;
            if ((now - st->established_at) >= ECMP_MIN_AGE_SECS && (best_rtt == 0 || st->rtt_us < best_rtt)) {
                best_rtt = st->rtt_us;
            }
        }
    }
    if (best_rtt == 0) return;

    uint32_t thresh = (best_rtt * ECMP_RTT_RATIO_PCT) / 100U + ECMP_RTT_SLACK_US;
    int fast_cnt = 0;
    for (int i = 0; i < MAX_CONN; i++) {
        tcp_stream_t *st = &g_streams[i];
        if (st->fd >= 0 && st->authed && !st->draining) {
            if (st->rtt_us == 0 || st->rtt_us <= thresh) {
                st->slow_ecmp = 0;
                fast_cnt++;
            }
        }
    }
    if (fast_cnt <= 0) return;

    for (int i = 0; i < MAX_CONN; i++) {
        tcp_stream_t *st = &g_streams[i];
        if (st->fd >= 0 && st->authed && !st->draining && (now - st->established_at) >= ECMP_MIN_AGE_SECS) {
            if (st->rtt_us > thresh) {
                st->slow_ecmp = 1;
                if (st->rtt_us >= PORT_HIGH_RTT_US) {
                    mark_port_bad(st->port_idx, now);
                }
            }
        }
    }
    /* Never collapse a multi-stream pool onto a single fast lane under transient jitter bursts. */
    if (g_num_streams >= 4 && fast_cnt < 2) {
        for (int i = 0; i < MAX_CONN; i++) {
            if (g_streams[i].fd >= 0 && g_streams[i].authed && !g_streams[i].draining) {
                g_streams[i].slow_ecmp = 0;
            }
        }
    }
#endif
}

static void maintain_streams(time_t now) {
    for (int i = 0; i < MAX_CONN; i++) {
        tcp_stream_t *st = &g_streams[i];
        if (st->fd < 0) continue;
        if (st->draining && (now - st->drain_started_at) >= DRAIN_GRACE_SECS) {
            close_stream(st);
        } else if (st->connecting && (now - st->last_attempt) >= CONNECT_TIMEOUT_SECS) {
            /* Abort wedged SYN handshakes so lane retry/rotation recovers quickly */
            mark_port_bad(st->port_idx, now);
            close_stream(st);
        }
    }

    if (g_mode == MODE_SERVER) {
        int active_cnt = 0;
        int oldest_idx = -1;
        uint64_t oldest_seq = UINT64_MAX;
        for (int i = 0; i < MAX_CONN; i++) {
            if (g_streams[i].fd >= 0 && g_streams[i].authed && !g_streams[i].draining) {
                active_cnt++;
                if (g_streams[i].auth_seq < oldest_seq) {
                    oldest_seq = g_streams[i].auth_seq;
                    oldest_idx = i;
                }
            }
        }
        if (active_cnt <= g_num_streams) {
            g_server_excess_since = 0;
        } else if (g_server_excess_since == 0) {
            g_server_excess_since = now;
        } else if ((now - g_server_excess_since) >= SERVER_EXCESS_GRACE_SECS && oldest_idx >= 0) {
            /* Persistent overflow (>5s) indicates orphaned client sockets rather than rotation overlap */
            start_stream_drain(&g_streams[oldest_idx], now);
            g_server_excess_since = now;
        }
        return;
    }

    refresh_stream_rtts(now);
    if (g_ecmp_win_start == 0 || (now - g_ecmp_win_start) >= 60) {
        g_ecmp_win_start = now;
        g_ecmp_rerolls = 0;
    }

    for (int lane = 0; lane < g_num_streams; lane++) {
        int has_active = 0;
        int has_pending = 0;
        int needs_rotate = 0;
        int needs_ecmp_reroll = 0;
        int active_port_idx = -1;
        for (int i = 0; i < MAX_CONN; i++) {
            tcp_stream_t *st = &g_streams[i];
            if (st->fd < 0 || st->slot_group != lane) continue;
            if (st->connecting) {
                has_pending = 1;
            } else if (st->authed && !st->draining) {
                has_active = 1;
                if (active_port_idx < 0) active_port_idx = st->port_idx;
                if (g_stream_ttl > 0 && st->rotate_at > 0 && now >= st->rotate_at) {
                    needs_rotate = 1;
                }
                if (st->slow_ecmp) {
                    needs_ecmp_reroll = 1;
                }
            }
        }
        if (!has_active && !has_pending) {
            if ((now - g_lane_last_attempt[lane]) >= 2) {
                int slot = find_free_slot();
                if (slot >= 0) {
                    client_connect_stream(slot, lane, 1, -1);
                }
            }
        } else if (needs_rotate && !has_pending && (now - g_lane_last_attempt[lane]) >= 2) {
            int slot = find_free_slot();
            if (slot >= 0) {
                client_connect_stream(slot, lane, 0, active_port_idx);
            }
        } else if (needs_ecmp_reroll && !has_pending &&
                   (now - g_lane_last_attempt[lane]) >= ECMP_REROLL_COOLDOWN &&
                   g_ecmp_rerolls < ECMP_MAX_REROLLS_PER_MIN) {
            int slot = find_free_slot();
            if (slot >= 0) {
                g_ecmp_rerolls++;
                client_connect_stream(slot, lane, 0, active_port_idx);
            }
        }
    }
}

static void usage(const char *prog) {
    fprintf(stderr,
        "Usage: %s --mode <server|client> --ifname <tun> --port <port> [--port-span <1-16>] "
        "[--local-ip <ip>] [--remote <ip>] [--streams <1-16>] [--race <1-4>] [--race-small <1-6>] "
        "[--stream-ttl <0-3600>] [--obfs <none|xor>] [--ecmp-guard <0|1>] [--psk <secret>]\n",
        prog);
}

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--mode") == 0 && i + 1 < argc) {
            i++;
            g_mode = (strcmp(argv[i], "server") == 0) ? MODE_SERVER : MODE_CLIENT;
        } else if (strcmp(argv[i], "--ifname") == 0 && i + 1 < argc) {
            snprintf(g_ifname, sizeof(g_ifname), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--local-ip") == 0 && i + 1 < argc) {
            snprintf(g_local_ip, sizeof(g_local_ip), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--remote") == 0 && i + 1 < argc) {
            snprintf(g_remote_ip, sizeof(g_remote_ip), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--port") == 0 && i + 1 < argc) {
            g_port = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--port-span") == 0 && i + 1 < argc) {
            g_port_span = atoi(argv[++i]);
            if (g_port_span < 1) g_port_span = 1;
            if (g_port_span > MAX_PORTS) g_port_span = MAX_PORTS;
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
        } else if (strcmp(argv[i], "--stream-ttl") == 0 && i + 1 < argc) {
            g_stream_ttl = atoi(argv[++i]);
            if (g_stream_ttl < 0) g_stream_ttl = 0;
            if (g_stream_ttl > 3600) g_stream_ttl = 3600;
        } else if (strcmp(argv[i], "--obfs") == 0 && i + 1 < argc) {
            i++;
            g_obfs_mode = (strcmp(argv[i], "xor") == 0) ? OBFS_XOR : OBFS_NONE;
        } else if (strcmp(argv[i], "--ecmp-guard") == 0 && i + 1 < argc) {
            g_ecmp_guard = (atoi(argv[++i]) != 0) ? 1 : 0;
        } else if (strcmp(argv[i], "--psk") == 0 && i + 1 < argc) {
            snprintf(g_psk, sizeof(g_psk), "%s", argv[++i]);
        } else {
            usage(argv[0]);
            return 1;
        }
    }

    if (g_port < 1 || g_port > 65535 || g_port + g_port_span - 1 > 65535) {
        fprintf(stderr, "Error: --port (%d) with --port-span (%d) must stay within 1..65535\n", g_port, g_port_span);
        return 1;
    }
    if (g_mode == MODE_CLIENT && g_remote_ip[0] == '\0') {
        fprintf(stderr, "Error: --remote is required in client mode\n");
        return 1;
    }
    if (g_local_ip[0] != '\0') {
        struct in_addr tmp_addr;
        if (inet_pton(AF_INET, g_local_ip, &tmp_addr) != 1) {
            fprintf(stderr, "Error: invalid --local-ip '%s'\n", g_local_ip);
            return 1;
        }
    }

    signal(SIGINT, handle_sig);
    signal(SIGTERM, handle_sig);
    signal(SIGPIPE, SIG_IGN);

    dedup_reset();
    for (int i = 0; i < MAX_CONN; i++) {
        g_streams[i].fd = -1;
        g_streams[i].slot_group = -1;
        g_streams[i].port_idx = -1;
    }
    for (int p = 0; p < MAX_PORTS; p++) {
        g_listen_fds[p] = -1;
        g_port_bad_until[p] = 0;
    }
    memset(g_lane_last_attempt, 0, sizeof(g_lane_last_attempt));

    g_tun_fd = open_tun(g_ifname);
    if (g_tun_fd < 0) return 1;

    g_epoll_fd = epoll_create1(0);
    if (g_epoll_fd < 0) {
        perror("epoll_create1");
        return 1;
    }

    epoll_add(g_tun_fd, EPOLLIN, &g_tun_fd);

    if (g_mode == MODE_SERVER) {
        for (int p = 0; p < g_port_span; p++) {
            g_listen_fds[p] = create_listener(g_port + p);
            if (g_listen_fds[p] < 0) {
                for (int k = 0; k < p; k++) {
                    if (g_listen_fds[k] >= 0) close(g_listen_fds[k]);
                }
                close(g_tun_fd);
                close(g_epoll_fd);
                return 1;
            }
            epoll_add(g_listen_fds[p], EPOLLIN, &g_listen_fds[p]);
        }
        fprintf(stderr, "[INFO] tcptun server listening on 0.0.0.0:%d..%d (ifname=%s, streams=%d, race=%d/%d, ttl=%ds, obfs=%s)\n",
                g_port, g_port + g_port_span - 1, g_ifname, g_num_streams, g_race_data, g_race_small, g_stream_ttl,
                g_obfs_mode == OBFS_XOR ? "xor" : "none");
    } else {
        fprintf(stderr, "[INFO] tcptun client connecting to %s:%d..%d (ifname=%s, streams=%d, race=%d/%d, ttl=%ds, obfs=%s, ecmp_guard=%d)\n",
                g_remote_ip, g_port, g_port + g_port_span - 1, g_ifname, g_num_streams, g_race_data, g_race_small, g_stream_ttl,
                g_obfs_mode == OBFS_XOR ? "xor" : "none", g_ecmp_guard);
        for (int i = 0; i < g_num_streams; i++) {
            client_connect_stream(i, i, 1, -1);
        }
    }

    struct epoll_event events[64];
    int wait_ms = (g_stream_ttl > 0 || (g_ecmp_guard && g_mode == MODE_CLIENT)) ? 500 : 1000;
    while (g_running) {
        int nfds = epoll_wait(g_epoll_fd, events, 64, wait_ms);
        if (nfds < 0) {
            if (errno == EINTR) continue;
            break;
        }
        time_t now = monotonic_secs();
        for (int i = 0; i < nfds; i++) {
            void *ptr = events[i].data.ptr;
            uint32_t ev = events[i].events;

            if (ptr == &g_tun_fd) {
                if (ev & EPOLLIN) handle_tun_read();
                continue;
            }
            int is_listen = 0;
            for (int p = 0; p < g_port_span; p++) {
                if (ptr == &g_listen_fds[p]) {
                    if (ev & EPOLLIN) handle_accept(g_listen_fds[p]);
                    is_listen = 1;
                    break;
                }
            }
            if (is_listen) continue;

            tcp_stream_t *st = (tcp_stream_t *)ptr;
            if (ev & (EPOLLERR | EPOLLHUP)) {
                if ((ev & EPOLLERR) && g_mode == MODE_CLIENT && !st->draining) {
                    mark_port_bad(st->port_idx, now);
                }
                close_stream(st);
                continue;
            }
            if (st->connecting && (ev & EPOLLOUT)) {
                int err = 0;
                socklen_t elen = sizeof(err);
                if (getsockopt(st->fd, SOL_SOCKET, SO_ERROR, &err, &elen) < 0 || err != 0) {
                    mark_port_bad(st->port_idx, now);
                    close_stream(st);
                    continue;
                }
                st->connecting = 0;
                st->authed = 1;
                st->slow_ecmp = 0;
                st->rtt_us = 0;
                st->established_at = now;
                st->auth_seq = ++g_auth_seq;
                st->rotate_at = compute_rotate_deadline(now, st->slot_group, 0);
                set_epoll_out(st, 0);
                send_auth_frame(st);
                if (st->fd >= 0) {
                    drain_other_lane_streams(st, now);
                    g_last_rtt_check = 0;
                    refresh_stream_rtts(now);
                }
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
        maintain_streams(now);
    }

    for (int i = 0; i < MAX_CONN; i++) {
        close_stream(&g_streams[i]);
    }
    for (int p = 0; p < MAX_PORTS; p++) {
        if (g_listen_fds[p] >= 0) close(g_listen_fds[p]);
    }
    if (g_tun_fd >= 0) close(g_tun_fd);
    if (g_epoll_fd >= 0) close(g_epoll_fd);
    return 0;
}
