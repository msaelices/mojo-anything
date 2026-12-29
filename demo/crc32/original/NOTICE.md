`crc32.c` is Gary S. Brown's CRC-32, from FreeBSD (<https://github.com/freebsd/freebsd-src>):
the table `crc32_tab` and the opening comment from `sys/libkern/gsb_crc32.c` (commit
`d7deefe79cb5314f365aa16e8f96dac0258dd270`), and `crc32_raw` and `crc32` from
`sys/sys/gsb_crc32.h` (commit `95ee2897e98f5d444f26ed2334cc7c439f9c16c6`). The rest of
`gsb_crc32.c` (CRC-32C, other authors) is left out. Changed: the kernel headers replaced by
`<stddef.h>` and `<stdint.h>`, and `static __inline` dropped so the functions are exported; the
code and the table are as they are there.

Its terms, from both files: "COPYRIGHT (C) 1986 Gary S. Brown. You may use this program, or code
or tables extracted from it, as desired without restriction."
