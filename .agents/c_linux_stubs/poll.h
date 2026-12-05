#ifndef XFWD_STUB_POLL_H
#define XFWD_STUB_POLL_H

#define POLLIN 0x0001

typedef unsigned long nfds_t;

struct pollfd {
    int fd;
    short events;
    short revents;
};

int poll(struct pollfd *fds, nfds_t nfds, int timeout);

#endif /* XFWD_STUB_POLL_H */
