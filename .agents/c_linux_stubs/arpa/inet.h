#ifndef XFWD_STUB_ARPA_INET_H
#define XFWD_STUB_ARPA_INET_H

#include <netinet/in.h>
#include <stdint.h>

uint32_t htonl(uint32_t hostlong);
uint16_t htons(uint16_t hostshort);
uint32_t ntohl(uint32_t netlong);
uint16_t ntohs(uint16_t netshort);
int inet_pton(int af, const char *src, void *dst);
const char *inet_ntop(int af, const void *src, char *dst, socklen_t size);

#endif /* XFWD_STUB_ARPA_INET_H */
