#!/usr/bin/env python3
"""Build Arena Desktop for the system you run this on. The finished files land in dist/, nothing else does.

    python scripts/build.py                # build the current version
    python scripts/build.py --bump patch   # raise the version first (patch | minor | major)

Windows: Arena-Desktop-Setup.exe, Arena-Desktop-Portable.exe, and Arena-Desktop.exe (see NOTE)
Linux:   Arena-Desktop.AppImage, Arena-Desktop.deb
Mac:     Arena-Desktop-mac-<arch>.dmg (beta)

It packs the Python engine (PyInstaller), builds the screens (esbuild), then wraps both in Electron
(electron-builder). You need Python with requirements.txt and pyinstaller, and Node 22 or newer.
The version lives only in arena/__init__.py.

Before packing it checks this Python really has the requirements installed — PyInstaller only
WARNINGS about a missing module (say, pywebview) and would otherwise ship an app that crashes at
launch with ModuleNotFoundError — and it starts the packed engine once to prove it answers.

NOTE: people on 1.9 update from inside the app, and that updater looks for a file called Arena-Desktop.exe.
So the installer is saved under that name too. Upload it with every release, or they can't update.
"""
import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from importlib.util import find_spec

ROOT = pathlib.Path(__file__).resolve().parent.parent
INIT, APP, DIST = ROOT / "arena" / "__init__.py", ROOT / "desktop", ROOT / "dist"
SYSTEM = {"win32": "win", "darwin": "mac"}.get(sys.platform, "linux")
MADE = {"win": ("Arena-Desktop-Setup.exe", "Arena-Desktop-Portable.exe"),
        "linux": ("Arena-Desktop.AppImage", "Arena-Desktop.deb"),
        "mac": ("Arena-Desktop-mac-*.dmg",)}[SYSTEM]

# Modules PyInstaller must be able to find in THIS python. A missing one is only
# a warning to PyInstaller ("Hidden import 'webview' not found"), so the build
# "succeeds" and the finished app dies at launch (the reported
# ModuleNotFoundError: No module named 'webview'). Fail here instead, before
# anything is packed. CI is immune because it installs requirements.lock first;
# a local build run with a system python (or after a failed pip install) was not.
REQUIRED_MODULES = ["webview", "flask", "PIL", "pystray", "requests", "rich"]
if SYSTEM == "win":
    REQUIRED_MODULES += ["winpty", "clr"]  # the terminal, and pywebview's Windows backend (pythonnet)


def missing_required_modules() -> list:
    missing = []
    for name in REQUIRED_MODULES:
        try:
            found = find_spec(name)
        except (ImportError, ValueError):
            found = None
        if found is None:
            missing.append(name)
    return missing


def _fail_missing_modules(missing) -> None:
    sys.exit(
        f"\nerror: {', '.join(missing)} not installed in the Python running this build ({sys.executable}).\n"
        "PyInstaller would only warn about this and produce an app that crashes on launch.\n"
        "Install the dependencies into THIS python, then run the build again:\n"
        f"    {sys.executable} -m pip install -r requirements.txt pyinstaller\n"
        "(On Windows run .venv\\Scripts\\python scripts/build.py, not a system python.)\n")


def _warned_required_modules() -> list:
    """Required modules PyInstaller reported missing in build/engine/**/warn-*.txt."""
    warned = set()
    for warn in (ROOT / "build" / "engine").rglob("warn-*.txt"):
        for line in warn.read_text(encoding="utf-8", errors="ignore").splitlines():
            match = re.search(r"missing module named '?([A-Za-z0-9_.]+)'?", line)
            if match:
                warned.add(match.group(1))
    return sorted(m for m in warned if m.split(".")[0] in REQUIRED_MODULES)


def smoke_test_engine() -> None:
    """Start the packed engine the way CI does and check that it answers.

    The last line of defence against a build that packages fine but cannot
    start (a missing module or DLL): fail here, showing the engine's own
    output, instead of on the user's PC at launch."""
    exe = APP / "engine" / "arena-engine" / ("arena-engine.exe" if SYSTEM == "win" else "arena-engine")
    if not exe.is_file():
        sys.exit(f"packed engine not found at {exe}; refusing to package a build without it")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="arena-engine-smoke-") as tmp:
        tmp = pathlib.Path(tmp)
        env = {**os.environ,
               "ARENA_PORT": str(port),
               "ARENA_UI_DIR": str(APP / "dist"),
               "ARENA_CONFIG_DIR": str(tmp / "cfg"),
               "ARENA_PROJECTS_DIR": str(tmp / "projects")}
        env.pop("ARENA_PARENT_PID", None)  # the smoke engine must not follow this script's parent
        log_path = tmp / "engine.log"
        with log_path.open("wb") as log:
            proc = subprocess.Popen([str(exe), "--engine"], env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.time() + 60
                answered = False
                while time.time() < deadline:
                    if proc.poll() is not None:
                        break
                    try:
                        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2).read().decode("utf-8", "ignore")
                    except (OSError, urllib.error.URLError):
                        body = ""
                    if "api-token" in body:
                        answered = True
                        break
                    time.sleep(0.5)
                if answered:
                    print("Packed engine starts and answers.")
                    return
                tail = log_path.read_text(encoding="utf-8", errors="ignore")[-2000:].strip()
                exited = f" (it exited with code {proc.poll()})" if proc.poll() is not None else ""
                sys.exit(f"packed engine did not answer on port {port} within 60 seconds{exited}.\n"
                         "Not packaging a build that cannot start. Engine output:\n"
                         f"{tail or '(no output captured — on Windows a missing module shows as a dialog in the packed app)'}\n")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()


def read_version() -> str:
    return re.search(r'__version__\s*=\s*"([^"]+)"', INIT.read_text(encoding="utf-8")).group(1)


def bump(kind: str) -> str:
    major, minor, patch = (int(x) for x in read_version().split("."))
    new = {"major": f"{major + 1}.0.0", "minor": f"{major}.{minor + 1}.0"}.get(kind, f"{major}.{minor}.{patch + 1}")
    INIT.write_text(re.sub(r'(__version__\s*=\s*")[^"]+', rf"\g<1>{new}", INIT.read_text(encoding="utf-8")), encoding="utf-8")
    readme = ROOT / "README.md"
    text = re.sub(r"badge/version-[\d.]+-", f"badge/version-{new}-", readme.read_text(encoding="utf-8"))
    readme.write_text(re.sub(r'alt="Version [\d.]+"', f'alt="Version {new}"', text), encoding="utf-8")
    return new


def run(*cmd: str, cwd: pathlib.Path = ROOT, **env: str) -> None:
    print("+", " ".join(cmd), flush=True)
    # npm and npx are .cmd files on Windows, which only start by their full name
    subprocess.run([shutil.which(cmd[0]) or cmd[0], *cmd[1:]], cwd=cwd, check=True, env={**os.environ, **env})


def setup_window(work: pathlib.Path, source: pathlib.Path, inner: pathlib.Path, unpacked: pathlib.Path, version: str, out: pathlib.Path) -> None:
    """Pack installer/setup.py with its screens, and put the real installer inside the same file."""
    shutil.rmtree(work, ignore_errors=True)
    (work / "ui").mkdir(parents=True)
    for name in ("app.js", "app.css"):
        shutil.copy2(APP / "dist" / name, work / "ui" / name)
    (work / "ui" / "setup.html").write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>Arena Desktop</title><link rel="stylesheet" href="app.css">'
        '<style>body{margin:0;background:#121210}</style><div id="root"></div>'
        '<script>window.VIEW = { view: "Installer", real: true }</script><script src="app.js"></script></html>', encoding="utf-8")
    size = sum(f.stat().st_size for f in unpacked.rglob("*") if f.is_file())
    (work / "facts.json").write_text(json.dumps({"version": version, "size": size}), encoding="utf-8")
    run(sys.executable, "-m", "PyInstaller", str(source), "--name", "window", "--noconfirm", "--onefile", "--noconsole",
        "--icon", str(ROOT / "assets" / "arena-cli.ico"), "--add-data", f"{work / 'ui'}{os.pathsep}ui",
        "--add-data", f"{work / 'facts.json'}{os.pathsep}.", "--collect-all", "webview",
        "--distpath", str(work), "--workpath", str(work / "build"), "--specpath", str(work))
    # PyInstaller keeps its archive at the end of the program and searches for it from there, so ours goes in front of it.
    # unpack() in setup.py finds it the same way.
    window = (work / "window.exe").read_bytes()
    if window[-88:-80] != b"MEI\014\013\012\013\016":
        sys.exit("PyInstaller changed how it ends its programs. Look at setup_window() and unpack().")
    cut = len(window) - int.from_bytes(window[-80:-76], "big")
    with open(out, "wb") as f, open(inner, "rb") as g:
        f.write(window[:cut])
        shutil.copyfileobj(g, f)
        f.write(struct.pack("<Q", inner.stat().st_size) + b"ARENA-SETUP" + window[cut:])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bump", choices=["patch", "minor", "major"])
    args = ap.parse_args()
    missing = missing_required_modules()
    if missing:
        _fail_missing_modules(missing)
    version = bump(args.bump) if args.bump else read_version()
    print(f"Building Arena Desktop {version} for {SYSTEM}")

    package = APP / "package.json"
    data = json.loads(package.read_text(encoding="utf-8"))
    if data["version"] != version:
        data["version"] = version
        package.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    run(sys.executable, "-m", "PyInstaller", "arena-cli.spec", "--noconfirm",
        "--distpath", str(APP / "engine"), "--workpath", "build/engine", ARENA_ENGINE="1")
    warned_missing = _warned_required_modules()
    if warned_missing:
        _fail_missing_modules(warned_missing)
    if not (APP / "node_modules").is_dir():
        run("npm", "ci", cwd=APP)
    run("node", "build.mjs", cwd=APP)
    smoke_test_engine()
    shutil.rmtree(APP / "release", ignore_errors=True)
    env = {"CSC_IDENTITY_AUTO_DISCOVERY": "false"}
    if SYSTEM == "win":
        # NSIS 3.12, called directly: the default 3.0.4 crashes on newer Windows 11 builds, and the .cmd
        # wrapper that comes with 3.12 loses the quotes around names with a space in them.
        find = "require('app-builder-lib/out/toolsets/windows').getNsisPluginsPath('1.2.1').then((p) => console.log(require('path').dirname(p)))"
        env["ELECTRON_BUILDER_NSIS_DIR"] = subprocess.run([shutil.which("node"), "-e", find], cwd=APP, check=True,
                                                          capture_output=True, text=True).stdout.strip().splitlines()[-1]
        nsis = pathlib.Path(env["ELECTRON_BUILDER_NSIS_DIR"])
        shutil.copy2(nsis.parent / "elevate.exe", nsis)  # the portable build looks for it here
    run("npx", "electron-builder", f"--{SYSTEM}", "--config", "electron-builder.yml", cwd=APP, **env)

    DIST.mkdir(exist_ok=True)
    built = [f for name in MADE for f in sorted((APP / "release").glob(name))]
    if len(built) < len(MADE):
        sys.exit(f"Something is missing. Expected {MADE}, got {[f.name for f in built]}")
    if SYSTEM == "win":
        inner = built[0].rename(APP / "release" / "inner.exe")
        setup_window(ROOT / "build" / "setup", ROOT / "installer" / "setup.py", inner, APP / "release" / "win-unpacked", version, built[0])
    out = [pathlib.Path(shutil.copy2(f, DIST / f.name)) for f in built]
    if SYSTEM == "win":
        out.append(pathlib.Path(shutil.copy2(out[0], DIST / "Arena-Desktop.exe")))
    sums = DIST / "SHA256SUMS.txt"
    lines = dict(reversed(x.split("  ", 1)) for x in sums.read_text(encoding="utf-8").splitlines() if "  " in x) if sums.exists() else {}
    lines = {name: h for name, h in lines.items() if (DIST / name).is_file()}  # keep the ones other systems built
    lines.update({f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in out})
    sums.write_text("".join(f"{h}  {name}\n" for name, h in sorted(lines.items())), encoding="utf-8")
    print(f"\nDone. In {DIST}:")
    for f in out:
        print(f"  {f.name}  {f.stat().st_size / 2**20:.0f} MB")
    print(f"Upload every file in dist/ to a GitHub release tagged v{version}.")
    print("Write its description as plain bullet points: the app shows them as what's new.")


if __name__ == "__main__":
    main()
