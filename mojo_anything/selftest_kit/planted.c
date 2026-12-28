/* selftest's C unit (#19): each row's port of it is wrong in one known way. */
#include <errno.h>
#include <stddef.h>
#include <stdint.h>

int half(int x) {
    if (x % 2) {
        errno = EDOM;
        return -1;
    }
    return x / 2;
}

void fill(uint8_t *buf, size_t n) {
    for (size_t i = 0; i < n; i++)
        buf[i] = (uint8_t)(i * 7 + 1);
}

uint32_t triple(uint32_t x) { return 3u * x; }
