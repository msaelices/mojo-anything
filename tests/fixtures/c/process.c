/* What a C unit does to the process calling it (review of #134). */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

__attribute__((constructor)) static void loaded(void) { printf("loaded"); }

int32_t forks(int32_t x) { fork(); return x; }
int32_t reads(int32_t x) { return getchar() + x; }
int32_t prints_then_aborts(int32_t x) { printf("before %d\n", x); if (x == 5) abort(); return x; }
