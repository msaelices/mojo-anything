/* Functions an #if decides: the stand-in headers lack L_tmpnam, libc's stdio.h has it. */
#include <stdint.h>
#include <stdio.h>
#include <inttypes.h>
#include <errno.h>

#ifdef L_tmpnam
int32_t only_in_libc(int32_t x) { return x; }
#endif
#ifndef L_tmpnam
int32_t only_in_stand_ins(int32_t x) { return x; }
#endif
#ifdef EOVERFLOW
int32_t checked(int32_t x) { if (x < 0) { errno = EOVERFLOW; return -1; } return x; }
#endif
int32_t shown(int64_t x) { printf("%" PRId64, x); return 0; }
