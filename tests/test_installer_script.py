"""The Windows installer must never load StdUtils.dll: it crashes on Windows 11 26H2 while it's being unloaded."""
import re
from pathlib import Path

DESKTOP = Path(__file__).resolve().parents[1] / "desktop"
OURS = (DESKTOP / "installer" / "installer.nsh").read_text(encoding="utf-8")


def test_every_stdutils_job_the_packager_uses_is_replaced():
    packager = DESKTOP / "node_modules" / "app-builder-lib"
    if not packager.is_dir():  # the engine's test machines don't install the desktop packages
        used = {"TestParameter", "GetAllParameters", "GetParentPath", "ExecShellAsUser"}
    else:
        nsis = packager / "templates" / "nsis"
        files = [f for f in nsis.rglob("*.ns[hi]") if f.name not in ("StdUtils.nsh", "portable.nsi")]
        text = "\n".join(f.read_text(encoding="utf-8") for f in files) + (
            packager / "out" / "targets" / "nsis" / "nsisScriptGenerator.js").read_text(encoding="utf-8")
        used = set(re.findall(r"StdUtils\.(\w+)\}", text)) - {"GetParameter", "HashFile"}  # only for web installers
    names = {"TestParameter": "TestParameter", "GetAllParameters": "GetAllParams",
             "GetParentPath": "GetParentPath", "ExecShellAsUser": "ExecShlUser"}
    assert used <= set(names), f"electron-builder uses StdUtils for more now: {used - set(names)}"
    for name in names.values():
        assert f"!macroundef _StdU_{name}" in OURS and f"!macro _StdU_{name} " in OURS
    assert "StdUtils::" not in OURS
