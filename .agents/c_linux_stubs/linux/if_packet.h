#ifndef XFWD_STUB_LINUX_IF_PACKET_H
#define XFWD_STUB_LINUX_IF_PACKET_H

#include <stdint.h>

#define PACKET_HOST     0
#define PACKET_OUTGOING 4

#define PACKET_STATISTICS 6
#define PACKET_RX_RING 5
#define PACKET_VERSION 10

#define TPACKET_V3 2
#define TP_STATUS_KERNEL 0
#define TP_STATUS_USER (1 << 0)

#define TPACKET_ALIGNMENT 16
#define TPACKET_ALIGN(x) (((x) + TPACKET_ALIGNMENT - 1) & ~(TPACKET_ALIGNMENT - 1))

struct sockaddr_ll {
    unsigned short sll_family;
    uint16_t sll_protocol;
    int sll_ifindex;
    unsigned short sll_hatype;
    unsigned char sll_pkttype;
    unsigned char sll_halen;
    unsigned char sll_addr[8];
};

struct tpacket_req3 {
    unsigned int tp_block_size;
    unsigned int tp_block_nr;
    unsigned int tp_frame_size;
    unsigned int tp_frame_nr;
    unsigned int tp_retire_blk_tov;
    unsigned int tp_sizeof_priv;
    unsigned int tp_feature_req_word;
};

struct tpacket_hdr_v1 {
    uint32_t block_status;
    uint32_t num_pkts;
    uint32_t offset_to_first_pkt;
    uint32_t blk_len;
    uint64_t seq_num;
    uint64_t ts_first_pkt;
    uint64_t ts_last_pkt;
};

union tpacket_bd_header_u {
    struct tpacket_hdr_v1 bh1;
};

struct tpacket_block_desc {
    uint32_t version;
    uint32_t offset_to_priv;
    union tpacket_bd_header_u hdr;
};

struct tpacket3_hdr {
    uint32_t tp_next_offset;
    uint32_t tp_sec;
    uint32_t tp_nsec;
    uint32_t tp_snaplen;
    uint32_t tp_len;
    uint32_t tp_status;
    uint16_t tp_mac;
    uint16_t tp_net;
    uint32_t hv1_pad[4];
};

struct tpacket_stats_v3 {
    unsigned int tp_packets;
    unsigned int tp_drops;
    unsigned int tp_freeze_q_cnt;
};

#endif /* XFWD_STUB_LINUX_IF_PACKET_H */
