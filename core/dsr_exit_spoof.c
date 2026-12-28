/*
 * XForwarder - Exit Server DSR Source-IP Spoofer (tc clsact egress eBPF)
 *
 * Replaces HAProxy user-space TCP termination on 3-hop `nftables_dsr_direct` Exit
 * servers. Runs strictly AFTER Netfilter NF_IP_PRI_CONNTRACK_CONFIRM so stateful
 * conntrack DNAT/SNAT stays completely intact and zero-copy kernel forwarding
 * handles all non-SYN-ACK reply packets.
 *
 * Entrypoints:
 *   - SEC("tc_egress_eth") : Ethernet WAN NICs (eth0/ens3, L2=14B + 802.1Q/AD VLAN)
 *   - SEC("tc_egress_l3")  : Raw L3 IPIP tunnels (detour*, L2=0B)
 *
 * Compiles cleanly with zero external kernel-header dependencies:
 *   clang -O2 -g -Wall -Wextra -Werror -target bpf -c dsr_exit_spoof.c -o dsr_exit_spoof.o
 *   clang -O2 -g -Wall -Wextra -Werror -DXFWD_LIBBPF -target bpf -c dsr_exit_spoof.c -o dsr_exit_spoof_btf.o
 */

#ifdef __BPF__
typedef unsigned char xf_u8;
typedef unsigned short xf_u16;
typedef unsigned int xf_u32;
typedef unsigned long long xf_u64;
#define SEC(NAME) __attribute__((section(NAME), used))
#ifndef __always_inline
#define __always_inline inline __attribute__((always_inline))
#endif
#else
#include <stdint.h>
typedef uint8_t xf_u8;
typedef uint16_t xf_u16;
typedef uint32_t xf_u32;
typedef uint64_t xf_u64;
#define SEC(NAME) __attribute__((unused))
#ifndef __always_inline
#define __always_inline inline
#endif
#endif

#define TC_ACT_OK   0
#define TC_ACT_SHOT 2

#define ETH_P_IP     0x0800
#define ETH_P_8021Q  0x8100
#define ETH_P_8021AD 0x88A8
#define IPPROTO_TCP  6

#define TCP_FLAG_SYN 0x02U
#define TCP_FLAG_ACK 0x10U

#define BPF_F_PSEUDO_HDR (1ULL << 4)

#define DSR_SPOOF_FLAG_ACTIVE 1U
#define DSR_STAT_PKTS  0U
#define DSR_STAT_BYTES 1U

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
#define xf_htons(x) ((xf_u16)(x))
#define xf_ntohs(x) ((xf_u16)(x))
#else
#define xf_htons(x) __builtin_bswap16((xf_u16)(x))
#define xf_ntohs(x) __builtin_bswap16((xf_u16)(x))
#endif

struct __sk_buff {
    xf_u32 len;
    xf_u32 pkt_type;
    xf_u32 mark;
    xf_u32 queue_mapping;
    xf_u32 protocol;
    xf_u32 vlan_present;
    xf_u32 vlan_tci;
    xf_u32 vlan_proto;
    xf_u32 priority;
    xf_u32 ingress_ifindex;
    xf_u32 ifindex;
    xf_u32 tc_index;
    xf_u32 cb[5];
    xf_u32 hash;
    xf_u32 tc_classid;
    xf_u32 data;
    xf_u32 data_end;
    xf_u32 napi_id;
    xf_u32 family;
    xf_u32 remote_ip4;
    xf_u32 local_ip4;
    xf_u32 remote_ip6[4];
    xf_u32 local_ip6[4];
    xf_u32 remote_port;
    xf_u32 local_port;
    xf_u32 data_meta;
};

struct xf_ethhdr {
    xf_u8  h_dest[6];
    xf_u8  h_source[6];
    xf_u16 h_proto;
} __attribute__((packed));

struct xf_iphdr {
    xf_u8  ver_ihl;
    xf_u8  tos;
    xf_u16 tot_len;
    xf_u16 id;
    xf_u16 frag_off;
    xf_u8  ttl;
    xf_u8  protocol;
    xf_u16 check;
    xf_u32 saddr;
    xf_u32 daddr;
} __attribute__((packed));

struct xf_tcphdr {
    xf_u16 source;
    xf_u16 dest;
    xf_u32 seq;
    xf_u32 ack_seq;
    xf_u8  doff_res;
    xf_u8  flags;
    xf_u16 window;
    xf_u16 check;
    xf_u16 urg_ptr;
} __attribute__((packed));

struct dsr_spoof_key {
    xf_u32 saddr;   /* tunnel local IPv4, network byte order */
    xf_u16 sport;   /* backend_p, network byte order */
    xf_u16 pad;     /* always 0 */
};
_Static_assert(sizeof(struct dsr_spoof_key) == 8, "dsr_spoof_key must be 8 bytes");

struct dsr_spoof_val {
    xf_u32 spoof_ip;      /* Iran relay IPv4, network byte order */
    xf_u16 rewrite_sport; /* client_p, network byte order; 0 = keep sport */
    xf_u16 flags;         /* bit 0 = active */
};
_Static_assert(sizeof(struct dsr_spoof_val) == 8, "dsr_spoof_val must be 8 bytes");

#ifdef __BPF__
static void *(*bpf_map_lookup_elem)(void *map, const void *key) = (void *)1;
static int (*bpf_skb_store_bytes)(struct __sk_buff *skb, xf_u32 offset, const void *from, xf_u32 len, xf_u64 flags) = (void *)9;
static int (*bpf_l3_csum_replace)(struct __sk_buff *skb, xf_u32 offset, xf_u64 from, xf_u64 to, xf_u64 size) = (void *)10;
static int (*bpf_l4_csum_replace)(struct __sk_buff *skb, xf_u32 offset, xf_u64 from, xf_u64 to, xf_u64 flags) = (void *)11;
static int (*bpf_skb_load_bytes)(const struct __sk_buff *skb, xf_u32 offset, void *to, xf_u32 len) = (void *)26;
#else
static void *bpf_map_lookup_elem(void *map, const void *key) { (void)map; (void)key; return (void *)0; }
static int bpf_skb_store_bytes(struct __sk_buff *skb, xf_u32 offset, const void *from, xf_u32 len, xf_u64 flags) { (void)skb; (void)offset; (void)from; (void)len; (void)flags; return 0; }
static int bpf_l3_csum_replace(struct __sk_buff *skb, xf_u32 offset, xf_u64 from, xf_u64 to, xf_u64 size) { (void)skb; (void)offset; (void)from; (void)to; (void)size; return 0; }
static int bpf_l4_csum_replace(struct __sk_buff *skb, xf_u32 offset, xf_u64 from, xf_u64 to, xf_u64 flags) { (void)skb; (void)offset; (void)from; (void)to; (void)flags; return 0; }
static int bpf_skb_load_bytes(const struct __sk_buff *skb, xf_u32 offset, void *to, xf_u32 len) { (void)skb; (void)offset; (void)to; (void)len; return 0; }
#endif

#ifdef XFWD_LIBBPF
#define __uint(name, val) int (*name)[val]
#define __type(name, val) typeof(val) *name
struct {
    __uint(type, 1); /* BPF_MAP_TYPE_HASH */
    __uint(max_entries, 1024);
    __type(key, struct dsr_spoof_key);
    __type(value, struct dsr_spoof_val);
    __uint(pinning, 1); /* LIBBPF_PIN_BY_NAME */
} xfwd_dsr_spoof SEC(".maps");

struct {
    __uint(type, 6); /* BPF_MAP_TYPE_PERCPU_ARRAY */
    __uint(max_entries, 2);
    __type(key, xf_u32);
    __type(value, xf_u64);
    __uint(pinning, 1); /* LIBBPF_PIN_BY_NAME */
} xfwd_dsr_stat SEC(".maps");
#else
struct bpf_elf_map {
    xf_u32 type;
    xf_u32 size_key;
    xf_u32 size_value;
    xf_u32 max_elems;
    xf_u32 flags;
    xf_u32 id;
    xf_u32 pinning;
    xf_u32 inner_id;
    xf_u32 inner_idx;
};

struct bpf_elf_map SEC("maps") xfwd_dsr_spoof = {
    .type = 1, /* BPF_MAP_TYPE_HASH */
    .size_key = sizeof(struct dsr_spoof_key),
    .size_value = sizeof(struct dsr_spoof_val),
    .max_elems = 1024,
    .pinning = 2, /* PIN_GLOBAL_NS */
};

struct bpf_elf_map SEC("maps") xfwd_dsr_stat = {
    .type = 6, /* BPF_MAP_TYPE_PERCPU_ARRAY */
    .size_key = sizeof(xf_u32),
    .size_value = sizeof(xf_u64),
    .max_elems = 2,
    .pinning = 2, /* PIN_GLOBAL_NS */
};
#endif

static __always_inline void dsr_stat_add(xf_u32 pkt_len)
{
    xf_u32 k0 = DSR_STAT_PKTS;
    xf_u32 k1 = DSR_STAT_BYTES;
    xf_u64 *pkts = bpf_map_lookup_elem(&xfwd_dsr_stat, &k0);
    if (pkts)
        *pkts += 1ULL;
    xf_u64 *bytes = bpf_map_lookup_elem(&xfwd_dsr_stat, &k1);
    if (bytes)
        *bytes += (xf_u64)pkt_len;
}

static __always_inline int dsr_spoof_ip4(struct __sk_buff *skb, xf_u32 ip_off)
{
    struct xf_iphdr ip;
    if (bpf_skb_load_bytes(skb, ip_off, &ip, sizeof(ip)) < 0)
        return TC_ACT_OK;

    if ((ip.ver_ihl >> 4) != 4U)
        return TC_ACT_OK;

    xf_u32 ihl = ((xf_u32)(ip.ver_ihl & 0x0fU)) * 4U;
    if (ihl < 20U || ihl > 60U)
        return TC_ACT_OK;

    if (ip.protocol != IPPROTO_TCP)
        return TC_ACT_OK;

    /* Skip non-initial IP fragments (no L4 header / offset != 0) */
    if ((xf_ntohs(ip.frag_off) & 0x1fffU) != 0U)
        return TC_ACT_OK;

    xf_u32 l4_off = ip_off + ihl;
    struct xf_tcphdr tcp;
    if (bpf_skb_load_bytes(skb, l4_off, &tcp, sizeof(tcp)) < 0)
        return TC_ACT_OK;

    /* Safety guard: SYN-ACK packets must return untouched via Iran tunnel */
    if ((tcp.flags & (TCP_FLAG_SYN | TCP_FLAG_ACK)) == (TCP_FLAG_SYN | TCP_FLAG_ACK))
        return TC_ACT_OK;

    struct dsr_spoof_key key;
    key.saddr = ip.saddr;
    key.sport = tcp.source;
    key.pad = 0;

    struct dsr_spoof_val *val = bpf_map_lookup_elem(&xfwd_dsr_spoof, &key);
    if (!val || !(val->flags & DSR_SPOOF_FLAG_ACTIVE))
        return TC_ACT_OK;

    xf_u32 old_ip = ip.saddr;
    xf_u32 new_ip = val->spoof_ip;
    if (new_ip != old_ip) {
        if (bpf_l3_csum_replace(skb, ip_off + 10U, (xf_u64)old_ip, (xf_u64)new_ip, 4ULL) < 0)
            return TC_ACT_SHOT;
        if (bpf_l4_csum_replace(skb, l4_off + 16U, (xf_u64)old_ip, (xf_u64)new_ip, BPF_F_PSEUDO_HDR | 4ULL) < 0)
            return TC_ACT_SHOT;
        if (bpf_skb_store_bytes(skb, ip_off + 12U, &new_ip, 4U, 0ULL) < 0)
            return TC_ACT_SHOT;
    }

    xf_u16 new_sport = val->rewrite_sport;
    xf_u16 old_sport = tcp.source;
    if (new_sport != 0U && new_sport != old_sport) {
        if (bpf_l4_csum_replace(skb, l4_off + 16U, (xf_u64)old_sport, (xf_u64)new_sport, 2ULL) < 0)
            return TC_ACT_SHOT;
        if (bpf_skb_store_bytes(skb, l4_off + 0U, &new_sport, 2U, 0ULL) < 0)
            return TC_ACT_SHOT;
    }

    dsr_stat_add(skb->len);
    return TC_ACT_OK;
}

SEC("tc_egress_eth")
int xfwd_dsr_tc_egress_eth(struct __sk_buff *skb)
{
    struct xf_ethhdr eth;
    if (bpf_skb_load_bytes(skb, 0U, &eth, sizeof(eth)) < 0)
        return TC_ACT_OK;

    if (eth.h_proto == xf_htons(ETH_P_IP))
        return dsr_spoof_ip4(skb, 14U);

    if (eth.h_proto == xf_htons(ETH_P_8021Q) || eth.h_proto == xf_htons(ETH_P_8021AD)) {
        xf_u16 inner_proto = 0;
        if (bpf_skb_load_bytes(skb, 16U, &inner_proto, sizeof(inner_proto)) < 0)
            return TC_ACT_OK;
        if (inner_proto == xf_htons(ETH_P_IP))
            return dsr_spoof_ip4(skb, 18U);
    }
    return TC_ACT_OK;
}

SEC("tc_egress_l3")
int xfwd_dsr_tc_egress_l3(struct __sk_buff *skb)
{
    if (skb->protocol != xf_htons(ETH_P_IP))
        return TC_ACT_OK;
    return dsr_spoof_ip4(skb, 0U);
}

char _license[] SEC("license") = "GPL";
