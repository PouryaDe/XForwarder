#ifndef XFWD_C_LINUX_STUBS_SYS_SYSCALL_H
#define XFWD_C_LINUX_STUBS_SYS_SYSCALL_H

#ifndef __linux__
#ifndef __NR_bpf
#define __NR_bpf 321
#endif

long syscall(long number, ...);
#endif

#endif /* XFWD_C_LINUX_STUBS_SYS_SYSCALL_H */
