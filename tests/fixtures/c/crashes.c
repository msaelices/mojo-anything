#include <stdint.h>
#include <stdlib.h>
#include <time.h>

int32_t boom(int32_t x) {
    if (x == 7) { volatile int *p = 0; return *p; }
    if (x == 8) exit(3);
    if (x == 9) for (;;) {}
    return x;
}

int64_t now(void) { struct timespec ts; clock_gettime(CLOCK_MONOTONIC, &ts); return (int64_t)ts.tv_nsec; }
