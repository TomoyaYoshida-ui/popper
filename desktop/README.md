# Popper Desktop

Native Windows Electron shell for **Popper** — zero browser address bar, zero manual `popper serve` commands.

## Quick Start

From PowerShell:

```powershell
.\desktop\start-popper-desktop.ps1
```

Optional flags:
- `-RebuildFrontend`: force a fresh `frontend/dist` build before launching.
- `-Workspace <path>`: point the auto-managed backend at a specific Popper workspace directory.

Or run directly from `desktop/`:

```powershell
cd desktop
npm install
npm start
```

## Architecture

- **Auto-managed Python backend (`main.cjs`)**:
  - Allocates an ephemeral loopback port (`127.0.0.1`).
  - Ensures a default workspace exists (`.acceptance/desktop-workspace` inside a repo checkout, or `%LOCALAPPDATA%\PopperDesktop\workspace` otherwise) and auto-initializes it with `popper demo init` if empty.
  - Spawns `popper.exe serve <workspace> --port <port> --trusted-local` with `POPPER_WORKBENCH_SHOWCASE_DIR` pointed to `.acceptance/first-proof-carrying-paper` when present.
  - Polls `http://127.0.0.1:<port>/api/session` until HTTP 200 before revealing the frameless Obsidian window on `ready-to-show` (zero white flash).
  - Terminates the full Python process tree (`taskkill /PID <pid> /T /F` on Windows) on quit or window close.
- **Sandboxed Preload Bridge (`preload.cjs`)**:
  - `contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`.
  - Exposes `window.popperDesktop`:
    - `isDesktop: true`
    - `selectDirectory(options?)` -> `{ canceled, path }`
    - `openExternal(url)` -> strictly `https://` only (rejects `file://`, `javascript:`, `http:`, etc.)
    - `revealPath(targetPath)` -> strictly validated local filesystem reveal in Explorer
    - `getAppInfo()` -> `{ isDesktop, version, platform, backendUrl, showcaseAvailable }`
    - `setTitleBarTheme({ color, symbolColor, height? })` -> syncs native Windows `titleBarOverlay`

## Smoke Tests

```powershell
cd desktop
npm test
```
