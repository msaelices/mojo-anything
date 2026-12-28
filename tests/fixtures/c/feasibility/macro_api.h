/* A header whose API is a function-like macro: a port exports functions only. */
#define CLAMP(x, lo, hi) ((x) < (lo) ? (lo) : (x) > (hi) ? (hi) : (x))
int clamp_byte(int x);
