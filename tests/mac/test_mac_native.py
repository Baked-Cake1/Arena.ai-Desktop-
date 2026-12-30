"""The Mac side of the Python engine (mac/native.py)."""
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

import pytest

from arena.engine import BrowserEngine
from mac import native

ROOT = Path(__file__).resolve().parents[2]
posix = pytest.mark.skipif(os.name != "posix", reason="needs a POSIX shell")
real_mac = pytest.mark.skipif(sys.platform != "darwin" or platform.machine() != "arm64", reason="needs an M-series Mac")
BARE = "/usr/bin:/bin:/usr/sbin:/sbin"


def _shell(tmp_path, body):
    sh = tmp_path / "shell"
    sh.write_text("#!/bin/sh\n" + body)
    sh.chmod(0o755)
    return str(sh)


def test_only_the_bare_path_counts_as_finder():
    assert native.from_finder(BARE)
    assert not native.from_finder("/opt/homebrew/bin:" + BARE)


@posix
def test_shell_path_ignores_what_startup_files_print(tmp_path):
    sh = _shell(tmp_path, 'echo "Welcome back!"\nPATH=/my/tools:/usr/bin:/bin\nexport PATH\neval "$2"\n')
    assert native.shell_path(sh) == "/my/tools:/usr/bin:/bin"


@posix
def test_a_shell_that_hangs_or_is_missing_costs_nothing(tmp_path):
    assert native.shell_path(_shell(tmp_path, "exec sleep 20\n"), timeout=0.5) == ""
    assert native.shell_path(str(tmp_path / "nope")) == ""


def test_a_path_from_the_terminal_is_left_alone(monkeypatch):
    monkeypatch.setenv("PATH", "/my/venv/bin:" + BARE)
    monkeypatch.setattr(native, "shell_path", lambda: pytest.fail("asked the shell"))
    native.find_tools()
    assert os.environ["PATH"] == "/my/venv/bin:" + BARE


def test_finder_path_gets_your_shells_folders_first(monkeypatch):
    class Now:
        def __init__(self, target, daemon):
            self.start = target
    monkeypatch.setenv("PATH", BARE)
    monkeypatch.setattr(native.threading, "Thread", Now)
    monkeypatch.setattr(native, "shell_path", lambda: "/my/node/bin:/usr/bin")
    native.find_tools()
    dirs = os.environ["PATH"].split(":")
    assert dirs[:2] == ["/my/node/bin", "/usr/bin"] and set(BARE.split(":")) <= set(dirs) and len(dirs) == len(set(dirs))


@pytest.mark.parametrize("answer, want", [("/a/model.GGUF\n", "/a/model.GGUF"), ("/a/photo.png\n", ""), ("", "")])
def test_pick_file_only_accepts_the_right_kind(monkeypatch, answer, want):
    monkeypatch.setattr(native.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, answer, ""))
    assert native.pick_file("Choose", ".gguf") == want


class _Window:
    native = object()

    def __init__(self):
        self.did = []

    def __getattr__(self, name):
        return lambda *a: self.did.append(name)


def test_the_engine_tucks_its_window_away_instead_of_hiding_it(monkeypatch):
    monkeypatch.setattr("arena.engine.sys.platform", "darwin")
    engine = BrowserEngine()
    engine.window = w = _Window()
    monkeypatch.setattr(native, "bring_out", lambda x: x.did.append("bring_out"))
    monkeypatch.setattr(native, "tuck_away", lambda x: x.did.append("tuck_away"))
    engine.show()
    assert w.did.index("bring_out") < w.did.index("show")
    engine.hide()
    assert w.did[-1] == "tuck_away" and "hide" not in w.did


def test_switching_accounts_reloads_only_after_the_cookies_changed(monkeypatch):
    monkeypatch.setattr("arena.engine.sys.platform", "darwin")
    engine = BrowserEngine()
    engine.window = w = _Window()
    monkeypatch.setattr(native, "swap_cookies", lambda origin, prefix, pairs: w.did.append(pairs) or True)
    assert engine.import_cookies("arena-auth-prod-v1.0=a; other=1")
    assert w.did == [[["arena-auth-prod-v1.0", "a"]], "load_url"]
    monkeypatch.setattr(native, "swap_cookies", lambda *a: False)
    assert engine.import_cookies("arena-auth-prod-v1.0=b") is False and w.did.count("load_url") == 1


_REAL = r'''
import http.server, json, os, threading, time
import webview
from mac import native

class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Set-Cookie", "arenatest=old; Path=/; HttpOnly")
        self.send_header("Set-Cookie", "keep=me; Path=/; HttpOnly")
        self.end_headers()
        self.wfile.write(b"<script>window.n=0;setInterval(()=>n++,100)</script>")
    def log_message(self, *a): pass

srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_port}"
native.prepare_engine()
w = webview.create_window("test", url, hidden=True)
w.events.shown += lambda *a: native.tuck_away(w)

def cookies():
    return {k: [m.value, bool(m["httponly"])] for jar in w.get_cookies() for k, m in jar.items() if k in ("arenatest", "keep")}

def check():
    from webview.platforms import cocoa
    time.sleep(2)
    a, t = int(w.evaluate_js("n")), time.time()
    time.sleep(5)
    out = {"per_second": (int(w.evaluate_js("n")) - a) / (time.time() - t), "policy": int(cocoa.BrowserView.app.activationPolicy())}
    out["swapped"] = native.swap_cookies(url, "arenatest", [("arenatest", "new")])
    out["cookies"] = cookies()
    native.swap_cookies(url, "arenatest", [])
    out["signed_out"] = cookies()
    native.swap_cookies(url, "keep", [])
    print("RESULT" + json.dumps(out), flush=True)
    os._exit(0)

threading.Thread(target=check, daemon=True).start()
threading.Timer(40, lambda: os._exit(3)).start()
webview.start(private_mode=False)
'''


@real_mac
def test_the_real_hidden_window_runs_at_full_speed_and_swaps_cookies():
    r = subprocess.run([sys.executable, "-c", _REAL], cwd=ROOT, capture_output=True, text=True, timeout=60)
    line = next((x for x in r.stdout.splitlines() if x.startswith("RESULT")), None)
    assert line, f"exit {r.returncode}: {r.stderr[-800:]}"
    got = json.loads(line[6:])
    assert got["per_second"] > 7  # 10 is perfect; hidden the normal way it is under 1
    assert got["policy"] == 2  # no Dock icon, can't take the focus
    assert got["swapped"] and got["cookies"] == {"arenatest": ["new", True], "keep": ["me", True]}
    assert got["signed_out"] == {"keep": ["me", True]}
