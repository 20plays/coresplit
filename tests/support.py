"""Shared fixtures: made-up processes and real, disposable ones."""

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Never let a test read or write the real settings.
_TEMP = tempfile.TemporaryDirectory(prefix="coresplit-test-")
SANDBOX = _TEMP.name
os.environ["XDG_CONFIG_HOME"] = f"{SANDBOX}/config"
os.environ["XDG_RUNTIME_DIR"] = f"{SANDBOX}/run"
os.makedirs(os.environ["XDG_RUNTIME_DIR"], mode=0o700)

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

import engine as eng  # noqa: E402

APPS = "/user.slice/user-1000.slice/user@1000.service/app.slice"
STEAM = f"{APPS}/app-steam@d2121b.service"
KONSOLE = f"{APPS}/app-org.kde.konsole-77.scope"
LIBRARY = "/home/u/.local/share/Steam/steamapps/common"


def proc(pid, comm, ppid=1, exe=None, argv=None, cgroup=KONSOLE, cpu=0.0, uid=None):
    """A process that only exists on paper."""
    exe = f"/usr/bin/{comm}" if exe is None else exe
    argv = tuple(argv or (exe,))
    return eng.ProcInfo(pid=pid, comm=comm[:15], state="S", ppid=ppid,
                        uid=os.getuid() if uid is None else uid, starttime=pid,
                        threads=1, nice=0, cgroup=cgroup, exe=exe, cmdline=" ".join(argv),
                        argv=argv, ticks=0, affinity=frozenset(range(24)), cpu=cpu)


def table(*procs):
    return {item.pid: item for item in procs}


def steam_game(root, title, app_id, cpu=0.0):
    """A Proton game the way Steam starts it: reaper -> proton -> wine -> game."""
    exe = f"{LIBRARY}/{title}/{title}.exe"
    proton = f"{LIBRARY}/Proton 9.0 (Beta)/proton"
    return [
        proc(root, "reaper", 100, "/home/u/.local/share/Steam/ubuntu12_32/reaper",
             ["reaper", "SteamLaunch", f"AppId={app_id}", "--", proton, "waitforexitandrun", exe], STEAM),
        proc(root + 1, "python3", root, "/usr/bin/python3.13",
             ["python3", proton, "waitforexitandrun", exe], STEAM),
        proc(root + 2, "wineserver", root,
             f"{LIBRARY}/Proton 9.0 (Beta)/files/bin/wineserver", ["wineserver"], STEAM),
        proc(root + 3, "GameThread", root + 1,
             f"{LIBRARY}/Proton 9.0 (Beta)/files/bin/wine64-preloader",
             [f"S:\\steamapps\\common\\{title}\\{title}.exe"], STEAM, cpu=cpu),
    ]


STEAM_CLIENT = proc(100, "steam", 1, "/home/u/.local/share/Steam/ubuntu12_32/steam",
                    ["steam"], STEAM)


def ryzen_9900x():
    siblings = {cpu: sorted([cpu, (cpu + 12) % 24]) for cpu in range(24)}
    return eng.Topology(range(24), [[*range(6), *range(12, 18)], [*range(6, 12), *range(18, 24)]],
                        siblings)


class Child:
    """A real process of ours, with a few threads, that does nothing."""

    CODE = ("import threading, time, sys\n"
            "for _ in range(2): threading.Thread(target=time.sleep, args=(60,), daemon=True).start()\n"
            "print('up', flush=True)\n"
            "exec(sys.argv[1]) if len(sys.argv) > 1 else None\n"
            "time.sleep(60)\n")

    def __init__(self, code=""):
        self.popen = subprocess.Popen([sys.executable, "-c", self.CODE, code],
                                      stdout=subprocess.PIPE, text=True)
        self.popen.stdout.readline()
        self.pid = self.popen.pid

    def threads(self):
        return [int(tid) for tid in os.listdir(f"/proc/{self.pid}/task")]

    def affinities(self):
        return {frozenset(os.sched_getaffinity(tid)) for tid in self.threads()}

    def nices(self):
        return {os.getpriority(os.PRIO_PROCESS, tid) for tid in self.threads()}

    def ioprio_classes(self):
        return {(eng.prio.get_ioprio(tid) or 0) >> 13 for tid in self.threads()}

    def close(self):
        self.popen.kill()
        self.popen.wait()
        self.popen.stdout.close()


def wait_for(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False
