#!/usr/bin/env python3
"""Priorities that can always be handed back.

Linux lets anyone make a process *less* important, but making it important
again is a privilege: with the stock limits, a process reniced to 19 stays at
19 until it exits. CoreSplit promises to put everything back, so nothing here
lowers a priority unless the same user is allowed to raise it again.

Three mechanisms, from most to least widely available:

  * I/O priority     always reversible, so it is always used
  * CPU nice         only when RLIMIT_NICE or CAP_SYS_NICE allows the way back
  * systemd weights  a CPU weight per desktop app. Reversible without any
                     privileges, and the fallback when nice is not.

nice and I/O priority are per *thread* on Linux. Setting them on a pid alone
only touches the main thread, so everything here walks /proc/<pid>/task.
"""

from __future__ import annotations

import ctypes
import os
import platform
import resource
import subprocess
from pathlib import Path

CAP_SYS_NICE = 23

# ioprio has no wrapper in libc or Python, only syscall numbers.
_IOPRIO_SYSCALLS = {  # machine -> (ioprio_set, ioprio_get)
    "x86_64": (251, 252),
    "aarch64": (30, 31),
}
_IOPRIO_WHO_PROCESS = 1
IOPRIO_IDLE = 3 << 13

# An app at the default weight of 100 gets twenty times the CPU of one at 5
# when both want it. Low enough to protect a game, high enough that a voice
# chat or a music player in the background does not stall.
YIELD_WEIGHT = 5


def threads_of(pid: int) -> list[int]:
    try:
        return [int(tid) for tid in os.listdir(f"/proc/{pid}/task")]
    except OSError:
        return []


# -- nice ------------------------------------------------------------------- #

def _has_cap_sys_nice() -> bool:
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as handle:
            for line in handle:
                if line.startswith("CapEff:"):
                    return bool(int(line.split()[1], 16) >> CAP_SYS_NICE & 1)
    except (OSError, ValueError, IndexError):
        pass
    return False


_PRIVILEGED = _has_cap_sys_nice()


def can_set_nice(pid: int, value: int) -> bool:
    """True when this process may lower the nice of `pid` down to `value`."""
    if _PRIVILEGED:
        return True
    try:
        soft, _hard = resource.prlimit(pid, resource.RLIMIT_NICE)
    except (OSError, ValueError):
        return False
    return soft == resource.RLIM_INFINITY or soft >= 20 - value


def renice(pid: int, value: int, only=None) -> bool:
    """Set the nice of every thread in `pid`.

    `only` limits the change to threads currently at one of those values, so a
    thread the application placed somewhere else on purpose keeps its setting.
    """
    changed = False
    for tid in threads_of(pid):
        try:
            if only is not None and os.getpriority(os.PRIO_PROCESS, tid) not in only:
                continue
            os.setpriority(os.PRIO_PROCESS, tid, value)
            changed = True
        except OSError:
            continue
    return changed


# -- i/o priority ----------------------------------------------------------- #

def _load_ioprio():
    numbers = _IOPRIO_SYSCALLS.get(platform.machine())
    if numbers is None:
        return None, None
    try:
        syscall = ctypes.CDLL(None, use_errno=True).syscall
    except (OSError, AttributeError):
        return None, None
    return (lambda tid, value: syscall(numbers[0], _IOPRIO_WHO_PROCESS, tid, value),
            lambda tid: syscall(numbers[1], _IOPRIO_WHO_PROCESS, tid))


_ioprio_set, _ioprio_get = _load_ioprio()


def get_ioprio(pid: int) -> int | None:
    """Raw I/O priority of the main thread; None when it cannot be read."""
    if _ioprio_get is None:
        return None
    value = _ioprio_get(pid)
    if value < 0:
        return None
    # Since Linux 6.x an unset priority reads back as "best effort, derived
    # from nice". Writing 0 is how that state is expressed.
    return value if value >> 13 in (1, 3) else 0


def set_ioprio(pid: int, value: int, only_idle: bool = False) -> bool:
    if _ioprio_set is None:
        return False
    changed = False
    for tid in threads_of(pid):
        if only_idle and _ioprio_get(tid) >> 13 != 3:
            continue
        changed |= _ioprio_set(tid, value) == 0
    return changed


# -- systemd weights -------------------------------------------------------- #

def app_unit(cgroup: str) -> str:
    """The unit directly under the user's app.slice that holds this cgroup.

    CPU weights compete between siblings, so this is the level that counts:
    /user.slice/.../app.slice/app-foo.slice/app-foo@1.service -> app-foo.slice
    """
    _before, found, rest = (cgroup or "").partition("/app.slice/")
    if not found or f"user@{os.getuid()}.service" not in _before:
        return ""
    unit = rest.split("/", 1)[0]
    return unit if unit.endswith((".service", ".scope", ".slice")) else ""


def unit_weights_available() -> bool:
    """True when the user's own systemd may weigh apps against each other."""
    uid = os.getuid()
    path = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service"
                "/app.slice/cgroup.controllers")
    try:
        return "cpu" in path.read_text().split()
    except OSError:
        return False


def _systemctl(*args) -> str | None:
    try:
        result = subprocess.run(["systemctl", "--user", *args],
                                capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def get_unit_weight(unit: str) -> str | None:
    """Configured CPUWeight: a number, "idle", "" for unset, None on failure."""
    value = _systemctl("show", "--property=CPUWeight", "--value", "--", unit)
    if value is None:
        return None
    return "" if value in ("", "[not set]", "18446744073709551615") else value


def set_unit_weight(unit: str, weight) -> bool:
    """Set a runtime-only weight; an empty weight goes back to the default."""
    return _systemctl("set-property", "--runtime", "--", unit,
                      f"CPUWeight={weight}") is not None
