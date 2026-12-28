/* A unit for bridge's C exports (#18): a tagged typedef'd struct and a tag-only one, a typedef'd
   scalar, parameters named as Mojo keywords, a string that may be NULL, a `void` buffer. */
#include "shapes.h"

static int32_t twice(int32_t x) { return x * 2; }

crc_t mix(crc_t a, uint8_t ref) { return a * 31u + ref; }

vec vadd(vec a, vec b) {
    vec r = { a.x + b.x, a.y + b.y };
    return r;
}

double area(struct box b) { return b.w * b.h; }

const char *name_of(int code) { return code == 0 ? "zero" : code == 1 ? "one" : NULL; }

ssize_t count_set(const void *data, size_t len) {
    const uint8_t *p = data;
    ssize_t n = 0;
    for (size_t i = 0; i < len; i++)
        n += p[i] != 0;
    return n;
}

bool split(int32_t x, int32_t *out) {
    if (x < 0)
        return false;
    *out = twice(x);
    return true;
}

/* Refused by v1: an array of ints with its length. */
int sum_all(const int *xs, int n) {
    int s = 0;
    for (int i = 0; i < n; i++)
        s += xs[i];
    return s;
}
