"""Optional external components (v5.5): detection + guided installation.

The app itself is a single EXE and needs none of these for normal chats.
They unlock specific features and are installed only on explicit request:

- cloudflared  - Agent Gateway (temporary Cloudflare Quick Tunnel).
                 One official .exe, version + SHA-256 pinned below,
                 verified after download, kept in <config>/bin.
- Node.js      - local MCP servers started with npx. Detection + winget
                 or the official download page.
- Python       - local MCP servers run as Python scripts. Same deal.
- WebView2     - the app window itself. Detection + Microsoft bootstrapper.
- uv, Docker   - MCP servers started with uvx / docker (v1.8.0).

Package installs try winget, then Chocolatey; with neither, the user picks
PowerShell (official script, uv only) or the download page.

Nothing here ever downloads or runs anything silently.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from arena.config import CONFIG_DIR

BIN_DIR = CONFIG_DIR / "bin"

CLOUDFLARED_VERSION = "2026.12.2"
CLOUDFLARED_URL = (f"https://github.com/cloudflare/cloudflared/releases/download/"
                   f"{CLOUDFLARED_VERSION}/cloudflared-windows-amd64.exe")
CLOUDFLARED_SHA256 = "6957105acaf646bd45a85f651057bde93738a7124dc41d6324f8abfe530a7264"
CLOUDFLARED_SIZE = 56006800

# Update checks ask GitHub for the newest cloudflared release, then reuse the
# same download + SHA-256 verify + replace flow as the first install. The
# answer is cached for a day (releases are monthly); `force` bypasses it.
CLOUDFLARED_API = "https://api.github.com/repos/cloudflare/cloudflared/releases/latest"
CLOUDFLARED_CHECK_TTL = 24 * 3600
_latest_cache: Dict[str, Any] = {"t": 0.0, "data": None}

WEBVIEW2_BOOTSTRAPPER_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
NODE_DOWNLOAD_URL = "https://nodejs.org/en/download"
PYTHON_DOWNLOAD_URL = "https://www.python.org/downloads/windows/"

_lock = threading.Lock()
_jobs: Dict[str, Dict[str, Any]] = {}
_version_cache: Dict[str, Any] = {}


def _is_windows() -> bool:
    return sys.platform.startswith("win")


def cloudflared_path() -> Optional[Path]:
    managed = BIN_DIR / ("cloudflared.exe" if _is_windows() else "cloudflared")
    if managed.is_file():
        return managed
    found = shutil.which("cloudflared")
    return Path(found) if found else None


def _run_version(args: List[str], cache_key: str) -> Optional[str]:
    # Keyed by the executable's mtime+size too, so replacing the binary (an
    # update) can never keep reporting the old version.
    stat_key = ""
    try:
        size = Path(args[0]).stat()
        stat_key = f":{size.st_mtime_ns}:{size.st_size}"
    except Exception:
        pass
    key = f"{cache_key}{stat_key}"
    if key in _version_cache:
        return _version_cache[key]
    version = None
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=8)
        text = (proc.stdout or proc.stderr or "").strip().splitlines()
        if text:
            version = text[0].strip()[:80]
    except Exception:
        version = None
    _version_cache[key] = version
    return version


def _cf_managed_path() -> Path:
    return BIN_DIR / ("cloudflared.exe" if _is_windows() else "cloudflared")


def _cf_is_managed(path: Any) -> bool:
    """True when `path` is the copy this app downloaded into <config>/bin —
    the only copy the in-app Update button may replace."""
    if not path:
        return False
    try:
        return str(Path(path)) == str(_cf_managed_path())
    except Exception:
        return False


def _cf_installed_version() -> Optional[str]:
    cf = cloudflared_path()
    if not cf:
        return None
    raw = _run_version([str(cf), "--version"], "cloudflared") or ""
    return raw.replace("cloudflared version ", "").strip() or None


def _cf_is_newer(latest: Optional[str], current: Optional[str]) -> bool:
    if not latest or not current:
        return False
    try:
        from arena.updater import version_tuple
    except Exception:  # pragma: no cover - updater is part of the app
        def version_tuple(v: Any) -> tuple:  # type: ignore[no-redef]
            parts = []
            for bit in str(v or "").lstrip("v").split("."):
                digits = "".join(c for c in bit if c.isdigit())
                parts.append(int(digits) if digits else 0)
            return tuple(parts) or (0,)
    return version_tuple(latest) > version_tuple(current)


def _cf_asset_name() -> str:
    import platform
    machine = platform.machine().lower()
    if _is_windows():
        return ("cloudflared-windows-386.exe" if machine in ("x86", "i386", "i686")
                else "cloudflared-windows-amd64.exe")
    if sys.platform == "darwin":
        return ("cloudflared-darwin-arm64.tgz" if machine in ("arm64", "aarch64")
                else "cloudflared-darwin-amd64.tgz")
    return ("cloudflared-linux-arm64" if machine in ("arm64", "aarch64")
            else "cloudflared-linux-amd64")


def _fetch_latest_cloudflared() -> Dict[str, Any]:
    """Ask GitHub for the newest cloudflared release and this platform's asset."""
    req = urllib.request.Request(
        CLOUDFLARED_API,
        headers={"Accept": "application/vnd.github+json",
                 "User-Agent": f"ArenaDesktop/{CLOUDFLARED_VERSION}"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    version = str(payload.get("tag_name") or "").lstrip("v")
    asset_name = _cf_asset_name()
    asset = next((a for a in payload.get("assets") or []
                  if isinstance(a, dict) and a.get("name") == asset_name), None)
    if not version or asset is None:
        raise ValueError(f"Latest cloudflared release has no {asset_name} asset.")
    digest = str(asset.get("digest") or "")
    sha256 = (digest.split(":", 1)[1] if ":" in digest else digest).strip().lower()
    return {"version": version, "url": asset.get("browser_download_url"),
            "sha256": sha256, "size": asset.get("size"), "asset": asset_name,
            "published_at": payload.get("published_at")}


def _latest_cloudflared(force: bool = False) -> tuple:
    """(latest release info, error) — cached for CLOUDFLARED_CHECK_TTL seconds.
    A failed refresh falls back to the cached answer when there is one."""
    now = time.time()
    if not force and _latest_cache["data"] and now - _latest_cache["t"] < CLOUDFLARED_CHECK_TTL:
        return dict(_latest_cache["data"]), None
    try:
        data = _fetch_latest_cloudflared()
        _latest_cache.update(t=now, data=data)
        return dict(data), None
    except Exception as e:
        cached = dict(_latest_cache["data"]) if _latest_cache["data"] else None
        return cached, f"{type(e).__name__}: {e}"


def check_cloudflared_update(force: bool = False) -> Dict[str, Any]:
    """Is a newer cloudflared available? Never raises: offline just sets error."""
    cf = cloudflared_path()
    current = _cf_installed_version()
    info, error = _latest_cloudflared(force)
    latest = info.get("version") if info else None
    managed = _cf_is_managed(cf) if cf else False
    return {
        "installed": cf is not None,
        "managed": managed,
        "current": current,
        "latest": latest,
        "update_available": bool(cf and latest and _cf_is_newer(latest, current)),
        "can_update": bool(cf and managed and _is_windows() and info
                           and info.get("url") and info.get("sha256")),
        "checked_at": _latest_cache["t"] or None,
        "error": error,
        "asset": info.get("asset") if info else _cf_asset_name(),
        "size": info.get("size") if info else None,
    }


def _webview2_version() -> Optional[str]:
    if not _is_windows():
        return None
    try:
        import winreg
    except Exception:
        return None
    client = r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (0, getattr(winreg, "KEY_WOW64_32KEY", 0)):
            try:
                with winreg.OpenKey(root, client, 0, winreg.KEY_READ | view) as key:
                    value, _ = winreg.QueryValueEx(key, "pv")
                    if value and str(value) != "0.0.0.0":
                        return str(value)
            except OSError:
                continue
    return None


# How each package can be installed: winget id, Chocolatey id, official
# PowerShell one-liner (shown in a visible window) and the download page.
PACKAGES: Dict[str, Dict[str, str]] = {
    "node": {"winget": "OpenJS.NodeJS.LTS", "choco": "nodejs-lts", "url": "https://nodejs.org/en/download"},
    "python": {"winget": "Python.Python.3.12", "choco": "python312", "url": "https://www.python.org/downloads/windows/"},
    "uv": {"winget": "astral-sh.uv", "choco": "uv", "url": "https://docs.astral.sh/uv/getting-started/installation/",
           "script": "irm https://astral.sh/uv/install.ps1 | iex"},
    "docker": {"winget": "Docker.DockerDesktop", "choco": "docker-desktop",
               "url": "https://docs.docker.com/desktop/setup/install/windows-install/"},
}


def install_methods(cid: str) -> List[str]:
    """Usable ways to install a package here, best first."""
    pkg = PACKAGES.get(cid)
    if not pkg:
        return []
    methods = []
    if _is_windows():
        if shutil.which("winget"):
            methods.append("winget")
        if shutil.which("choco"):
            methods.append("choco")
        if pkg.get("script") and (shutil.which("powershell") or shutil.which("pwsh")):
            methods.append("powershell")
    return methods + ["browser"]


def _package_entry(cid: str, name: str, purpose: str, exe: Optional[str], version_args: List[str], note: str) -> Dict[str, Any]:
    methods = install_methods(cid)
    auto = next((m for m in methods if m in ("winget", "choco")), None)
    sources = {"winget": f"winget ({PACKAGES[cid]['winget']})", "choco": f"Chocolatey ({PACKAGES[cid]['choco']})"}
    return {
        "id": cid, "name": name, "purpose": purpose,
        "installed": exe is not None,
        "version": _run_version([exe, *version_args], cid) if exe else None,
        "path": exe,
        "install_kind": auto or ("choose" if len(methods) > 1 else "link"),
        "methods": methods,
        "source": sources.get(auto or "", PACKAGES[cid]["url"]),
        "note": note,
    }


def detect() -> List[Dict[str, Any]]:
    """Current status of every known component (cheap enough for a settings tab)."""
    cf = cloudflared_path()
    cf_version = _run_version([str(cf), "--version"], "cloudflared") if cf else None
    cf_clean = (cf_version or "").replace("cloudflared version ", "").strip() or None
    cf_latest = (_latest_cache.get("data") or {}).get("version")
    cf_managed = _cf_is_managed(cf) if cf else False
    node = shutil.which("node")
    python = shutil.which("py") or shutil.which("python")
    webview2 = _webview2_version()
    return [
        {
            "id": "cloudflared", "name": "cloudflared (Cloudflare Tunnel)",
            "purpose": "Agent Gateway: the temporary secure tunnel that lets the Arena "
                       "Agent reach MCP servers on this computer.",
            "installed": cf is not None,
            "version": cf_clean,
            "managed": cf_managed,
            "latest_version": cf_latest,
            "update_available": (_cf_is_newer(cf_latest, cf_clean)
                                 if cf and cf_latest else None),
            "can_update": bool(cf and cf_managed and _is_windows()),
            "path": str(cf) if cf else None,
            "install_kind": "download" if _is_windows() else "unsupported",
            "size_mb": round(CLOUDFLARED_SIZE / 1048576),
            "source": "github.com/cloudflare/cloudflared (official release, SHA-256 verified)",
            "note": "Single file, no administrator rights. Some antivirus tools flag "
                    "cloudflared because tunnel tools are dual-use; this copy is the "
                    "official Cloudflare build and its checksum is verified.",
        },
        _package_entry("node", "Node.js", "Local MCP servers installed with npx (most presets).",
                       node, ["--version"], "Only needed if you add npx-based MCP servers."),
        _package_entry("python", "Python", "Local MCP servers that run as Python scripts.", python, ["--version"],
                       "The app carries its own Python internally; user MCP scripts use the system one."),
        _package_entry("uv", "uv (Astral)", "MCP servers started with uvx: Git, Fetch, Blender, Tripo, Ghidra and more.",
                       shutil.which("uvx") or shutil.which("uv"), ["--version"],
                       "Small single tool; no administrator rights with winget or PowerShell."),
        _package_entry("docker", "Docker Desktop", "MCP servers shipped as containers (GitHub's official server).",
                       shutil.which("docker"), ["--version"],
                       "Large install; needs WSL 2 and a restart. Only for Docker-based presets."),
        {
            "id": "webview2", "name": "Microsoft Edge WebView2 Runtime",
            "purpose": "Renders the app window and the arena.ai session window.",
            "installed": webview2 is not None,
            "version": webview2,
            "path": None,
            "install_kind": "bootstrapper" if _is_windows() else "unsupported",
            "source": "Microsoft (Evergreen bootstrapper)",
            "note": "Comes with Windows 11 and Microsoft Edge; almost always present.",
        },
    ]


def install_status() -> Dict[str, Any]:
    with _lock:
        return {"jobs": {cid: dict(job) for cid, job in _jobs.items()}}


def _set_job(cid: str, **updates: Any) -> None:
    with _lock:
        job = _jobs.setdefault(cid, {"id": cid, "state": "idle", "progress": 0, "error": None})
        job.update(updates)


def _download(url: str, dest: Path, cid: str) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "ArenaDesktop-Components"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        with open(dest, "wb") as fh:
            while True:
                chunk = resp.read(262144)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if total:
                    _set_job(cid, progress=min(99, int(done * 100 / total)))


def _job_busy(cid: str) -> bool:
    with _lock:
        return ((_jobs.get(cid) or {}).get("state") == "downloading")


def _verified_download(url: str, sha256: str, cid: str) -> Optional[Path]:
    """Download to the temp file and verify its SHA-256. Returns the temp
    path, or None (job marked error, temp deleted) on a checksum mismatch."""
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BIN_DIR / "cloudflared.download"
    _download(url, tmp, cid)
    digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
    if sha256 and digest.lower() != str(sha256).lower():
        tmp.unlink(missing_ok=True)
        _set_job(cid, state="error", progress=0,
                 error="Downloaded file failed SHA-256 verification and was deleted.")
        return None
    return tmp


def _clear_cf_version_cache() -> None:
    for key in [k for k in _version_cache if k.startswith("cloudflared")]:
        _version_cache.pop(key, None)


def _install_cloudflared() -> None:
    cid = "cloudflared"
    try:
        tmp = _verified_download(CLOUDFLARED_URL, CLOUDFLARED_SHA256, cid)
        if tmp is None:
            return
        target = BIN_DIR / "cloudflared.exe"
        os.replace(tmp, target)
        _clear_cf_version_cache()
        _set_job(cid, state="done", progress=100, error=None)
    except Exception as e:  # network/disk/AV problems: report, never crash
        _set_job(cid, state="error", progress=0, error=f"{type(e).__name__}: {e}")


def _update_cloudflared(info: Dict[str, Any], before_replace: Any = None,
                        after_replace: Any = None) -> None:
    """Replace the managed cloudflared with `info` (a verified latest-release
    record). The gateway hooks stop the tunnel right before the file swap
    (Windows locks a running .exe) and restart it afterwards; a download
    failure leaves the running tunnel untouched. A binary that does not
    report the expected version is rolled back to the previous copy."""
    cid = "cloudflared"
    target = BIN_DIR / "cloudflared.exe"
    backup = BIN_DIR / "cloudflared.exe.bak"
    replaced = False
    try:
        tmp = _verified_download(str(info.get("url") or ""), str(info.get("sha256") or ""), cid)
        if tmp is None:
            return
        if before_replace:
            before_replace()
        if target.is_file():
            shutil.copy2(target, backup)
        os.replace(tmp, target)
        replaced = True
        _clear_cf_version_cache()
        got = (_run_version([str(target), "--version"], "cloudflared") or "")
        got = got.replace("cloudflared version ", "").strip()
        if info.get("version") and info["version"] not in got:
            if backup.is_file():
                os.replace(backup, target)
                _clear_cf_version_cache()
            _set_job(cid, state="error", progress=0,
                     error=f"The new cloudflared did not report version {info['version']}; "
                           "the previous copy was restored.")
            return
        backup.unlink(missing_ok=True)
        _latest_cache.update(t=time.time(), data=dict(info))
        _set_job(cid, state="done", progress=100, error=None, version=info.get("version"))
    except Exception as e:  # network/disk/AV problems: report, never crash
        if replaced and backup.is_file():
            try:
                os.replace(backup, target)
                _clear_cf_version_cache()
            except Exception:
                pass
        _set_job(cid, state="error", progress=0, error=f"{type(e).__name__}: {e}")
    finally:
        if after_replace:
            try:
                after_replace()
            except Exception:
                pass


def start_update_cloudflared(before_replace: Any = None,
                             after_replace: Any = None) -> Dict[str, Any]:
    """Kick off an in-app cloudflared update of the managed copy only.
    A system-wide copy (winget/Chocolatey/PATH) is never overwritten."""
    cf = cloudflared_path()
    if cf is None:
        return {"ok": False, "error": "cloudflared is not installed yet."}
    if not _cf_is_managed(cf):
        return {"ok": False, "code": "unmanaged",
                "error": "This cloudflared is installed system-wide, so Arena only updates its own "
                         "managed copy. Install the managed copy to update it here, or update the "
                         "system copy with winget or Chocolatey."}
    if not _is_windows():
        return {"ok": False, "error": "Updating cloudflared in the app is only supported on Windows."}
    info = check_cloudflared_update()
    if not info.get("latest"):
        suffix = f" {info['error']}" if info.get("error") else ""
        return {"ok": False, "error": f"Couldn't check for a newer cloudflared.{suffix}"}
    if not info.get("update_available"):
        return {"ok": True, "already": True, "version": info.get("current")}
    full, _err = _latest_cloudflared()
    if not full or not full.get("url") or not full.get("sha256"):
        return {"ok": False, "error": "The latest cloudflared release has no verified download."}
    if _job_busy("cloudflared"):
        return {"ok": True, "already": True}
    _set_job("cloudflared", state="downloading", progress=0, error=None)
    threading.Thread(target=_update_cloudflared, args=(full, before_replace, after_replace),
                     daemon=True).start()
    return {"ok": True, "updating": True, "version": full.get("version")}


def _spawn_console(args: List[str]) -> None:
    """Run an installer in its own visible console so the user sees and can answer it."""
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if _is_windows() else 0
    subprocess.Popen(args, creationflags=flags, close_fds=True)


def _install_package(cid: str, method: str) -> None:
    pkg = PACKAGES[cid]
    try:
        if method == "winget":
            _spawn_console(["winget", "install", "-e", "--id", pkg["winget"],
                            "--accept-source-agreements", "--accept-package-agreements"])
        elif method == "choco":
            # Chocolatey needs administrator rights: Windows shows its UAC prompt.
            _spawn_console(["powershell", "-NoProfile", "-Command",
                            "Start-Process choco -Verb RunAs -ArgumentList 'install','" + pkg["choco"] + "','-y'"])
        elif method == "powershell":
            _spawn_console(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-NoExit", "-Command", pkg["script"]])
        _set_job(cid, state="installer_started", progress=100, error=None,
                 hint="Finish the installer window, then press Check again.")
    except Exception as e:
        _set_job(cid, state="error", progress=0, error=f"{type(e).__name__}: {e}")


def _spawn_detached(args: List[str]) -> None:
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) if _is_windows() else 0
    subprocess.Popen(args, creationflags=flags, close_fds=True)


def _install_winget(cid: str, package: str) -> None:
    try:
        _spawn_detached(["winget", "install", "-e", "--id", package,
                         "--accept-source-agreements", "--accept-package-agreements"])
        _set_job(cid, state="installer_started", progress=100, error=None,
                 hint="Complete the installer window; this page detects it afterwards.")
    except Exception as e:
        _set_job(cid, state="error", progress=0, error=f"{type(e).__name__}: {e}")


def _install_webview2() -> None:
    cid = "webview2"
    try:
        BIN_DIR.mkdir(parents=True, exist_ok=True)
        dest = BIN_DIR / "MicrosoftEdgeWebview2Setup.exe"
        _download(WEBVIEW2_BOOTSTRAPPER_URL, dest, cid)
        _spawn_detached([str(dest)])
        _set_job(cid, state="installer_started", progress=100, error=None,
                 hint="Complete the Microsoft installer, then restart Arena Desktop.")
    except Exception as e:
        _set_job(cid, state="error", progress=0, error=f"{type(e).__name__}: {e}")


def start_install(cid: str, method: Optional[str] = None, managed: bool = False) -> Dict[str, Any]:
    """Kick off installation; returns immediately with the job, a URL to open, or
    {"choose": [...]} when nothing can install it without asking the user how.
    `managed=True` for cloudflared installs the app's own copy alongside a
    system-wide one (the copy the Update button manages)."""
    components = {c["id"]: c for c in detect()}
    comp = components.get(cid)
    if comp is None:
        return {"ok": False, "error": f"Unknown component: {cid}"}
    take_managed_copy = managed and cid == "cloudflared" and not comp.get("managed")
    if comp["installed"] and not take_managed_copy:
        return {"ok": True, "already": True}
    if cid in PACKAGES:
        methods = comp.get("methods") or ["browser"]
        if method is None and comp["install_kind"] in ("winget", "choco"):
            method = comp["install_kind"]
        if method is None:
            if methods == ["browser"]:
                return {"ok": True, "open_url": PACKAGES[cid]["url"]}
            return {"ok": True, "choose": methods, "name": comp["name"], "url": PACKAGES[cid]["url"]}
        if method not in methods:
            return {"ok": False, "error": f"{method} is not available on this computer."}
        if method == "browser":
            return {"ok": True, "open_url": PACKAGES[cid]["url"]}
        _install_package(cid, method)
        return {"ok": True, "method": method}
    kind = comp["install_kind"]
    if kind == "unsupported":
        return {"ok": False, "error": "Automatic installation is only supported on Windows."}
    with _lock:
        current = _jobs.get(cid) or {}
        if current.get("state") == "downloading":
            return {"ok": True, "already": True}
    _set_job(cid, state="downloading", progress=0, error=None)
    if cid == "cloudflared":
        threading.Thread(target=_install_cloudflared, daemon=True).start()
    elif cid == "webview2":
        threading.Thread(target=_install_webview2, daemon=True).start()
    else:
        return {"ok": False, "error": f"No installer for: {cid}"}
    return {"ok": True}


def repair_node() -> Dict[str, Any]:
    """Reinstall Node.js over a broken copy (npm missing files). Visible console, user can watch."""
    if not shutil.which("winget"):
        return {"ok": False, "error": "winget is not available. Download Node.js from nodejs.org and run its installer; choose Repair."}
    _spawn_console(["winget", "install", "-e", "--id", PACKAGES["node"]["winget"], "--force",
                    "--accept-source-agreements", "--accept-package-agreements"])
    _set_job("node", state="installer_started", progress=100, error=None)
    return {"ok": True, "method": "winget"}
