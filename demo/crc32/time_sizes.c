/* Times crc32() from two libraries on one buffer per size: `time_sizes ORIGINAL.so PORT.so`.
   Each library is opened apart (RTLD_LOCAL) and called through a function pointer; per size, the
   best of 7 samples of at least 50 ms each, alternating which side goes first. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>

typedef uint32_t (*crc_fn)(const void *, size_t);

static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec * 1e-9;
}

static crc_fn open_crc(const char *path) {
    void *h = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    crc_fn f = h ? (crc_fn)dlsym(h, "crc32") : NULL;
    if (!f) { fprintf(stderr, "%s: %s\n", path, dlerror()); exit(1); }
    return f;
}

static volatile uint32_t sink;

static double sample(crc_fn f, const unsigned char *buf, size_t n) {
    long reps = 1;
    for (;;) {
        double t0 = now();
        for (long i = 0; i < reps; i++) sink = f(buf, n);
        double dt = now() - t0;
        if (dt >= 0.05) return dt / reps;
        reps *= 2;
    }
}

int main(int argc, char **argv) {
    if (argc != 3) { fprintf(stderr, "usage: %s ORIGINAL.so PORT.so\n", argv[0]); return 2; }
    crc_fn f[2] = { open_crc(argv[1]), open_crc(argv[2]) };
    static const size_t sizes[] = { 16, 256, 4096, 65536, 1 << 20 };
    unsigned char *buf = malloc(1 << 20);
    uint32_t x = 2463534242u;
    for (size_t i = 0; i < (1 << 20); i++) { x ^= x << 13; x ^= x >> 17; x ^= x << 5; buf[i] = (unsigned char)x; }
    printf("| Bytes | Original | Port | Speedup |\n| ---: | ---: | ---: | ---: |\n");
    for (size_t s = 0; s < sizeof sizes / sizeof *sizes; s++) {
        size_t n = sizes[s];
        if (f[0](buf, n) != f[1](buf, n)) { fprintf(stderr, "the two differ on %zu bytes\n", n); return 1; }
        double best[2] = { 1e9, 1e9 };
        for (int r = 0; r < 7; r++)
            for (int j = 0; j < 2; j++) {
                int side = (r + j) % 2;
                double t = sample(f[side], buf, n);
                if (t < best[side]) best[side] = t;
            }
        printf("| %zu | %.1f ns (%.2f GB/s) | %.1f ns (%.2f GB/s) | %.2fx |\n", n, best[0] * 1e9, n / best[0] * 1e-9,
               best[1] * 1e9, n / best[1] * 1e-9, best[0] / best[1]);
    }
    return 0;
}
