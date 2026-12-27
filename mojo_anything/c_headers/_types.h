/* mojo-anything: the C types pycparser needs to read a unit's declarations (#19). Only names and
   macros: the unit is compiled with the real headers. */
#ifndef MOJO_ANYTHING_TYPES_H
#define MOJO_ANYTHING_TYPES_H
typedef signed char int8_t;
typedef unsigned char uint8_t;
typedef short int16_t;
typedef unsigned short uint16_t;
typedef int int32_t;
typedef unsigned int uint32_t;
typedef long long int64_t;
typedef unsigned long long uint64_t;
typedef unsigned long size_t;
typedef long ssize_t;
typedef long ptrdiff_t;
typedef long intptr_t;
typedef unsigned long uintptr_t;
typedef long intmax_t;
typedef unsigned long uintmax_t;
typedef int wchar_t;
typedef long time_t;
typedef long clock_t;
typedef long off_t;
typedef int pid_t;
typedef unsigned int mode_t;
typedef int wint_t;
typedef struct __mojo_anything_FILE FILE;
struct tm { int tm_sec; int tm_min; int tm_hour; int tm_mday; int tm_mon; int tm_year; int tm_wday; int tm_yday; int tm_isdst; };
struct timespec { time_t tv_sec; long tv_nsec; };
typedef struct __mojo_anything_va_list *va_list;
#define NULL ((void *)0)
#define true 1
#define false 0
#define bool _Bool
#define INT8_MIN (-128)
#define INT8_MAX 127
#define UINT8_MAX 255
#define INT16_MIN (-32768)
#define INT16_MAX 32767
#define UINT16_MAX 65535
#define INT32_MIN (-2147483647 - 1)
#define INT32_MAX 2147483647
#define UINT32_MAX 4294967295U
#define INT64_MIN (-9223372036854775807LL - 1)
#define INT64_MAX 9223372036854775807LL
#define UINT64_MAX 18446744073709551615ULL
#define SIZE_MAX 18446744073709551615UL
#define CHAR_BIT 8
#define INT_MIN (-2147483647 - 1)
#define INT_MAX 2147483647
#define UINT_MAX 4294967295U
#define LONG_MIN (-9223372036854775807L - 1)
#define LONG_MAX 9223372036854775807L
#define ULONG_MAX 18446744073709551615UL
#define EOF (-1)
#define CLOCKS_PER_SEC 1000000L
#define CLOCK_REALTIME 0
#define CLOCK_MONOTONIC 1
#define RAND_MAX 2147483647
#define EXIT_SUCCESS 0
#define EXIT_FAILURE 1
#define HUGE_VAL (1e500)
#define INFINITY (1e500f)
#define NAN (0.0f / 0.0f)
/* Only for #if and as constants in declarations: the values are placeholders, the compiled
   library uses libc's. */
#define EPERM 1
#define ENOENT 2
#define ESRCH 3
#define EINTR 4
#define EIO 5
#define ENXIO 6
#define E2BIG 7
#define ENOEXEC 8
#define EBADF 9
#define ECHILD 10
#define EAGAIN 11
#define ENOMEM 12
#define EACCES 13
#define EFAULT 14
#define ENOTBLK 15
#define EBUSY 16
#define EEXIST 17
#define EXDEV 18
#define ENODEV 19
#define ENOTDIR 20
#define EISDIR 21
#define EINVAL 22
#define ENFILE 23
#define EMFILE 24
#define ENOTTY 25
#define ETXTBSY 26
#define EFBIG 27
#define ENOSPC 28
#define ESPIPE 29
#define EROFS 30
#define EMLINK 31
#define EPIPE 32
#define EDOM 33
#define ERANGE 34
#define EDEADLK 35
#define ENAMETOOLONG 36
#define ENOLCK 37
#define ENOSYS 38
#define ENOTEMPTY 39
#define ELOOP 40
#define EWOULDBLOCK 41
#define ENOMSG 42
#define EIDRM 43
#define ENOSTR 44
#define ENODATA 45
#define ETIME 46
#define ENOSR 47
#define ENOLINK 48
#define EPROTO 49
#define EBADMSG 50
#define EOVERFLOW 51
#define EILSEQ 52
#define ENOTSOCK 53
#define EDESTADDRREQ 54
#define EMSGSIZE 55
#define EPROTOTYPE 56
#define ENOPROTOOPT 57
#define EPROTONOSUPPORT 58
#define ENOTSUP 59
#define EOPNOTSUPP 60
#define EAFNOSUPPORT 61
#define EADDRINUSE 62
#define EADDRNOTAVAIL 63
#define ENETDOWN 64
#define ENETUNREACH 65
#define ENETRESET 66
#define ECONNABORTED 67
#define ECONNRESET 68
#define ENOBUFS 69
#define EISCONN 70
#define ENOTCONN 71
#define ETIMEDOUT 72
#define ECONNREFUSED 73
#define EHOSTUNREACH 74
#define EALREADY 75
#define EINPROGRESS 76
#define ECANCELED 77
#define EOWNERDEAD 78
#define ENOTRECOVERABLE 79
extern int errno;
#define __attribute__(x)
#define __restrict
#define restrict
#define __inline inline
#define __extension__
#define __asm__(x)
#define PRId8 "d"
#define PRId16 "d"
#define PRId32 "d"
#define PRId64 "d"
#define PRIdMAX "d"
#define PRIdPTR "d"
#define PRIdLEAST8 "d"
#define PRIdLEAST16 "d"
#define PRIdLEAST32 "d"
#define PRIdLEAST64 "d"
#define PRIdFAST8 "d"
#define PRIdFAST16 "d"
#define PRIdFAST32 "d"
#define PRIdFAST64 "d"
#define PRIi8 "i"
#define PRIi16 "i"
#define PRIi32 "i"
#define PRIi64 "i"
#define PRIiMAX "i"
#define PRIiPTR "i"
#define PRIiLEAST8 "i"
#define PRIiLEAST16 "i"
#define PRIiLEAST32 "i"
#define PRIiLEAST64 "i"
#define PRIiFAST8 "i"
#define PRIiFAST16 "i"
#define PRIiFAST32 "i"
#define PRIiFAST64 "i"
#define PRIu8 "u"
#define PRIu16 "u"
#define PRIu32 "u"
#define PRIu64 "u"
#define PRIuMAX "u"
#define PRIuPTR "u"
#define PRIuLEAST8 "u"
#define PRIuLEAST16 "u"
#define PRIuLEAST32 "u"
#define PRIuLEAST64 "u"
#define PRIuFAST8 "u"
#define PRIuFAST16 "u"
#define PRIuFAST32 "u"
#define PRIuFAST64 "u"
#define PRIo8 "o"
#define PRIo16 "o"
#define PRIo32 "o"
#define PRIo64 "o"
#define PRIoMAX "o"
#define PRIoPTR "o"
#define PRIoLEAST8 "o"
#define PRIoLEAST16 "o"
#define PRIoLEAST32 "o"
#define PRIoLEAST64 "o"
#define PRIoFAST8 "o"
#define PRIoFAST16 "o"
#define PRIoFAST32 "o"
#define PRIoFAST64 "o"
#define PRIx8 "x"
#define PRIx16 "x"
#define PRIx32 "x"
#define PRIx64 "x"
#define PRIxMAX "x"
#define PRIxPTR "x"
#define PRIxLEAST8 "x"
#define PRIxLEAST16 "x"
#define PRIxLEAST32 "x"
#define PRIxLEAST64 "x"
#define PRIxFAST8 "x"
#define PRIxFAST16 "x"
#define PRIxFAST32 "x"
#define PRIxFAST64 "x"
#define PRIX8 "X"
#define PRIX16 "X"
#define PRIX32 "X"
#define PRIX64 "X"
#define PRIXMAX "X"
#define PRIXPTR "X"
#define PRIXLEAST8 "X"
#define PRIXLEAST16 "X"
#define PRIXLEAST32 "X"
#define PRIXLEAST64 "X"
#define PRIXFAST8 "X"
#define PRIXFAST16 "X"
#define PRIXFAST32 "X"
#define PRIXFAST64 "X"
#define SCNd8 "d"
#define SCNd16 "d"
#define SCNd32 "d"
#define SCNd64 "d"
#define SCNdMAX "d"
#define SCNdPTR "d"
#define SCNdLEAST8 "d"
#define SCNdLEAST16 "d"
#define SCNdLEAST32 "d"
#define SCNdLEAST64 "d"
#define SCNdFAST8 "d"
#define SCNdFAST16 "d"
#define SCNdFAST32 "d"
#define SCNdFAST64 "d"
#define SCNi8 "i"
#define SCNi16 "i"
#define SCNi32 "i"
#define SCNi64 "i"
#define SCNiMAX "i"
#define SCNiPTR "i"
#define SCNiLEAST8 "i"
#define SCNiLEAST16 "i"
#define SCNiLEAST32 "i"
#define SCNiLEAST64 "i"
#define SCNiFAST8 "i"
#define SCNiFAST16 "i"
#define SCNiFAST32 "i"
#define SCNiFAST64 "i"
#define SCNu8 "u"
#define SCNu16 "u"
#define SCNu32 "u"
#define SCNu64 "u"
#define SCNuMAX "u"
#define SCNuPTR "u"
#define SCNuLEAST8 "u"
#define SCNuLEAST16 "u"
#define SCNuLEAST32 "u"
#define SCNuLEAST64 "u"
#define SCNuFAST8 "u"
#define SCNuFAST16 "u"
#define SCNuFAST32 "u"
#define SCNuFAST64 "u"
#define SCNo8 "o"
#define SCNo16 "o"
#define SCNo32 "o"
#define SCNo64 "o"
#define SCNoMAX "o"
#define SCNoPTR "o"
#define SCNoLEAST8 "o"
#define SCNoLEAST16 "o"
#define SCNoLEAST32 "o"
#define SCNoLEAST64 "o"
#define SCNoFAST8 "o"
#define SCNoFAST16 "o"
#define SCNoFAST32 "o"
#define SCNoFAST64 "o"
#define SCNx8 "x"
#define SCNx16 "x"
#define SCNx32 "x"
#define SCNx64 "x"
#define SCNxMAX "x"
#define SCNxPTR "x"
#define SCNxLEAST8 "x"
#define SCNxLEAST16 "x"
#define SCNxLEAST32 "x"
#define SCNxLEAST64 "x"
#define SCNxFAST8 "x"
#define SCNxFAST16 "x"
#define SCNxFAST32 "x"
#define SCNxFAST64 "x"
#endif
