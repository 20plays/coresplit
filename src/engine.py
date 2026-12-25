#!/usr/bin/env python3
"""CoreSplit engine: CPU topology, process scanning, classification, affinity pinning.

Pure Python, no Qt. Both the GUI and the headless daemon drive this class.

The rule that shapes everything here: a CPU affinity mask is a permission, not an
exclusion. A process may run on any CPU in its mask, so the only way to keep a game
clear of other work is to move the other work somewhere else.

The second rule: everything is handed back. What a process had before CoreSplit
touched it is written to disk first and restored when the game ends, when the
app stops, or on the next start if it never got the chance.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import detect
import priority as prio

HOME = Path.home()
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or (HOME / ".config")) / "coresplit"
CONFIG_PATH = CONFIG_DIR / "config.json"

def _runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR")
    return Path(base) / "coresplit" if base else Path(f"/tmp/coresplit-{os.getuid()}")


RUNTIME_DIR = _runtime_dir()
# Pins only mean something until the next reboot, and they change every few
# seconds while tests run, so the record lives in memory-backed storage.
STATE_PATH = RUNTIME_DIR / "state.json"
LEGACY_STATE_PATH = CONFIG_DIR / "state.json"

try:
    CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
except (ValueError, OSError):  # pragma: no cover - non-Linux
    CLOCK_TICKS = 100

MODES = ("off", "boost", "smart", "hard")

ALL_NICE = 19         # parked and yielding work
BACKGROUND_NICE = 5   # a second game nobody is playing
GAME_NICE = -5        # the game itself, where the system allows it

DEFAULT_TEST_PATTERNS = [
    # rust
    "cargo", "rustc", "rustdoc", "clippy-driver", "rust-analyzer", "nextest",
    "cargo-nextest",
    # c / c++
    "cc1", "cc1plus", "clang", "clang++", "gcc", "g++", "ld", "ld.lld", "lld",
    "mold", "cmake", "ninja", "make", "gmake", "meson", "bazel", "scons",
    # jvm / .net
    "gradle", "mvn", "dotnet", "msbuild", "java",
    # go
    "go", "gopls", "gotestsum",
    # js / ts
    "node", "bun", "deno", "tsc", "esbuild", "swc", "webpack", "vite", "turbo",
    "jest", "vitest", "mocha", "playwright", "cypress", "eslint",
    # python
    "pytest", "tox", "nox", "mypy", "pyright", "ruff", "black", "isort",
    "coverage", "hypothesis",
]

# Coding agents. Whatever they start counts as agent work too, which is what
# catches the browser a test run opens over your game.
DEFAULT_AGENTS = [
    "claude", "codex", "opencode", "zcode", "aider", "gemini", "cursor-agent",
    "goose", "amp", "crush", "qwen", "droid", "copilot",
]

DEFAULT_GAME_PATH_MARKERS = [
    "/steamapps/common/",
    "/compatdata/",
    "/Games/Heroic/",
    "/.wine/drive_c/",
]

DEFAULT_EMULATORS = [
    "retroarch", "dolphin-emu", "pcsx2", "pcsx2-qt", "rpcs3", "yuzu", "eden",
    "ryujinx", "cemu", "azahar", "shadps4", "duckstation", "duckstation-qt",
    "ppsspp", "ppssppqt", "ppssppsdl", "melonds", "mgba", "mgba-qt", "snes9x",
    "snes9x-gtk", "mupen64plus", "flycast", "xemu",
]

# In the frame/audio path: these belong on the game CCD, not parked on the test CCD.
DEFAULT_PROTECTED = [
    "kwin_wayland", "kwin_wayland_wrapper", "kwin_x11", "vela-compositor", "Xwayland",
    "pipewire", "pipewire-pulse", "wireplumber",
    "gamemoded", "gamescope", "gamescopereaper", "mangohud",
]

# Some processes hold file capabilities (setcap), which makes them non-dumpable
# and refuses affinity changes with EPERM even for the owning user. Leaving them
# unpinned is correct: they are privileged helpers or the compositor, and both
# are better off unconstrained than half-pinned.
# Note: only the compositor itself, not its plain wrapper script.
DEFAULT_UNPINNABLE = [
    "kwin_wayland", "gsr-kms-server",
]

# Lists where a missing entry is a correctness bug rather than a preference.
# Saved configs are unioned with these defaults so upgrades keep applying new
# safety entries instead of freezing an old copy.
ADDITIVE_KEYS = (
    "protected", "unpinnable", "floating", "test_patterns",
    "emulators", "agents", "agent_scopes", "game_path_markers",
)

# Shipped entries that turned out to be wrong. Saved configs carry a copy of the
# old defaults, so they are removed from there as well.
RETIRED = {
    # Heroic is a game launcher, not an agent; this kept its windows from
    # getting focus and parked it as test work.
    "agent_scopes": {"app-com.heroicgameslauncher.hgl@"},
}

# Idle session plumbing. Leaving these alone is safer than pinning them.
DEFAULT_FLOATING = [
    "plasmashell", "kded6", "kded5", "kactivitymanagerd", "ksmserver",
    "kglobalaccel", "kaccess", "klipper", "kscreen", "powerdevil",
    "polkit-kde-authentication-agent-1", "xdg-desktop-portal",
    "xdg-desktop-portal-kde", "xdg-desktop-portal-gtk", "dbus-daemon",
    "dbus-broker", "systemd", "gnome-keyring-daemon", "kwalletd6", "kwalletd5",
    "kdeconnectd", "gmenudbusmenuproxy", "xembedsniproxy", "at-spi-bus-launcher",
    "at-spi2-registryd", "klauncher", "upowerd", "xwaylandvideobridge",
    "kscreen_backend_launcher", "kio_http_cache_cleaner",
    "vela-supervise", "vela-shell", "vela-lock", "vela-polkit-agent", "vela-polkit-prompt",
    "vela-bluetooth", "vela-brightness", "vela-login-watch",
]

DEFAULT_CONFIG = {
    "game_cpus": "",
    "test_cpus": "",
    "auto_enable": True,
    "auto_mode": "hard",
    # With two games open, the background one gets its own cores on the game
    # side but yields priority to the one being played.
    "favour_foreground": True,
    # The game always wins: parked work runs at the lowest priority and
    # yields disk I/O, in every pinning mode, even with a single game.
    "game_priority": True,
    "agent_scopes": [
        "app-zcode-", "app-opencode-", "app-code-", "app-ai.opencode",
        "app-cursor-", "app-dev.zed.Zed-",
    ],
    "agents": DEFAULT_AGENTS,
    "test_patterns": DEFAULT_TEST_PATTERNS,
    "game_path_markers": DEFAULT_GAME_PATH_MARKERS,
    "emulators": DEFAULT_EMULATORS,
    "protected": DEFAULT_PROTECTED,
    "unpinnable": DEFAULT_UNPINNABLE,
    "floating": DEFAULT_FLOATING,
    "detection": {
        "gamemode": True,
        "paths": True,
        "launcher": True,
    },
    # Programs the user marked as games, and titles they said are not one.
    "games": [],
    "not_games": [],
    "hysteresis": {"enter_polls": 3, "exit_seconds": 20},
    "poll_interval": 1.5,
    "autostart": False,
    # Never let agent windows take focus away from a running game.
    "focus_guard": True,
}


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

def _deep_merge(base, override):
    out = dict(base)
    for key, value in override.items():
        if value is None:
            # A null in a saved file means "unset", never "clear the default".
            continue
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        elif key in ADDITIVE_KEYS and isinstance(value, list) and isinstance(out.get(key), list):
            # Union, defaults first, so new safety entries always take effect
            # while user additions survive.
            merged = list(out[key])
            for item in value:
                if item not in merged:
                    merged.append(item)
            out[key] = merged
        else:
            out[key] = value
    return out


class Config:
    """JSON-backed settings with defaults merged in."""

    def __init__(self, data=None):
        self.data = _deep_merge(DEFAULT_CONFIG, data or {})
        self._enforce_invariants()

    def _enforce_invariants(self):
        """Keep the safety lists consistent.

        `protected` and `unpinnable` overlap only for names that are genuinely
        impossible to pin (the compositor). If a name was moved from one list to
        the other in a newer version, a stale saved copy would otherwise keep it
        in the wrong list forever, so anything that is not a shipped unpinnable
        name but is protected gets dropped from `unpinnable`.
        """
        protected = set(self.data.get("protected") or ())
        shipped = set(DEFAULT_UNPINNABLE)
        for key, gone in RETIRED.items():
            self.data[key] = [item for item in self.data[key] if item not in gone]
        self.data["unpinnable"] = [
            name for name in (self.data.get("unpinnable") or ())
            if name in shipped or name not in protected
        ]

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value

    def get(self, key, default=None):
        return self.data.get(key, default)

    def update(self, values):
        self.data = _deep_merge(self.data, values)

    def save(self) -> bool:
        """Settings that cannot be written still apply until the app closes."""
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            _atomic_write(CONFIG_PATH, json.dumps(self.data, indent=2) + "\n")
        except OSError as exc:
            print(f"CoreSplit could not save its settings: {exc}", file=sys.stderr)
            return False
        return True

    def ensure_split(self, topo):
        """Fill the CPU sets from topology if they are missing or invalid."""
        game = parse_cpulist(self.data.get("game_cpus"))
        test = parse_cpulist(self.data.get("test_cpus"))
        all_cpus = set(topo.all_cpus)
        if not game or not test or not (game | test) <= all_cpus or (game & test):
            game, test = topo.default_split()
            self.data["game_cpus"] = format_cpulist(game)
            self.data["test_cpus"] = format_cpulist(test)
            return True
        return False

    @classmethod
    def load(cls):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as handle:
                return cls(json.load(handle))
        except OSError:
            return cls()
        except (ValueError, TypeError, AttributeError):
            # Unreadable settings: start fresh, but keep what the user had.
            try:
                os.replace(CONFIG_PATH, CONFIG_PATH.with_suffix(".json.broken"))
            except OSError:
                pass
            return cls()


def _atomic_write(path: Path, text: str):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# cpu lists
# --------------------------------------------------------------------------- #

def parse_cpulist(spec) -> set[int]:
    cpus: set[int] = set()
    if not spec:
        return cpus
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start, _, end = part.partition("-")
            try:
                cpus.update(range(int(start), int(end) + 1))
            except ValueError:
                continue
        else:
            try:
                cpus.add(int(part))
            except ValueError:
                continue
    return cpus


def format_cpulist(cpus) -> str:
    ordered = sorted(set(cpus))
    chunks = []
    index = 0
    while index < len(ordered):
        end = index
        while end + 1 < len(ordered) and ordered[end + 1] == ordered[end] + 1:
            end += 1
        if end == index:
            chunks.append(str(ordered[index]))
        else:
            chunks.append(f"{ordered[index]}-{ordered[end]}")
        index = end + 1
    return ",".join(chunks)


# --------------------------------------------------------------------------- #
# topology
# --------------------------------------------------------------------------- #

def _read_text(path) -> str:
    try:
        return Path(path).read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return ""


def _parse_size(text: str) -> int:
    """"32768K" -> 32768"""
    match = re.match(r"(\d+)([KMG]?)", text)
    if not match:
        return 0
    return int(match.group(1)) * {"": 1, "K": 1, "M": 1024, "G": 1024 ** 2}[match.group(2)]


class Topology:
    """CPU layout discovered from sysfs.

    `ccds` are groups of CPUs that share a cache, best group for a game first.
    They come from L3 sharing, not from halving CPU numbers: on a 9900X that
    yields 0-5,12-17 and 6-11,18-23, which is what we actually want.
    """

    def __init__(self, all_cpus, ccds, siblings, hybrid=False):
        self.all_cpus = sorted(all_cpus)
        self.ccds = [sorted(group) for group in ccds]
        self.siblings = siblings  # cpu -> sorted sibling list
        self.hybrid = hybrid      # groups are P-cores and E-cores, not caches
        rank = {cpu: index for index, group in enumerate(self.ccds) for cpu in group}
        cores = {tuple(siblings.get(cpu, [cpu])) for cpu in self.all_cpus}
        self._cores = [list(core) for core in
                       sorted(cores, key=lambda core: (rank.get(core[0], 0), core))]

    @classmethod
    def read(cls, base="/sys/devices"):
        cpu_dir = Path(base) / "system/cpu"
        # Offline CPUs keep their directory but have no topology, so ask for the
        # online ones instead of listing what is there.
        online = parse_cpulist(_read_text(cpu_dir / "online"))
        all_cpus = sorted(online) or list(range(os.cpu_count() or 1))

        siblings = {}
        caches: dict[str, list[int]] = {}
        sizes: dict[str, int] = {}
        for cpu in all_cpus:
            node = cpu_dir / f"cpu{cpu}"
            shared = parse_cpulist(_read_text(node / "topology/thread_siblings_list")) & set(all_cpus)
            siblings[cpu] = sorted(shared) or [cpu]
            key = _read_text(node / "cache/index3/shared_cpu_list")
            caches.setdefault(key, []).append(cpu)
            sizes[key] = _parse_size(_read_text(node / "cache/index3/size"))

        # Intel hybrid parts share one L3 but have two very different kinds of
        # core. The line that matters there is performance against efficiency.
        fast = parse_cpulist(_read_text(Path(base) / "cpu_core/cpus")) & set(all_cpus)
        slow = set(all_cpus) - fast
        if fast and slow:
            return cls(all_cpus, [fast, slow], siblings, hybrid=True)

        # Biggest cache first: on an X3D chip that is the half games want.
        order = sorted(caches, key=lambda key: (-sizes[key], caches[key][0]))
        return cls(all_cpus, [caches[key] for key in order], siblings)

    def physical_cores(self):
        """Sibling groups, one entry per physical core, game-friendly first."""
        return [list(core) for core in self._cores]

    def core_count(self, cpus) -> int:
        """Number of physical cores fully or partly covered by `cpus`."""
        wanted = set(cpus)
        return sum(1 for group in self._cores if wanted.intersection(group))

    def span(self, cpus) -> int:
        """How many cache domains `cpus` reaches into."""
        wanted = set(cpus)
        return sum(1 for group in self.ccds if wanted.intersection(group))

    def split_by_core_count(self, game_cores):
        game = {cpu for core in self._cores[:game_cores] for cpu in core}
        return game, set(self.all_cpus) - game

    def split_side(self, cpus, parts):
        """Divide `cpus` into `parts` whole-physical-core blocks, so two games
        sharing one side each get their own cores instead of colliding.

        With more games than cores the blocks are reused rather than empty.
        """
        wanted = set(cpus)
        cores = [set(group) & wanted for group in self._cores if set(group) & wanted]
        if not cores:
            return [set() for _ in range(parts)]
        count = max(1, min(parts, len(cores)))
        base, extra = divmod(len(cores), count)
        blocks, index = [], 0
        for position in range(count):
            take = base + (1 if position < extra else 0)
            blocks.append(set().union(*cores[index:index + take]))
            index += take
        return [blocks[position % count] for position in range(max(1, parts))]

    def recommended_game_cores(self) -> int:
        """Physical cores the game gets out of the box.

        Whole cache domains, until it has half the chip or eight cores. That is
        one half of a two-CCD Ryzen, and two of the four small domains of a
        3900X. A chip with a single domain has no seam to split along, so there
        the game simply gets the larger share.
        """
        total = len(self._cores)
        if len(self.ccds) < 2:
            return max(1, min(total - 1, round(total * 2 / 3)))
        if self.hybrid:
            return self.core_count(self.ccds[0])
        cores = 0
        for group in self.ccds[:-1]:
            cores += self.core_count(group)
            if cores >= min(total / 2, 8):
                break
        return cores

    def default_split(self):
        return self.split_by_core_count(self.recommended_game_cores())

    def smt_split(self, cpus) -> list[int]:
        """CPUs whose SMT sibling is outside `cpus` (a warning signal)."""
        wanted = set(cpus)
        return sorted(
            cpu for cpu in wanted
            if any(sib not in wanted for sib in self.siblings.get(cpu, [cpu]))
        )


# --------------------------------------------------------------------------- #
# /proc readers
# --------------------------------------------------------------------------- #

@dataclass
class ProcInfo:
    pid: int
    comm: str
    state: str
    ppid: int
    uid: int
    starttime: int
    threads: int
    nice: int
    cgroup: str
    exe: str
    cmdline: str
    argv: tuple
    ticks: int
    affinity: frozenset
    cpu: float = 0.0


def _read_stat(pid: int):
    """Return (comm, state, ppid, utime+stime, nice, threads, starttime).

    comm can contain spaces and parentheses, so everything is parsed after the
    last ')'. Field N of /proc/pid/stat is rest[N-3].
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    left = data.find(b"(")
    right = data.rfind(b")")
    if left < 0 or right < 0:
        return None
    comm = data[left + 1:right].decode("utf-8", "replace")
    rest = data[right + 2:].split()
    if len(rest) < 20:
        return None
    try:
        return (
            comm,
            rest[0].decode(),
            int(rest[1]),
            int(rest[11]) + int(rest[12]),
            int(rest[16]),
            int(rest[17]),
            int(rest[19]),
        )
    except (ValueError, IndexError):
        return None


def _read_cgroup(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cgroup", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("0::"):
                    return line[3:].strip()
    except OSError:
        pass
    return ""


def _read_exe(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return ""


def _read_cmdline(pid: int):
    """Return (joined cmdline, argv tuple).

    argv is kept separately because game paths routinely contain spaces, and
    joining then splitting on whitespace shreds them.
    """
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            raw = handle.read(8192)
    except OSError:
        return "", ()
    parts = [chunk.decode("utf-8", "replace") for chunk in raw.split(b"\0") if chunk]
    return " ".join(parts).strip(), tuple(parts)


def _read_identity(pid: int):
    """(uid, cgroup, exe, cmdline, argv), or None when the process is gone."""
    try:
        uid = os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return None
    cmdline, argv = _read_cmdline(pid)
    return uid, _read_cgroup(pid), _read_exe(pid), cmdline, argv


def read_process(pid: int) -> ProcInfo | None:
    """Read one process. Used by the focus guard, which must answer per window."""
    stat = _read_stat(pid)
    identity = _read_identity(pid) if stat else None
    if identity is None:
        return None
    comm, state, ppid, ticks, nice, threads, start = stat
    uid, cgroup, exe, cmdline, argv = identity
    return ProcInfo(pid=pid, comm=comm, state=state, ppid=ppid, uid=uid, starttime=start,
                    threads=threads, nice=nice, cgroup=cgroup, exe=exe, cmdline=cmdline,
                    argv=argv, ticks=ticks, affinity=frozenset())


class Scanner:
    """Snapshots /proc, remembering what does not change between polls.

    Reading a process in full takes five files. Its path, arguments and unit
    are settled moments after it starts, so they are read a few times early on
    and only now and then after that.
    """

    REFRESH = 12  # scans between re-reads of the settled part

    def __init__(self):
        self._known: dict[int, tuple] = {}  # pid -> (start, comm, age, identity)
        self._ticks: dict[int, int] = {}
        self._time = 0.0

    def scan(self) -> dict[int, ProcInfo]:
        now = time.monotonic()
        elapsed = now - self._time
        procs: dict[int, ProcInfo] = {}
        known, ticks_now = {}, {}
        try:
            names = os.listdir("/proc")
        except OSError:
            return procs
        for name in names:
            if not name.isdigit():
                continue
            pid = int(name)
            stat = _read_stat(pid)
            if stat is None:
                continue
            comm, state, ppid, ticks, nice, threads, start = stat
            old = self._known.get(pid)
            age = old[2] + 1 if old and old[:2] == (start, comm) else 0
            if age < 3 or (age + pid) % self.REFRESH == 0:
                identity = _read_identity(pid)
                if identity is None:
                    continue
            else:
                identity = old[3]
            uid, cgroup, exe, cmdline, argv = identity
            known[pid] = (start, comm, age, identity)
            ticks_now[pid] = ticks
            try:
                affinity = frozenset(os.sched_getaffinity(pid))
            except OSError:
                affinity = frozenset()
            cpu = 0.0
            if old and old[0] == start and elapsed > 0.05:
                cpu = max(0.0, (ticks - self._ticks[pid]) / CLOCK_TICKS / elapsed * 100.0)
            procs[pid] = ProcInfo(
                pid=pid, comm=comm, state=state, ppid=ppid, uid=uid, starttime=start,
                threads=threads, nice=nice, cgroup=cgroup, exe=exe, cmdline=cmdline,
                argv=argv, ticks=ticks, affinity=affinity, cpu=cpu)
        self._known, self._ticks, self._time = known, ticks_now, now
        return procs


class CoreLoads:
    """How busy each CPU was since the last look, in percent."""

    def __init__(self, path="/proc/stat"):
        self._path = path
        self._last: dict[int, tuple[int, int]] = {}

    def sample(self) -> dict[int, float]:
        now, loads = {}, {}
        for line in _read_text(self._path).splitlines():
            name, _, rest = line.partition(" ")
            if not name.startswith("cpu") or not name[3:].isdigit():
                continue
            # user nice system idle iowait irq softirq steal; the guest columns
            # after these are already part of user.
            ticks = [int(part) for part in rest.split()[:8]]
            cpu, total, idle = int(name[3:]), sum(ticks), sum(ticks[3:5])
            now[cpu] = (total, idle)
            before = self._last.get(cpu)
            if before and total > before[0]:
                passed = total - before[0]
                busy = passed - (idle - before[1])
                loads[cpu] = max(0.0, min(100.0, 100.0 * busy / passed))
        self._last = now
        return loads


# --------------------------------------------------------------------------- #
# affinity
# --------------------------------------------------------------------------- #

def pin_threads(pid: int, mask, ours: set) -> bool:
    """Move the threads of `pid` onto `mask`. False when none could be moved.

    sched_setaffinity acts on one thread, so each needs touching. A thread
    that already stays inside the mask is left alone, because games place their
    own threads deliberately and that is better cache behaviour; unless it sits
    there because of an earlier mask of `ours`. The kernel may trim a mask to
    what a container allows; what it made of ours is then added to that set.
    """
    mask = frozenset(mask)
    moved = refused = 0
    for _ in range(3):  # threads can appear while we walk the list
        again = False
        for tid in prio.threads_of(pid):
            try:
                current = frozenset(os.sched_getaffinity(tid))
                if current == mask or (current <= mask and current not in ours):
                    continue
                os.sched_setaffinity(tid, mask)
                ours.add(frozenset(os.sched_getaffinity(tid)))
                moved += 1
                again = True
            except ProcessLookupError:
                continue
            except OSError:
                refused += 1
        if not again:
            break
    return moved > 0 or refused == 0


def unpin_threads(pid: int, original, ours):
    """Give the threads we narrowed their original CPUs back."""
    for _ in range(3):
        again = False
        for tid in prio.threads_of(pid):
            try:
                if frozenset(os.sched_getaffinity(tid)) in ours:
                    os.sched_setaffinity(tid, original)
                    again = True
            except OSError:
                continue
        if not again:
            return


# --------------------------------------------------------------------------- #
# what counts as background work
# --------------------------------------------------------------------------- #

# Programs whose arguments name the real program: `python3 -m pytest`, `npx jest`
_RUNNER = re.compile(
    r"^(?:python[\d.]*|bash|sh|dash|zsh|fish|npm|npx|pnpm|yarn|corepack|uv|uvx|poetry|pdm|hatch"
    r"|env|time|nice|ionice|chrt|taskset|nohup|timeout|setsid|sudo|xvfb-run|ruby|perl|php)$")


class WorkClassifier:
    """Recognises tests, builds and coding agents, and whatever they start."""

    def __init__(self, cfg):
        self._names = {name.lower() for key in ("test_patterns", "agents")
                       for name in cfg.get(key) or ()}
        self._scopes = [(scope, self._compile(scope))
                        for scope in cfg.get("agent_scopes") or () if scope]
        self._spared = {name for key in ("protected", "floating", "unpinnable")
                        for name in cfg.get(key) or ()}

    @staticmethod
    def _compile(scope: str):
        """app-code- also has to match app-code@<uuid>.service, which is what
        Plasma 6 names the same app."""
        match = re.match(r"^app-(.+?)[-@.]*$", scope)
        if not match:
            return re.compile(re.escape(scope))
        return re.compile(rf"/app-(?:flatpak-)?{re.escape(match.group(1))}(?:[-@.]|\\x2d)")

    def spares(self, proc) -> bool:
        """Desktop plumbing that is never background work."""
        return detect.name_matches(proc.comm, self._spared)

    def reason(self, proc) -> str | None:
        """Why this process, by itself, is background work."""
        for scope, pattern in self._scopes:
            if pattern.search(proc.cgroup):
                return f"cgroup {scope}"
        exe = detect.basename(proc.exe).lower()
        for name in (proc.comm.lower(), exe):
            if name and detect.name_matches(name, self._names):
                return f"process {name}"
        if _RUNNER.match(exe or proc.comm.lower()):
            for token in proc.cmdline.split()[1:7]:
                if (name := detect.basename(token).lower()) in self._names or name == "unittest":
                    return f"runs {name}"
        return None

    def classify(self, procs) -> dict[int, str]:
        """pid -> reason, including everything started by background work."""
        found = {pid: reason for pid, proc in procs.items()
                 if not self.spares(proc) and (reason := self.reason(proc))}
        children = detect.children_of(procs)
        for pid in list(found):
            stack = list(children.get(pid, ()))
            while stack:
                child = stack.pop()
                if child not in found and not self.spares(procs[child]):
                    found[child] = f"started by {procs[pid].comm}"
                    stack.extend(children.get(child, ()))
        return found


# --------------------------------------------------------------------------- #
# state
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Plan:
    """What a process should look like right now."""
    role: str                       # game | test | yield
    mask: frozenset | None = None   # None: any core
    nice: int | None = None         # None: leave it
    idle_io: bool = False


@dataclass
class Entry:
    """What a process looked like before, and what was done to it."""
    start: int
    affinity: list
    nice: int
    ioprio: int | None = None
    role: str = ""
    mask: frozenset | None = None
    set_nice: int | None = None
    idle_io: bool = False

    def to_json(self):
        data = dict(self.__dict__)
        data["mask"] = sorted(self.mask) if self.mask else None
        return data

    @classmethod
    def from_json(cls, data):
        if "orig" in data:  # written by CoreSplit 1.x
            return cls(start=int(data["start"]), affinity=[int(cpu) for cpu in data["orig"]],
                       nice=0, mask=frozenset())
        entry = cls(**data)
        entry.mask = frozenset(entry.mask) if entry.mask else None
        return entry


class EngineState:
    def __init__(self):
        self.mode = "off"
        self.game = None
        self.game_set: set[int] = set()
        self.touched: dict[int, Entry] = {}
        self.units: dict[str, str] = {}      # systemd unit -> weight it had before
        self.manual: dict[int, tuple[int, str]] = {}  # pid -> (start, role)
        self.masks: set[frozenset] = set()   # every mask handed out since `since`
        self.nices: set[int] = set()         # every nice handed out since `since`
        # Boot-relative tick of the first change. Children forked after it can
        # inherit our mask without ever being scanned, and need a sweep.
        self.since = 0
        self.logs: list[str] = []


def undo(pid: int, entry: Entry, masks):
    """Give one process back what it had. Never touches a reused pid."""
    stat = _read_stat(pid)
    if stat is None or stat[6] != entry.start:
        return
    if entry.mask is not None and entry.affinity:
        unpin_threads(pid, entry.affinity, masks | {entry.mask} if entry.mask else masks)
    if entry.set_nice is not None:
        prio.renice(pid, entry.nice, only={entry.set_nice})
    if entry.idle_io:
        prio.set_ioprio(pid, entry.ioprio or 0, only_idle=True)
    entry.mask, entry.set_nice, entry.idle_io = None, None, False


def sweep_children(all_cpus, masks, nices, since) -> int:
    """Free processes that inherited our settings but were never recorded.

    A child forked by a parked parent starts out parked. If it appeared after
    the last scan, nothing else knows about it and it would stay that way.
    """
    if not since:
        return 0
    uid, freed = os.getuid(), 0
    for _ in range(3):  # children of children, while we are looking
        found = 0
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            pid = int(name)
            stat = _read_stat(pid)
            if stat is None or stat[6] < since:
                continue
            try:
                if os.stat(f"/proc/{pid}").st_uid != uid:
                    continue
                if frozenset(os.sched_getaffinity(pid)) in masks:
                    unpin_threads(pid, all_cpus, masks)
                    found += 1
            except OSError:
                continue
            if stat[4] in nices and (stat[4] < 0 or prio.can_set_nice(pid, 0)):
                prio.renice(pid, 0, only=nices)
            if (prio.get_ioprio(pid) or 0) >> 13 == 3:
                prio.set_ioprio(pid, 0, only_idle=True)
        freed += found
        if not found:
            break
    return freed


def _boot_id() -> str:
    return _read_text("/proc/sys/kernel/random/boot_id")


def recover_from_disk() -> int:
    """Undo what an instance that died left behind. Returns processes freed."""
    restored = 0
    for path in (STATE_PATH, LEGACY_STATE_PATH):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        try:
            if payload.get("boot", _boot_id()) == _boot_id():
                restored += _recover(payload)
        except (AttributeError, TypeError, ValueError, KeyError):
            pass  # not something we wrote
        try:
            path.unlink()
        except OSError:
            pass
    return restored


def _recover(payload) -> int:
    all_cpus = Topology.read().all_cpus
    masks = {frozenset(mask) for mask in payload.get("masks") or ()}
    masks |= {frozenset(parse_cpulist(payload.get(key))) for key in ("game_cpus", "test_cpus")}
    masks -= {frozenset(), frozenset(all_cpus)}
    count = 0
    for pid, data in (payload.get("entries") or {}).items():
        entry = Entry.from_json(data)
        stat = _read_stat(int(pid))
        if stat is not None and stat[6] == entry.start:
            undo(int(pid), entry, masks)
            count += 1
    for unit, weight in (payload.get("units") or {}).items():
        prio.set_unit_weight(unit, weight)
    return count + sweep_children(all_cpus, masks, set(payload.get("nices") or ()),
                                  payload.get("since") or 0)


# --------------------------------------------------------------------------- #
# engine
# --------------------------------------------------------------------------- #

class Engine:
    """Owns all state on a single background thread.

    Callers talk to it through `request()`; results come back via callbacks so
    the Qt layer can marshal them onto the GUI thread.
    """

    SWEEP_EVERY = 4  # ticks between looks at individual threads

    def __init__(self, cfg: Config, on_snapshot=None, on_log=None, on_guard=None, topo=None):
        self.cfg = cfg
        self.topo = topo or Topology.read()
        if cfg.ensure_split(self.topo):
            cfg.save()
        self.on_snapshot = on_snapshot or (lambda snap: None)
        self.on_log = on_log or (lambda line: None)
        self.on_guard = on_guard or (lambda active: None)
        self._q: queue.Queue = queue.Queue()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = EngineState()
        self._scanner = Scanner()
        self._detector = detect.Detector(cfg)
        self._work = WorkClassifier(cfg)
        self._trees: list[tuple[int, set[int]]] = []
        self._roles: dict[int, str] = {}
        self._last_snapshot: dict | None = None
        self._auto_engaged = False
        self._guarding = False
        self._announced = False
        self._refused: dict[int, int] = {}  # pid -> start of processes we may not touch
        self._promote_streak = 0
        self._slice_sig = None
        self._ticks = 0
        self._weights: bool | None = None

    # -- public api -------------------------------------------------------- #

    @property
    def game_mask(self) -> frozenset:
        return frozenset(parse_cpulist(self.cfg["game_cpus"]))

    @property
    def test_mask(self) -> frozenset:
        return frozenset(parse_cpulist(self.cfg["test_cpus"]))

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="coresplit-engine", daemon=True)
        self._thread.start()

    def stop(self, timeout=6.0):
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    def request(self, name, **kwargs):
        self._q.put((name, kwargs))
        self._wake.set()

    def set_mode(self, mode):
        self.request("set_mode", mode=mode)

    def status(self) -> dict:
        return self._last_snapshot or self._build_snapshot({})

    # -- focus guard ------------------------------------------------------- #

    def guard_active(self) -> bool:
        """True while a game is protected from focus stealing."""
        state = self._state
        return bool(self.cfg["focus_guard"]) and state.mode != "off" and state.game is not None

    def should_block(self, pid: int) -> bool:
        """True when a window of this process must not take focus.

        Only tests, builds and agents are barred, whatever the mode: the
        browser and terminal you alt-tab to yourself keep working. The process
        and its parents are read fresh, since a stray window usually belongs to
        something that started a second ago.
        """
        if not self.guard_active() or pid <= 0 or pid == os.getpid():
            return False
        game_set, work, uid = self._state.game_set, self._work, os.getuid()
        for depth in range(24):
            proc = read_process(pid)
            if pid in game_set or proc is None or proc.uid != uid:
                return False
            if depth == 0 and work.spares(proc):
                return False
            if work.reason(proc):
                return True
            pid = proc.ppid
        return False

    def _update_guard(self):
        active = self.guard_active()
        if active != self._guarding:
            self._guarding = active
            self._call(self.on_guard, active)

    # -- thread loop ------------------------------------------------------- #

    def _run(self):
        try:
            if restored := recover_from_disk():
                self._log(f"recovered {processes(restored)} left over from a previous session")
            while not self._stop.is_set():
                started = time.monotonic()
                self._wake.clear()
                try:
                    self._drain()
                    self._tick()
                except Exception as exc:  # keep the loop alive
                    self._log(f"engine error: {exc!r}")
                interval = max(0.5, float(self.cfg["poll_interval"]))
                self._wake.wait(max(0.05, interval - (time.monotonic() - started)))
        finally:
            self._state.mode = "off"
            self._state.game = None
            self._release_all("CoreSplit stopped")
            self._update_guard()
            self._emit_snapshot({})

    def _drain(self):
        while True:
            try:
                name, kwargs = self._q.get_nowait()
            except queue.Empty:
                return
            if name == "set_mode":
                self._set_mode(kwargs["mode"])
            elif name == "reset":
                self._set_mode("off")
                self._release_all("reset")
            elif name == "manual_pin":
                for pid in kwargs["pids"]:
                    self._set_manual(pid, kwargs["role"])
            elif name == "manual_release":
                for pid in kwargs["pids"]:
                    self._release_manual(pid)
            elif name == "apply_config":
                self._detector.configure(self.cfg)
                self._work = WorkClassifier(self.cfg)
                self._slice_sig = None

    def _tick(self):
        procs = self._scanner.scan()
        state = self._state
        game = self._detector.update(procs, time.monotonic())
        if game and not state.game:
            self._on_game_start(game)
        elif not game and state.game:
            self._on_game_end()
        else:
            state.game = game
        self._apply(procs)
        self._update_guard()
        self._emit_snapshot(procs)

    # -- mode -------------------------------------------------------------- #

    def _set_mode(self, mode, auto=False):
        if mode not in MODES:
            return
        state = self._state
        if not auto and mode == "off":
            # Off is an instruction for this game, not just for this moment.
            self._auto_engaged = False
        if mode == state.mode:
            return
        state.mode = mode
        self._announced = False
        self._log(f"mode: {mode}" + (" (automatic)" if auto else ""))
        if mode == "off":
            self._release_all()

    def _on_game_start(self, game):
        self._state.game = game
        self._log(f"game detected: {game.name} (pid {game.pid}, via {game.reason})")
        # A mode that was already picked by hand stays, now and afterwards.
        if self.cfg["auto_enable"] and self._state.mode == "off":
            self._auto_engaged = True
            self._set_mode(self.cfg["auto_mode"], auto=True)

    def _on_game_end(self):
        self._log(f"game exited: {self._state.game.name}")
        self._state.game = None
        self._state.game_set = set()
        self._trees = []
        self._slice_sig = None
        if self._auto_engaged:
            self._auto_engaged = False
            self._set_mode("off", auto=True)

    # -- manual pins ------------------------------------------------------- #

    def _set_manual(self, pid, role):
        if stat := _read_stat(pid):
            self._state.manual[pid] = (stat[6], role)

    def _release_manual(self, pid):
        """Free one process and the children that inherited its cores. While a
        split is on it stays free instead of being parked again next tick."""
        state = self._state
        state.manual.pop(pid, None)
        if state.mode in ("smart", "hard"):
            self._set_manual(pid, "free")
        entry = state.touched.pop(pid, None)
        if entry is None:
            return
        undo(pid, entry, state.masks)
        parents = {int(name): stat[2] for name in os.listdir("/proc")
                   if name.isdigit() and (stat := _read_stat(int(name)))}
        children: dict[int, list[int]] = {}
        for child, parent in parents.items():
            children.setdefault(parent, []).append(child)
        for child in detect.descendants(children, pid) - {pid} - set(state.touched):
            unpin_threads(child, entry.affinity, state.masks)
        self._save_state()

    # -- deciding ---------------------------------------------------------- #

    def _find_trees(self, procs):
        """Process trees of the running games, the one being played first."""
        game = self._state.game
        if game is None:
            self._trees = []
        else:
            roots = [game.pid, *game.extra_roots]
            self._trees = list(zip(roots, detect.game_trees(procs, roots), strict=True))
            self._follow_foreground(procs)
        self._state.game_set = set().union(*(tree for _pid, tree in self._trees))

    def _follow_foreground(self, procs):
        """With several games running, promote the one being played.

        A played game burns CPU; a background one mostly idles. When another
        game out-burns the primary by a wide margin for a few polls, it takes
        over and the old primary starts yielding to it.
        """
        if len(self._trees) < 2:
            self._promote_streak = 0
            return
        load = [sum(procs[pid].cpu for pid in tree) for _root, tree in self._trees]
        rival = max(range(1, len(load)), key=load.__getitem__)
        if load[rival] <= load[0] * 3 + 20.0:
            self._promote_streak = 0
            return
        self._promote_streak += 1
        if self._promote_streak < 2:
            return
        self._promote_streak = 0
        root = self._trees[rival][0]
        self._detector.promote(root)
        self._state.game = self._detector.current()
        self._trees.insert(0, self._trees.pop(rival))
        self._log(f"{self._state.game.name} looks like the game being played; promoting it")

    def _plan(self, procs) -> dict[int, Plan]:
        """The one place that decides who goes where."""
        state, cfg = self._state, self.cfg
        mode, uid = state.mode, os.getuid()
        boost = mode == "boost"
        priority = bool(cfg["game_priority"])
        plans: dict[int, Plan] = {}

        park = Plan("test", self.test_mask, ALL_NICE if priority else None, priority)
        mine = [proc for proc in procs.values() if proc.uid == uid]
        protected, unpinnable = set(cfg["protected"]), set(cfg["unpinnable"])
        if boost and state.game is not None:
            others = Plan("yield", None, ALL_NICE, True)
            plans = {proc.pid: others for proc in mine if not self._work.spares(proc)}
        elif mode == "hard":
            for proc in mine:
                if detect.name_matches(proc.comm, protected):
                    plans[proc.pid] = Plan("game", self.game_mask)
                elif not self._work.spares(proc):
                    plans[proc.pid] = park
        elif mode == "smart":
            work = self._work.classify(procs)
            plans = {proc.pid: park for proc in mine if proc.pid in work}

        if mode != "off":
            slices = [self.game_mask] * len(self._trees)
            if len(self._trees) > 1 and not boost:
                # Several games on one side: each gets whole cores of its own,
                # so a background game cannot steal from the one being played.
                slices = [frozenset(part) for part in
                          self.topo.split_side(self.game_mask, len(self._trees))]
                self._log_slices(slices)
            for index, (_root, tree) in enumerate(self._trees):
                if index == 0:
                    nice = GAME_NICE if priority else None
                else:
                    nice = BACKGROUND_NICE if cfg["favour_foreground"] else None
                plan = Plan("game", None if boost else slices[index], nice)
                plans.update((pid, plan) for pid in tree if procs[pid].uid == uid)

        # CoreSplit itself has no business on the game's cores, but it has to
        # stay responsive, so it is moved without being slowed down.
        if mode in ("smart", "hard"):
            plans[os.getpid()] = Plan("test", self.test_mask)
        else:
            plans.pop(os.getpid(), None)

        for proc in mine:
            if detect.name_matches(proc.comm, unpinnable):
                plans.pop(proc.pid, None)
        for pid, (start, role) in list(state.manual.items()):
            if pid not in procs or procs[pid].starttime != start:
                del state.manual[pid]
            elif role == "free":
                plans.pop(pid, None)
            else:
                plans[pid] = Plan("game", self.game_mask) if role == "game" else park
        return {pid: plan for pid, plan in plans.items() if pid in procs}

    # -- doing ------------------------------------------------------------- #

    def _apply(self, procs):
        self._find_trees(procs)
        plans = self._plan(procs)
        state = self._state
        self._ticks += 1
        sweep = self._ticks % self.SWEEP_EVERY == 0

        for pid in [pid for pid, start in self._refused.items()
                    if pid not in procs or procs[pid].starttime != start]:
            del self._refused[pid]
        fresh = []
        for pid in [pid for pid in plans if pid in self._refused]:
            del plans[pid]
        for pid in plans:
            entry = state.touched.get(pid)
            if entry is None or entry.start != procs[pid].starttime:
                fresh.append(pid)
        gone = [pid for pid in state.touched if pid not in plans]

        if fresh:
            if not state.since:
                state.since = _boot_ticks()
            for pid in fresh:
                state.touched[pid] = self._remember(procs[pid])
            state.masks |= {plan.mask for plan in plans.values() if plan.mask}
            self._save_state()  # on disk before anything is touched

        slowed, known_masks = True, len(state.masks)
        for pid, plan in plans.items():
            slowed &= self._enforce(procs[pid], state.touched[pid], plan, sweep)
        for pid in gone:
            undo(pid, state.touched.pop(pid), state.masks)
        self._apply_units(procs, plans, needed=not slowed)
        self._roles = {pid: plan.role for pid, plan in plans.items()}

        if fresh:
            self._announce(plans)
        if fresh or gone or len(state.masks) != known_masks:
            if not state.touched and not state.units:
                self._release_all()
            else:
                self._save_state()

    def _remember(self, proc) -> Entry:
        """Record a process as it was before CoreSplit.

        One that started after we did may have inherited our settings from its
        parent; what it should go back to is what the parent had.
        """
        state = self._state
        entry = Entry(start=proc.starttime, affinity=sorted(proc.affinity),
                      nice=proc.nice, ioprio=prio.get_ioprio(proc.pid))
        if state.since and proc.starttime >= state.since:
            parent = state.touched.get(proc.ppid)
            if proc.affinity in state.masks:
                entry.affinity = list(parent.affinity) if parent else list(self.topo.all_cpus)
                entry.mask = proc.affinity
            if proc.nice in state.nices:
                entry.nice = parent.nice if parent else 0
                entry.set_nice = proc.nice
            if (entry.ioprio or 0) >> 13 == 3:
                entry.ioprio = parent.ioprio if parent else 0
                entry.idle_io = True
        return entry

    def _enforce(self, proc, entry, plan, sweep) -> bool:
        """Bring one process in line with its plan. False when it should yield
        but its nice could not be handed back afterwards, so was left alone."""
        pid, state = proc.pid, self._state
        entry.role = plan.role

        if plan.mask is None:
            if entry.mask is not None:
                unpin_threads(pid, entry.affinity, state.masks)
                entry.mask = None
        elif entry.mask != plan.mask or sweep or not proc.affinity <= plan.mask:
            state.masks.add(plan.mask)
            if not pin_threads(pid, plan.mask, state.masks):
                # Most failures are a process that exited since the scan.
                if _read_stat(pid) is not None:
                    self._refused[pid] = proc.starttime
                    self._log(f"cannot pin {proc.comm} (pid {pid}); leaving it alone")
                return True
            entry.mask = plan.mask

        if plan.idle_io != entry.idle_io:
            if plan.idle_io:
                prio.set_ioprio(pid, prio.IOPRIO_IDLE)
            else:
                prio.set_ioprio(pid, entry.ioprio or 0, only_idle=True)
            entry.idle_io = plan.idle_io

        want = plan.nice
        if want is not None and want > 0 and entry.nice >= want:
            want = None  # already nicer than asked
        if want == entry.set_nice:
            return True
        if want is not None and not prio.can_set_nice(pid, min(want, entry.nice)):
            if entry.set_nice is not None:
                prio.renice(pid, entry.nice, only={entry.set_nice})
                entry.set_nice = None
            return want < 0  # failing to raise the game is not a problem
        now = {entry.nice if entry.set_nice is None else entry.set_nice}
        prio.renice(pid, entry.nice if want is None else want, only=now)
        entry.set_nice = want
        if want is not None:
            state.nices.add(want)
        return True

    def _apply_units(self, procs, plans, needed):
        """Boost without nice: weigh whole apps against the game's instead."""
        state = self._state
        wanted: set[str] = set()
        if needed and state.mode == "boost" and self._trees:
            if self._weights is None:
                self._weights = prio.unit_weights_available()
            if self._weights:
                units = {pid: prio.app_unit(procs[pid].cgroup) for pid in plans}
                games = {unit for pid, unit in units.items() if plans[pid].role == "game"}
                wanted = set(units.values()) - games - {""}
        for unit in [unit for unit in state.units if unit not in wanted]:
            prio.set_unit_weight(unit, state.units.pop(unit))
            self._save_state()
        for unit in wanted - set(state.units):
            before = prio.get_unit_weight(unit)
            if before is None:
                continue
            state.units[unit] = before
            self._save_state()
            prio.set_unit_weight(unit, prio.YIELD_WEIGHT)

    def _release_all(self, reason=""):
        state = self._state
        count = len(state.touched)
        for pid, entry in state.touched.items():
            undo(pid, entry, state.masks)
        for unit, weight in state.units.items():
            prio.set_unit_weight(unit, weight)
        count += sweep_children(self.topo.all_cpus, state.masks, state.nices, state.since)
        had = bool(count or state.units)
        state.touched.clear()
        state.units.clear()
        state.manual.clear()
        state.masks.clear()
        state.nices.clear()
        state.since = 0
        self._roles = {}
        self._refused.clear()
        try:
            STATE_PATH.unlink()
        except OSError:
            pass
        if had:
            self._log(f"put {processes(count)} back to normal" + (f" ({reason})" if reason else ""))

    # -- persistence ------------------------------------------------------- #

    def _save_state(self):
        state = self._state
        payload = {
            "version": 2,
            "boot": _boot_id(),
            "since": state.since,
            "masks": [sorted(mask) for mask in state.masks],
            "nices": sorted(state.nices),
            "units": state.units,
            "entries": {pid: entry.to_json() for pid, entry in state.touched.items()},
        }
        try:
            STATE_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _atomic_write(STATE_PATH, json.dumps(payload))
        except OSError as exc:
            self._log(f"could not save state: {exc}")

    # -- output ------------------------------------------------------------ #

    def _log(self, line):
        text = f"[{time.strftime('%H:%M:%S')}] {line}"
        self._state.logs.append(text)
        del self._state.logs[:-400]
        self._call(self.on_log, text)

    @staticmethod
    def _call(callback, value):
        try:
            callback(value)
        except Exception:  # a broken listener must not stop the engine
            pass

    def _announce(self, plans):
        """One line when a mode engages, not one per process and poll."""
        if self._announced or self._state.mode == "off":
            return
        roles = [plan.role for plan in plans.values()]
        if self._state.mode == "boost":
            if not self._trees:
                return
            how = "lowest priority"
            if any(e.role == "yield" and e.set_nice is None and e.nice < ALL_NICE
                   for e in self._state.touched.values()):
                how = ("reduced app weight" if self._state.units
                       else "idle disk priority only; see README, \"Priorities\"")
            self._log(f"boost: {processes(roles.count('yield'))} yielding to the game ({how})")
        else:
            self._log(f"split: {processes(roles.count('game'))} on {self.cfg['game_cpus']}, "
                      f"{roles.count('test')} on {self.cfg['test_cpus']}")
        self._announced = True

    def _log_slices(self, slices):
        """One line when the per-game core layout changes, not every tick."""
        signature = tuple((root, slices[i]) for i, (root, _tree) in enumerate(self._trees))
        if signature == self._slice_sig:
            return
        self._slice_sig = signature
        names = self._detector.names()
        parts = [f"{names.get(root, root)} ({'background' if index else 'foreground'}) "
                 f"-> {format_cpulist(slices[index])}"
                 for index, (root, _tree) in enumerate(self._trees)]
        self._log(f"{len(parts)} games share the game side: " + "; ".join(parts))

    def _build_snapshot(self, procs):
        state, uid = self._state, os.getuid()
        counts = {"game": 0, "test": 0, "yield": 0, "other": 0, "pinned": 0}
        counts["pinned"] = sum(entry.mask is not None for entry in state.touched.values())
        rows = []
        for pid, proc in procs.items():
            role = self._roles.get(pid, "other")
            counts[role] += 1
            rows.append({
                "pid": pid,
                "name": proc.comm,
                "cpu": round(proc.cpu, 1),
                "role": role,
                "affinity": format_cpulist(proc.affinity) if proc.affinity else "?",
                "scope": _short_scope(proc.cgroup),
                "threads": proc.threads,
                "own": proc.uid == uid,
                "key": detect.program_key(proc),
            })
        game = state.game
        return {
            "mode": state.mode,
            "auto": bool(self.cfg["auto_enable"]),
            "auto_mode": self.cfg["auto_mode"],
            "game": None if game is None else {
                "pid": game.pid, "name": game.name, "reason": game.reason,
            },
            "games": self._game_names(),
            "game_cpus": self.cfg["game_cpus"],
            "test_cpus": self.cfg["test_cpus"],
            "all_cpus": format_cpulist(self.topo.all_cpus),
            "guard": self._guarding,
            "counts": counts,
            "procs": rows,
            "logs": list(state.logs[-200:]),
        }

    def _game_names(self):
        """Display names of every running game, the played one first."""
        game = self._state.game
        if game is None:
            return []
        known = self._detector.names()
        names = [game.name, *(known.get(pid) for pid in game.extra_roots)]
        return list(dict.fromkeys(name for name in names if name))

    def _emit_snapshot(self, procs):
        self._last_snapshot = self._build_snapshot(procs)
        self._call(self.on_snapshot, self._last_snapshot)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def processes(count: int) -> str:
    return "1 process" if count == 1 else f"{count} processes"


def _boot_ticks() -> int:
    """Current boot-relative tick count, in the same units as /proc stat field 22."""
    try:
        return int(float(_read_text("/proc/uptime").split()[0]) * CLOCK_TICKS)
    except (ValueError, IndexError):
        return 0


def _short_scope(cgroup: str) -> str:
    parts = [part for part in cgroup.split("/") if part]
    for part in reversed(parts):
        if part.endswith((".scope", ".service")):
            return part
    return parts[-1] if parts else ""


_WRAPPER_MARK = "# Generated by CoreSplit"


def testcpus_script(cfg: Config, topo: Topology) -> str:
    cpus = cfg["test_cpus"]
    jobs = len(parse_cpulist(cpus)) or 1
    return f"""#!/usr/bin/env bash
{_WRAPPER_MARK}: run CPU-heavy work on the background cores at low priority.
export CARGO_BUILD_JOBS="${{CARGO_BUILD_JOBS:-{jobs}}}"
export RAYON_NUM_THREADS="${{RAYON_NUM_THREADS:-{jobs}}}"
export GOMAXPROCS="${{GOMAXPROCS:-{jobs}}}"
export MAKEFLAGS="${{MAKEFLAGS:--j{jobs}}}"
if [ $# -eq 0 ]; then echo "usage: testcpus <command> [args...]" >&2; exit 2; fi
exec taskset -c {cpus} ionice -c 3 nice -n 19 "$@"
"""


def testcpus_path() -> Path:
    return HOME / ".local/bin/testcpus"


def write_testcpus(cfg: Config, topo: Topology, only_existing=False) -> bool:
    """Write the wrapper; with `only_existing`, just refresh one of ours."""
    path = testcpus_path()
    if only_existing:
        try:
            if _WRAPPER_MARK not in path.read_text(encoding="utf-8"):
                return False
        except (OSError, UnicodeDecodeError):
            return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(testcpus_script(cfg, topo), encoding="utf-8")
    path.chmod(0o755)
    return True


def steam_launch_option(cfg: Config) -> str:
    # A launch option naming a program that is not there stops the game from
    # starting at all.
    gamemode = "gamemoderun " if shutil.which("gamemoderun") else ""
    return f"taskset -c {cfg['game_cpus']} {gamemode}%command%"


def run_test_load(cfg: Config, topo: Topology, seconds: float = 10) -> int:
    """Keep every background core busy for a moment. Blocking."""
    cpus = parse_cpulist(cfg["test_cpus"])
    procs = []
    try:
        for _ in range(topo.core_count(cpus) or 1):
            proc = subprocess.Popen(["sh", "-c", "while :; do :; done"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            procs.append(proc)
            os.sched_setaffinity(proc.pid, cpus)
        time.sleep(seconds)
    finally:
        for proc in procs:
            proc.kill()
        for proc in procs:
            proc.wait()
    return len(procs)
