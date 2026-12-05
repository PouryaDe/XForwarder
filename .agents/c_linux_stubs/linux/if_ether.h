#ifndef XFWD_STUB_LINUX_IF_ETHER_H
#define XFWD_STUB_LINUX_IF_ETHER_H

#include <stdint.h>

#define ETH_ALEN 6
#define ETH_P_IP 0x0800
#define ETH_P_ALL 0x0003

struct ethhdr {
    unsigned char h_dest[ETH_ALEN];
    unsigned char h_source[ETH_ALEN];
    uint16_t h_proto;
};

#endif /* XFWD_STUB_LINUX_IF_ETHER_H */
