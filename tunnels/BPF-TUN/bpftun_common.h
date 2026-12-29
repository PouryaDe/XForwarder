#ifndef BPFTUN_COMMON_H
#define BPFTUN_COMMON_H

#ifdef __BPF__
typedef unsigned char bpftun_u8;
typedef unsigned short bpftun_u16;
typedef unsigned int bpftun_u32;
typedef unsigned long long bpftun_u64;
#else
#include <stdint.h>
typedef uint8_t bpftun_u8;
typedef uint16_t bpftun_u16;
typedef uint32_t bpftun_u32;
typedef uint64_t bpftun_u64;
#endif

#define BPFTUN_MAGIC 0x42504654554E534CULL /* "BPFTUNSL" */

#define BPFTUN_CARRIER_ESP_SLIM 1
#define BPFTUN_CARRIER_QUIC_UDP 2
#define BPFTUN_CARRIER_FAKE_TCP 3

#define BPFTUN_DIR_DIRECT  0
#define BPFTUN_DIR_REVERSE 1

/* Fixed header overheads (bytes) excluding outer IPv4+ETH */
#define BPFTUN_HDR_ESP_SLIM 28 /* 20B IP + 8B ESP (SPI+Seq) */
#define BPFTUN_HDR_QUIC_UDP 33 /* 20B IP + 8B UDP + 5B QUIC 1-RTT Short Header */
#define BPFTUN_HDR_FAKE_TCP 45 /* 20B IP + 20B TCP + 5B TLS 1.3 AppData Header */

#define BPFTUN_SYNC_PAYLOAD_LEN 24
#define BPFTUN_SYNC_RECORD_LEN  29 /* 5B TLS header + 24B sync body */
#define BPFTUN_SYNC_MAGIC       0x58465359U /* "XFSY" */

#define BPFTUN_WHITEN_MAX_BYTES 128

struct bpftun_slot {
    bpftun_u64 magic;
    bpftun_u64 psk_k0;
    bpftun_u64 psk_k1;
    /* Legacy v1 counters retained in-place for v1 fallback & struct ABI stability. */
    bpftun_u64 tx_pkts;
    bpftun_u64 tx_bytes;
    bpftun_u64 rx_pkts;
    bpftun_u64 rx_bytes;
    bpftun_u32 tx_seq;
    bpftun_u32 peer_seq;
    bpftun_u32 local_ip;        /* network byte order */
    bpftun_u32 remote_ip;       /* network byte order */
    bpftun_u32 local_spoof_ip;  /* network byte order; 0 = disabled */
    bpftun_u32 remote_spoof_ip; /* network byte order; 0 = disabled */
    bpftun_u32 wan_ifindex;
    bpftun_u32 peer_veth_ifindex;
    bpftun_u32 spi;             /* network byte order for ESP, host mask for QUIC */
    bpftun_u16 wan_port;        /* host byte order */
    bpftun_u16 client_port;     /* host byte order */
    bpftun_u8 carrier;
    bpftun_u8 ready;
    bpftun_u8 direction;
    bpftun_u8 is_server;
    bpftun_u8 tun_mac[6];
    bpftun_u8 wan_mac[6];
    bpftun_u8 reserved[16];
};

struct bpftun_percpu_stats {
    bpftun_u64 tx_pkts;
    bpftun_u64 tx_bytes;
    bpftun_u64 rx_pkts;
    bpftun_u64 rx_bytes;
};
_Static_assert(sizeof(struct bpftun_percpu_stats) == 32,
               "bpftun_percpu_stats must be 32 bytes (8-byte aligned)");

static __inline__ bpftun_u64 bpftun_mix64(bpftun_u64 z)
{
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}

static __inline__ bpftun_u64 bpftun_keystream64(
    bpftun_u64 k0,
    bpftun_u64 k1,
    bpftun_u32 nonce,
    bpftun_u32 block_idx
)
{
    bpftun_u64 z = k0 ^ (((bpftun_u64)nonce) << 32) ^ (k1 + (bpftun_u64)block_idx * 0x9e3779b97f4a7c15ULL);
    return bpftun_mix64(z);
}

static __inline__ bpftun_u32 bpftun_sync_tag(bpftun_u64 k0, bpftun_u64 k1, bpftun_u32 seq)
{
    bpftun_u64 h = bpftun_keystream64(k0 ^ 0x53594e4354414731ULL, k1, seq, 0xA5U);
    return (bpftun_u32)(h ^ (h >> 32));
}

#endif /* BPFTUN_COMMON_H */
