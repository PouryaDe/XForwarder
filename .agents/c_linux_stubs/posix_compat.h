#ifndef XFWD_C_LINUX_STUBS_POSIX_COMPAT_H
#define XFWD_C_LINUX_STUBS_POSIX_COMPAT_H

/*
 * Compatibility fallback for non-Linux IDEs and static syntax checks (clangd / clang / gcc).
 * Never active on Linux builds (__linux__ is defined), where native glibc and kernel headers apply.
 */
#ifndef __linux__
#include <fcntl.h>
#include <signal.h>

#ifndef F_GETFL
#define F_GETFL 3
#endif
#ifndef F_SETFL
#define F_SETFL 4
#endif
#ifndef O_NONBLOCK
#define O_NONBLOCK 04000
#endif
#ifndef SIGPIPE
#define SIGPIPE 13
#endif

int fcntl(int fd, int cmd, ...);
#endif /* !__linux__ */

#endif /* XFWD_C_LINUX_STUBS_POSIX_COMPAT_H */
