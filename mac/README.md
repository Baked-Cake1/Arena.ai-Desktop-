# Mac port (M-series)

Everything that exists only for the Apple silicon (arm64) Mac version goes in this folder: scripts, packaging files, icons and notes.

Tests for it go in [`tests/mac/`](../tests/mac/).

- `native.py`: what the Python engine does differently on a Mac. It finds Homebrew's tools, keeps the hidden arena.ai page at full speed, swaps sign-in cookies and opens the file dialog.

## Build it

On an M-series Mac with Python 3.11 and Node 22 or newer:

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install --require-hashes -r requirements-dev.lock && pip install pyinstaller
python scripts/build.py
```

This makes `dist/Arena-Desktop-mac-arm64.dmg`. It is signed without an Apple Developer account, so on another Mac the first start has to be allowed under System Settings > Privacy & Security.

## Shared files

Some Mac code has to stay in files shared with Windows and Linux:

| File | What it does on a Mac |
| --- | --- |
| `scripts/build.py` | Builds `Arena-Desktop-mac-<arch>.dmg` |
| `desktop/electron-builder.yml` | The `mac` and `dmg` packaging settings |
| `desktop/electron/main.cjs` | Window behaviour, memory use |
| `arena/desktop.py`, `arena/engine.py`, `arena/web/server/devtools.py` | Call `native.py` |
| `arena/auth.py` | Finds installed browsers |
| `arena/connector_setup.py`, `arena/connectors.py` | Connector setup |
| `arena/hardware.py` | Detects the chip and memory |
| `arena/local_models.py` | Picks the arm64 llama.cpp download |
| `arena/updater.py` | Picks and checks the Mac update file |
