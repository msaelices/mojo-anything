#include "macro_api.h"

int clamp_byte(int x) { return x < 0 ? 0 : x > 255 ? 255 : x; }
