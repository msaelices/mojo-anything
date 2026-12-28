/* A library whose own code gets in the C worker's way (#19): its fork handlers run in the
 * worker. MISBEHAVE=hang blocks the worker before it forks a call's child; MISBEHAVE=garbage
 * writes a line on every open descriptor of the worker, its answer channel included. */
#include <stdlib.h>
#include <string.h>

/* Declared here: the stand-in headers that read the unit have no pthread.h or unistd.h. */
int pthread_atfork(void (*prepare)(void), void (*parent)(void), void (*child)(void));
int pause(void);
long write(int fd, const void *buf, unsigned long n);

static int mode;

static void prepare(void) {
    if (mode == 1)
        for (;;)
            pause();
}

static void parent(void) {
    if (mode == 2)
        for (int fd = 3; fd < 64; fd++)
            (void)write(fd, "garbage\n", 8);
}

__attribute__((constructor)) static void setup(void) {
    const char *m = getenv("MISBEHAVE");
    mode = m && !strcmp(m, "hang") ? 1 : m && !strcmp(m, "garbage") ? 2 : 0;
    pthread_atfork(prepare, parent, NULL);
}

int twice(int x) { return 2 * x; }
