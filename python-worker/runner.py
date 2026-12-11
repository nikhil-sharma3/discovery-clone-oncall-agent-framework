"""Resource and syscall boundary applied before executing submitted Python."""

from __future__ import annotations

import ctypes
import ctypes.util
import platform
import resource
import sys
from pathlib import Path

CPU_SECONDS = 120


def _apply_limits() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS + 1))
    resource.setrlimit(
        resource.RLIMIT_AS, (2 * 1024 * 1024 * 1024, 2 * 1024 * 1024 * 1024)
    )
    resource.setrlimit(resource.RLIMIT_FSIZE, (2 * 1024 * 1024, 2 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_NPROC, (32, 32))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    syscall_numbers = {
        "x86_64": (41, 42, 43, 44, 45, 46, 47, 49, 50, 53, 288, 425, 426, 427),
        "aarch64": (
            198,
            203,
            202,
            206,
            207,
            211,
            212,
            200,
            201,
            199,
            242,
            425,
            426,
            427,
        ),
    }.get(platform.machine().lower())
    if syscall_numbers is None:
        raise RuntimeError("Unsupported architecture for network syscall isolation")

    class SockFilter(ctypes.Structure):
        _fields_ = [
            ("code", ctypes.c_ushort),
            ("jt", ctypes.c_ubyte),
            ("jf", ctypes.c_ubyte),
            ("k", ctypes.c_uint32),
        ]

    class SockFprog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(SockFilter))]

    # Deny unexpected ABIs and x32 syscall numbers, then load seccomp_data.nr.
    audit_arch = 0xC000003E if platform.machine().lower() == "x86_64" else 0xC00000B7
    instructions = [
        SockFilter(0x20, 0, 0, 4),  # BPF_LD | BPF_W | BPF_ABS, seccomp_data.arch
        SockFilter(0x15, 1, 0, audit_arch),  # BPF_JMP | BPF_JEQ | BPF_K
        SockFilter(0x06, 0, 0, 0x80000000),  # SECCOMP_RET_KILL_PROCESS
        SockFilter(0x20, 0, 0, 0),  # seccomp_data.nr
    ]
    if platform.machine().lower() == "x86_64":
        instructions.extend(
            [
                SockFilter(0x45, 0, 1, 0x40000000),  # BPF_JSET x32 syscall bit
                SockFilter(0x06, 0, 0, 0x00050000 | 1),  # SECCOMP_RET_ERRNO | EPERM
            ]
        )
    for number in syscall_numbers:
        instructions.append(SockFilter(0x15, 0, 1, number))
        instructions.append(SockFilter(0x06, 0, 0, 0x00050000 | 1))
    instructions.append(SockFilter(0x06, 0, 0, 0x7FFF0000))
    filters = (SockFilter * len(instructions))(*instructions)
    program = SockFprog(len(instructions), filters)
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_NO_NEW_PRIVS) failed")
    if libc.prctl(22, 2, ctypes.byref(program), 0, 0) != 0:  # PR_SET_SECCOMP/FILTER
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_SECCOMP) failed")


def main() -> None:
    _apply_limits()
    code_path = Path(sys.argv[1])
    source = code_path.read_text(encoding="utf-8")
    namespace = {
        "__name__": "__main__",
        "__file__": str(code_path),
        "__builtins__": __builtins__,
    }
    exec(compile(source, str(code_path), "exec"), namespace, namespace)


if __name__ == "__main__":
    main()
