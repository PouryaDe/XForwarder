#ifndef XFWD_STUB_LINUX_IF_H
#define XFWD_STUB_LINUX_IF_H

#define IFNAMSIZ 16

struct ifreq {
    char ifr_name[IFNAMSIZ];
    short ifr_flags;
};

#endif /* XFWD_STUB_LINUX_IF_H */
