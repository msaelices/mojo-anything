/* analyze on a C unit (#20): state kept between calls, however it is written; and what is not state. */
#include <errno.h>
#include <string.h>

#include "state.h"

static int counter;
static int *pc = &counter;
static int arr[4];
static int (*fp)(int);
static const unsigned char table[4] = {1, 2, 3, 4};

static int side(int x) { return counter += x; }

int via_pointer(void) { return *pc += 1; }

int via_memset(int x) { memset(arr, x, sizeof arr); return arr[0]; }

int via_function_pointer(int x) { fp = side; return fp(x); }

int via_header(int x) { return bump() + x; }

int last_errno(void) { return errno; }

int sets_errno(int x) {
    errno = 0;
    if (x < 0)
        errno = ERANGE;
    return errno ? -1 : x;
}

int constant_tables(int i) {
    static const unsigned char lut[4] = {9, 8, 7, 6};
    const unsigned char *p = &table[0];
    return lut[i & 3] + p[i & 3];
}

int
spelled_on_two_lines
    (int x) { return x; }
