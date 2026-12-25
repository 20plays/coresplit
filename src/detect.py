#!/usr/bin/env python3
"""Game detection for CoreSplit.

Independent signals, each able to raise a game on its own:

  1. Steam launch    - Steam starts every game under `reaper SteamLaunch AppId=N`
  2. your own list   - programs marked as games on the Processes page
  3. GameMode        - games registered with gamemoded over D-Bus
  4. install paths   - programs running out of steamapps/common, Heroic, wine
  5. emulators and Minecraft, by name
  6. launcher scope  - what Lutris, Heroic or Bottles start in their systemd unit

Detection tolerates noise on purpose: Proton spawns and reaps helpers
constantly, so entering gaming needs several consecutive polls and leaving needs
a quiet period. Without that the mode would flap during loading screens.

This module never imports engine.py; it works on any object exposing
pid/comm/ppid/exe/argv/cmdline/cgroup.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

HOME = Path.home()

STEAM_CLIENT_ROOTS = [
    HOME / ".local/share/Steam",
    HOME / ".steam/steam",
    HOME / ".steam/root",
    HOME / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
]

# Units that Lutris, Heroic and Bottles run in: app-lutris-123.scope,
# app-net.lutris.Lutris@<uuid>.service, app-flatpak-com.usebottles.bottles-1.scope
_LAUNCHER_UNIT = re.compile(
    r"/app-(?:flatpak-)?(?:net\.lutris\.Lutris|lutris|com\.heroicgameslauncher\.hgl|heroic"
    r"|com\.usebottles\.bottles|bottles)(?:[-@.]|\\x2d)[^/]*", re.IGNORECASE)

# Launchers, their plumbing and their downloaders. Never a game, even though
# they sit in the same place as one.
CLIENT_NAMES = {
    "steam", "steam.sh", "steamwebhelper", "steam-runtime-launch-client",
    "steam-runtime-launcher-service", "steam-runtime-system-info",
    "steamerrorreporter", "gameoverlayui", "fossilize_replay",
    "gldriverquery", "vulkandriverquery", "vulkaninfo",
    "reaper", "srt-logger", "srt-bwrap", "pv-bwrap", "pv-adverb", "bwrap",
    "pressure-vessel-shim", "pressure-vessel-wrap", "xdg-dbus-proxy",
    "lutris", "heroic", "bottles", "bottles-cli", "electron",
    "legendary", "gogdl", "nile", "comet", "aria2c",
    "gamemoderun", "gamemoded", "steamtinkerlaunch", "protonfixes",
    "wineserver", "winetricks", "protontricks", "cabextract",
    "crashpad_handler", "chrome_crashpad_handler",
}

# Programs that take the game as an argument, so their arguments say what runs.
WRAPPER_NAMES = {
    "gamescope", "gamescope-wl", "mangohud", "gamemoderun", "umu-run", "proton",
    "wine", "wine64", "wine-preloader", "wine64-preloader", "taskset", "nice", "env",
}

INTERPRETER = re.compile(r"^(?:python[\d.]*|bash|sh|dash|zsh|fish|ksh|perl|busybox)$")

# steamapps/common also holds runtimes and tools. "Proton 9.0 (Beta)" is one,
# a title that merely starts with the same letters is not.
_RUNTIME_DIR = re.compile(
    r"^(?:proton(?:$| -| \d| hotfix| experimental| next| battleye| easyanticheat)"
    r"|steamlinuxruntime|steam linux runtime|steamworks|steamvr$)", re.IGNORECASE)

# Launcher tooling and windows' own files, wherever they are installed.
_TOOL_PATH = re.compile(
    r"/compatibilitytools\.d/|/heroic/tools/|/lutris/(?:runners|runtime)/"
    r"|/drive_c/windows/|^[a-z]:/windows/", re.IGNORECASE)

_TITLE_DIR = re.compile(r"/steamapps/common/([^/]+)", re.IGNORECASE)
_APP_ID = re.compile(r"^AppId=(\d+)$")

_MINECRAFT = ("net.minecraft.client", "org.prismlauncher.EntryPoint", "org.multimc.EntryPoint",
              "net.fabricmc.loader", "cpw.mods.bootstraplauncher", "cpw.mods.modlauncher",
              "net.minecraft.launchwrapper", "com.moonsworth.lunar")

# Folder names that say nothing about which game an .exe belongs to.
_DULL_FOLDERS = {"", "drive_c", "bin", "binaries", "win64", "win32", "x64", "x86", "game"}

REASON_PRIORITY = {
    "Steam": 0,
    "your games list": 1,
    "GameMode": 2,
    "install path": 3,
    "emulator": 3,
    "Minecraft": 3,
    "launcher": 4,
}


class GameInfo:
    __slots__ = ("pid", "name", "exe", "reason", "extra_roots")

    def __init__(self, pid, name, exe, reason, extra_roots=()):
        self.pid = pid
        self.name = name
        self.exe = exe
        self.reason = reason
        self.extra_roots = tuple(extra_roots)

    def __repr__(self):
        return f"GameInfo(pid={self.pid}, name={self.name!r}, reason={self.reason!r})"


# --------------------------------------------------------------------------- #
# what is this process
# --------------------------------------------------------------------------- #

def basename(path: str) -> str:
    return (path or "").removesuffix(" (deleted)").replace("\\", "/").rsplit("/", 1)[-1]


def name_matches(comm: str, names) -> bool:
    """Match against names, allowing for /proc cutting comm to 15 characters."""
    return comm in names or (len(comm) == 15 and any(name[:15] == comm for name in names))


def _names(proc) -> tuple[str, str]:
    """Both names a process goes by. Scripts keep their own name only in comm:
    Lutris is `lutris` there while its exe is python3."""
    return proc.comm.lower(), basename(proc.exe).lower()


def _is_named(proc, names) -> bool:
    return any(name and name_matches(name, names) for name in _names(proc))


def _is_client(proc) -> bool:
    if _is_named(proc, CLIENT_NAMES):
        return True
    for root in STEAM_CLIENT_ROOTS:
        prefix = f"{root}/"
        if proc.exe.startswith(prefix):
            inner = proc.exe[len(prefix):]
            return not inner.startswith(("steamapps/", "compatibilitytools.d/"))
    return False


def _is_interpreter(proc) -> bool:
    return bool(INTERPRETER.match(basename(proc.exe).lower() or proc.comm.lower()))


def program_paths(proc) -> list[str]:
    """Paths of what this process *is*, not of what it was merely told about.

    `rg foo steamapps/common/X` mentions a game folder without being a game, so
    arguments only count for programs whose job is to run their arguments. Wine
    re-execs everything through its preloader, which leaves the real program in
    argv[0] as a Windows path.
    """
    argv = proc.argv
    paths = [proc.exe]
    if argv:
        paths.append(argv[0])
        wraps = _is_named(proc, WRAPPER_NAMES)
        if not wraps and _is_interpreter(proc):
            # Proton and umu are python scripts.
            wraps = any(basename(arg) in ("proton", "umu-run", "umu_run.py") for arg in argv[1:3])
        if wraps:
            paths.extend(argv[1:])
    return [path.replace("\\", "/") for path in paths if path]


def _title(path: str) -> str:
    """Install folder name for a path inside a Steam library, "" otherwise."""
    match = _TITLE_DIR.search(path)
    return match.group(1) if match and not _RUNTIME_DIR.match(match.group(1)) else ""


def _is_tool_path(path: str) -> bool:
    return bool(_TOOL_PATH.search(path) or (_TITLE_DIR.search(path) and not _title(path)))


def _name_from(paths) -> str:
    """Best display name among program paths, "" when none stands out."""
    for path in paths:
        if title := _title(path):
            return title
    for path in paths:
        if not path.lower().endswith(".exe") or _is_tool_path(path):
            continue
        folders = path.split("/")[:-1]
        for folder in reversed(folders):
            if folder.lower() not in _DULL_FOLDERS and not folder.endswith(":"):
                return folder
        return path.rsplit("/", 1)[-1]
    return ""


def program_key(proc) -> str:
    """How a program is remembered on the user's own games list."""
    for path in program_paths(proc):
        if path.lower().endswith(".exe"):
            return basename(path)
    return proc.exe if proc.exe and not _is_interpreter(proc) else proc.comm


# --------------------------------------------------------------------------- #
# process trees
# --------------------------------------------------------------------------- #

def children_of(procs) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for proc in procs.values():
        children.setdefault(proc.ppid, []).append(proc.pid)
    return children


def descendants(children, root) -> set[int]:
    """`root` and everything below it."""
    seen: set[int] = set()
    stack = [root]
    while stack:
        pid = stack.pop()
        if pid not in seen:
            seen.add(pid)
            stack.extend(children.get(pid, ()))
    return seen


def _launcher_unit(proc) -> str:
    match = _LAUNCHER_UNIT.search(proc.cgroup)
    return match.group(0) if match else ""


def _install_dir(path: str) -> str:
    """The game's own folder, without the drive or library in front of it: wine
    maps S:\\ and friends, so the same folder shows up under several roots."""
    if title := _title(path):
        return f"/steamapps/common/{title}/".lower()
    return ""


def game_trees(procs, roots) -> list[set[int]]:
    """The processes belonging to each root, without overlaps.

    A game's own process tree comes first. Wine likes to detach helpers from
    it, so a process that nobody claimed also joins the game whose folder it
    runs from, or the only game inside its launcher's unit.
    """
    children = children_of(procs)
    trees = []
    claimed: set[int] = set()
    for root in roots:
        tree = (descendants(children, root) if root in procs else set()) - claimed
        claimed |= tree
        trees.append(tree)

    folders: dict[str, set] = {}
    units: dict[str, list] = {}
    for root, tree in zip(roots, trees, strict=True):
        proc = procs.get(root)
        if proc is None:
            continue
        for path in program_paths(proc):
            if folder := _install_dir(path):
                folders.setdefault(folder, tree)
        if unit := _launcher_unit(proc):
            units.setdefault(unit, []).append(tree)
    if folders or units:
        for proc in procs.values():
            if proc.pid in claimed:
                continue
            tree = next((folders[folder] for path in program_paths(proc)
                         if (folder := _install_dir(path)) in folders), None)
            if tree is None and units:
                candidates = units.get(_launcher_unit(proc), ())
                if len(candidates) == 1 and (
                        proc.comm == "wineserver" or not (_is_client(proc) or _is_interpreter(proc))):
                    tree = candidates[0]
            if tree is not None:
                tree.add(proc.pid)
                claimed.add(proc.pid)
    return trees


# --------------------------------------------------------------------------- #
# detector
# --------------------------------------------------------------------------- #

class Detector:
    def __init__(self, cfg):
        self._candidate = None
        self._candidate_polls = 0
        self._last_seen = 0.0
        self._current = None
        self._roots: list = []
        self._names: dict[int, str] = {}
        self._gamemode: set[int] = set()
        self.configure(cfg)

    def configure(self, cfg):
        """Take new settings without forgetting the game that is running."""
        self.cfg = cfg
        settings = cfg.get("detection") or {}
        self.use_gamemode = settings.get("gamemode", True)
        self.use_paths = settings.get("paths", True)
        self.use_launcher = settings.get("launcher", True)
        hysteresis = cfg.get("hysteresis") or {}
        self.enter_polls = max(1, int(hysteresis.get("enter_polls", 3)))
        self.exit_seconds = float(hysteresis.get("exit_seconds", 20))
        self._emulators = {name.lower() for name in cfg.get("emulators") or ()}
        self._markers = [marker for marker in cfg.get("game_path_markers") or () if marker]
        self._own_games = {game.lower() for game in cfg.get("games") or ()}
        self._not_games = {name.lower() for name in cfg.get("not_games") or ()}

    # -- public ------------------------------------------------------------ #

    def names(self) -> dict:
        """Display names of the game roots seen on the last update()."""
        return dict(self._names)

    def current(self):
        """The primary game, if one is confirmed."""
        return self._current

    def promote(self, pid):
        """Make `pid` the primary game; the others stay along as extras."""
        for info in self._roots:
            if info.pid == pid:
                self._current = info
                self._refresh_extra_roots()
                return

    def scan(self, procs) -> list[GameInfo]:
        """Everything that looks like a game right now, best match first."""
        self._gamemode = self._gamemode_pids(procs) if self.use_gamemode else set()
        return self._find(procs)

    def update(self, procs, now):
        found = self.scan(procs)

        if not found:
            self._candidate = None
            self._candidate_polls = 0
            if self._current is not None:
                dismissed = self._current.name.lower() in self._not_games
                if dismissed or now - self._last_seen >= self.exit_seconds:
                    self._current = None
            return self._current

        self._last_seen = now
        self._roots = found
        self._names = {info.pid: info.name for info in found}

        if self._current is None:
            if self._candidate is not None and self._candidate.pid == found[0].pid:
                self._candidate_polls += 1
            else:
                self._candidate_polls = 1
            self._candidate = found[0]
            if self._candidate_polls >= self.enter_polls:
                self._current = self._candidate
                self._refresh_extra_roots()
            return self._current

        # A confirmed game keeps its role even when the ordering flips; every
        # other root rides along as an extra. When the primary exits while
        # another game still runs, the role hands over without a round trip.
        by_pid = {info.pid: info for info in found}
        self._current = by_pid.get(self._current.pid, found[0])
        self._refresh_extra_roots()
        return self._current

    def _refresh_extra_roots(self):
        self._current.extra_roots = tuple(
            info.pid for info in self._roots if info.pid != self._current.pid)

    # -- signals ----------------------------------------------------------- #

    def _find(self, procs) -> list[GameInfo]:
        children = children_of(procs)
        roots = []
        claimed: set[int] = set()
        for proc in procs.values():
            if self._is_steam_launch(proc):
                tree = descendants(children, proc.pid)
                claimed |= tree
                roots.append(GameInfo(proc.pid, self._tree_name(proc, procs, children),
                                      proc.exe, "Steam"))

        matches = {}
        for proc in procs.values():
            if proc.pid not in claimed and (reason := self._match(proc)):
                matches[proc.pid] = reason
        for pid, reason in matches.items():
            # A match below another match is part of the same game.
            parent, depth = procs[pid].ppid, 0
            while parent in procs and parent not in matches and depth < 32:
                parent, depth = procs[parent].ppid, depth + 1
            if parent not in matches:
                name = "Minecraft" if reason == "Minecraft" else self._tree_name(
                    procs[pid], procs, children)
                roots.append(GameInfo(pid, name, procs[pid].exe, reason))

        roots = [info for info in roots if info.name.lower() not in self._not_games]
        roots.sort(key=lambda info: (REASON_PRIORITY[info.reason], info.pid))

        # Wine re-parents a game away from its launcher, so one game can surface
        # as several roots. Same title, or a loose launcher match next to a
        # better one in the same unit: one game.
        unique, seen_names, seen_units = [], set(), set()
        for info in roots:
            unit = _launcher_unit(procs[info.pid])
            if info.name.lower() in seen_names or (info.reason == "launcher" and unit in seen_units):
                continue
            seen_names.add(info.name.lower())
            if unit:
                seen_units.add(unit)
            unique.append(info)
        return unique

    @staticmethod
    def _is_steam_launch(proc) -> bool:
        argv = proc.argv
        if proc.comm != "reaper" or "SteamLaunch" not in argv[:3]:
            return False
        if any("iscriptevaluator" in arg for arg in argv):
            return False  # Steam's first-run installer, not the game
        app = next((match for arg in argv[:6] if (match := _APP_ID.match(arg))), None)
        return app is not None and app.group(1) != "0"

    def _match(self, proc) -> str | None:
        """Why this process is a game, or None."""
        paths = program_paths(proc)
        if self._own_games:
            keys = {proc.exe.lower(), proc.comm.lower(), *(basename(p).lower() for p in paths)}
            if keys & self._own_games:
                return "your games list"
        if _is_client(proc):
            return None
        if proc.pid in self._gamemode:
            return "GameMode"
        if self.use_paths:
            for path in paths:
                if not _is_tool_path(path) and any(m in f"{path}/" for m in self._markers):
                    return "install path"
            if _is_named(proc, self._emulators):
                return "emulator"
            if "java" in _names(proc) and any(m in proc.cmdline for m in _MINECRAFT):
                return "Minecraft"
        if self.use_launcher and _launcher_unit(proc) and not _is_interpreter(proc):
            # Wine's own services live in C:\windows and come along with the game.
            if not any(_is_tool_path(path) for path in paths[1:2]):
                return "launcher"
        return None

    @staticmethod
    def _tree_name(proc, procs, children) -> str:
        """Name the game, not the wrapper it was started through."""
        if name := _name_from([path.replace("\\", "/") for path in (proc.exe, *proc.argv)]
                              if proc.comm == "reaper" else program_paths(proc)):
            return name
        if not (_is_client(proc) or _is_interpreter(proc) or _is_named(proc, WRAPPER_NAMES)):
            return basename(proc.exe) or proc.comm
        for pid in sorted(descendants(children, proc.pid)):
            child = procs[pid]
            if _is_client(child) or _is_interpreter(child):
                continue
            if name := _name_from(program_paths(child)):
                return name
            if not _is_named(child, WRAPPER_NAMES):
                return basename(child.exe) or child.comm
        return basename(proc.exe) or proc.comm

    # -- external queries -------------------------------------------------- #

    @staticmethod
    def _gamemode_pids(procs) -> set[int]:
        """PIDs registered with gamemoded.

        Asked only while the daemon runs: the call would otherwise start it, and
        spawn a process every poll for nothing.
        """
        uid = os.getuid()
        if not any(proc.comm == "gamemoded" and proc.uid == uid for proc in procs.values()):
            return set()
        try:
            result = subprocess.run(
                ["gdbus", "call", "--session", "--timeout", "1",
                 "--dest", "com.feralinteractive.GameMode",
                 "--object-path", "/com/feralinteractive/GameMode",
                 "--method", "com.feralinteractive.GameMode.ListGames"],
                capture_output=True, text=True, timeout=1.5,
            )
        except (OSError, subprocess.SubprocessError):
            return set()
        return parse_gamemode_games(result.stdout) if result.returncode == 0 else set()


def parse_gamemode_games(text: str) -> set[int]:
    """([(14043, objectpath '/com/.../Games/14043'), (15, ...)],) -> {14043, 15}"""
    return {int(pid) for pid in re.findall(r"\((\d+), (?:objectpath )?'", text)}
