#!/usr/bin/env python3
"""CoreSplit: keep a game on one half of the CPU and everything else on the other.

Usage:
    coresplit                     open the window
    coresplit --tray              start hidden in the tray
    coresplit daemon              run without a window or tray

    coresplit status [--json]     what is it doing right now
    coresplit detect              which games does it see
    coresplit hard|smart|boost|off
                                  switch mode
    coresplit focusguard on|off   stop agent windows from taking focus
    coresplit reset               put every process back to normal, even if
                                  CoreSplit itself died
    coresplit show | hide | quit  control the running window
    coresplit pace ...            let AI use the graphics card only between a
                                  game's frames (see: coresplit pace help)

    coresplit --help | --version
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import detect as det
import engine as eng

__version__ = "2.0.0"

SOCKET_PATH = eng.RUNTIME_DIR / "control.sock"


# --------------------------------------------------------------------------- #
# ipc
# --------------------------------------------------------------------------- #

def ipc_send(command: str, timeout: float = 3.0):
    """Send one command to a running instance. Returns the reply dict or None."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(SOCKET_PATH))
            sock.sendall((command.strip() + "\n").encode())
            chunks = []
            while data := sock.recv(65536):
                chunks.append(data)
        return json.loads(b"".join(chunks))
    except (OSError, ValueError):
        return None


class AlreadyRunning(Exception):
    pass


class IpcServer:
    """Tiny line-protocol control socket. Runs on its own thread."""

    def __init__(self, handler):
        self._handler = handler
        self._sock = None
        self._stop = False

    def start(self):
        SOCKET_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if SOCKET_PATH.parent.stat().st_uid != os.getuid():
            raise OSError(f"{SOCKET_PATH.parent} belongs to someone else")
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._sock.bind(str(SOCKET_PATH))
        except OSError:
            # Two engines would fight over the same processes, so never take a
            # socket from a live instance. One that nobody listens on is stale.
            if self._someone_listens():
                self._sock.close()
                self._sock = None
                raise AlreadyRunning from None
            SOCKET_PATH.unlink()
            self._sock.bind(str(SOCKET_PATH))
        os.chmod(SOCKET_PATH, 0o600)
        self._sock.listen(8)
        self._sock.settimeout(0.5)
        threading.Thread(target=self._serve, name="coresplit-ipc", daemon=True).start()

    @staticmethod
    def _someone_listens() -> bool:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            try:
                probe.connect(str(SOCKET_PATH))
                return True
            except TimeoutError:
                return True
            except OSError:
                return False

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            try:
                with conn:
                    conn.settimeout(3.0)
                    raw = b""
                    while not raw.endswith(b"\n") and (chunk := conn.recv(4096)):
                        raw += chunk
                    reply = self._handler(raw.decode("utf-8", "replace").split())
                    conn.sendall((json.dumps(reply) + "\n").encode())
            except (OSError, ValueError):
                continue

    def stop(self):
        if self._sock is None or self._stop:
            return
        self._stop = True
        self._sock.close()
        try:
            SOCKET_PATH.unlink()
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# the running application, with or without a window
# --------------------------------------------------------------------------- #

def _build_app():
    """Qt parts are imported here so the plain commands work without PySide6."""
    from PySide6.QtCore import QObject, QSocketNotifier, Signal, Slot

    import guard

    class App(QObject):
        """Ties engine, focus guard and control socket together.

        The engine and the socket run on threads of their own. They only ever
        emit signals; everything that touches Qt happens on the main thread.
        """

        snapshot = Signal(dict)
        log = Signal(str)
        settings_changed = Signal()
        show_requested = Signal()
        hide_requested = Signal()
        quit_requested = Signal()
        _guard_wanted = Signal(bool)

        def __init__(self, config, qt_app, has_window):
            super().__init__()
            self.cfg = config
            self.qt = qt_app
            self.has_window = has_window
            self._quitting = False
            self.engine = eng.Engine(config, on_snapshot=self.snapshot.emit,
                                     on_log=self.log.emit, on_guard=self._guard_wanted.emit)
            self.guard = guard.create(self.engine.should_block, eng.RUNTIME_DIR)
            self._guard_wanted.connect(self.guard.set_active)
            self.quit_requested.connect(self.quit)
            self.server = IpcServer(self.handle)
            self._catch_signals()

        def start(self):
            self.server.start()
            guard.remove_legacy_script()
            self.engine.start()

        @Slot()
        def quit(self):
            """Put everything back, then leave."""
            if self._quitting:
                return
            self._quitting = True
            self.engine.stop()
            self.guard.set_active(False)
            self.server.stop()
            self.qt.quit()

        def set_focus_guard(self, enabled: bool):
            self.cfg["focus_guard"] = bool(enabled)
            self.cfg.save()
            self.engine.request("refresh")
            self.settings_changed.emit()

        def handle(self, words) -> dict:
            """One command from the control socket. Runs on the socket's thread."""
            verb = words[0].lower() if words else "status"
            if verb in eng.MODES:
                self.engine.set_mode(verb)
                return {"ok": True, "mode": verb}
            if verb == "reset":
                self.engine.request("reset")
                return {"ok": True}
            if verb == "focusguard" and words[1:] in (["on"], ["off"]):
                self.set_focus_guard(words[1] == "on")
                return {"ok": True}
            if verb in ("show", "hide"):
                if not self.has_window:
                    return {"ok": False, "message": "CoreSplit runs as a daemon, without a window."}
                # Not even our own window may cover a game. Clicking the tray
                # icon is the way in that is clearly a person's doing.
                if verb == "show" and self.engine.guard_active():
                    return {"ok": False, "message": "The focus guard is protecting your game; "
                                                    "use the tray icon to open the window."}
                (self.show_requested if verb == "show" else self.hide_requested).emit()
                return {"ok": True}
            if verb == "quit":
                self.quit_requested.emit()
                return {"ok": True}
            if verb == "status":
                return {"ok": True, "status": {**self.engine.status(), "guard": self.guard.working}}
            return {"ok": False, "message": f"Unknown command: {' '.join(words)}"}

        def _catch_signals(self):
            """Turn SIGTERM and Ctrl-C into a clean quit.

            Python only runs signal handlers between its own instructions, and
            Qt's event loop has none, so the signal arrives through a pipe.
            """
            self._pipe = socket.socketpair()
            for end in self._pipe:
                end.setblocking(False)
            signal.set_wakeup_fd(self._pipe[1].fileno(), warn_on_full_buffer=False)
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(number, lambda *_: None)
            self._notifier = QSocketNotifier(self._pipe[0].fileno(), QSocketNotifier.Type.Read, self)
            self._notifier.activated.connect(self._on_signal)

        def _on_signal(self, *_):
            try:
                received = self._pipe[0].recv(64)
            except OSError:
                return
            if any(number in received for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)):
                self.quit()

    return App


NEEDS_PYSIDE = """CoreSplit needs PySide6 for this. Install it with your package manager:
  Arch, CachyOS    sudo pacman -S pyside6
  Fedora           sudo dnf install python3-pyside6
  Debian, Ubuntu   sudo apt install python3-pyside6.qtwidgets python3-pyside6.qtdbus
or run ./install.sh --venv to keep a private copy in your home folder."""


def run_app(config, window=True, hidden=False) -> int:
    # Ask first: a second copy must not get as far as touching anything.
    if reply := ipc_send("show" if window else "status"):
        if not window:
            print("CoreSplit is already running.", file=sys.stderr)
            return 1
        print(reply.get("message") or "CoreSplit is already running; opened its window.")
        return 0
    try:
        from PySide6.QtCore import QCoreApplication
        app_class = _build_app()
        if window:
            import ui
    except ImportError:
        if not window:
            return run_plain_daemon(config)
        print(NEEDS_PYSIDE, file=sys.stderr)
        return 1

    qt_app = ui.create_application(sys.argv) if window else QCoreApplication(sys.argv)
    app = app_class(config, qt_app, has_window=window)
    if window:
        main_window = ui.MainWindow(app)
        main_window.tray = ui.TrayController(app, main_window)
    else:
        app.log.connect(lambda line: print(line, flush=True))
        print("CoreSplit is running. Ctrl-C stops it and puts everything back.", flush=True)
    try:
        app.start()
    except AlreadyRunning:
        print("CoreSplit is already running.", file=sys.stderr)
        return 1
    if window and not hidden:
        main_window.show()
    qt_app.aboutToQuit.connect(app.quit)
    try:
        return qt_app.exec()
    finally:
        app.quit()


def run_plain_daemon(config) -> int:
    """Daemon for machines without PySide6: everything but the focus guard."""
    engine = eng.Engine(config, on_log=lambda line: print(line, flush=True))
    done = threading.Event()

    def handle(words):
        verb = words[0].lower() if words else "status"
        if verb in eng.MODES:
            engine.set_mode(verb)
        elif verb == "reset":
            engine.request("reset")
        elif verb == "quit":
            done.set()
        elif verb == "status":
            return {"ok": True, "status": engine.status()}
        else:
            return {"ok": False, "message": f"'{verb}' needs PySide6, which is not installed."}
        return {"ok": True}

    server = IpcServer(handle)
    try:
        server.start()
    except AlreadyRunning:
        print("CoreSplit is already running.", file=sys.stderr)
        return 1
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda *_: done.set())
    engine.start()
    print("PySide6 is not installed: running without the focus guard.", flush=True)
    done.wait()
    engine.stop()
    server.stop()
    return 0


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #

def print_status(snapshot):
    counts = snapshot["counts"]
    game = snapshot.get("game")
    print(f"mode         {snapshot['mode']}")
    print(f"automatic    {snapshot['auto_mode'] if snapshot['auto'] else 'off'}")
    print(f"game         {' + '.join(snapshot['games']) + ' (via ' + game['reason'] + ')' if game else 'none'}")
    print(f"game side    {snapshot['game_cpus']}  ({eng.processes(counts['game'])})")
    print(f"other side   {snapshot['test_cpus']}  ({eng.processes(counts['test'])})")
    if counts["yield"]:
        print(f"yielding     {eng.processes(counts['yield'])}")
    print(f"focus guard  {'protecting the game' if snapshot['guard'] else 'idle'}")


def print_games(config) -> int:
    procs = eng.Scanner().scan()
    found = det.Detector(config).scan(procs)
    for info in found:
        print(f"{info.name} (pid {info.pid}, via {info.reason})")
    if not found:
        print("No game detected.")
    return 0 if found else 1


def main(argv) -> int:
    if argv[1:2] == ["pace"]:
        import pacing
        return pacing.main(argv[2:])  # what follows may be another program's options

    flags = {arg for arg in argv[1:] if arg.startswith("-")}
    args = [arg for arg in argv[1:] if not arg.startswith("-")]
    command = args[0].lower() if args else ""

    if flags & {"--help", "-h"} or command == "help":
        print(__doc__.strip())
        return 0
    if "--version" in flags:
        print(f"CoreSplit {__version__}")
        return 0
    if unknown := flags - {"--tray", "--json"}:
        print(f"Unknown option: {' '.join(sorted(unknown))}. Try coresplit --help.", file=sys.stderr)
        return 2

    if command in ("", "gui"):
        return run_app(eng.Config.load(), hidden="--tray" in flags)
    if command == "daemon":
        return run_app(eng.Config.load(), window=False)
    if command == "detect":
        return print_games(eng.Config.load())
    if command == "focusguard" and args[1:] not in (["on"], ["off"]):
        print("Usage: coresplit focusguard on|off", file=sys.stderr)
        return 2
    if command not in (*eng.MODES, "status", "reset", "focusguard", "show", "hide", "quit"):
        print(f"Unknown command: {command}. Try coresplit --help.", file=sys.stderr)
        return 2

    reply = ipc_send(" ".join(args))
    if reply is None:
        if command == "reset":
            freed = eng.recover_from_disk()
            print(f"CoreSplit is not running. Put {eng.processes(freed)} back to normal.")
            return 0
        if command == "focusguard":
            config = eng.Config.load()
            config["focus_guard"] = args[1] == "on"
            config.save()
            print(f"Focus guard turned {args[1]}; it applies when CoreSplit starts.")
            return 0
        print("CoreSplit is not running. Start it with: coresplit", file=sys.stderr)
        return 1
    if not reply.get("ok"):
        print(reply.get("message", "That did not work."), file=sys.stderr)
        return 1
    if command == "status":
        snapshot = reply["status"]
        if "--json" in flags:
            print(json.dumps(snapshot, indent=2))
        else:
            print_status(snapshot)
    elif command in eng.MODES:
        print(f"Mode set to {command}.")
    elif command == "reset":
        print("Everything is back to normal.")
    elif command == "focusguard":
        print(f"Focus guard turned {args[1]}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
