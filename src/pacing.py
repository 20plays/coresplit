"""Frame pacing: AI uses the graphics card only while a game is not drawing.

The work happens in a small Vulkan layer (pace/coresplit_pace.c) loaded into
both programs. This module builds it, starts AI programs with it, and reads
the numbers both sides leave in a shared file.
"""

from __future__ import annotations

import json
import mmap
import os
import shutil
import statistics
import struct
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIBRARY = "libcoresplit_pace.so"
LAYER = "VK_LAYER_CORESPLIT_pace"
STEAM_OPTION = "CORESPLIT_PACE=1 %command%"

# The layout in pace/coresplit_pace.c; tests check that the two agree.
VERSION = 1
SLOTS = 4
FRAME_RING = 8192
_HEAD = struct.Struct("=II")
_AI = struct.Struct("=10QII16s")
_GAME = struct.Struct("=7QII16s")
AI_SIZE = _AI.size
GAME_SIZE = _GAME.size + 4 * FRAME_RING
FILE_SIZE = _HEAD.size + SLOTS * (AI_SIZE + GAME_SIZE)

GAME_STALE = 250_000_000


def shared_path() -> Path:
    return Path(os.environ.get("CORESPLIT_PACE_FILE") or f"/dev/shm/coresplit-pace-{VERSION}-{os.getuid()}")


def manifest_path() -> Path:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return data / "vulkan/implicit_layer.d/coresplit_pace.json"


def manifest(library: Path) -> str:
    return json.dumps({
        "file_format_version": "1.2.0",
        "layer": {
            "name": LAYER,
            "type": "GLOBAL",
            "library_path": str(library),
            "api_version": "1.4.0",
            "implementation_version": str(VERSION),
            "description": "CoreSplit frame pacing: AI waits for the game's frames",
            "functions": {"vkNegotiateLoaderLayerInterfaceVersion": "vkNegotiateLoaderLayerInterfaceVersion"},
            "enable_environment": {"CORESPLIT_PACE": "1"},
            "disable_environment": {"CORESPLIT_PACE_DISABLE": "1"},
        },
    }, indent=2) + "\n"


# --------------------------------------------------------------------------- #
# setting up
# --------------------------------------------------------------------------- #

class PaceError(Exception):
    """Something the user has to sort out; the text says what."""


def build(target: Path) -> Path:
    """Compile the layer. It is not shipped ready-made: it has to match the system's C library."""
    compiler = next(filter(None, map(shutil.which, ("cc", "gcc", "clang"))), None)
    if not compiler:
        raise PaceError("Frame pacing needs a C compiler, such as gcc.")
    target.parent.mkdir(parents=True, exist_ok=True)
    # A running game may have the old file open, so replace it instead of writing into it.
    fresh = target.with_suffix(f".{os.getpid()}")
    result = subprocess.run(
        [compiler, "-std=c11", "-O2", "-fPIC", "-shared", "-fvisibility=hidden", "-o", str(fresh),
         str(HERE / "pace/coresplit_pace.c"), "-lpthread"],
        capture_output=True, text=True)
    if result.returncode:
        fresh.unlink(missing_ok=True)
        if "vulkan/" in result.stderr and "No such file" in result.stderr:
            raise PaceError("Frame pacing needs the Vulkan headers. Install them with one of:\n"
                            "  Arch, CachyOS    sudo pacman -S vulkan-headers\n"
                            "  Fedora           sudo dnf install vulkan-headers\n"
                            "  Debian, Ubuntu   sudo apt install libvulkan-dev")
        raise PaceError(f"The pacing layer did not compile:\n{result.stderr.strip()}")
    fresh.replace(target)
    return target


def set_up() -> Path:
    library = build(HERE / LIBRARY)
    path = manifest_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(manifest(library), encoding="utf-8")
    return library


def remove():
    manifest_path().unlink(missing_ok=True)
    (HERE / LIBRARY).unlink(missing_ok=True)
    shared_path().unlink(missing_ok=True)


def is_set_up() -> bool:
    return manifest_path().is_file() and (HERE / LIBRARY).is_file()


def ai_environment(environ) -> dict:
    env = dict(environ, CORESPLIT_PACE="1", CORESPLIT_PACE_ROLE="ai")
    # llama.cpp sends up to 100 operations at a time, too much for one gap.
    env.setdefault("GGML_VK_MAX_NODES_PER_SUBMIT", "8")
    return env


# --------------------------------------------------------------------------- #
# the shared file
# --------------------------------------------------------------------------- #

class Shared:
    """The file both sides write their numbers to."""

    def __init__(self, path: Path | None = None):
        flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
        fd = os.open(path or shared_path(), flags, 0o600)
        try:
            if os.fstat(fd).st_size < FILE_SIZE:
                os.ftruncate(fd, FILE_SIZE)
            self._map = mmap.mmap(fd, FILE_SIZE)
        finally:
            os.close(fd)

    def close(self):
        self._map.close()

    @property
    def off(self) -> bool:
        return bool(_HEAD.unpack_from(self._map, 0)[0])

    @off.setter
    def off(self, value: bool):
        self._map[0:4] = struct.pack("=I", bool(value))

    def games(self) -> list[dict]:
        """Games that are drawing right now."""
        found, now = [], time.monotonic_ns()
        for index in range(SLOTS):
            at = _HEAD.size + SLOTS * AI_SIZE + index * GAME_SIZE
            owner, seen, _start, period, busy, frames, _since, _idle, pid, name = _GAME.unpack_from(self._map, at)
            if owner and seen and now - seen < GAME_STALE:
                found.append({"slot": index, "owner": owner, "pid": pid, "name": _text(name),
                              "period_ms": period / 1e6, "busy_ns": busy, "frames": frames})
        return found

    def ais(self) -> list[dict]:
        found = []
        keys = ("pieces", "paced", "gap_ns", "outside_ns", "held_ns", "overruns", "overrun_ns", "largest_ns")
        for index in range(SLOTS):
            values = _AI.unpack_from(self._map, _HEAD.size + index * AI_SIZE)
            owner, pid, name = values[0], values[10], values[12]
            if owner and os.path.exists(f"/proc/{pid}"):
                found.append({"slot": index, "owner": owner, "pid": pid, "name": _text(name),
                              **dict(zip(keys, values[2:10], strict=True))})
        return found

    def frame_times(self, slot: int, start: int, end: int) -> list[float]:
        """Milliseconds between frames number `start` and `end`, as far back as they are kept."""
        start = max(start, end - FRAME_RING + 1)
        at = _HEAD.size + SLOTS * AI_SIZE + slot * GAME_SIZE + _GAME.size
        return [struct.unpack_from("=I", self._map, at + 4 * (n % FRAME_RING))[0] / 1000
                for n in range(start, end)]


def _text(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode("utf-8", "replace") or "unknown"


# --------------------------------------------------------------------------- #
# measuring
# --------------------------------------------------------------------------- #

def summarise(times: list[float]) -> dict:
    """Average rate, the rate of the slowest 1 % of frames, and the worst frame."""
    slowest = sorted(times, reverse=True)[:max(1, len(times) // 100)]
    return {"fps": 1000 / statistics.fmean(times), "low": 1000 / statistics.fmean(slowest), "worst_ms": slowest[0]}


def measure(shared: Shared, seconds: float) -> dict:
    """Watch the running game, and the AI if there is one, for a while."""
    games = shared.games()
    if not games:
        raise PaceError("No paced game is drawing right now.")
    game, ais = games[0], {ai["owner"]: ai for ai in shared.ais()}
    began = time.monotonic()
    time.sleep(seconds)
    lasted = time.monotonic() - began
    after = next((g for g in shared.games() if g["owner"] == game["owner"]), None)
    if after is None or after["frames"] - game["frames"] < 10:
        raise PaceError("The game stopped drawing, so there is nothing to compare.")
    done = [(ai, ais[ai["owner"]]) for ai in shared.ais() if ai["owner"] in ais]
    result = summarise(shared.frame_times(game["slot"], game["frames"], after["frames"]))
    result["game"] = game["name"]
    result["pieces"] = sum(new["pieces"] - old["pieces"] for new, old in done) / lasted
    return result


def compare(shared: Shared, seconds: float, say=print) -> tuple[dict, dict]:
    """Take turns between pacing and not, so a change of scene does not favour one."""
    before, rounds = shared.off, {False: [], True: []}
    try:
        for turn in (True, False, False, True):
            shared.off = turn
            say(f"  pacing {'off' if turn else 'on '}  {seconds:g} s")
            time.sleep(1)  # let what was already queued drain
            rounds[turn].append(measure(shared, seconds))
    finally:
        shared.off = before

    def merge(results):
        return {"fps": statistics.fmean(r["fps"] for r in results),
                "low": min(r["low"] for r in results),
                "worst_ms": max(r["worst_ms"] for r in results),
                "pieces": statistics.fmean(r["pieces"] for r in results)}

    return merge(rounds[True]), merge(rounds[False])


# --------------------------------------------------------------------------- #
# coresplit pace ...
# --------------------------------------------------------------------------- #

USAGE = """Usage:
  coresplit pace                    what is being paced right now
  coresplit pace setup              build and install the Vulkan layer
  coresplit pace remove             take it out again
  coresplit pace run <command...>   start an AI program that waits for the game
  coresplit pace on | off           switch pacing while both are running
  coresplit pace test [seconds]     compare the game with pacing on and off

Give the game this launch option in Steam:  """ + STEAM_OPTION


def print_status(shared: Shared):
    games, ais = shared.games(), shared.ais()
    print(f"pacing       {'off' if shared.off else 'on'}")
    for game in games:
        rate = f"{1000 / game['period_ms']:.0f} fps" if game["period_ms"] else "starting"
        print(f"game         {game['name']} (pid {game['pid']}, up to {rate})")
    for ai in ais:
        print(f"AI           {ai['name']} (pid {ai['pid']})")
        if not ai["paced"]:
            continue
        used = ai["gap_ns"] + ai["outside_ns"]
        print(f"  between frames  {ai['gap_ns'] / max(used, 1):.0%} of its work")
        print(f"  ran late        {ai['overruns'] / ai['paced']:.1%} of pieces")
        print(f"  longest piece   about {ai['largest_ns'] / 1e6:.1f} ms")
    if not games:
        print("game         none drawing with pacing loaded")
    if not ais:
        print("AI           none started with: coresplit pace run")


def print_comparison(off: dict, on: dict):
    print(f"\n{'':14}{'pacing off':>12}{'pacing on':>12}")
    print(f"{'average fps':14}{off['fps']:12.1f}{on['fps']:12.1f}")
    print(f"{'1% low fps':14}{off['low']:12.1f}{on['low']:12.1f}")
    print(f"{'worst frame':14}{off['worst_ms']:9.1f} ms{on['worst_ms']:9.1f} ms")
    if off["pieces"]:
        print(f"{'AI speed':14}{'100%':>12}{on['pieces'] / off['pieces']:12.0%}")
    else:
        print("The AI was idle. Keep it answering during the test to compare its speed.")


def main(args: list[str]) -> int:
    command, rest = (args[0], args[1:]) if args else ("status", [])
    try:
        if command == "run" and rest:
            if not is_set_up():
                raise PaceError("Run this first: coresplit pace setup")
            try:
                os.execvpe(rest[0], rest, ai_environment(os.environ))
            except OSError as error:
                raise PaceError(f"Could not start {rest[0]}: {error.strerror}") from None
        if command == "setup" and not rest:
            print(f"Built {set_up()}")
            print(f"Now give the game this launch option in Steam:  {STEAM_OPTION}")
            print("and start the AI with:  coresplit pace run llama-server ...")
            return 0
        if command == "remove" and not rest:
            remove()
            print("Frame pacing is removed. Clear the game's launch option too.")
            return 0
        if command in ("on", "off") and not rest:
            Shared().off = command == "off"
            print(f"Pacing is {command}.")
            return 0
        if command == "status" and not rest:
            if not is_set_up():
                print("Not set up yet. Start with: coresplit pace setup")
                return 1
            print_status(Shared())
            return 0
        if command == "test" and len(rest) < 2:
            seconds = float(rest[0]) if rest else 15
            if not 1 <= seconds <= 60:
                raise ValueError
            shared = Shared()
            print("Keep playing, and keep the AI busy.")
            print_comparison(*compare(shared, seconds))
            return 0
    except PaceError as error:
        print(error, file=sys.stderr)
        return 1
    except ValueError:
        print("The seconds have to be a number from 1 to 60.", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"That did not work: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print()
        return 130
    print(USAGE, file=sys.stderr if command not in ("help", "--help", "-h") else sys.stdout)
    return 0 if command in ("help", "--help", "-h") else 2
