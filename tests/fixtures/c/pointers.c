/* Pointers v1 must not take as an out-pointer to one scalar (review of #134). */
#include <stdint.h>
#include <stddef.h>
#include <string.h>

typedef const char cchar;

void rev(char *s) { size_t n = strlen(s); for (size_t i = 0; i < n / 2; i++) { char t = s[i]; s[i] = s[n - 1 - i]; s[n - 1 - i] = t; } }
int64_t sum(int32_t *xs, size_t n) { int64_t t = 0; for (size_t i = 0; i < n; i++) t += xs[i]; return t; }
void copy(uint8_t *dst, const uint8_t *src, size_t n) { memcpy(dst, src, n); }
void fill(uint8_t *buf, int n) { memset(buf, 1, (size_t)n); }
int pc(char *const p) { return p[0]; }
size_t slen2(cchar *s) { return strlen(s); }
uint32_t hseed(const char *key, size_t seed) { uint32_t h = (uint32_t)seed; while (*key) h = h * 31u + (uint8_t)*key++; return h; }
int add(a, b) int a; int b; { return a + b; }
size_t strings(cchar *s, const char *t) { return strlen(s) + strlen(t); }
int32_t twice(int32_t *out) { *out *= 2; return 0; }
