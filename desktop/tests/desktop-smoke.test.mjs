import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { EventEmitter } from 'node:events';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const main = require('../main.cjs');
const preload = require('../preload.cjs');

test('preload bridge exposes exact window.popperDesktop API and invokes expected IPC channels', async () => {
  const calls = [];
  const fakeIpc = {
    invoke: async (channel, ...args) => {
      calls.push({ channel, args });
      return { channel, ok: true };
    },
  };

  const bridge = preload.createPopperDesktopBridge(fakeIpc);

  assert.equal(bridge.isDesktop, true);
  assert.equal(Object.isFrozen(bridge), true);
  assert.deepEqual(
    Object.keys(bridge).sort(),
    ['getAppInfo', 'isDesktop', 'openExternal', 'revealPath', 'selectDirectory', 'setTitleBarTheme']
  );

  await bridge.selectDirectory({ title: 'Choose workspace' });
  await bridge.openExternal('https://arxiv.org/abs/2401.00001');
  await bridge.revealPath('C:\\temp\\paper.pdf');
  await bridge.getAppInfo();
  await bridge.setTitleBarTheme({ color: '#0b0d11', symbolColor: '#94a3b8' });

  assert.deepEqual(
    calls.map((c) => c.channel),
    [
      'popper:select-directory',
      'popper:open-external',
      'popper:reveal-path',
      'popper:app-info',
      'popper:set-titlebar-theme',
    ]
  );
});

test('assertSafeHttpsUrl allows valid https:// URLs and strictly rejects unsafe schemes', () => {
  assert.equal(
    main.assertSafeHttpsUrl('https://arxiv.org/abs/2401.00001?foo=bar'),
    'https://arxiv.org/abs/2401.00001?foo=bar'
  );

  const blockedInputs = [
    'http://example.com',
    'http://127.0.0.1:8000',
    'file:///C:/Windows/System32/calc.exe',
    'javascript:alert(1)',
    'data:text/html,<script>alert(1)</script>',
    'vbscript:msgbox(1)',
    'ms-msdt:/id',
    '',
    '   ',
    'not a url',
    'https://example.com/\x00evil',
    null,
    123,
  ];

  for (const bad of blockedInputs) {
    assert.throws(
      () => main.assertSafeHttpsUrl(bad),
      /External URL|non-HTTPS|malformed/,
      `Expected assertSafeHttpsUrl to reject: ${String(bad)}`
    );
  }
});

test('validateRevealPath blocks unsafe paths/schemes/UNC and resolves existing local paths', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'popper-desktop-test-'));
  try {
    const existing = main.validateRevealPath(tmpDir);
    assert.equal(existing.valid, true);
    assert.equal(existing.exists, true);
    assert.equal(existing.resolvedPath, path.resolve(tmpDir));

    const missing = main.validateRevealPath(path.join(tmpDir, 'does-not-exist.txt'));
    assert.equal(missing.valid, true);
    assert.equal(missing.exists, false);

    for (const bad of [
      '',
      '   ',
      'file:///C:/Windows',
      'https://example.com',
      'javascript:alert(1)',
      '\\\\evil-server\\share\\file.txt',
      '//evil-server/share/file.txt',
      'C:\\temp\\bad\x00file.txt',
      null,
    ]) {
      assert.throws(() => main.validateRevealPath(bad), `Expected validateRevealPath to reject: ${String(bad)}`);
    }
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('registerIpcHandlers wires security guards and native handlers properly', async () => {
  const handlers = new Map();
  const openedUrls = [];
  const revealedPaths = [];
  let titleBarOverlay = null;
  let bgColor = null;

  const fakeIpcMain = {
    handle: (channel, fn) => handlers.set(channel, fn),
  };
  const fakeDialog = {
    showOpenDialog: async () => ({ canceled: false, filePaths: ['C:\\Projects\\MyLab'] }),
  };
  const fakeShell = {
    openExternal: async (url) => openedUrls.push(url),
    showItemInFolder: (p) => revealedPaths.push(p),
  };
  const fakeWindow = {
    isDestroyed: () => false,
    setBackgroundColor: (c) => { bgColor = c; },
    setTitleBarOverlay: (o) => { titleBarOverlay = o; },
  };

  main.registerIpcHandlers({
    ipcMain: fakeIpcMain,
    dialog: fakeDialog,
    shell: fakeShell,
    getMainWindow: () => fakeWindow,
    getRuntimeState: () => ({
      backendUrl: 'http://127.0.0.1:43210',
      showcaseAvailable: true,
    }),
  });

  // select-directory
  const dirResult = await handlers.get('popper:select-directory')(null, {});
  assert.deepEqual(dirResult, { canceled: false, path: 'C:\\Projects\\MyLab' });

  // open-external allows https:// and rejects file:// / javascript:
  const okExt = await handlers.get('popper:open-external')(null, 'https://popper.science/docs');
  assert.deepEqual(okExt, { ok: true });
  assert.deepEqual(openedUrls, ['https://popper.science/docs']);

  await assert.rejects(
    () => handlers.get('popper:open-external')(null, 'file:///C:/Windows/win.ini'),
    /non-HTTPS/
  );
  await assert.rejects(
    () => handlers.get('popper:open-external')(null, 'javascript:alert(1)'),
    /non-HTTPS/
  );

  // app-info
  const info = await handlers.get('popper:app-info')(null);
  assert.equal(info.isDesktop, true);
  assert.equal(info.backendUrl, 'http://127.0.0.1:43210');
  assert.equal(info.showcaseAvailable, true);
  assert.equal(typeof info.version, 'string');
  assert.equal(info.platform, process.platform);

  // set-titlebar-theme
  const themeRes = await handlers.get('popper:set-titlebar-theme')(null, {
    color: '#ffffff',
    symbolColor: '#0f172a',
  });
  assert.deepEqual(themeRes, { ok: true });
  assert.equal(bgColor, '#ffffff');
  assert.deepEqual(titleBarOverlay, { color: '#ffffff', symbolColor: '#0f172a', height: 42 });

  // reveal-path existing dir
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'popper-reveal-'));
  try {
    const revOk = await handlers.get('popper:reveal-path')(null, tmpDir);
    assert.deepEqual(revOk, { ok: true });
    assert.deepEqual(revealedPaths, [path.resolve(tmpDir)]);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('buildWindowOptions enforces Obsidian frameless shell and Electron security defaults', () => {
  const opts = main.buildWindowOptions('C:\\app\\preload.cjs');
  assert.equal(opts.width, 1440);
  assert.equal(opts.height, 920);
  assert.equal(opts.minWidth, 1024);
  assert.equal(opts.minHeight, 680);
  assert.equal(opts.backgroundColor, '#0b0d11');
  assert.equal(opts.title, 'Popper');
  assert.equal(opts.titleBarStyle, 'hidden');
  assert.deepEqual(opts.titleBarOverlay, {
    color: '#0b0d11',
    symbolColor: '#94a3b8',
    height: 42,
  });
  assert.equal(opts.show, false);
  assert.equal(opts.webPreferences.contextIsolation, true);
  assert.equal(opts.webPreferences.nodeIntegration, false);
  assert.equal(opts.webPreferences.sandbox, true);
  assert.equal(opts.webPreferences.preload, 'C:\\app\\preload.cjs');
});

test('findFreePort allocates a usable localhost port and pollBackendReady waits for HTTP 200', async () => {
  const port = await main.findFreePort('127.0.0.1');
  assert.equal(typeof port, 'number');
  assert.ok(port > 0 && port < 65536);

  let hits = 0;
  const server = http.createServer((req, res) => {
    if (req.url === '/api/session') {
      hits += 1;
      if (hits < 2) {
        res.writeHead(503);
        res.end('starting');
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ token: 'test-token' }));
      return;
    }
    res.writeHead(404);
    res.end();
  });

  await new Promise((resolve) => server.listen(port, '127.0.0.1', resolve));
  try {
    const ready = await main.pollBackendReady({
      baseUrl: `http://127.0.0.1:${port}`,
      timeoutMs: 3000,
      intervalMs: 30,
    });
    assert.equal(ready, true);
    assert.ok(hits >= 2);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test('pollBackendReady fails fast when backend child exits early', async () => {
  const fakeChild = new EventEmitter();
  fakeChild.exitCode = null;
  fakeChild.signalCode = null;

  setTimeout(() => {
    fakeChild.exitCode = 1;
    fakeChild.emit('exit', 1, null);
  }, 40);

  await assert.rejects(
    () =>
      main.pollBackendReady({
        baseUrl: 'http://127.0.0.1:1',
        timeoutMs: 3000,
        intervalMs: 20,
        child: fakeChild,
        getLogs: () => '[stderr] simulated startup crash',
        probeFn: async () => 0,
      }),
    /exited before becoming ready.*simulated startup crash/s
  );
});

test('buildBackendLaunchSpec, resolvePopperPaths, and killProcessTree configure Windows backend lifecycle', () => {
  const desktopDir = path.resolve(path.dirname(new URL(import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, '$1')), '..');
  const paths = main.resolvePopperPaths({ desktopDir });

  assert.equal(paths.isRepoCheckout, true);
  assert.ok(paths.popperBin.toLowerCase().includes('popper'));
  assert.ok(paths.workspaceDir.endsWith(path.join('.acceptance', 'desktop-workspace')));

  const spec = main.buildBackendLaunchSpec({
    popperBin: paths.popperBin,
    workspaceDir: paths.workspaceDir,
    port: 41234,
    showcaseDir: paths.showcaseDir,
    env: { PATH: 'C:\\Windows\\System32' },
  });

  assert.deepEqual(spec.args, ['serve', paths.workspaceDir, '--port', '41234', '--trusted-local']);
  assert.equal(spec.options.windowsHide, true);
  assert.equal(spec.options.env.PYTHONUNBUFFERED, '1');
  if (paths.showcaseDir) {
    assert.equal(spec.options.env.POPPER_WORKBENCH_SHOWCASE_DIR, paths.showcaseDir);
  }

  let taskkillCall = null;
  const killed = main.killProcessTree(98765, {
    platform: 'win32',
    spawnSyncFn: (cmd, args, opts) => {
      taskkillCall = { cmd, args, opts };
      return { status: 0 };
    },
  });
  assert.equal(killed, true);
  assert.deepEqual(taskkillCall.cmd, 'taskkill');
  assert.deepEqual(taskkillCall.args, ['/PID', '98765', '/T', '/F']);
  assert.equal(taskkillCall.opts.windowsHide, true);
});

test('resolvePopperPaths falls back to %LOCALAPPDATA%\\PopperDesktop\\workspace outside repo checkout', () => {
  const paths = main.resolvePopperPaths({
    desktopDir: 'C:\\Program Files\\PopperDesktop\\resources\\app',
    env: { LOCALAPPDATA: 'C:\\Users\\Alice\\AppData\\Local' },
    platform: 'win32',
    existsSync: () => false,
  });

  assert.equal(paths.isRepoCheckout, false);
  assert.equal(paths.workspaceDir, path.join('C:\\Users\\Alice\\AppData\\Local', 'PopperDesktop', 'workspace'));
  assert.equal(paths.showcaseAvailable, false);
  assert.equal(paths.showcaseDir, null);
});

test('ensurePopperWorkspace initializes empty workspace via popper demo init and skips when state.db exists', () => {
  const calls = [];
  const resInit = main.ensurePopperWorkspace({
    workspaceDir: 'C:\\Temp\\fresh-ws',
    popperBin: 'popper.exe',
    existsSync: () => false,
    mkdirSync: () => {},
    readdirSync: () => [],
    spawnSyncFn: (cmd, args) => {
      calls.push({ cmd, args });
      return { status: 0, stdout: 'ok', stderr: '' };
    },
  });
  assert.deepEqual(resInit, { workspaceDir: 'C:\\Temp\\fresh-ws', initialized: true });
  assert.deepEqual(calls, [{ cmd: 'popper.exe', args: ['demo', 'init', 'C:\\Temp\\fresh-ws'] }]);

  const resExisting = main.ensurePopperWorkspace({
    workspaceDir: 'C:\\Temp\\existing-ws',
    popperBin: 'popper.exe',
    existsSync: (p) => p.endsWith(path.join('.popper', 'state.db')),
    mkdirSync: () => { throw new Error('should not mkdir'); },
    readdirSync: () => { throw new Error('should not readdir'); },
    spawnSyncFn: () => { throw new Error('should not spawn'); },
  });
  assert.deepEqual(resExisting, { workspaceDir: 'C:\\Temp\\existing-ws', initialized: false });
});

test('shouldAutoStart triggers under Electron regardless of require.main and respects opt-out env', () => {
  assert.equal(main.shouldAutoStart({ versions: { node: '24.0.0' }, env: {} }), false);
  assert.equal(main.shouldAutoStart({ versions: { electron: '45.8.2' }, env: {} }), true);
  assert.equal(
    main.shouldAutoStart({ versions: { electron: '45.8.2' }, env: { POPPER_DESKTOP_NO_AUTOSTART: '1' } }),
    false
  );
});
