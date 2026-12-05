#ifndef XFWD_STUB_LINUX_FILTER_H
#define XFWD_STUB_LINUX_FILTER_H

#include <stdint.h>

#define BPF_LD   0x00
#define BPF_LDX  0x01
#define BPF_ALU  0x04
#define BPF_JMP  0x05
#define BPF_RET  0x06
#define BPF_W    0x00
#define BPF_H    0x08
#define BPF_B    0x10
#define BPF_ABS  0x20
#define BPF_IND  0x40
#define BPF_MSH  0xa0
#define BPF_AND  0x50
#define BPF_JEQ  0x10
#define BPF_JSET 0x40
#define BPF_K    0x00

#define SKF_AD_OFF     (-0x1000)
#define SKF_AD_PKTTYPE 4

#define BPF_STMT(code, k) { (uint16_t)(code), 0, 0, (uint32_t)(k) }
#define BPF_JUMP(code, k, jt, jf) { (uint16_t)(code), (uint8_t)(jt), (uint8_t)(jf), (uint32_t)(k) }

struct sock_filter {
    uint16_t code;
    uint8_t jt;
    uint8_t jf;
    uint32_t k;
};

struct sock_fprog {
    unsigned short len;
    struct sock_filter *filter;
};

#endif /* XFWD_STUB_LINUX_FILTER_H */
