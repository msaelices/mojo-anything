/* bridge's naming cases (#18): one struct under two spellings, a typedef of an untagged struct
   typedef'd again, a function and fields named like Mojo keywords, and a program's main. */
#include <stdint.h>

struct point { int32_t x; int32_t y; };
typedef struct point point_t;
typedef struct tok { int class; int in; int in_; } tok;
typedef struct { int32_t v; } A;
typedef A B;

int32_t norm1(struct point p) { return (p.x < 0 ? -p.x : p.x) + (p.y < 0 ? -p.y : p.y); }

point_t shift(point_t p, int32_t by) {
    point_t r = { p.x + by, p.y + by };
    return r;
}

int match(tok t, int class) { return t.class + class + t.in + t.in_; }

B rewrap(A a) { return a; }

/* A parameter named like a type the signature spells, or like the stubs' `abort`. */
struct point scale(struct point point, int32_t k, int abort) {
    struct point r = { point.x * k, point.y * k + abort };
    return r;
}

int main(void) { return 0; }
