#include "bpftun_common.h"

#ifdef __BPF__
#define SEC(NAME) __attribute__((section(NAME), used))
#ifndef __always_inline
#define __always_inline inline __attribute__((always_inline))
#endif
#else
#define SEC(NAME) __attribute__((unused))
#ifndef __always_inline
#define __always_inline inline
#endif
#endif

#define TC_ACT_UNSPEC (-1)
#define TC_ACT_OK   0
#define TC_ACT_SHOT 2

#define ETH_P_IP 0x0800
#define IPPROTO_TCP 6
#define IPPROTO_UDP 17
#define IPPROTO_ESP 50

#define BPF_ADJ_ROOM_MAC 1
#define BPF_FIB_LKUP_RET_SUCCESS 0
#define BPF_FIB_LKUP_RET_NO_NEIGH 7
#define BPF_FIB_LOOKUP_OUTPUT 2U
#define BPF_ANY 0

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
#define bpf_htons(x) (x)
#define bpf_ntohs(x) (x)
#define bpf_htonl(x) (x)
#define bpf_ntohl(x) (x)
#else
#define bpf_htons(x) __builtin_bswap16((bpftun_u16)(x))
#define bpf_ntohs(x) __builtin_bswap16((bpftun_u16)(x))
#define bpf_htonl(x) __builtin_bswap32((bpftun_u32)(x))
#define bpf_ntohl(x) __builtin_bswap32((bpftun_u32)(x))
#endif

#ifndef __BPF__
#include <stddef.h>
#endif

struct __sk_buff {
    bpftun_u32 len;
    bpftun_u32 pkt_type;
    bpftun_u32 mark;
    bpftun_u32 queue_mapping;
    bpftun_u32 protocol;
    bpftun_u32 vlan_present;
    bpftun_u32 vlan_tci;
    bpftun_u32 vlan_proto;
    bpftun_u32 priority;
    bpftun_u32 ingress_ifindex;
    bpftun_u32 ifindex;
    bpftun_u32 tc_index;
    bpftun_u32 cb[5];
    bpftun_u32 hash;
    bpftun_u32 tc_classid;
    bpftun_u32 data;
    bpftun_u32 data_end;
    bpftun_u32 napi_id;
    bpftun_u32 family;
    bpftun_u32 remote_ip4;
    bpftun_u32 local_ip4;
    bpftun_u32 remote_ip6[4];
    bpftun_u32 local_ip6[4];
    bpftun_u32 remote_port;
    bpftun_u32 local_port;
    bpftun_u32 data_meta;
};

struct bpf_fib_lookup {
    bpftun_u8  family;       /* 0 */
    bpftun_u8  l4_protocol;  /* 1 */
    bpftun_u16 sport;        /* 2 */
    bpftun_u16 dport;        /* 4 */
    bpftun_u16 tot_len;      /* 6 */
    bpftun_u32 ifindex;      /* 8 */
    union {                  /* 12 */
        bpftun_u8  tos;
        bpftun_u32 flowinfo;
        bpftun_u32 rt_metric;
    };
    union {                  /* 16 */
        bpftun_u32 ipv4_src;
        bpftun_u32 ipv6_src[4];
    };
    union {                  /* 32 */
        bpftun_u32 ipv4_dst;
        bpftun_u32 ipv6_dst[4];
    };
    bpftun_u16 h_vlan_proto; /* 48 */
    bpftun_u16 h_vlan_TCI;   /* 50 */
    bpftun_u8  smac[6];      /* 52 */
    bpftun_u8  dmac[6];      /* 58 */
};
_Static_assert(sizeof(struct bpf_fib_lookup) == 64, "bpf_fib_lookup must be 64 bytes");

struct bpftun_ethhdr {
    bpftun_u8 h_dest[6];
    bpftun_u8 h_source[6];
    bpftun_u16 h_proto;
} __attribute__((packed));

struct bpftun_iphdr {
    bpftun_u8 ver_ihl;
    bpftun_u8 tos;
    bpftun_u16 tot_len;
    bpftun_u16 id;
    bpftun_u16 frag_off;
    bpftun_u8 ttl;
    bpftun_u8 protocol;
    bpftun_u16 check;
    bpftun_u32 saddr;
    bpftun_u32 daddr;
} __attribute__((packed));

struct bpftun_udphdr {
    bpftun_u16 source;
    bpftun_u16 dest;
    bpftun_u16 len;
    bpftun_u16 check;
} __attribute__((packed));

struct bpftun_tcphdr {
    bpftun_u16 source;
    bpftun_u16 dest;
    bpftun_u32 seq;
    bpftun_u32 ack_seq;
    bpftun_u8 doff_res;
    bpftun_u8 flags;
    bpftun_u16 window;
    bpftun_u16 check;
    bpftun_u16 urg_ptr;
} __attribute__((packed));

struct bpftun_esphdr {
    bpftun_u32 spi;
    bpftun_u32 seq_no;
} __attribute__((packed));

#ifdef __BPF__
static void *(*bpf_map_lookup_elem)(void *map, const void *key) = (void *)1;
static int (*bpf_skb_store_bytes)(struct __sk_buff *skb, bpftun_u32 offset, const void *from, bpftun_u32 len, bpftun_u64 flags) = (void *)9;
static int (*bpf_skb_load_bytes)(const struct __sk_buff *skb, bpftun_u32 offset, void *to, bpftun_u32 len) = (void *)26;
static bpftun_u64 (*bpf_csum_diff)(bpftun_u32 *from, bpftun_u32 from_size, bpftun_u32 *to, bpftun_u32 to_size, bpftun_u32 seed) = (void *)28;
static int (*bpf_redirect)(bpftun_u32 ifindex, bpftun_u64 flags) = (void *)23;
static bpftun_u32 (*bpf_get_prandom_u32)(void) = (void *)7;
static int (*bpf_skb_adjust_room)(struct __sk_buff *skb, int len_diff, bpftun_u32 mode, bpftun_u64 flags) = (void *)50;
static int (*bpf_fib_lookup)(void *ctx, struct bpf_fib_lookup *params, int plen, bpftun_u32 flags) = (void *)69;
static int (*bpf_redirect_neigh)(bpftun_u32 ifindex, void *params, int plen, bpftun_u64 flags) = (void *)152;
#else
static void *bpf_map_lookup_elem(void *map, const void *key) { (void)map; (void)key; return (void *)0; }
static int bpf_skb_store_bytes(struct __sk_buff *skb, bpftun_u32 offset, const void *from, bpftun_u32 len, bpftun_u64 flags) { (void)skb; (void)offset; (void)from; (void)len; (void)flags; return 0; }
static int bpf_skb_load_bytes(const struct __sk_buff *skb, bpftun_u32 offset, void *to, bpftun_u32 len) { (void)skb; (void)offset; (void)to; (void)len; return 0; }
static bpftun_u64 bpf_csum_diff(bpftun_u32 *from, bpftun_u32 from_size, bpftun_u32 *to, bpftun_u32 to_size, bpftun_u32 seed) { (void)from; (void)from_size; (void)to; (void)to_size; return (bpftun_u64)seed; }
static int bpf_redirect(bpftun_u32 ifindex, bpftun_u64 flags) { (void)ifindex; (void)flags; return TC_ACT_OK; }
static bpftun_u32 bpf_get_prandom_u32(void) { return 0; }
static int bpf_skb_adjust_room(struct __sk_buff *skb, int len_diff, bpftun_u32 mode, bpftun_u64 flags) { (void)skb; (void)len_diff; (void)mode; (void)flags; return 0; }
static int bpf_fib_lookup(void *ctx, struct bpf_fib_lookup *params, int plen, bpftun_u32 flags) { (void)ctx; (void)params; (void)plen; (void)flags; return 0; }
static int bpf_redirect_neigh(bpftun_u32 ifindex, void *params, int plen, bpftun_u64 flags) { (void)ifindex; (void)params; (void)plen; (void)flags; return TC_ACT_OK; }
#endif

#ifdef BPFTUN_LIBBPF
#define __uint(name, val) int (*name)[val]
#define __type(name, val) typeof(val) *name
struct {
    __uint(type, 2); /* BPF_MAP_TYPE_ARRAY */
    __uint(max_entries, 1);
    __type(key, bpftun_u32);
    __type(value, struct bpftun_slot);
    __uint(pinning, 1); /* LIBBPF_PIN_BY_NAME */
} bpftun_sl_00 SEC(".maps");

struct {
    __uint(type, 6); /* BPF_MAP_TYPE_PERCPU_ARRAY */
    __uint(max_entries, 1);
    __type(key, bpftun_u32);
    __type(value, struct bpftun_percpu_stats);
    __uint(pinning, 1); /* LIBBPF_PIN_BY_NAME */
} bpftun_st_00 SEC(".maps");
#else
struct bpf_elf_map {
    bpftun_u32 type;
    bpftun_u32 size_key;
    bpftun_u32 size_value;
    bpftun_u32 max_elems;
    bpftun_u32 flags;
    bpftun_u32 id;
    bpftun_u32 pinning;
    bpftun_u32 inner_id;
    bpftun_u32 inner_idx;
};
struct bpf_elf_map SEC("maps") bpftun_sl_00 = {
    .type = 2, /* BPF_MAP_TYPE_ARRAY */
    .size_key = sizeof(bpftun_u32),
    .size_value = sizeof(struct bpftun_slot),
    .max_elems = 1,
    .pinning = 2, /* PIN_GLOBAL_NS */
};
struct bpf_elf_map SEC("maps") bpftun_st_00 = {
    .type = 6, /* BPF_MAP_TYPE_PERCPU_ARRAY */
    .size_key = sizeof(bpftun_u32),
    .size_value = sizeof(struct bpftun_percpu_stats),
    .max_elems = 1,
    .pinning = 2, /* PIN_GLOBAL_NS */
};
#endif

static __always_inline void bpftun_stat_tx_add(bpftun_u32 bytes)
{
    bpftun_u32 key = 0;
    struct bpftun_percpu_stats *st = bpf_map_lookup_elem(&bpftun_st_00, &key);
    if (st) {
        st->tx_pkts += 1ULL;
        st->tx_bytes += (bpftun_u64)bytes;
    }
}

static __always_inline void bpftun_stat_rx_add(bpftun_u32 bytes)
{
    bpftun_u32 key = 0;
    struct bpftun_percpu_stats *st = bpf_map_lookup_elem(&bpftun_st_00, &key);
    if (st) {
        st->rx_pkts += 1ULL;
        st->rx_bytes += (bpftun_u64)bytes;
    }
}

static __always_inline bpftun_u16 fold_csum(bpftun_u64 sum)
{
    sum = (sum & 0xffffULL) + (sum >> 16);
    sum = (sum & 0xffffULL) + (sum >> 16);
    sum = (sum & 0xffffULL) + (sum >> 16);
    return (bpftun_u16)(~sum);
}

static __always_inline bpftun_u16 ipv4_hdr_csum(const struct bpftun_iphdr *ip)
{
    const bpftun_u16 *p = (const bpftun_u16 *)ip;
    bpftun_u64 sum = 0;
    for (int i = 0; i < 10; i++) {
        sum += p[i];
    }
    return fold_csum(sum);
}

static __always_inline int whiten_prefix(
    struct __sk_buff *skb,
    bpftun_u32 payload_off,
    bpftun_u32 inner_len,
    bpftun_u64 k0,
    bpftun_u64 k1,
    bpftun_u32 nonce
)
{
    bpftun_u32 limit = inner_len < BPFTUN_WHITEN_MAX_BYTES ? inner_len : BPFTUN_WHITEN_MAX_BYTES;
    for (bpftun_u32 i = 0; i < 16; i++) {
        bpftun_u32 rel = i * 8U;
        if (rel + 8U > limit)
            break;
        bpftun_u64 w = 0;
        if (bpf_skb_load_bytes(skb, payload_off + rel, &w, 8) < 0)
            return -1;
        w ^= bpftun_keystream64(k0, k1, nonce, i);
        if (bpf_skb_store_bytes(skb, payload_off + rel, &w, 8, 0) < 0)
            return -1;
    }

    bpftun_u32 tail_off = payload_off + (limit & ~7U);
    bpftun_u32 rem = limit & 7U;
    bpftun_u64 ks = bpftun_keystream64(k0, k1, nonce, 16U);

    if (rem & 4U) {
        bpftun_u32 w4 = 0;
        if (bpf_skb_load_bytes(skb, tail_off, &w4, 4) < 0)
            return -1;
        w4 ^= (bpftun_u32)ks;
        if (bpf_skb_store_bytes(skb, tail_off, &w4, 4, 0) < 0)
            return -1;
        tail_off += 4U;
        ks >>= 32;
    }
    if (rem & 2U) {
        bpftun_u16 w2 = 0;
        if (bpf_skb_load_bytes(skb, tail_off, &w2, 2) < 0)
            return -1;
        w2 ^= (bpftun_u16)ks;
        if (bpf_skb_store_bytes(skb, tail_off, &w2, 2, 0) < 0)
            return -1;
        tail_off += 2U;
        ks >>= 16;
    }
    if (rem & 1U) {
        bpftun_u8 w1 = 0;
        if (bpf_skb_load_bytes(skb, tail_off, &w1, 1) < 0)
            return -1;
        w1 ^= (bpftun_u8)ks;
        if (bpf_skb_store_bytes(skb, tail_off, &w1, 1, 0) < 0)
            return -1;
    }
    return 0;
}

static __always_inline bpftun_u32 compute_inner_sym_hash(const struct __sk_buff *skb, bpftun_u32 inner_off, bpftun_u32 inner_len)
{
    struct bpftun_iphdr iip;
    __builtin_memset(&iip, 0, sizeof(iip));
    if (bpf_skb_load_bytes(skb, inner_off, &iip, sizeof(iip)) < 0)
        return 0;
    bpftun_u32 h = iip.saddr ^ iip.daddr ^ ((bpftun_u32)iip.protocol << 16);
    bpftun_u32 ihl = ((bpftun_u32)(iip.ver_ihl & 0x0f)) * 4U;
    if (ihl >= 20U && ihl <= 60U && (iip.protocol == IPPROTO_TCP || iip.protocol == IPPROTO_UDP) && inner_len >= ihl + 4U) {
        bpftun_u32 ports = 0;
        if (bpf_skb_load_bytes(skb, inner_off + ihl, &ports, 4) == 0) {
            bpftun_u16 sp = (bpftun_u16)(ports & 0xffffU);
            bpftun_u16 dp = (bpftun_u16)(ports >> 16);
            h ^= ((bpftun_u32)(sp ^ dp) * 0x9e3779b1U);
        }
    }
    h ^= h >> 16;
    h *= 0x85ebca6bU;
    h ^= h >> 13;
    return h;
}

static __always_inline bpftun_u16 compute_faketcp_csum(
    struct __sk_buff *skb,
    bpftun_u32 tcp_off,
    bpftun_u32 tcp_tot_len,
    bpftun_u32 saddr,
    bpftun_u32 daddr
)
{
    bpftun_u32 pseudo[3];
    pseudo[0] = saddr;
    pseudo[1] = daddr;
    pseudo[2] = bpf_htonl(((bpftun_u32)IPPROTO_TCP << 16) | (tcp_tot_len & 0xffffU));

    bpftun_u32 csum = (bpftun_u32)bpf_csum_diff(0, 0, pseudo, sizeof(pseudo), 0);

    bpftun_u32 off = tcp_off;
    bpftun_u32 rem = tcp_tot_len;
    bpftun_u32 buf[16];

    for (int i = 0; i < 24; i++) {
        if (rem < 64U)
            break;
        if (bpf_skb_load_bytes(skb, off, buf, 64U) < 0)
            return 0;
        csum = (bpftun_u32)bpf_csum_diff(0, 0, buf, 64U, csum);
        off += 64U;
        rem -= 64U;
    }

    if (rem > 0) {
        __builtin_memset(buf, 0, sizeof(buf));
        bpftun_u32 boff = 0;
        bpftun_u8 *bptr = (bpftun_u8 *)buf;
        if (rem & 32U) {
            if (bpf_skb_load_bytes(skb, off, bptr + boff, 32U) < 0)
                return 0;
            off += 32U;
            boff += 32U;
        }
        if (rem & 16U) {
            if (bpf_skb_load_bytes(skb, off, bptr + boff, 16U) < 0)
                return 0;
            off += 16U;
            boff += 16U;
        }
        if (rem & 8U) {
            if (bpf_skb_load_bytes(skb, off, bptr + boff, 8U) < 0)
                return 0;
            off += 8U;
            boff += 8U;
        }
        if (rem & 4U) {
            if (bpf_skb_load_bytes(skb, off, bptr + boff, 4U) < 0)
                return 0;
            off += 4U;
            boff += 4U;
        }
        if (rem & 2U) {
            if (bpf_skb_load_bytes(skb, off, bptr + boff, 2U) < 0)
                return 0;
            off += 2U;
            boff += 2U;
        }
        if (rem & 1U) {
            if (bpf_skb_load_bytes(skb, off, bptr + boff, 1U) < 0)
                return 0;
        }
        csum = (bpftun_u32)bpf_csum_diff(0, 0, buf, 64U, csum);
    }

    return fold_csum((bpftun_u64)csum);
}

SEC("tc_encap")
int bpftun_tc_encap(struct __sk_buff *skb)
{
    bpftun_u32 key = 0;
    struct bpftun_slot *slot = bpf_map_lookup_elem(&bpftun_sl_00, &key);
    if (!slot || slot->magic != BPFTUN_MAGIC)
        return TC_ACT_OK;

    if (skb->len < 14U + 20U)
        return TC_ACT_SHOT;

    struct bpftun_ethhdr eth;
    if (bpf_skb_load_bytes(skb, 0, &eth, sizeof(eth)) < 0)
        return TC_ACT_SHOT;
    if (eth.h_proto != bpf_htons(ETH_P_IP))
        return TC_ACT_OK;

    bpftun_u32 inner_len = skb->len - 14U;
    if (inner_len < 20U || inner_len > 1460U)
        return TC_ACT_SHOT;

    if (!slot->ready && slot->carrier == BPFTUN_CARRIER_FAKE_TCP)
        return TC_ACT_SHOT;

    bpftun_u32 hdr_len = BPFTUN_HDR_ESP_SLIM;
    bpftun_u8 outer_proto = IPPROTO_ESP;
    if (slot->carrier == BPFTUN_CARRIER_QUIC_UDP) {
        hdr_len = BPFTUN_HDR_QUIC_UDP;
        outer_proto = IPPROTO_UDP;
    } else if (slot->carrier == BPFTUN_CARRIER_FAKE_TCP) {
        hdr_len = BPFTUN_HDR_FAKE_TCP;
        outer_proto = IPPROTO_TCP;
    }

    bpftun_u32 sym_hash = 0;
    if (slot->carrier == BPFTUN_CARRIER_QUIC_UDP)
        sym_hash = compute_inner_sym_hash(skb, 14U, inner_len);

    bpftun_u32 seq_delta = (slot->carrier == BPFTUN_CARRIER_FAKE_TCP) ? (5U + inner_len) : 1U;
#ifdef BPFTUN_USE_BPF_FETCH
    bpftun_u32 seq_val = __sync_fetch_and_add(&slot->tx_seq, seq_delta);
#else
    bpftun_u32 seq_val = *(volatile bpftun_u32 *)&slot->tx_seq;
    __sync_fetch_and_add(&slot->tx_seq, seq_delta);
#endif
    if (slot->carrier != BPFTUN_CARRIER_FAKE_TCP)
        seq_val += 1U;

    if (bpf_skb_adjust_room(skb, (int)hdr_len, BPF_ADJ_ROOM_MAC, 0) < 0)
        return TC_ACT_SHOT;

    if (whiten_prefix(skb, 14U + hdr_len, inner_len, slot->psk_k0, slot->psk_k1, seq_val) < 0)
        return TC_ACT_SHOT;

    bpftun_u32 saddr = slot->local_spoof_ip ? slot->local_spoof_ip : slot->local_ip;
    bpftun_u32 daddr = slot->remote_ip;
    bpftun_u16 tot_len = (bpftun_u16)(hdr_len + inner_len);

    struct bpftun_iphdr oip;
    __builtin_memset(&oip, 0, sizeof(oip));
    oip.ver_ihl = 0x45;
    oip.tos = 0;
    oip.tot_len = bpf_htons(tot_len);
    oip.id = bpf_htons((bpftun_u16)(seq_val ^ (seq_val >> 16)));
    oip.frag_off = bpf_htons(0x4000);
    oip.ttl = 64;
    oip.protocol = outer_proto;
    oip.saddr = saddr;
    oip.daddr = daddr;
    oip.check = ipv4_hdr_csum(&oip);

    if (bpf_skb_store_bytes(skb, 14U, &oip, sizeof(oip), 0) < 0)
        return TC_ACT_SHOT;

    if (slot->carrier == BPFTUN_CARRIER_ESP_SLIM) {
        struct bpftun_esphdr esp;
        esp.spi = slot->spi;
        esp.seq_no = bpf_htonl(seq_val);
        if (bpf_skb_store_bytes(skb, 14U + 20U, &esp, sizeof(esp), 0) < 0)
            return TC_ACT_SHOT;
    } else if (slot->carrier == BPFTUN_CARRIER_QUIC_UDP) {
        bpftun_u16 dyn_port = slot->client_port
            ? slot->client_port
            : (bpftun_u16)(49152U + (sym_hash & 0x3fffU));
        struct bpftun_udphdr udp;
        udp.source = slot->is_server ? bpf_htons(slot->wan_port) : bpf_htons(dyn_port);
        udp.dest = slot->is_server ? bpf_htons(dyn_port) : bpf_htons(slot->wan_port);
        udp.len = bpf_htons((bpftun_u16)(8U + 5U + inner_len));
        udp.check = 0;
        if (bpf_skb_store_bytes(skb, 14U + 20U, &udp, sizeof(udp), 0) < 0)
            return TC_ACT_SHOT;

        bpftun_u8 qhdr[5];
        bpftun_u32 rnd = bpf_get_prandom_u32();
        bpftun_u32 masked_pn = seq_val ^ slot->spi;
        qhdr[0] = (bpftun_u8)(0x43U | (rnd & 0x1cU));
        qhdr[1] = (bpftun_u8)(masked_pn >> 24);
        qhdr[2] = (bpftun_u8)(masked_pn >> 16);
        qhdr[3] = (bpftun_u8)(masked_pn >> 8);
        qhdr[4] = (bpftun_u8)(masked_pn);
        if (bpf_skb_store_bytes(skb, 14U + 28U, qhdr, sizeof(qhdr), 0) < 0)
            return TC_ACT_SHOT;
    } else {
        bpftun_u8 tlshdr[5];
        tlshdr[0] = 0x17;
        tlshdr[1] = 0x03;
        tlshdr[2] = 0x03;
        tlshdr[3] = (bpftun_u8)(inner_len >> 8);
        tlshdr[4] = (bpftun_u8)(inner_len & 0xffU);
        if (bpf_skb_store_bytes(skb, 14U + 40U, tlshdr, sizeof(tlshdr), 0) < 0)
            return TC_ACT_SHOT;

        struct bpftun_tcphdr tcp;
        __builtin_memset(&tcp, 0, sizeof(tcp));
        tcp.source = slot->is_server ? bpf_htons(slot->wan_port) : bpf_htons(slot->client_port);
        tcp.dest = slot->is_server ? bpf_htons(slot->client_port) : bpf_htons(slot->wan_port);
        tcp.seq = bpf_htonl(seq_val);
        tcp.ack_seq = bpf_htonl(slot->peer_seq);
        tcp.doff_res = (5U << 4);
        tcp.flags = 0x18; /* PSH | ACK */
        tcp.window = bpf_htons(65535);
        tcp.check = 0;
        if (bpf_skb_store_bytes(skb, 14U + 20U, &tcp, sizeof(tcp), 0) < 0)
            return TC_ACT_SHOT;

        tcp.check = compute_faketcp_csum(skb, 14U + 20U, 25U + inner_len, saddr, daddr);
        if (bpf_skb_store_bytes(skb, 14U + 20U + 16U, &tcp.check, 2, 0) < 0)
            return TC_ACT_SHOT;
    }

    bpftun_stat_tx_add(inner_len);

    struct bpf_fib_lookup fib;
    __builtin_memset(&fib, 0, sizeof(fib));
    fib.family = 2; /* AF_INET */
    fib.l4_protocol = outer_proto;
    fib.tot_len = tot_len;
    fib.ifindex = slot->wan_ifindex;
    fib.ipv4_src = slot->local_ip;
    fib.ipv4_dst = daddr;

    int rc = bpf_fib_lookup(skb, &fib, sizeof(fib), BPF_FIB_LOOKUP_OUTPUT);
    if (rc == BPF_FIB_LKUP_RET_SUCCESS) {
        __builtin_memcpy(eth.h_dest, fib.dmac, 6);
        __builtin_memcpy(eth.h_source, fib.smac, 6);
        eth.h_proto = bpf_htons(ETH_P_IP);
        if (bpf_skb_store_bytes(skb, 0, &eth, sizeof(eth), 0) < 0)
            return TC_ACT_SHOT;
        return bpf_redirect(fib.ifindex, 0);
    }
    if (rc == BPF_FIB_LKUP_RET_NO_NEIGH) {
        return bpf_redirect_neigh(slot->wan_ifindex, 0, 0, 0);
    }
    return TC_ACT_SHOT;
}

SEC("tc_decap")
int bpftun_tc_decap(struct __sk_buff *skb)
{
    bpftun_u32 key = 0;
    struct bpftun_slot *slot = bpf_map_lookup_elem(&bpftun_sl_00, &key);
    if (!slot || slot->magic != BPFTUN_MAGIC)
        return TC_ACT_UNSPEC;

    if (skb->len < 14U + 20U)
        return TC_ACT_UNSPEC;

    struct bpftun_ethhdr eth;
    if (bpf_skb_load_bytes(skb, 0, &eth, sizeof(eth)) < 0)
        return TC_ACT_UNSPEC;
    if (eth.h_proto != bpf_htons(ETH_P_IP))
        return TC_ACT_UNSPEC;

    struct bpftun_iphdr ip;
    if (bpf_skb_load_bytes(skb, 14U, &ip, sizeof(ip)) < 0)
        return TC_ACT_UNSPEC;

    bpftun_u32 ihl = ((bpftun_u32)(ip.ver_ihl & 0x0f)) * 4U;
    if ((ip.ver_ihl >> 4) != 4U || ihl < 20U || ihl > 60U)
        return TC_ACT_UNSPEC;

    if (ip.daddr != slot->local_ip)
        return TC_ACT_UNSPEC;
    if (ip.saddr != slot->remote_ip && (!slot->remote_spoof_ip || ip.saddr != slot->remote_spoof_ip))
        return TC_ACT_UNSPEC;

    bpftun_u32 ip_tot = (bpftun_u32)bpf_ntohs(ip.tot_len);
    if (ip_tot < ihl || 14U + ip_tot > skb->len)
        return TC_ACT_UNSPEC;

    bpftun_u32 strip_len = 0;
    bpftun_u32 inner_len = 0;
    bpftun_u32 nonce = 0;

    if (slot->carrier == BPFTUN_CARRIER_ESP_SLIM) {
        if (ip.protocol != IPPROTO_ESP || ip_tot < ihl + 8U + 20U)
            return TC_ACT_UNSPEC;
        struct bpftun_esphdr esp;
        if (bpf_skb_load_bytes(skb, 14U + ihl, &esp, sizeof(esp)) < 0)
            return TC_ACT_UNSPEC;
        if (esp.spi != slot->spi)
            return TC_ACT_UNSPEC;
        nonce = bpf_ntohl(esp.seq_no);
        strip_len = ihl + 8U;
        inner_len = ip_tot - strip_len;
    } else if (slot->carrier == BPFTUN_CARRIER_QUIC_UDP) {
        if (ip.protocol != IPPROTO_UDP || ip_tot < ihl + 8U + 5U + 20U)
            return TC_ACT_UNSPEC;
        struct bpftun_udphdr udp;
        if (bpf_skb_load_bytes(skb, 14U + ihl, &udp, sizeof(udp)) < 0)
            return TC_ACT_UNSPEC;
        bpftun_u16 sp = bpf_ntohs(udp.source);
        bpftun_u16 dp = bpf_ntohs(udp.dest);
        if (slot->is_server) {
            if (dp != slot->wan_port)
                return TC_ACT_UNSPEC;
            if (slot->client_port) {
                if (sp != slot->client_port)
                    return TC_ACT_UNSPEC;
            } else if (sp != slot->wan_port && sp < 49152U) {
                return TC_ACT_UNSPEC;
            }
        } else {
            if (sp != slot->wan_port)
                return TC_ACT_UNSPEC;
            if (slot->client_port) {
                if (dp != slot->client_port)
                    return TC_ACT_UNSPEC;
            } else if (dp != slot->wan_port && dp < 49152U) {
                return TC_ACT_UNSPEC;
            }
        }
        bpftun_u8 qhdr[5];
        if (bpf_skb_load_bytes(skb, 14U + ihl + 8U, qhdr, sizeof(qhdr)) < 0)
            return TC_ACT_UNSPEC;
        if ((qhdr[0] & 0xe3U) != 0x43U)
            return TC_ACT_UNSPEC;
        bpftun_u32 masked_pn = ((bpftun_u32)qhdr[1] << 24) | ((bpftun_u32)qhdr[2] << 16) |
                               ((bpftun_u32)qhdr[3] << 8) | (bpftun_u32)qhdr[4];
        nonce = masked_pn ^ slot->spi;
        strip_len = ihl + 13U;
        inner_len = ip_tot - strip_len;
    } else if (slot->carrier == BPFTUN_CARRIER_FAKE_TCP) {
        if (ip.protocol != IPPROTO_TCP || ip_tot < ihl + 20U)
            return TC_ACT_UNSPEC;
        struct bpftun_tcphdr tcp;
        if (bpf_skb_load_bytes(skb, 14U + ihl, &tcp, sizeof(tcp)) < 0)
            return TC_ACT_UNSPEC;
        bpftun_u16 sp = bpf_ntohs(tcp.source);
        bpftun_u16 dp = bpf_ntohs(tcp.dest);
        if (slot->is_server) {
            if (dp != slot->wan_port)
                return TC_ACT_UNSPEC;
        } else {
            if (sp != slot->wan_port)
                return TC_ACT_UNSPEC;
            if (slot->client_port != 0 && dp != slot->client_port)
                return TC_ACT_UNSPEC;
        }
        if (tcp.flags & 0x07U) /* FIN | SYN | RST -> let kernel socket handle */
            return TC_ACT_UNSPEC;

        bpftun_u32 tcph_len = ((bpftun_u32)(tcp.doff_res >> 4)) * 4U;
        if (tcph_len < 20U || tcph_len > 60U || ip_tot <= ihl + tcph_len)
            return TC_ACT_UNSPEC;

        bpftun_u32 tcp_plen = ip_tot - ihl - tcph_len;
        if (tcp_plen < 5U)
            return TC_ACT_UNSPEC;

        bpftun_u8 tlshdr[5];
        if (bpf_skb_load_bytes(skb, 14U + ihl + tcph_len, tlshdr, sizeof(tlshdr)) < 0)
            return TC_ACT_UNSPEC;
        if (tlshdr[0] != 0x17U || tlshdr[1] != 0x03U || tlshdr[2] != 0x03U)
            return TC_ACT_UNSPEC;

        bpftun_u32 rec_len = ((bpftun_u32)tlshdr[3] << 8) | (bpftun_u32)tlshdr[4];
        bpftun_u32 tcp_seq_val = bpf_ntohl(tcp.seq);

        if (tcp_plen == BPFTUN_SYNC_RECORD_LEN && rec_len == BPFTUN_SYNC_PAYLOAD_LEN) {
            bpftun_u32 sync_head[2];
            if (bpf_skb_load_bytes(skb, 14U + ihl + tcph_len + 5U, sync_head, sizeof(sync_head)) == 0) {
                if (bpf_ntohl(sync_head[0]) == BPFTUN_SYNC_MAGIC &&
                    bpf_ntohl(sync_head[1]) == bpftun_sync_tag(slot->psk_k0, slot->psk_k1, BPFTUN_SYNC_MAGIC)) {
                    slot->peer_seq = tcp_seq_val + BPFTUN_SYNC_RECORD_LEN;
                    if (slot->is_server)
                        slot->client_port = sp;
                    if (!slot->ready) {
                        slot->tx_seq = bpf_ntohl(tcp.ack_seq);
                        slot->ready = 1;
                    }
                }
            }
            return TC_ACT_OK;
        }

        if (rec_len < 20U || rec_len > 1460U || 5U + rec_len != tcp_plen)
            return TC_ACT_UNSPEC;

        nonce = tcp_seq_val;
        strip_len = ihl + tcph_len + 5U;
        inner_len = rec_len;
    } else {
        return TC_ACT_UNSPEC;
    }

    if (inner_len < 20U || inner_len > 1460U)
        return TC_ACT_UNSPEC;

    bpftun_u32 peek4 = 0;
    if (bpf_skb_load_bytes(skb, 14U + strip_len, &peek4, 4) < 0)
        return TC_ACT_UNSPEC;
    peek4 ^= (bpftun_u32)bpftun_keystream64(slot->psk_k0, slot->psk_k1, nonce, 0U);
    bpftun_u8 *pbytes = (bpftun_u8 *)&peek4;
    bpftun_u16 peek_tot = ((bpftun_u16)pbytes[2] << 8) | (bpftun_u16)pbytes[3];
    if ((pbytes[0] >> 4) != 4U || peek_tot != (bpftun_u16)inner_len)
        return TC_ACT_UNSPEC;

    if (slot->carrier == BPFTUN_CARRIER_FAKE_TCP) {
        struct bpftun_tcphdr tcp_upd;
        if (bpf_skb_load_bytes(skb, 14U + ihl, &tcp_upd, sizeof(tcp_upd)) == 0) {
            bpftun_u32 next_seq = bpf_ntohl(tcp_upd.seq) + 5U + inner_len;
            if (!slot->ready || (int)(next_seq - slot->peer_seq) > 0)
                slot->peer_seq = next_seq;
            if (slot->is_server)
                slot->client_port = bpf_ntohs(tcp_upd.source);
            slot->ready = 1;
        }
    }

    if (bpf_skb_adjust_room(skb, -(int)strip_len, BPF_ADJ_ROOM_MAC, 0) < 0)
        return TC_ACT_SHOT;

    if (whiten_prefix(skb, 14U, inner_len, slot->psk_k0, slot->psk_k1, nonce) < 0)
        return TC_ACT_SHOT;

    __builtin_memcpy(eth.h_dest, slot->tun_mac, 6);
    eth.h_proto = bpf_htons(ETH_P_IP);
    if (bpf_skb_store_bytes(skb, 0, &eth, sizeof(eth), 0) < 0)
        return TC_ACT_SHOT;

    bpftun_stat_rx_add(inner_len);

    return bpf_redirect(slot->peer_veth_ifindex, 0);
}

char _license[] SEC("license") = "GPL";
