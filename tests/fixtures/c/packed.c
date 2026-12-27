#include <stdint.h>

typedef struct __attribute__((packed)) { uint8_t a; uint32_t b; } pk;
typedef struct { uint8_t a; uint32_t b; } plain;

uint32_t getb(pk p) { return p.b; }
uint32_t plainb(plain p) { return p.b; }
