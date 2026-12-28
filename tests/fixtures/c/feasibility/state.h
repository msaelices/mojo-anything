/* A helper with state of its own, in the unit's header. */
static int hidden;
static inline int bump(void) { return ++hidden; }
