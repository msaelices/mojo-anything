"""Keep a process from reading some files, at the OS level: Linux Landlock.

`restrict(denied)` lets the calling process (and every process it starts, and any native code it
runs) read and execute everything except the paths in `denied` (files, or whole folders). It
cannot be undone by the process. Landlock rules grant access by folder or file, so the folders
on the way to a denied path are expanded: each of their entries is granted on its own, except
the denied ones. Entries created in those folders afterwards cannot be read, and the expanded
folders themselves cannot be listed. Linking or moving a file to another folder is refused by
Landlock whenever a ruleset is in force.

`available()` says whether this kernel supports it. On other systems `diff` fails unless run
with `--no-isolation` (DECISIONS.md V4, V5).
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from pathlib import Path

_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF = 444, 445, 446  # the same on x86_64 and arm64
_CREATE_RULESET_VERSION = 1
_RULE_PATH_BENEATH = 1
_PR_SET_NO_NEW_PRIVS = 38
EXECUTE, READ_FILE, READ_DIR = 1 << 0, 1 << 2, 1 << 3
HANDLED = EXECUTE | READ_FILE | READ_DIR
FILE_RIGHTS = EXECUTE | READ_FILE  # the rights a rule on a regular file may hold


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


def plan(denied: list[str]) -> list[tuple[str, int]]:
    """The (path, rights) rules that grant everything but `denied`."""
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
    if not denied_ids:
        return [("/", HANDLED)]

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
            rules.append((entry.path, HANDLED if entry.is_dir() else FILE_RIGHTS))

    walk("/")
    return rules


def restrict(denied: list[str]) -> int:
    """Apply the rules to the calling thread's process from now on; return how many rules."""
    version = abi()
    if version < 1:
        raise IsolationError("Landlock is not available on this system")
    libc = _libc()
    attr = struct.pack("=Q", HANDLED)
    ruleset = libc.syscall(_CREATE_RULESET, ctypes.c_char_p(attr), ctypes.c_size_t(len(attr)), ctypes.c_uint32(0))
    if ruleset < 0:
        raise IsolationError(ctypes.get_errno(), f"landlock_create_ruleset: {os.strerror(ctypes.get_errno())}")
    rules = plan(denied)
    try:
        for path, rights in rules:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                beneath = struct.pack("=Qi", rights, fd)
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
    return len(rules)
