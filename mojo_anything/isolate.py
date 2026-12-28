"""Keep a process away from the original, at the OS level: Linux Landlock.

`restrict(denied, writable)` applies, to the calling process and every process and native code
it starts, for good:

- **Read** everything except the paths in `denied` (files, or whole folders).
- **Execute** nothing: no program can be started (so no other interpreter, no `git show`), but
  the files in `executable`, when given (bench's C harness and its loader, which then forbids
  executing anything itself before it loads the port).
- **Write**, create or remove files only under `writable` (and write `/dev/null`).
- **Connect** or bind no TCP socket (Landlock ABI 4 and later), reach no abstract Unix socket
  and signal no process outside (ABI 6 and later).
- **Create no socket** of any kind (a seccomp filter): a Unix socket could reach a service
  outside the sandbox (the session bus, a window manager) that starts programs. System calls of
  another architecture are refused too.

Landlock rules grant access by folder or file, so the folders on the way to a denied path are
expanded: each of their entries is granted on its own, except the denied ones. Entries created in
those folders afterwards cannot be read, and the expanded folders themselves cannot be listed.
Linking or moving a file to another folder is refused whenever a ruleset is in force.

`available()` says whether this kernel supports it. Elsewhere `diff` fails unless run with
`--no-isolation` (DECISIONS.md V4, V5, V8).
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from pathlib import Path

try:
    import resource  # here, not in no_core_files: a preexec_fn must not import
except ImportError:  # not a Unix
    resource = None

_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF = 444, 445, 446  # the same on x86_64 and arm64
_CREATE_RULESET_VERSION = 1
_RULE_PATH_BENEATH = 1
_PR_SET_NO_NEW_PRIVS = 38

EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
REMOVE_DIR, REMOVE_FILE, MAKE_CHAR, MAKE_DIR, MAKE_REG = 1 << 4, 1 << 5, 1 << 6, 1 << 7, 1 << 8
MAKE_SOCK, MAKE_FIFO, MAKE_BLOCK, MAKE_SYM = 1 << 9, 1 << 10, 1 << 11, 1 << 12
TRUNCATE = 1 << 14  # ABI 3
NET_BIND_TCP, NET_CONNECT_TCP = 1 << 0, 1 << 1  # ABI 4
SCOPE_ABSTRACT_UNIX_SOCKET, SCOPE_SIGNAL = 1 << 0, 1 << 1  # ABI 6

READ = READ_FILE | READ_DIR
WRITE = WRITE_FILE | REMOVE_DIR | REMOVE_FILE | MAKE_CHAR | MAKE_DIR | MAKE_REG | MAKE_SOCK | MAKE_FIFO | MAKE_BLOCK | MAKE_SYM
ON_FILES = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE  # the rights a rule on a regular file may hold
VCS_FOLDERS = (".git", ".hg", ".svn", ".jj", ".bzr")


class IsolationError(OSError):
    pass


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def abi() -> int:
    """The Landlock ABI version, or 0 when there is none."""
    if not sys.platform.startswith("linux"):
        return 0
    try:
        version = _libc().syscall(_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(_CREATE_RULESET_VERSION))
    except (OSError, AttributeError):
        return 0
    return max(version, 0)


def available() -> bool:
    return abi() >= 1


def version_control(path: str) -> list[str]:
    """The version-control folders of `path` and of every folder above it: they hold copies of
    the original."""
    found = []
    for folder in [Path(os.path.realpath(path)), *Path(os.path.realpath(path)).parents]:
        found.extend(str(folder / name) for name in VCS_FOLDERS if (folder / name).exists())
    return found


def plan(denied: list[str], writable: list[str], handled: int, executable: tuple[str, ...] = ()) -> list[tuple[str, int]]:
    """The (path, rights) rules that grant reading everything but `denied`, writing under
    `writable` and /dev, and running the `executable` files (nothing else may be executed)."""
    denied_ids, expand_ids = set(), set()
    for d in denied:
        p = Path(os.path.realpath(d))
        if not p.exists():
            continue
        st = p.stat()
        denied_ids.add((st.st_dev, st.st_ino))
        for parent in p.parents:
            st = parent.stat()
            expand_ids.add((st.st_dev, st.st_ino))
    rules: list[tuple[str, int]] = []

    def walk(directory: str) -> None:
        try:
            entries = list(os.scandir(directory))
        except OSError:
            return
        for entry in entries:
            try:
                st = os.stat(entry.path)  # follows links: a rule holds for what the path reaches
            except OSError:
                continue
            key = (st.st_dev, st.st_ino)
            if key in denied_ids:
                continue
            if key in expand_ids:
                if not entry.is_symlink():  # walked once, through its real path
                    walk(entry.path)
                continue
            rules.append((entry.path, READ if entry.is_dir() else READ_FILE))

    if denied_ids:
        walk("/")
    else:
        rules.append(("/", READ))
    rules.append(("/dev/null", READ_FILE | WRITE_FILE | (TRUNCATE & handled)))
    rules.extend((w, READ | (WRITE & handled) | (TRUNCATE & handled)) for w in writable)
    rules.extend((e, READ_FILE | EXECUTE) for e in executable)
    return rules


def no_core_files() -> None:
    """The core size limit 0: a crash leaves no core file. Kept across exec, so it is also the
    `preexec_fn` of the programs gate and the capability probes run, which may crash on purpose;
    systemd-coredump still logs such a crash, with no file. As a `preexec_fn` it runs in a child
    forked from a process that may have threads: only two system calls, nothing imported there."""
    if resource is None:
        return
    try:
        _, hard = resource.getrlimit(resource.RLIMIT_CORE)
        resource.setrlimit(resource.RLIMIT_CORE, (0, hard))
    except (ValueError, OSError):  # a platform without the limit: the crashes are reported as before
        pass


def no_core_dumps() -> None:
    """A crash of the code a worker runs is a recorded outcome, often made on purpose (a call
    past a buffer, a division by zero): no core file for it (`no_core_files`), and on Linux no
    entry in the system's crash log either, the process not dumpable, so the kernel hands the
    crash to no core handler. Forked processes inherit both; a program started by exec keeps only
    the zero limit. macOS's ReportCrash still writes its reports.

    Not dumpable, the process cannot read its own /proc/self/environ and /proc/self/auxv (the
    rest of /proc/self it reads as before). A C unit's recording and its port run in such a
    worker alike; a Python unit reading them is refused by record already (a file outside its
    folder)."""
    no_core_files()
    if sys.platform == "linux":
        # A kernel that refuses it leaves the zero limit: no core file still, only a log entry.
        _libc().prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)


def restrict(denied: list[str], writable: list[str], executable: tuple[str, ...] = ()) -> int:
    """Apply the rules to the calling thread and what it starts from now on; return how many
    rules. Make the `writable` folders before: the process cannot create them afterwards.
    `executable`: the files it may still execute (a program and its ELF interpreter)."""
    version = abi()
    if version < 1:
        raise IsolationError("Landlock is not available on this system")
    handled = EXECUTE | READ | WRITE | (TRUNCATE if version >= 3 else 0)
    net = NET_BIND_TCP | NET_CONNECT_TCP if version >= 4 else 0
    scoped = SCOPE_ABSTRACT_UNIX_SOCKET | SCOPE_SIGNAL if version >= 6 else 0
    libc = _libc()
    if scoped:
        attr = struct.pack("=QQQ", handled, net, scoped)
    elif net:
        attr = struct.pack("=QQ", handled, net)
    else:
        attr = struct.pack("=Q", handled)
    ruleset = libc.syscall(_CREATE_RULESET, ctypes.c_char_p(attr), ctypes.c_size_t(len(attr)), ctypes.c_uint32(0))
    if ruleset < 0:
        raise IsolationError(ctypes.get_errno(), f"landlock_create_ruleset: {os.strerror(ctypes.get_errno())}")
    rules = plan(denied, writable, handled, executable)
    try:
        for path, rights in rules:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                if not os.path.isdir(path):
                    rights &= ON_FILES
                beneath = struct.pack("=Qi", rights & handled, fd)
                if libc.syscall(_ADD_RULE, ctypes.c_int(ruleset), ctypes.c_int(_RULE_PATH_BENEATH), ctypes.c_char_p(beneath), ctypes.c_uint32(0)) < 0:
                    raise IsolationError(ctypes.get_errno(), f"landlock_add_rule {path}: {os.strerror(ctypes.get_errno())}")
            finally:
                os.close(fd)
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) < 0:
            raise IsolationError(ctypes.get_errno(), f"prctl(PR_SET_NO_NEW_PRIVS): {os.strerror(ctypes.get_errno())}")
        if libc.syscall(_RESTRICT_SELF, ctypes.c_int(ruleset), ctypes.c_uint32(0)) < 0:
            raise IsolationError(ctypes.get_errno(), f"landlock_restrict_self: {os.strerror(ctypes.get_errno())}")
    finally:
        os.close(ruleset)
    _deny_sockets(libc)
    return len(rules)


# seccomp: refuse socket() (and any system call of another architecture) with EACCES.
_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER = 22, 2
_PR_SET_DUMPABLE = 4
_RET_ALLOW, _RET_EACCES = 0x7FFF0000, 0x00050000 | 13
_ARCHES = {"x86_64": (0xC000003E, 41), "aarch64": (0xC00000B7, 198)}  # audit arch, socket's number
_X32_BIT = 0x40000000


class _SockFilter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_uint16), ("jt", ctypes.c_uint8), ("jf", ctypes.c_uint8), ("k", ctypes.c_uint32)]


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(_SockFilter))]


def _deny_sockets(libc) -> None:
    machine = os.uname().machine
    if machine not in _ARCHES:
        raise IsolationError(f"cannot filter system calls on {machine}")
    arch, socket_nr = _ARCHES[machine]
    ld_w_abs, jeq, jge, ret = 0x20, 0x15, 0x35, 0x06
    program = [
        (ld_w_abs, 0, 0, 4),  # arch
        (jeq, 1, 0, arch),
        (ret, 0, 0, _RET_EACCES),  # another architecture's system calls
        (ld_w_abs, 0, 0, 0),  # number
        (jge, 2, 0, _X32_BIT) if machine == "x86_64" else (jge, 2, 0, 0xFFFFFFFF),
        (jeq, 1, 0, socket_nr),
        (ret, 0, 0, _RET_ALLOW),
        (ret, 0, 0, _RET_EACCES),
    ]
    filters = (_SockFilter * len(program))(*[_SockFilter(*f) for f in program])
    prog = _SockFprog(len(program), filters)
    if libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(prog), 0, 0) < 0:
        raise IsolationError(ctypes.get_errno(), f"seccomp: {os.strerror(ctypes.get_errno())}")


def interpreter(program: str) -> str | None:
    """An ELF program's interpreter (the dynamic loader the kernel runs it with), or None."""
    try:
        with open(program, "rb") as f:
            data = f.read(1 << 16)
        if data[:4] != b"\x7fELF" or data[4] != 2:  # 64-bit only
            return None
        end = "<" if data[5] == 1 else ">"
        phoff, = struct.unpack_from(end + "Q", data, 0x20)
        phentsize, phnum = struct.unpack_from(end + "HH", data, 0x36)
        for i in range(phnum):
            at = phoff + i * phentsize
            p_type, = struct.unpack_from(end + "I", data, at)
            if p_type == 3:  # PT_INTERP
                offset, = struct.unpack_from(end + "Q", data, at + 8)
                size, = struct.unpack_from(end + "Q", data, at + 32)
                return data[offset:offset + size].rstrip(b"\0").decode()
    except (OSError, struct.error, UnicodeDecodeError, IndexError):
        return None
    return None
