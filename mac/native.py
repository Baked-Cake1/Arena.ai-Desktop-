"""What the Python engine does differently on a Mac. Only call these when sys.platform == "darwin".

AppKit and WebKit come with pywebview (PyObjC) and are imported inside the functions, so this file can be
read on Windows and Linux too.
"""
import logging
import os
import re
import subprocess
import threading
from pathlib import Path

LOG = logging.getLogger("arena.mac")

_SYSTEM_DIRS = {"/usr/bin", "/bin", "/usr/sbin", "/sbin"}
_USUAL_DIRS = ("/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "~/.local/bin")
_awake = None  # set by prepare_engine() and held for as long as the engine runs


# ---------- Finding your tools ----------

def from_finder(path: str) -> bool:
    """True when PATH is the bare one macOS gives an app you open from Finder or the Dock."""
    return all(d in _SYSTEM_DIRS for d in path.split(":") if d)


def _join(*paths: str) -> str:
    return ":".join(dict.fromkeys(d for p in paths for d in p.split(":") if d))


def shell_path(shell: str = "", timeout: float = 10) -> str:
    """The PATH your own terminal has, or "" when the shell doesn't say in time."""
    shell = shell or os.environ.get("SHELL") or "/bin/zsh"
    try:
        # Startup files may print things of their own, so the answer sits between two marks.
        # printenv, because fish keeps PATH as a list.
        r = subprocess.run([shell, "-ilc", "echo __ARENA__; /usr/bin/printenv PATH; echo __ARENA__"], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, errors="replace", timeout=timeout, start_new_session=True)
    except (OSError, subprocess.TimeoutExpired):
        LOG.warning("%s did not report its PATH", shell)
        return ""
    found = re.search(r"__ARENA__\s*\n(.*?)\n\s*__ARENA__", r.stdout, re.S)
    return found.group(1).strip() if found else ""


def find_tools() -> None:
    """Without this, git, node and python from Homebrew are missing when the app is opened from Finder.
    The usual folders count at once; your shell can take a second, so it is asked in the background."""
    bare = os.environ.get("PATH", "")
    if not from_finder(bare):
        return
    usual = _join(*(p for p in map(os.path.expanduser, _USUAL_DIRS) if os.path.isdir(p)), bare)
    os.environ["PATH"] = usual

    def ask():
        mine = shell_path()
        if mine:
            os.environ["PATH"] = _join(mine, usual)

    threading.Thread(target=ask, daemon=True).start()


# ---------- The arena.ai window ----------

def prepare_engine() -> None:
    """Call on the main thread before webview.start(). The engine is a helper of the Electron app: it gets no
    Dock icon of its own, never takes the focus while its window is hidden, and isn't slowed down in the background."""
    global _awake
    import Foundation
    from webview.platforms import cocoa  # importing it makes this a normal app with a Dock icon, so it comes first
    cocoa.BrowserView.app.setActivationPolicy_(2)  # NSApplicationActivationPolicyProhibited
    _awake = Foundation.NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
        0x00FFFFFF & ~(1 << 20),  # NSActivityUserInitiatedAllowingIdleSystemSleep: no App Nap, but the Mac may still sleep
        "Answering chats")


def _view(window):
    from webview.platforms import cocoa
    return cocoa.BrowserView.instances.get(window.uid)


def tuck_away(window) -> None:
    """Hide the window without the page noticing. macOS slows a hidden page to about one timer tick every few
    seconds, and every chat runs through this page. So it stays open, but see-through, behind everything,
    out of the way of clicks and out of the window switcher."""
    from PyObjCTools import AppHelper

    def tuck():
        view = _view(window)
        if view is None:
            return
        page, win = view.webview, view.window
        if page.respondsToSelector_("_setWindowOcclusionDetectionEnabled:"):  # WebKit's own switch, not a public one
            page._setWindowOcclusionDetectionEnabled_(False)
        else:
            LOG.warning("this macOS can't keep the hidden arena.ai page at full speed")
        win.setAlphaValue_(0.0)
        win.setIgnoresMouseEvents_(True)
        win.setCollectionBehavior_(1 << 0 | 1 << 4 | 1 << 6)  # on every Space, not in Mission Control or Cmd+`
        if _awake is not None:
            view.app.setActivationPolicy_(2)  # prohibited: hands the focus back
        keep_open(win, 40)

    def keep_open(win, checks):
        # An app that is still launching opens the window and closes it again a moment later, so look more than once.
        if win.alphaValue() > 0:  # bring_out() came first
            return
        if not win.isVisible():
            win.orderBack_(None)
        if checks:
            AppHelper.callLater(0.25, keep_open, win, checks - 1)
    AppHelper.callAfter(tuck)


def bring_out(window) -> None:
    """Undo tuck_away(), right before the window is shown."""
    from PyObjCTools import AppHelper

    def bring():
        view = _view(window)
        if view is None:
            return
        if _awake is not None:
            view.app.setActivationPolicy_(1)  # accessory: may come to the front, still no Dock icon
        view.window.setCollectionBehavior_(1 << 1 | 1 << 8)  # on the Space you're looking at, also over a full-screen app
        view.window.setIgnoresMouseEvents_(False)
        view.window.setAlphaValue_(1.0)
    AppHelper.callAfter(bring)


def swap_cookies(origin: str, prefix: str, pairs, timeout: float = 10) -> bool:
    """Replace the sign-in cookies in the browser's own store. They are HttpOnly, so a page script can't.
    Google's are dropped as well: it would quietly pick the last account, and a second one could never be added."""
    import Foundation
    import WebKit
    from PyObjCTools import AppHelper
    host, done = origin.split("//")[1].split(":")[0], threading.Event()

    def start():
        store = WebKit.WKWebsiteDataStore.defaultDataStore().httpCookieStore()

        def swap(cookies):
            steps = []
            for c in cookies:
                domain = c.domain().lstrip(".")
                ours = (domain == host or domain.endswith("." + host)) and c.name().startswith(prefix)
                if ours or domain == "google.com" or domain.endswith(".google.com"):
                    steps.append((store.deleteCookie_completionHandler_, c))
            for name, value in pairs:
                steps.append((store.setCookie_completionHandler_, Foundation.NSHTTPCookie.cookieWithProperties_({
                    "Name": name, "Value": value, "Domain": host, "Path": "/", "HttpOnly": "TRUE",
                    "Expires": Foundation.NSDate.dateWithTimeIntervalSinceNow_(34560000),
                    **({"Secure": "TRUE"} if origin.startswith("https:") else {})})))

            def following():  # one at a time, so nothing old is deleted after the new one is in
                if not steps:
                    return done.set()
                do, cookie = steps.pop(0)
                do(cookie, following)
            following()
        store.getAllCookies_(swap)

    AppHelper.callAfter(start)
    return done.wait(timeout)


# ---------- Dialogs ----------

def pick_file(prompt: str, extension: str) -> str:
    """The Mac's own file dialog. "" when it was cancelled."""
    script = ('on run argv\nactivate\nset f to choose file with prompt (item 1 of argv)\nreturn POSIX path of f\nend run')
    try:
        r = subprocess.run(["/usr/bin/osascript", "-e", script, prompt], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    # macOS has no file type for .gguf, so the dialog can't filter on it. Check the answer instead.
    chosen = r.stdout.strip()
    return chosen if Path(chosen).suffix.lower() == extension else ""
