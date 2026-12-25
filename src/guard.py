#!/usr/bin/env python3
"""Focus guard: stops agent windows from stealing focus while a game runs.

This is the one for KDE Plasma 6; Vela has its own in vela.py. Everywhere else
the guard reports itself unavailable and the rest of CoreSplit works as usual.

A small KWin script is loaded when a game starts being protected and unloaded
when it ends, so nothing is left in the compositor or in kwinrc in between.
Whenever a window gets focus, the script asks CoreSplit over D-Bus whether that
window belongs to a test or an agent. If so, focus goes straight back to where
it was, which need not be the game: if you are in the browser, you stay there.

Asking at that moment is what makes it work for a browser that a test opened a
second ago. A list published in advance would not have it yet.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from PySide6.QtCore import ClassInfo, QObject, Slot
from PySide6.QtDBus import (
    QDBusConnection,
    QDBusInterface,
    QDBusMessage,
    QDBusServiceWatcher,
)

import vela

SCRIPT_ID = "coresplit-focus-guard"
SERVICE = "io.github.coresplit"
OBJECT_PATH = "/Guard"
INTERFACE = "io.github.coresplit.Guard"

# This runs inside the compositor, so every entry point catches its errors.
MAIN_JS = r"""
// CoreSplit focus guard. Loaded only while a game is being protected.
"use strict";

// A window that was just sent away and is picked again within this time was
// picked by a person, so it is let through.
const INSIST_MS = 3000;

let home = workspace.activeWindow;   // the window that rightfully has focus
let bounced = null;                  // the last one sent away, and when
let bouncedAt = 0;
let allowedPid = 0;                  // a process the user insisted on

function usable(win) {
    return win && !win.deleted && !win.minimized;
}

function sendBack(win) {
    if (workspace.activeWindow !== win) {
        return;                      // focus already moved on
    }
    const now = Date.now();
    if (bounced === win && now - bouncedAt < INSIST_MS) {
        allowedPid = win.pid;
        home = win;
        bounced = null;
        return;
    }
    if (!usable(home)) {
        home = workspace.windowList().filter(w => usable(w) && w.fullScreen && w !== win)[0] || null;
    }
    if (home) {
        bounced = win;
        bouncedAt = now;
        workspace.activeWindow = home;
        print("CoreSplit: kept focus away from " + win.resourceClass + " (pid " + win.pid + ")");
    }
}

function onActivated(win) {
    try {
        if (!win || win === home) {
            return;
        }
        if (allowedPid && win.pid === allowedPid) {
            home = win;
            return;
        }
        callDBus("@SERVICE@", "@PATH@", "@INTERFACE@", "ShouldBlock", String(win.pid), blocked => {
            try {
                if (blocked) {
                    sendBack(win);
                } else if (workspace.activeWindow === win) {
                    home = win;
                    allowedPid = 0;
                }
            } catch (e) {
                print("CoreSplit guard error: " + e);
            }
        });
    } catch (e) {
        print("CoreSplit guard error: " + e);
    }
}

workspace.windowActivated.connect(onActivated);
""".replace("@SERVICE@", SERVICE).replace("@PATH@", OBJECT_PATH).replace("@INTERFACE@", INTERFACE)


@ClassInfo({"D-Bus Interface": INTERFACE})
class _Answerer(QObject):
    """The object the KWin script talks to."""

    def __init__(self, should_block):
        super().__init__()
        self._should_block = should_block

    @Slot(str, result=bool)
    def ShouldBlock(self, pid):
        try:
            return bool(self._should_block(int(pid)))
        except Exception:
            return False


class KWinGuard(QObject):
    """Lives on the Qt main thread; the engine reaches it through signals."""

    def __init__(self, should_block, script_dir: Path):
        super().__init__()
        self._bus = QDBusConnection.sessionBus()
        self._answerer = _Answerer(should_block)
        self._script = script_dir / "focus-guard.js"
        self._wanted = False
        self._serving = False
        self.working = False  # the script is loaded and answering
        # KWin forgets loaded scripts when it restarts.
        self._watcher = QDBusServiceWatcher(
            "org.kde.KWin", self._bus,
            QDBusServiceWatcher.WatchModeFlag.WatchForRegistration, self)
        self._watcher.serviceRegistered.connect(self._kwin_restarted)

    def available(self) -> bool:
        """True when a KWin that can run the guard is on the session bus."""
        return bool(self._scripting().isValid())

    @Slot(bool)
    def set_active(self, active: bool):
        if active == self._wanted:
            return
        self._wanted = active
        if active:
            self.working = self._load()
        else:
            self.working = False
            self._call("unloadScript", SCRIPT_ID)

    def _kwin_restarted(self, _name):
        if self._wanted:
            self.working = self._load()

    # -- kwin -------------------------------------------------------------- #

    def _scripting(self):
        return QDBusInterface("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", self._bus)

    def _call(self, method, *args):
        interface = self._scripting()
        if not interface.isValid():
            return None
        interface.setTimeout(1500)
        reply = interface.call(method, *args)
        if reply.type() != QDBusMessage.MessageType.ReplyMessage:
            return None
        return reply.arguments()

    def _load(self) -> bool:
        if not self._serving:
            self._serving = (
                self._bus.registerObject(OBJECT_PATH, self._answerer,
                                         QDBusConnection.RegisterOption.ExportAllSlots)
                and self._bus.registerService(SERVICE))
        if not self._serving:
            return False
        try:
            self._script.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._script.write_text(MAIN_JS, encoding="utf-8")
        except OSError:
            return False
        self._call("unloadScript", SCRIPT_ID)  # left over from an instance that died
        if self._call("loadScript", str(self._script), SCRIPT_ID) is None:
            return False
        return self._call("start") is not None


def create(should_block, script_dir: Path):
    """The guard that fits this desktop."""
    if vela.find_session():
        return vela.VelaGuard(should_block)
    return KWinGuard(should_block, script_dir)


def remove_legacy_script():
    """CoreSplit 1.x installed its script permanently and configured it through
    kwinrc, which KWin never re-read. Clean that up once."""
    old = Path.home() / ".local/share/kwin/scripts" / SCRIPT_ID
    if not old.is_dir():
        return
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "kwinrc"
    for group, key in (("Plugins", f"{SCRIPT_ID}Enabled"),
                       (f"Script-{SCRIPT_ID}", "GuardActive"),
                       (f"Script-{SCRIPT_ID}", "GuardGamePid"),
                       (f"Script-{SCRIPT_ID}", "GuardBlockedPids")):
        try:
            subprocess.run(["kwriteconfig6", "--file", str(config), "--group", group,
                            "--key", key, "--delete", ""], capture_output=True, timeout=4)
        except (OSError, subprocess.SubprocessError):
            break
    shutil.rmtree(old, ignore_errors=True)
