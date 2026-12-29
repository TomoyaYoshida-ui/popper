'use strict';

const fs = require('node:fs');
const http = require('node:http');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const { spawn, spawnSync } = require('node:child_process');

const pkg = require('./package.json');

const TITLEBAR_DEFAULT_HEIGHT = 42;
const HEX_COLOR_RE = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/;
const CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;
const URL_SCHEME_RE = /^[a-zA-Z][a-zA-Z0-9+.-]*:/;

/**
 * Strictly validates that a URL uses the https:// scheme with a valid host.
 * Rejects http://, file://, javascript:, data:, vbscript:, malformed strings, etc.
 */
function assertSafeHttpsUrl(rawUrl) {
  if (typeof rawUrl !== 'string') {
    throw new Error('External URL must be a string');
  }
  const trimmed = rawUrl.trim();
  if (!trimmed || trimmed.length > 2048 || CONTROL_CHAR_RE.test(trimmed)) {
    throw new Error('External URL is empty, too long, or contains control characters');
  }
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error('External URL is malformed');
  }
  if (parsed.protocol !== 'https:') {
    throw new Error(`Blocked non-HTTPS external URL protocol: ${parsed.protocol}`);
  }
  if (!parsed.hostname) {
    throw new Error('External URL must include a hostname');
  }
  return parsed.toString();
}

/**
 * Validates a local filesystem path before passing it to shell.showItemInFolder.
 * Throws on unsafe inputs (non-string, control chars, URL schemes, UNC shares).
 * Returns { valid: true, exists: boolean, resolvedPath: string }.
 */
function validateRevealPath(targetPath, { existsSync = fs.existsSync } = {}) {
  if (typeof targetPath !== 'string') {
    throw new Error('Reveal path must be a string');
  }
  const trimmed = targetPath.trim();
  if (!trimmed || trimmed.length > 1024 || CONTROL_CHAR_RE.test(trimmed)) {
    throw new Error('Reveal path is empty, too long, or contains control characters');
  }
  // Block UNC network shares (\\server\share or //server/share)
  if (trimmed.startsWith('\\\\') || trimmed.startsWith('//')) {
    throw new Error('UNC network paths are not allowed');
  }
  // Block URL schemes (allow Windows drive letters like C:\ or C:/)
  const isWindowsDrive = /^[a-zA-Z]:[\\/]/.test(trimmed);
  if (!isWindowsDrive && URL_SCHEME_RE.test(trimmed)) {
    throw new Error('URL schemes are not valid local filesystem paths');
  }
  const resolvedPath = path.resolve(trimmed);
  if (resolvedPath.startsWith('\\\\') || resolvedPath.startsWith('//')) {
    throw new Error('Resolved UNC network paths are not allowed');
  }
  const exists = Boolean(existsSync(resolvedPath));
  return { valid: true, exists, resolvedPath };
}

/**
 * Validates and normalizes titleBarOverlay theme payload from renderer.
 */
function validateTitleBarTheme(theme) {
  if (!theme || typeof theme !== 'object') {
    throw new Error('Titlebar theme must be an object');
  }
  const { color, symbolColor, height } = theme;
  if (typeof color !== 'string' || !HEX_COLOR_RE.test(color.trim())) {
    throw new Error('Titlebar theme.color must be a valid hex color');
  }
  if (typeof symbolColor !== 'string' || !HEX_COLOR_RE.test(symbolColor.trim())) {
    throw new Error('Titlebar theme.symbolColor must be a valid hex color');
  }
  let normalizedHeight = TITLEBAR_DEFAULT_HEIGHT;
  if (height !== undefined) {
    if (typeof height !== 'number' || !Number.isFinite(height)) {
      throw new Error('Titlebar theme.height must be a finite number');
    }
    normalizedHeight = Math.max(28, Math.min(64, Math.round(height)));
  }
  return {
    color: color.trim(),
    symbolColor: symbolColor.trim(),
    height: normalizedHeight,
  };
}

/**
 * Finds an available TCP port bound to loopback (127.0.0.1).
 */
function findFreePort(host = '127.0.0.1') {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on('error', reject);
    server.listen(0, host, () => {
      const addr = server.address();
      const port = addr && typeof addr === 'object' ? addr.port : 0;
      server.close((closeErr) => {
        if (closeErr) return reject(closeErr);
        if (!port) return reject(new Error('Failed to allocate a free TCP port'));
        resolve(port);
      });
    });
  });
}

/**
 * Resolves paths for the Popper CLI binary, workspace directory, and showcase directory.
 */
function resolvePopperPaths({
  desktopDir = __dirname,
  env = process.env,
  platform = process.platform,
  existsSync = fs.existsSync,
} = {}) {
  const repoRoot = path.resolve(desktopDir, '..');
  const isRepoCheckout =
    existsSync(path.join(repoRoot, 'pyproject.toml')) &&
    existsSync(path.join(repoRoot, 'popper'));

  const candidateBins = [];
  if (env.POPPER_DESKTOP_BACKEND_BIN) {
    candidateBins.push(path.resolve(env.POPPER_DESKTOP_BACKEND_BIN));
  }
  if (platform === 'win32') {
    candidateBins.push(
      path.join(repoRoot, '.venv-reliability', 'Scripts', 'popper.exe'),
      path.join(repoRoot, '.venv', 'Scripts', 'popper.exe')
    );
  } else {
    candidateBins.push(
      path.join(repoRoot, '.venv-reliability', 'bin', 'popper'),
      path.join(repoRoot, '.venv', 'bin', 'popper')
    );
  }

  let popperBin = candidateBins.find((candidate) => existsSync(candidate));
  if (!popperBin) {
    popperBin = platform === 'win32' ? 'popper.exe' : 'popper';
  }

  let workspaceDir;
  if (env.POPPER_DESKTOP_WORKSPACE && env.POPPER_DESKTOP_WORKSPACE.trim()) {
    workspaceDir = path.resolve(env.POPPER_DESKTOP_WORKSPACE.trim());
  } else if (isRepoCheckout) {
    workspaceDir = path.join(repoRoot, '.acceptance', 'desktop-workspace');
  } else {
    const localAppData = env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local');
    workspaceDir = path.join(localAppData, 'PopperDesktop', 'workspace');
  }

  const showcaseCandidate =
    env.POPPER_WORKBENCH_SHOWCASE_DIR && env.POPPER_WORKBENCH_SHOWCASE_DIR.trim()
      ? path.resolve(env.POPPER_WORKBENCH_SHOWCASE_DIR.trim())
      : path.join(repoRoot, '.acceptance', 'first-proof-carrying-paper');
  const showcaseDir = existsSync(showcaseCandidate) ? showcaseCandidate : null;

  return {
    repoRoot,
    isRepoCheckout,
    popperBin,
    workspaceDir,
    showcaseDir,
    showcaseAvailable: Boolean(showcaseDir),
  };
}

/**
 * Checks whether a directory is already a valid Popper experiment or reproduction workspace.
 */
function isInitializedPopperWorkspace(workspaceDir, { existsSync = fs.existsSync } = {}) {
  return (
    existsSync(path.join(workspaceDir, '.popper', 'state.db')) ||
    existsSync(path.join(workspaceDir, '.popper-reproduction', 'state.json')) ||
    existsSync(path.join(workspaceDir, '.popper-reproduction', 'events.sqlite'))
  );
}

/**
 * Ensures the target workspace directory exists and has a valid Popper state store.
 * If missing, initializes it cleanly via `popper demo init <workspaceDir>`.
 */
function ensurePopperWorkspace({
  workspaceDir,
  popperBin,
  env = process.env,
  existsSync = fs.existsSync,
  mkdirSync = fs.mkdirSync,
  readdirSync = fs.readdirSync,
  spawnSyncFn = spawnSync,
}) {
  if (isInitializedPopperWorkspace(workspaceDir, { existsSync })) {
    return { workspaceDir, initialized: false };
  }

  mkdirSync(path.dirname(workspaceDir), { recursive: true });
  if (existsSync(workspaceDir)) {
    const entries = readdirSync(workspaceDir);
    if (entries.length > 0) {
      throw new Error(
        `Workspace directory "${workspaceDir}" is not empty and is not an initialized Popper workspace`
      );
    }
  }

  const result = spawnSyncFn(popperBin, ['demo', 'init', workspaceDir], {
    env: { ...env, PYTHONUNBUFFERED: '1' },
    encoding: 'utf8',
    windowsHide: true,
    timeout: 30000,
  });

  if (result.error) {
    throw new Error(`Failed to run "${popperBin} demo init": ${result.error.message}`);
  }
  if (result.status !== 0) {
    const detail = (result.stderr || result.stdout || '').trim();
    throw new Error(
      `Failed to initialize Popper workspace (exit ${result.status}): ${detail || 'unknown error'}`
    );
  }
  return { workspaceDir, initialized: true };
}

/**
 * Builds spawn arguments and environment variables for `popper serve`.
 */
function buildBackendLaunchSpec({ popperBin, workspaceDir, port, showcaseDir, env = process.env }) {
  const args = ['serve', workspaceDir, '--port', String(port), '--trusted-local'];
  const childEnv = {
    ...env,
    PYTHONUNBUFFERED: '1',
  };
  if (showcaseDir) {
    childEnv.POPPER_WORKBENCH_SHOWCASE_DIR = showcaseDir;
  }
  return {
    command: popperBin,
    args,
    options: {
      env: childEnv,
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    },
  };
}

/**
 * Spawns the local Popper Python backend process and collects a rolling log buffer.
 */
function spawnPopperBackend(spec, { spawnFn = spawn } = {}) {
  const child = spawnFn(spec.command, spec.args, spec.options);
  const logs = [];
  const pushLog = (streamName, chunk) => {
    const text = String(chunk || '').trim();
    if (!text) return;
    for (const line of text.split(/\r?\n/)) {
      logs.push(`[${streamName}] ${line}`);
      if (logs.length > 60) logs.shift();
    }
  };
  if (child.stdout) {
    child.stdout.on('data', (chunk) => pushLog('stdout', chunk));
  }
  if (child.stderr) {
    child.stderr.on('data', (chunk) => pushLog('stderr', chunk));
  }
  return { child, getLogs: () => logs.join('\n') };
}

/**
 * Single HTTP GET probe against /api/session returning status code or null on network error.
 */
function probeSessionEndpoint(url, timeoutMs = 1500) {
  return new Promise((resolve) => {
    const req = http.get(url, { timeout: timeoutMs }, (res) => {
      res.resume();
      resolve(res.statusCode || 0);
    });
    req.on('timeout', () => {
      req.destroy();
      resolve(0);
    });
    req.on('error', () => {
      resolve(0);
    });
  });
}

/**
 * Polls `${baseUrl}/api/session` until HTTP 200 or timeout/process-exit.
 */
async function pollBackendReady({
  baseUrl,
  timeoutMs = 20000,
  intervalMs = 150,
  child = null,
  getLogs = null,
  probeFn = probeSessionEndpoint,
}) {
  const sessionUrl = `${baseUrl.replace(/\/+$/, '')}/api/session`;
  const deadline = Date.now() + timeoutMs;

  let exited = false;
  let exitInfo = '';
  const onExit = (code, signal) => {
    exited = true;
    exitInfo = `code=${code}, signal=${signal}`;
  };
  if (child && typeof child.once === 'function') {
    if (child.exitCode !== null || child.signalCode !== null) {
      exited = true;
      exitInfo = `code=${child.exitCode}, signal=${child.signalCode}`;
    } else {
      child.once('exit', onExit);
    }
  }

  try {
    while (Date.now() < deadline) {
      if (exited) {
        const tail = typeof getLogs === 'function' ? getLogs() : '';
        throw new Error(
          `Popper backend exited before becoming ready (${exitInfo})${tail ? `\n${tail}` : ''}`
        );
      }
      const status = await probeFn(sessionUrl, Math.min(1500, Math.max(250, deadline - Date.now())));
      if (status === 200) {
        return true;
      }
      await new Promise((r) => setTimeout(r, intervalMs));
    }
    const tail = typeof getLogs === 'function' ? getLogs() : '';
    throw new Error(
      `Timed out waiting for Popper backend at ${sessionUrl} after ${timeoutMs}ms${tail ? `\n${tail}` : ''}`
    );
  } finally {
    if (child && typeof child.removeListener === 'function') {
      child.removeListener('exit', onExit);
    }
  }
}

/**
 * Cleanly terminates the entire backend process tree.
 * Uses `taskkill /PID <pid> /T /F` on Windows to guarantee child workers do not linger.
 */
function killProcessTree(pid, { platform = process.platform, spawnSyncFn = spawnSync, killFn = process.kill } = {}) {
  if (!Number.isInteger(pid) || pid <= 0) {
    return false;
  }
  if (platform === 'win32') {
    const result = spawnSyncFn('taskkill', ['/PID', String(pid), '/T', '/F'], {
      stdio: 'ignore',
      windowsHide: true,
      timeout: 5000,
    });
    return !result.error;
  }
  try {
    killFn(pid, 'SIGTERM');
    return true;
  } catch {
    return false;
  }
}

/**
 * Builds the frameless Obsidian BrowserWindow configuration.
 */
function buildWindowOptions(preloadPath = path.join(__dirname, 'preload.cjs')) {
  return {
    width: 1440,
    height: 920,
    minWidth: 1024,
    minHeight: 680,
    backgroundColor: '#0b0d11',
    title: 'Popper',
    titleBarStyle: 'hidden',
    titleBarOverlay: {
      color: '#0b0d11',
      symbolColor: '#94a3b8',
      height: TITLEBAR_DEFAULT_HEIGHT,
    },
    show: false,
    autoHideMenuBar: true,
    webPreferences: {
      preload: preloadPath,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: false,
    },
  };
}

/**
 * Registers all safe native IPC handlers on ipcMain.
 */
function registerIpcHandlers({
  ipcMain,
  dialog,
  shell,
  getMainWindow,
  getRuntimeState,
}) {
  ipcMain.handle('popper:select-directory', async (_event, options = {}) => {
    const dialogOpts = {
      properties: ['openDirectory'],
    };
    if (options && typeof options === 'object') {
      if (typeof options.title === 'string' && options.title.trim()) {
        dialogOpts.title = options.title.trim().slice(0, 120);
      }
      if (typeof options.defaultPath === 'string' && options.defaultPath.trim()) {
        try {
          const check = validateRevealPath(options.defaultPath);
          if (check.exists) {
            dialogOpts.defaultPath = check.resolvedPath;
          }
        } catch {
          // Ignore invalid optional defaultPath and let OS pick default
        }
      }
    }
    const win = getMainWindow();
    const res = win
      ? await dialog.showOpenDialog(win, dialogOpts)
      : await dialog.showOpenDialog(dialogOpts);
    const selected = !res.canceled && Array.isArray(res.filePaths) && res.filePaths[0]
      ? res.filePaths[0]
      : null;
    return {
      canceled: Boolean(res.canceled || !selected),
      path: selected,
    };
  });

  ipcMain.handle('popper:open-external', async (_event, rawUrl) => {
    const safeUrl = assertSafeHttpsUrl(rawUrl);
    await shell.openExternal(safeUrl);
    return { ok: true };
  });

  ipcMain.handle('popper:reveal-path', async (_event, targetPath) => {
    const check = validateRevealPath(targetPath);
    if (!check.exists) {
      return { ok: false, error: 'Path does not exist' };
    }
    shell.showItemInFolder(check.resolvedPath);
    return { ok: true };
  });

  ipcMain.handle('popper:app-info', async () => {
    const state = getRuntimeState();
    return {
      isDesktop: true,
      version: pkg.version,
      platform: process.platform,
      backendUrl: state.backendUrl,
      showcaseAvailable: Boolean(state.showcaseAvailable),
    };
  });

  ipcMain.handle('popper:set-titlebar-theme', async (_event, theme) => {
    const normalized = validateTitleBarTheme(theme);
    const win = getMainWindow();
    if (!win || win.isDestroyed()) {
      return { ok: false, error: 'Main window is not available' };
    }
    try {
      if (typeof win.setBackgroundColor === 'function') {
        win.setBackgroundColor(normalized.color);
      }
      if (typeof win.setTitleBarOverlay === 'function') {
        win.setTitleBarOverlay({
          color: normalized.color,
          symbolColor: normalized.symbolColor,
          height: normalized.height,
        });
      }
      return { ok: true };
    } catch (err) {
      return { ok: false, error: err && err.message ? err.message : String(err) };
    }
  });
}

function logStartup(message) {
  process.stderr.write(`[popper-desktop] ${message}\n`);
}

function shouldAutoStart(proc = process) {
  return Boolean(
    proc &&
    proc.versions &&
    proc.versions.electron &&
    (!proc.env || proc.env.POPPER_DESKTOP_NO_AUTOSTART !== '1')
  );
}

function startDesktopApp() {
  const { app, BrowserWindow, dialog, ipcMain, shell } = require('electron');

  logStartup(`starting Popper Desktop v${pkg.version} (electron ${process.versions.electron})`);

  const gotLock = app.requestSingleInstanceLock();
  if (!gotLock) {
    logStartup('another instance is already running; exiting duplicate instance');
    app.quit();
    return;
  }

  let mainWindow = null;
  let backendChild = null;
  let backendKilled = false;
  let runtimeState = {
    backendUrl: '',
    showcaseAvailable: false,
  };

  const cleanupBackend = () => {
    if (backendKilled || !backendChild || !backendChild.pid) {
      return;
    }
    backendKilled = true;
    logStartup(`terminating backend process tree (pid=${backendChild.pid})`);
    killProcessTree(backendChild.pid);
    backendChild = null;
  };

  app.on('second-instance', () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.focus();
    }
  });

  app.on('before-quit', () => {
    cleanupBackend();
  });

  app.on('will-quit', () => {
    cleanupBackend();
  });

  app.on('window-all-closed', () => {
    cleanupBackend();
    if (process.platform !== 'darwin') {
      app.quit();
    }
  });

  process.on('exit', () => {
    cleanupBackend();
  });

  for (const sig of ['SIGINT', 'SIGTERM']) {
    process.on(sig, () => {
      cleanupBackend();
      app.quit();
    });
  }

  registerIpcHandlers({
    ipcMain,
    dialog,
    shell,
    getMainWindow: () => mainWindow,
    getRuntimeState: () => runtimeState,
  });

  app.whenReady().then(async () => {
    try {
      const paths = resolvePopperPaths();
      logStartup(`workspace=${paths.workspaceDir} bin=${paths.popperBin} showcase=${paths.showcaseAvailable}`);

      const wsRes = ensurePopperWorkspace({
        workspaceDir: paths.workspaceDir,
        popperBin: paths.popperBin,
      });
      if (wsRes.initialized) {
        logStartup(`initialized new Popper workspace at ${wsRes.workspaceDir}`);
      }

      const port = await findFreePort('127.0.0.1');
      const backendUrl = `http://127.0.0.1:${port}`;
      runtimeState = {
        backendUrl,
        showcaseAvailable: paths.showcaseAvailable,
      };

      const launchSpec = buildBackendLaunchSpec({
        popperBin: paths.popperBin,
        workspaceDir: paths.workspaceDir,
        port,
        showcaseDir: paths.showcaseDir,
      });

      const { child, getLogs } = spawnPopperBackend(launchSpec);
      backendChild = child;
      backendKilled = false;
      logStartup(`spawned backend pid=${child.pid} url=${backendUrl}`);

      await pollBackendReady({
        baseUrl: backendUrl,
        timeoutMs: 25000,
        intervalMs: 150,
        child,
        getLogs,
      });
      logStartup(`backend ready at ${backendUrl}/api/session`);

      mainWindow = new BrowserWindow(buildWindowOptions(path.join(__dirname, 'preload.cjs')));

      mainWindow.webContents.setWindowOpenHandler(({ url }) => {
        try {
          const safeUrl = assertSafeHttpsUrl(url);
          shell.openExternal(safeUrl);
        } catch {
          // Block all non-https popups silently
        }
        return { action: 'deny' };
      });

      mainWindow.webContents.on('will-navigate', (event, navigationUrl) => {
        try {
          const targetOrigin = new URL(navigationUrl).origin;
          const allowedOrigin = new URL(backendUrl).origin;
          if (targetOrigin !== allowedOrigin) {
            event.preventDefault();
          }
        } catch {
          event.preventDefault();
        }
      });

      mainWindow.once('ready-to-show', () => {
        if (mainWindow && !mainWindow.isDestroyed()) {
          logStartup('window ready-to-show; presenting Popper Desktop');
          mainWindow.show();
        }
      });

      mainWindow.on('closed', () => {
        mainWindow = null;
        cleanupBackend();
      });

      await mainWindow.loadURL(backendUrl);
      logStartup(`loaded ${backendUrl}`);
    } catch (err) {
      cleanupBackend();
      const message = err && err.message ? err.message : String(err);
      logStartup(`startup failed: ${message}`);
      dialog.showErrorBox(
        'Popper Desktop 启动失败',
        `无法启动本地 Popper 后端服务。\n\n${message}`
      );
      app.exit(1);
    }
  });
}

module.exports = {
  TITLEBAR_DEFAULT_HEIGHT,
  shouldAutoStart,
  assertSafeHttpsUrl,
  validateRevealPath,
  validateTitleBarTheme,
  findFreePort,
  resolvePopperPaths,
  isInitializedPopperWorkspace,
  ensurePopperWorkspace,
  buildBackendLaunchSpec,
  spawnPopperBackend,
  probeSessionEndpoint,
  pollBackendReady,
  killProcessTree,
  buildWindowOptions,
  registerIpcHandlers,
};

if (shouldAutoStart()) {
  startDesktopApp();
}
