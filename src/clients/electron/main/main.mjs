import { app, BrowserWindow, dialog, Menu, session, shell, Tray } from 'electron';
import { spawn } from 'node:child_process';
import { mkdirSync, readFileSync } from 'node:fs';
import { access, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, resolve, join, relative } from 'node:path';
import { once } from 'node:events';
import { createWorkbenchServer } from '../../workbench/scripts/server.mjs';
import { setTimeout as sleep } from 'node:timers/promises';
import { installedUpdates } from './installed-updates.mjs';
import { attachThreadAttention } from './thread-attention.mjs';
import { readWindowsInstalledHome, readWindowsTrial, waitForWindowsUpdateCommit } from '../../../../packages/launcher/src/configuration/windows-trial.mjs';
import { verifyInstalledWorkspace } from '../../../../packages/launcher/src/gateway/product-readiness.mjs';
import { reportWindowsDesktopQuit, stopInstalledWindowsLauncher } from '../../../../packaging/installers/windows-lifecycle.mjs';
import { productEdition } from '../../../../packages/launcher/src/configuration/product-edition.mjs';

const edition = productEdition(JSON.parse(readFileSync(join(app.getAppPath(), 'package.json'), 'utf8')).backyardEdition);
const runtimeRoot = resolve(dirname(process.execPath), '..');
const installRoot = resolve(runtimeRoot, '..');
const trialToken = app.commandLine.getSwitchValue('update-trial');
const trayMode = process.platform === 'win32' && app.isPackaged && app.commandLine.hasSwitch('installed-tray');
const quitToken = trayMode ? app.commandLine.getSwitchValue('update-quit') : '';
const update = trayMode ? readWindowsTrial(installRoot, quitToken || trialToken) : null;
const trial = quitToken ? null : update;
const installedHome = trayMode ? readWindowsInstalledHome(installRoot) : null;
const backyardHome = resolve(update?.backyardHome || installedHome || process.env.BACKYARD_HOME?.trim() || join(homedir(), edition.homeDirectory));
const profile = join(backyardHome, 'clients/electron');
const gatewayValue = app.commandLine.getSwitchValue('gateway');
const trayOnly = trayMode && !gatewayValue;
const showOnLaunch = !trayOnly || app.commandLine.hasSwitch('show-client') || trial !== null;
/** @type {Promise<void> | undefined} */
let trialResult;

/** @param {{ workspaceId: string; requestId: string } | { error: string }} outcome */
function publishTrialResult(outcome) {
  if (!trial) throw new Error('缺少 Windows 更新试启动事务');
  const { receipt, id } = trial;
  return trialResult ??= (async () => {
    const staged = receipt + '.tmp';
    await writeFile(staged, JSON.stringify({ id, version: app.getVersion(), pid: process.pid, backyardHome,
      ...outcome }), { flag: 'wx', mode: 0o600 });
    await rename(staged, receipt);
  })();
}

function watchDesktopExit() {
  // 应用已完成退出准备；仍可能需要回收卡住的 Chromium 原生进程。
  const watcher = spawn(join(installRoot, 'Backyard.exe'), ['--watch-desktop-exit'], {
    detached: true, windowsHide: true, stdio: 'ignore',
  });
  watcher.once('error', cause => console.error('启动桌面退出监护失败', cause));
  watcher.unref();
}

/** @param {unknown} cause */
async function failStartup(cause) {
  console.error('Electron 工作台启动失败', cause);
  try {
    if (trial) {
      // 安装事务消费试启动结果。进程退出后，安装器才能回滚程序文件。
      await publishTrialResult({ error: cause instanceof Error ? cause.message : String(cause) });
    } else if (process.platform === 'win32') {
      await dialog.showMessageBox({ type: 'error', title: 'Backyard 启动失败', message: 'Backyard 启动失败', detail: String(cause) });
    }
  } catch (error) {
    console.error('交付 Electron 启动故障失败', error);
  } finally {
    if (trial) watchDesktopExit();
    app.exit(1);
  }
}

mkdirSync(profile, { recursive: true });
app.setPath('userData', profile);
app.setPath('sessionData', profile);
app.setName(edition.name);
if (process.platform === 'linux') app.setDesktopName(`${edition.artifactName}-desktop.desktop`);
const windowsAppId = `Backyard.${edition.id}`;
if (trayMode) {
  app.setAppUserModelId(windowsAppId);
  app.setToastActivatorCLSID(edition.windowsToastActivator);
}

const primaryInstance = app.requestSingleInstanceLock({ trayOnly, showOnLaunch, quitToken });
if (primaryInstance && quitToken && update?.desktopQuitReceipt) {
  // 次实例拿到锁，说明请求没有投递给正在安装器等待的原桌面。
  void reportWindowsDesktopQuit(update, 'no-instance').catch(cause => {
    console.error('回报未找到原桌面实例失败', cause);
  }).finally(() => app.exit(1));
} else if (!primaryInstance || quitToken) {
  app.exit(0);
} else {
  // 入口求值必须先结束，Electron 才能派发 ready；不能顶层等待 whenReady。
  void start().catch(failStartup);
}

function connectInstalledGateway() {
  const child = spawn(join(runtimeRoot, 'node/node.exe'), [
    join(installRoot, 'launcher/bin/bkyd.mjs'),
    '--no-open', '--runtime-manifest', join(runtimeRoot, 'runtime-manifest.json'),
  ], { cwd: installRoot, env: { ...process.env, BACKYARD_HOME: backyardHome,
    ...(trial ? { BACKYARD_WINDOWS_TRIAL_TOKEN: trial.id } : {}) },
    // 客户端独立于 Launcher，关闭客户端不终止后台。
    detached: true, windowsHide: true, stdio: ['ignore', 'ignore', 'ignore', 'ipc'] });
  return new Promise(/** @param {(url: string) => void} fulfill */ (fulfill, reject) => {
    child.once('error', reject);
    child.once('exit', (code, signal) => reject(new Error(`Launcher 启动中退出：${signal ?? code}`)));
    child.once('disconnect', () => reject(new Error('Launcher 未返回 Gateway 就绪结果')));
    child.once('message', (/** @type {{ url?: string; error?: string }} */ result) => {
      if (result.url) fulfill(result.url);
      else reject(new Error(result.error ?? 'Launcher 未返回 Gateway 地址'));
    });
  }).finally(() => child.unref());
}

async function start() {
  let showOnReady = showOnLaunch;
  let showClient = () => { showOnReady = true; };
  let trialPending = trial !== null;
  /** @type {ReturnType<typeof readWindowsTrial>} */
  let installQuit = null;
  /** @param {'close-vetoed' | 'save-failed'} status */
  function rejectInstallQuit(status) {
    const transaction = installQuit;
    installQuit = null;
    void reportWindowsDesktopQuit(transaction, status).catch(cause => {
      console.error('回报桌面关闭失败', cause);
    });
  }
  app.on('second-instance', (_event, _args, _directory, data) => {
    if (!data || typeof data !== 'object') return;
    if (trayMode && 'quitToken' in data && typeof data.quitToken === 'string' && data.quitToken) {
      try {
        const transaction = readWindowsTrial(installRoot, data.quitToken);
        if (!transaction || relative(backyardHome, transaction.backyardHome) !== '' || installQuit) return;
        installQuit = transaction;
        void reportWindowsDesktopQuit(transaction, 'accepted').catch(cause => {
          console.error('回报桌面已接收退出请求失败', cause);
        }).then(() => app.quit());
      } catch (cause) {
        console.error('更新退出请求与安装事务不一致', cause);
      }
      return;
    }
    if (!trayMode && 'trayOnly' in data && data.trayOnly === true) {
      dialog.showErrorBox('Backyard', '请关闭当前便携客户端，再启动已安装的 Backyard 托盘。');
      return;
    }
    if ('showOnLaunch' in data && data.showOnLaunch === true) showClient();
  });
  await app.whenReady();
  if (!gatewayValue && !trayOnly) throw new Error('请通过 --gateway=<HTTP(S)地址> 指定已有 Workspace Gateway');
  if (process.platform === 'win32') Menu.setApplicationMenu(null);
  const rendererRoot = join(app.getAppPath(), 'renderer');
  const tray = trayMode ? new Tray(join(rendererRoot, 'out/branding/icon.ico')) : null;
  if (tray && trialPending) {
    const label = '正在完成更新…';
    tray.setToolTip(`Backyard · ${label}`);
    tray.setContextMenu(Menu.buildFromTemplate([{ label, enabled: false }]));
  }
  const gateway = new URL(trayOnly ? await connectInstalledGateway() : gatewayValue);
  if (!['http:', 'https:'].includes(gateway.protocol) || gateway.username || gateway.password) {
    throw new Error('Gateway 必须是无内嵌凭据的 HTTP(S) 地址');
  }
  const stateFile = join(profile, 'renderer-origin.json');
  const saved = await readFile(stateFile, 'utf8').catch(cause => {
    if (cause.code === 'ENOENT') return null;
    throw cause;
  });
  const state = saved === null ? null : JSON.parse(saved);
  if (state !== null && (state.version !== 1 || !Number.isInteger(state.port) || state.port < 1 || state.port > 65535)) {
    throw new Error(`Electron 页面来源运行态损坏：${stateFile}`);
  }
  const icon = join(rendererRoot, 'out/branding/icon.png');
  await access(icon);
  app.dock?.setIcon(icon);
  await access(join(rendererRoot, 'index.html'));
  const server = createWorkbenchServer({ root: rendererRoot, gateway: gateway.href });
  /** @type {Set<import('node:stream').Duplex>} */
  const upgradedSockets = new Set();
  server.on('upgrade', (_request, socket) => {
    upgradedSockets.add(socket);
    socket.once('close', () => upgradedSockets.delete(socket));
  });
  server.listen(state?.port ?? 0, '127.0.0.1');
  await once(server, 'listening');
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('Electron 页面服务未绑定回环端口');
  const origin = `http://127.0.0.1:${address.port}`;
  if (!state) await writeFile(stateFile, JSON.stringify({ version: 1, port: address.port }), { flag: 'wx', mode: 0o600 });
  server.on('error', cause => { void failStartup(cause); });

  const partition = session.fromPartition('persist:backyard');
  partition.setPermissionRequestHandler((_contents, permission, callback, details) => {
    callback(details.requestingUrl.startsWith(origin + '/') && permission === 'clipboard-sanitized-write');
  });
  let quitting = false;
  let stopOnQuit = false;
  let stopping = false;
  /** @type {BrowserWindow | null} */
  let mainWindow = null;
  const updates = tray && trayOnly ? installedUpdates({
    installRoot, backyardHome, userInstall: Boolean(installedHome), tray, dialog,
    getWindow: () => BrowserWindow.getFocusedWindow() ?? (mainWindow?.isVisible() ? mainWindow : null),
  }) : undefined;
  /** @type {(() => void) | undefined} */
  let stopUpdateChecks;
  function enableTray() {
    if (!tray) return;
    tray.setToolTip('Backyard');
    tray.setContextMenu(Menu.buildFromTemplate([
      { label: '打开 Web 端', click: () => {
        void shell.openExternal(gateway.href).catch(cause => dialog.showErrorBox('无法打开 Backyard Web 端', String(cause)));
      } },
      { label: '打开客户端', click: () => showClient() },
      ...(updates ? [updates.menu] : []),
      { type: 'separator' },
      { label: '退出', click: () => {
        stopOnQuit = trayOnly;
        app.quit();
      } },
    ]));
    tray.on('double-click', () => showClient());
    stopUpdateChecks = updates?.startAutomaticChecks();
  }
  app.on('before-quit', event => {
    if (trialPending && !installQuit) {
      event.preventDefault();
      return;
    }
    quitting = true;
  });
  app.on('will-quit', event => {
    if (stopOnQuit) {
      event.preventDefault();
      if (stopping) return;
      stopping = true;
      // 所有窗口同意关闭后才停后台，保存过程中仍可访问 Gateway。
      void (async () => {
        if (installedHome && await updates?.installOnQuit()) return;
        await stopInstalledWindowsLauncher({ installationRoot: installRoot, backyardHome });
      })().then(() => {
        stopOnQuit = false;
        app.quit();
      }, cause => {
        stopOnQuit = false;
        quitting = false;
        console.error('停止 Backyard 后台失败', cause);
        dialog.showErrorBox('Backyard 未完全退出', String(cause));
      }).finally(() => { stopping = false; });
      return;
    }
    stopUpdateChecks?.();
    tray?.destroy();
    server.close();
    server.closeAllConnections();
    // Node 的 closeAllConnections 只回收 HTTP，实时连接已升级为 WebSocket。
    for (const socket of upgradedSockets) socket.destroy();
    if (trayMode) app.once('quit', watchDesktopExit);
  });
  app.on('window-all-closed', () => {
    if (quitting || (!trayMode && process.platform !== 'darwin')) app.quit();
  });
  app.on('activate', () => { if (!BrowserWindow.getAllWindows().length) showClient(); });
  const webPreferences = { partition: 'persist:backyard', nodeIntegration: false, contextIsolation: true, sandbox: true, webviewTag: false };
  const taskbarBadge = process.platform === 'win32' || process.platform === 'linux';
  const replyNotifications = trayMode || process.platform === 'linux';
  /** @type {Electron.BrowserWindowConstructorOptions} */
  const workbenchChrome = {
    // 共享工作台通过 Window Controls Overlay 自行预留按钮空间。
    ...(process.platform === 'win32' ? { titleBarStyle: 'hidden', titleBarOverlay: { height: 35 } } : {}),
    ...(taskbarBadge ? { webPreferences: { ...webPreferences, preload: join(app.getAppPath(), 'window-controls.cjs'),
      additionalArguments: [
        ...(updates ? ['--backyard-managed-updates'] : []),
        ...(replyNotifications ? ['--backyard-unread-notifications'] : []),
      ] } } : {}),
  };

  /** @param {BrowserWindow} window @param {string} navigationOrigin @param {boolean} workbench */
  function attachWindow(window, navigationOrigin, workbench) {
    const contents = window.webContents;
    if (workbench && updates) {
      const trusted = (/** @type {Electron.WebFrameMain | null} */ frame) => frame && frame === contents.mainFrame
        && frame.origin === origin && new URL(frame.url).pathname === '/';
      contents.ipc.handle('backyard:installed-update', async (event, action, value) => {
        if (!trusted(event.senderFrame)) throw new Error('当前页面无权管理本机安装更新');
        if (trialPending && action !== 'state' && action !== 'source') throw new Error('正在完成 Windows 更新');
        switch (action) {
          case 'state': return updates.state;
          case 'check': return updates.check();
          case 'download': return updates.download();
          case 'restart': await updates.restart(); return;
          case 'cancel': return updates.cancel();
          case 'source': return updates.readSource();
          case 'set-source': return updates.setSource(value);
          default: throw new Error('不支持的安装更新操作');
        }
      });
      const unobserve = updates.observe(state => {
        const frame = contents.mainFrame;
        if (trusted(frame)) frame.send('backyard:installed-update-state', state);
      });
      contents.once('destroyed', unobserve);
    }
    if (workbench && workbenchChrome.titleBarOverlay) {
      let activeColor = '';
      let inactiveColor = '';
      let paintedColor = '';
      const updateOverlay = () => {
        const symbolColor = window.isFocused() ? activeColor : inactiveColor;
        if (symbolColor && symbolColor !== paintedColor) {
          window.setTitleBarOverlay({ color: '#00000000', symbolColor });
          paintedColor = symbolColor;
        }
      };
      const isColor = (/** @type {unknown} */ value) => typeof value === 'string' && /^#[\da-f]{8}$/i.test(value);
      contents.ipc.on('backyard:window-control-colors', (event, active, inactive) => {
        if (event.senderFrame !== contents.mainFrame || event.senderFrame?.origin !== origin) return;
        if (!isColor(active) || !isColor(inactive)) return;
        activeColor = active;
        inactiveColor = inactive;
        updateOverlay();
      });
      window.on('focus', updateOverlay);
      window.on('blur', updateOverlay);
      /** @type {ReturnType<typeof setTimeout> | undefined} */
      let restoreVisibilityTimer;
      window.on('restore', () => {
        clearTimeout(restoreVisibilityTimer);
        // TODO: Electron 升级后若 Win32 恢复能正常同步文档可见性，移除此处。
        // 45.1.0 同步或立即重申显示会被原生窗口恢复过程覆盖；不抢占焦点。
        restoreVisibilityTimer = setTimeout(() => {
          if (!window.isDestroyed() && !window.isMinimized() && window.isVisible()) window.showInactive();
        }, 250);
      });
      window.on('closed', () => clearTimeout(restoreVisibilityTimer));
    }
    /** @param {Electron.Event} event @param {string} url */
    const restrictNavigation = (event, url) => { if (new URL(url).origin !== navigationOrigin) event.preventDefault(); };
    contents.on('will-navigate', restrictNavigation);
    contents.on('will-redirect', restrictNavigation);
    // 原生辅助窗口和独立打开的同源 Workbench 都使用同一宿主外壳。
    const isWorkbenchChild = (/** @type {string} */ url) => workbench
      && (url === 'about:blank' || (new URL(url).origin === origin && new URL(url).pathname === '/'));
    contents.setWindowOpenHandler(({ url }) => {
      if (trialPending) return { action: 'deny' };
      const childWorkbench = isWorkbenchChild(url);
      if (childWorkbench || ['https:', 'http:'].includes(new URL(url).protocol)) {
        return { action: 'allow', overrideBrowserWindowOptions: { webPreferences, ...(childWorkbench ? workbenchChrome : {}), icon } };
      }
      console.error(`拒绝不受支持的窗口协议：${new URL(url).protocol}`);
      return { action: 'deny' };
    });
    contents.on('will-attach-webview', event => event.preventDefault());
    contents.on('did-create-window', (child, details) => {
      const childWorkbench = isWorkbenchChild(details.url);
      attachWindow(child, childWorkbench ? origin : new URL(details.url).origin, childWorkbench);
    });
    contents.on('render-process-gone', (_event, details) => {
      console.error('Electron renderer 退出', details);
      app.exit(1);
    });
    let closing = false;
    let allowClose = false;
    contents.on('will-prevent-unload', () => {
      // 工作台可能因未保存文件否决关闭，下一次仍需重新提交缓存。
      closing = false;
      allowClose = false;
      quitting = false;
      stopOnQuit = false;
      rejectInstallQuit('close-vetoed');
    });
    window.on('close', event => {
      // 经原安装事务验证的退出请求可以直接关闭隐藏窗口。
      if (trialPending && installQuit) return;
      if (allowClose) return;
      event.preventDefault();
      if (trialPending || closing) return;
      closing = true;
      void (async () => {
        // 固定的 renderer 提交函数，不向页面暴露原生执行或文件系统入口。
        await contents.executeJavaScript('globalThis.backyardWorkbenchLifecycle?.prepareToClose()');
        partition.flushStorageData();
        // 继续原生关闭，让原版工作台处理 beforeunload、视图保存及未保存文件。
        allowClose = true;
        window.close();
      })().catch(cause => {
        closing = false;
        quitting = false;
        stopOnQuit = false;
        rejectInstallQuit('save-failed');
        console.error('关闭窗口前保存历史缓存失败', cause);
        const message = `会话历史缓存未保存，窗口保持打开。请处理错误后重试关闭。\n${cause instanceof Error ? cause.message : String(cause)}`;
        void contents.executeJavaScript(`document.getElementById('startup-error').textContent = ${JSON.stringify(message)}`)
          .catch(error => console.error('显示缓存保存错误失败', error));
      });
    });
  }
  const workbenchUrl = `${origin}/`;
  let notificationShortcutReady = false;
  function prepareNotification() {
    if (notificationShortcutReady) return true;
    // Electron 使用同一个开始菜单快捷方式注册 Toast；保留安装版的启动参数。
    const shortcut = join(app.getPath('appData'), 'Microsoft/Windows/Start Menu/Programs', `${edition.name}.lnk`);
    notificationShortcutReady = shell.writeShortcutLink(shortcut, 'create', {
      target: process.execPath,
      cwd: dirname(process.execPath),
      args: '--installed-tray --show-client',
      appUserModelId: windowsAppId,
      toastActivatorClsid: edition.windowsToastActivator,
    });
    if (!notificationShortcutReady) console.error('登记 Windows 新回复通知失败', shortcut);
    return notificationShortcutReady;
  }
  function createWorkbenchWindow() {
    const window = new BrowserWindow({ webPreferences, ...workbenchChrome, width: 1440, height: 960, title: 'Backyard', icon,
      show: !trialPending });
    mainWindow = window;
    window.on('closed', () => { mainWindow = null; });
    attachWindow(window, origin, true);
    if (taskbarBadge) attachThreadAttention(window, origin, icon, trayMode ? prepareNotification : undefined, () => showClient());
    return window;
  }
  showClient = () => {
    if (trialPending || stopping) return;
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.show();
      mainWindow.focus();
      return;
    }
    void createWorkbenchWindow().loadURL(workbenchUrl).catch(cause => {
      console.error('加载 Electron 工作台失败', cause);
      app.exit(1);
    });
  };

  if (trial) {
    if (app.getVersion() !== trial.to) throw new Error('试启动桌面版本与安装事务不一致');
    const window = createWorkbenchWindow();
    await window.loadURL(workbenchUrl);
    const ready = await verifyInstalledWorkspace(gateway.href);
    const deadline = performance.now() + 75_000;
    while (performance.now() < deadline &&
           !await window.webContents.executeJavaScript('Boolean(globalThis.backyardWorkbenchLifecycle?.waitUntilReady)')) {
      await sleep(150);
    }
    if (performance.now() >= deadline) throw new Error('试启动工作台未完成加载');
    const workspaceId = await window.webContents.executeJavaScript('globalThis.backyardWorkbenchLifecycle.waitUntilReady()');
    if (workspaceId !== ready.workspaceId) throw new Error('试启动桌面与 Gateway 的当前工作区不一致');
    await publishTrialResult({ workspaceId: ready.workspaceId, requestId: ready.requestId });
    const downloadCache = await waitForWindowsUpdateCommit(installRoot, trial);
    if (!downloadCache) throw new Error('Windows 更新未提交，请查看安装结果');
    // 销毁试启动文档，新窗口会在事务提交后建立业务订阅。
    window.destroy();
    trialPending = false;
    void rm(downloadCache, { recursive: true, force: true }).catch(cause => {
      console.error('Windows 已结算更新的下载缓存清理失败', cause);
    });
  }
  enableTray();
  if (showOnReady) showClient();
}
