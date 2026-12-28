#ifndef SHAPES_H
#define SHAPES_H
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>

typedef uint32_t crc_t;
typedef struct vec { int32_t x; int32_t y; } vec;
struct box { double w; double h; };

crc_t mix(crc_t a, uint8_t ref);
vec vadd(vec a, vec b);
double area(struct box b);
const char *name_of(int code);
ssize_t count_set(const void *data, size_t len);
bool split(int32_t x, int32_t *out);
int sum_all(const int *xs, int n);
#endif
