#include <stdint.h>
#include <stddef.h>
#include <stdarg.h>

struct inner { int32_t a; };
struct outer { struct inner in; };
union u { int32_t a; float b; };

int32_t takes_array(int32_t xs[4]) { return xs[0]; }
int32_t takes_union(union u v) { return v.a; }
int32_t takes_nested(struct outer o) { return o.in.a; }
int32_t takes_varargs(int32_t n, ...) { return n; }
int32_t *returns_pointer(int32_t x) { static int32_t v; v = x; return &v; }
int32_t takes_callback(int32_t (*f)(int32_t)) { return f(1); }
int32_t takes_bytes_without_length(const uint8_t *p) { return p[0]; }
static int32_t hidden(int32_t x) { return x; }
int32_t fine(int32_t x) { return hidden(x); }
