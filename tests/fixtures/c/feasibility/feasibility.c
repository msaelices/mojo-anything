/* analyze on a C unit (#20): one function per reason to refuse or warn. */
#include <setjmp.h>
#include <stdlib.h>

#include "feasibility.h"

static int counter;
static const int table[2] = {10, 20};
int scale = 3;
static jmp_buf env;

int log_all(const char *fmt, ...) { return fmt != 0; }

int count(void) { return ++counter; }

int tick(int x) {
    static int last;
    last = x;
    return last;
}

int calls_count(int x) { return count() + x; }

int jumps(int x) {
    if (setjmp(env))
        return 0;
    return x;
}

int outside(int x) { return external_helper(x); }

int scaled(int x) { return x * scale; }

int lookup(int i) { return table[i & 1]; }

int parse(const char *s) { return atoi(s); }

#define DEFINE_TWICE(name) \
    int name(int x) { return 2 * x; }
DEFINE_TWICE(twice)

int fine(int x) { return x + 1; }
