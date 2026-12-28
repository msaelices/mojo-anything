/* A C host (#18): built against the original's header and library, then against the header
   and library bridge generates from the Mojo port; both print the same. */
#include <stdio.h>
#include "shapes.h"

int main(void) {
    vec v = vadd((vec){ 1, 2 }, (struct vec){ 30, 40 });
    struct box b = { 2.5, 4.0 };
    int32_t got = -1;
    bool ok = split(21, &got);
    bool bad = split(-1, &got);
    const char *n0 = name_of(0), *n2 = name_of(2);
    printf("mix=%u vadd=%d,%d area=%.2f name=%s,%s count=%zd split=%d,%d,%d\n", mix(7, 200), v.x, v.y, area(b),
           n0, n2 ? n2 : "(null)", count_set("a\0b\0c", 5), ok, bad, got);
    return 0;
}
