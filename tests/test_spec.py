"""arena-cli.spec must bundle every module the app can import at run time."""
import ast
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _hidden_imports():
    tree = ast.parse((ROOT / "arena-cli.spec").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "hiddenimports":
            return {item.value for item in ast.walk(node.value) if isinstance(item, ast.Constant)}
    raise AssertionError("hiddenimports not found in arena-cli.spec")


def test_every_arena_module_is_listed():
    modules = set()
    for path in (ROOT / "arena").rglob("*.py"):
        parts = list(path.relative_to(ROOT).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        modules.add(".".join(parts))
    assert modules - _hidden_imports() == set()


def test_exe_is_not_upx_packed():
    assert "upx=False" in (ROOT / "arena-cli.spec").read_text(encoding="utf-8")


def test_spec_bundles_the_whole_webview_package():
    # pywebview picks its GUI backend at run time and keeps JS/WebView2 DLLs as
    # package data; a build missing the package died at launch with
    # ModuleNotFoundError: No module named 'webview' while PyInstaller only warned.
    text = (ROOT / "arena-cli.spec").read_text(encoding="utf-8")
    assert "collect_all('webview')" in text
    assert "webview_data" in text and "webview_bin" in text and "webview_imports" in text
    assert "_webview_found" in text  # missing pywebview must fail the build, not warn


def _load_build_script():
    spec = importlib.util.spec_from_file_location("arena_build_script", ROOT / "scripts" / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_script_names_missing_dependencies(monkeypatch):
    build = _load_build_script()
    monkeypatch.setattr(build, "find_spec", lambda name: None if name == "webview" else object())
    assert build.missing_required_modules() == ["webview"]
    monkeypatch.setattr(build, "find_spec", lambda name: object())
    assert build.missing_required_modules() == []


def test_missing_webview_explains_itself(monkeypatch):
    from arena import desktop
    monkeypatch.setitem(sys.modules, "webview", None)
    with pytest.raises(SystemExit) as excinfo:
        desktop.engine_main()
    message = str(excinfo.value)
    assert "pywebview" in message and "requirements.txt" in message


def _fake_engine(tmp_path, monkeypatch, body):
    build = _load_build_script()
    engine_dir = tmp_path / "engine" / "arena-engine"
    engine_dir.mkdir(parents=True)
    exe = engine_dir / "arena-engine"
    exe.write_text(body, encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setattr(build, "APP", tmp_path)
    return build


@pytest.mark.skipif(sys.platform == "win32", reason="fake engine is a shell/python script, not an .exe")
def test_smoke_test_passes_when_engine_answers(tmp_path, monkeypatch):
    build = _fake_engine(tmp_path, monkeypatch, "#!/usr/bin/env python3\n"
        "import os\n"
        "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
        "class Handler(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200); self.end_headers(); self.wfile.write(b'api-token')\n"
        "    def log_message(self, *args):\n"
        "        pass\n"
        "HTTPServer(('127.0.0.1', int(os.environ['ARENA_PORT'])), Handler).serve_forever()\n")
    build.smoke_test_engine()  # must not raise


@pytest.mark.skipif(sys.platform == "win32", reason="fake engine is a shell script, not an .exe")
def test_smoke_test_reports_a_crashing_engine(tmp_path, monkeypatch):
    build = _fake_engine(tmp_path, monkeypatch,
        "#!/bin/sh\necho \"ModuleNotFoundError: No module named 'webview'\" >&2\nexit 3\n")
    with pytest.raises(SystemExit) as excinfo:
        build.smoke_test_engine()
    message = str(excinfo.value)
    assert "did not answer" in message and "code 3" in message
    assert "ModuleNotFoundError" in message  # the engine's own output reaches the builder
