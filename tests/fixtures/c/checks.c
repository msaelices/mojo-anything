#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <errno.h>
#include <stdio.h>

typedef struct { int32_t x; int32_t y; } point;

static uint32_t helper(uint32_t a) { return a * 31u; }

uint32_t adler32(const uint8_t *data, size_t len) {
    uint32_t a = 1, b = 0;
    for (size_t i = 0; i < len; i++) { a = (a + data[i]) % 65521; b = (b + a) % 65521; }
    return (b << 16) | a;
}

int32_t add(int32_t a, int32_t b) { return a + b; }

size_t count_vowels(const char *s) {
    size_t n = 0;
    for (; *s; s++) if (strchr("aeiou", *s)) n++;
    return n;
}

void upper(char *buf, size_t len) { for (size_t i = 0; i < len; i++) if (buf[i] >= 'a' && buf[i] <= 'z') buf[i] -= 32; }

int divide(int a, int b, int *out) { if (b == 0) { errno = EDOM; return -1; } *out = a / b; return 0; }

point flip(point p) { point q = { p.y, p.x }; return q; }

double half(double x) { printf("half %g\n", x); return x / 2; }

void *bad(void *p) { return p; }

uint32_t hashed(uint32_t a) { return helper(a); }
