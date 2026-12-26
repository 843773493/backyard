import { app, BrowserWindow, dialog, Menu, Notification, session, shell, Tray } from 'electron';
import { promisify } from 'node:util';
import { execFile, spawn } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync } from 'node:fs';
import { access, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, resolve, join, relative } from 'node:path';
import { once } from 'node:events';
import { pathToFileURL } from 'node:url';
import { createWorkbenchServer } from '../../workbench/scripts/server.mjs';
import { setTimeout as sleep } from 'node:timers/promises';
import { installedUpdates } from './installed-updates.mjs';
import { attachThreadAttention } from './thread-attention.mjs';
import { readWindowsInstalledHome, readWindowsTrial, recoverWindowsTrial, waitForWindowsUpdateCommit } from '../../../../packages/launcher/src/configuration/windows-trial.mjs';
import { reportWindowsDesktopQuit, stopInstalledWindowsLauncher } from '../../../../packaging/installers/windows-lifecycle.mjs';
import { productEdition } from '../../../../packages/launcher/src/configuration/product-edition.mjs';

const edition = productEdition(JSON.parse(readFileSync(join(app.getAppPath(), 'package.json'), 'utf8')).backyardEdition);
const runtimeRoot = resolve(dirname(process.execPath), '..');
const versionRoot = resolve(runtimeRoot, '..');
const installedRoot = resolve(runtimeRoot, '../../..');
const installRoot = existsSync(join(installedRoot, 'installation.json')) ? installedRoot : versionRoot;
/** @param {string} left @param {string} right */
const sameWindowsPath = (left, right) => process.platform === 'win32'
  ? resolve(left).toLowerCase() === resolve(right).toLowerCase() : resolve(left) === resolve(right);
const trialToken = app.commandLine.getSwitchValue('update-trial');
const trayMode = process.platform === 'win32' && app.isPackaged && app.commandLine.hasSwitch('installed-tray');
const quitToken = trayMode ? app.commandLine.getSwitchValue('update-quit') : '';
if (trayMode && !quitToken && !trialToken) recoverWindowsTrial(installRoot);
const update = trayMode ? readWindowsTrial(installRoot, quitToken || trialToken, Boolean(quitToken)) : null;
const trial = quitToken ? null : update;
const installedHome = trayMode ? readWindowsInstalledHome(installRoot) : null;
const backyardHome = resolve(update?.backyardHome || installedHome || process.env.BACKYARD_HOME?.trim() || join(homedir(), edition.homeDirectory));
const trialProfile = update && (trial || quitToken) && /^[a-f0-9]{64}$/.test(update.manifestSha256) &&
  sameWindowsPath(versionRoot, join(installRoot, 'versions', update.manifestSha256));
const profile = trialProfile ? join(installRoot, '.backyard-updates', update.id, 'profile') : join(backyardHome, 'clients/electron');
const gatewayValue = app.commandLine.getSwitchValue('gateway');
const trayOnly = trayMode && !gatewayValue;
const showOnLaunch = !trayOnly || app.commandLine.hasSwitch('show-client') || trial !== null;
/** @type {Promise<void> | undefined} */
let trialResult;

/** @param {{ current_version: string; status: string; operation: string } | { error: string }} outcome */
function publishTrialResult(outcome) {
  if (!trial) throw new Error('缺少 Windows 更新试启动事务');
  const { receipt, id, manifestSha256 } = trial;
  return trialResult ??= (async () => {
    const staged = receipt + '.tmp';
    await writeFile(staged, JSON.stringify({ id, version: app.getVersion(), pid: process.pid, backyardHome,
      installation: installRoot, manifest_sha256: manifestSha256,
      ...outcome }), { flag: 'wx', mode: 0o600 });
    await rename(staged, receipt);
  })();
}

function watchDesktopExit() {
  // 应用已完成退出准备；仍可能需要回收卡住的 Chromium 原生进程。
  const watcher = spawn(join(installRoot, 'Backyard.exe'), [
    '--watch-desktop-exit', ...(trial ? [trial.manifestSha256] : []),
  ], {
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
  void (trial ? startTrial() : start()).catch(failStartup);
}

async function startTrial() {
  const transaction = trial;
  if (!transaction) throw new Error('缺少 Windows 试启动事务');
  await app.whenReady();
  app.on('second-instance', (_event, _args, _directory, data) => {
    if (!data || typeof data !== 'object' || !('quitToken' in data) || data.quitToken !== transaction.id) return;
    void reportWindowsDesktopQuit(transaction, 'accepted').finally(() => app.quit());
  });
  if (app.getVersion() !== transaction.to || !/^[a-f0-9]{64}$/.test(transaction.manifestSha256)) {
    throw new Error('试启动桌面版本或目标清单与安装事务不一致');
  }
  if (!sameWindowsPath(versionRoot, join(installRoot, 'versions', transaction.manifestSha256))) {
    throw new Error('试启动桌面不属于目标安装代');
  }
  const { stdout } = await promisify(execFile)(join(runtimeRoot, 'node/node.exe'), [
    join(versionRoot, 'launcher/windows-apply-update.mjs'), transaction.id, '--trial-state', installRoot,
  ], { cwd: versionRoot, windowsHide: true, timeout: 15_000 });
  const state = JSON.parse(stdout);
  if (state.current_version !== transaction.to || state.operation !== transaction.id || state.status !== 'ready') {
    throw new Error('目标 Launcher 返回的版本或试启动事务不一致');
  }
  const rendererRoot = join(app.getAppPath(), 'renderer');
  const page = join(rendererRoot, 'maintenance.html');
  await access(page);
  const window = new BrowserWindow({ show: false, width: 1120, height: 780,
    webPreferences: { partition: `backyard-trial-${transaction.id}`, nodeIntegration: false,
      contextIsolation: true, sandbox: true, webviewTag: false,
      preload: join(app.getAppPath(), 'window-controls.cjs'),
      additionalArguments: ['--backyard-update-trial'] } });
  const contents = window.webContents;
  const pageUrl = pathToFileURL(page).href;
  /** @param {Electron.WebFrameMain | null} frame */
  const trusted = frame => frame === contents.mainFrame && frame?.url === pageUrl;
  let stateRead = false;
  let finished = false;
  /** @type {() => void} */
  let resolveReady;
  const ready = new Promise(resolve => { resolveReady = () => resolve(undefined); });
  const failure = new Promise((_, reject) => {
    contents.once('render-process-gone', (_event, detail) => reject(new Error(`试启动渲染进程退出：${detail.reason}`)));
    contents.once('did-fail-load', (_event, code, description) => reject(new Error(`试启动页面加载失败：${code} ${description}`)));
    window.once('closed', () => reject(new Error('试启动窗口提前关闭')));
  });
  contents.ipc.handle('backyard:update-trial', async (event, action, value) => {
    if (!trusted(event.senderFrame)) throw new Error('试启动回执来自非受信页面');
    if (action === 'read-state') {
      stateRead = true;
      return state;
    }
    if (action === 'ready') {
      if (!stateRead || finished || value?.current_version !== transaction.to || value?.status !== 'ready' || value?.operation !== transaction.id) {
        throw new Error('试启动页面回执与本机安装事务不一致');
      }
      finished = true;
      await publishTrialResult(value);
      resolveReady();
      return true;
    }
    throw new Error('试启动页面请求了未授权操作');
  });
  await Promise.race([window.loadURL(pageUrl), failure]);
  await Promise.race([ready, failure, sleep(75_000).then(() => { throw new Error('试启动页面未提交更新入口回执'); })]);
  const downloadCache = await waitForWindowsUpdateCommit(installRoot, transaction);
  if (downloadCache === null) throw new Error('Windows 更新未提交，请查看安装结果');
  // 销毁唯一窗口会触发 Electron 自动退出，先等待本次下载目录释放。
  if (downloadCache) await rm(downloadCache, { recursive: true, force: true }).catch(cause => {
    console.error('Windows 已结算更新的下载缓存清理失败', cause);
  });
  window.destroy();
  app.exit(0);
}

async function connectInstalledGateway() {
  const child = spawn(join(runtimeRoot, 'node/node.exe'), [
    join(versionRoot, 'launcher/bin/bkyd.mjs'),
    '--no-open', '--runtime-manifest', join(runtimeRoot, 'runtime-manifest.json'),
  ], { cwd: versionRoot, env: { ...process.env, BACKYARD_HOME: backyardHome },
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

/** @param {string} value */
function gatewayAddress(value) {
  const gateway = new URL(value);
  if (!['http:', 'https:'].includes(gateway.protocol) || gateway.username || gateway.password) {
    throw new Error('Gateway 必须是无内嵌凭据的 HTTP(S) 地址');
  }
  return gateway.href;
}

async function start() {
  let showOnReady = showOnLaunch;
  let showClient = () => { showOnReady = true; };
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
        const transaction = readWindowsTrial(installRoot, data.quitToken, true);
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
  const fixedGateway = trayOnly ? undefined : gatewayAddress(gatewayValue);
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
  // 本机工作台和更新服务先可用，业务请求共享这一次 Launcher 就绪结果。
  let backendStatus = fixedGateway ? 'external' : 'not-started';
  /** @type {string | null} */
  let backendError = null;
  /** @type {Promise<string> | undefined} */
  let gatewayAttempt;
  /** @param {string} status @param {string | null} [error] */
  function setBackendStatus(status, error = null, recovered = false) {
    backendStatus = status;
    backendError = error;
    updates?.backendChanged(recovered);
  }
  function gateway() {
    if (fixedGateway) return Promise.resolve(fixedGateway);
    if (gatewayAttempt) return gatewayAttempt;
    const retrying = backendStatus === 'failed';
    setBackendStatus('starting');
    return gatewayAttempt = connectInstalledGateway().then(value => {
      setBackendStatus('ready', null, retrying);
      return gatewayAddress(value);
    }).catch(cause => {
      setBackendStatus('failed', cause instanceof Error ? cause.message : String(cause));
      const error = new Error(`Gateway 启动失败：${backendError}`, { cause });
      console.error(error.message);
      throw error;
    });
  }
  async function retryBackend() {
    if (fixedGateway) return true;
    if (backendStatus !== 'starting') gatewayAttempt = undefined;
    await gateway();
    return true;
  }
  const server = createWorkbenchServer({ root: rendererRoot, gateway, onGatewayUnavailable(error) {
    if (backendStatus === 'ready') setBackendStatus('failed', error.message);
  } });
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
  /** @type {WeakSet<Electron.WebContents>} */
  const workbenchPages = new WeakSet();
  /** @param {Electron.WebContents | null} contents @param {Electron.PermissionCheckHandlerHandlerDetails} details */
  function isWorkbenchDocument(contents, details) {
    return Boolean(contents && workbenchPages.has(contents) && details.isMainFrame && details.requestingUrl
      && details.requestingUrl === contents.getURL() && contents.mainFrame.origin === origin
      && new URL(details.requestingUrl).pathname === '/');
  }
  partition.setPermissionCheckHandler((contents, permission, requestingOrigin, details) => {
    if (permission === 'clipboard-sanitized-write') return requestingOrigin === origin;
    return permission === 'media' && details.mediaType === 'audio' && isWorkbenchDocument(contents, details);
  });
  partition.setPermissionRequestHandler((contents, permission, callback, details) => {
    if (permission === 'clipboard-sanitized-write') return callback(details.requestingUrl.startsWith(origin + '/'));
    callback(permission === 'media' && 'mediaTypes' in details && details.mediaTypes?.length === 1
      && details.mediaTypes[0] === 'audio' && isWorkbenchDocument(contents, details));
  });
  let quitting = false;
  let stopOnQuit = false;
  let stopping = false;
  /** @type {BrowserWindow | null} */
  let mainWindow = null;
  const updates = tray && trayOnly ? installedUpdates({
    installRoot, backyardHome, userInstall: Boolean(installedHome), tray, dialog,
    getBackendStatus: () => ({ status: backendStatus, error: backendError }),
    retryBackend,
    getWindow: () => BrowserWindow.getFocusedWindow() ?? (mainWindow?.isVisible() ? mainWindow : null),
  }) : undefined;
  /** @type {(() => void) | undefined} */
  let stopUpdateChecks;
  function enableTray() {
    if (!tray) return;
    tray.setToolTip('Backyard');
    tray.setContextMenu(Menu.buildFromTemplate([
      { label: '打开 Web 端', click: () => {
        void gateway().then(url => shell.openExternal(url))
          .catch(cause => dialog.showErrorBox('无法打开 Backyard Web 端', String(cause)));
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
  app.on('before-quit', () => {
    quitting = true;
  });
  app.on('will-quit', event => {
    // 托盘正常退出可触发安装。独立 worker 回送已认证退出请求后，由它接管后台停机。
    if (stopOnQuit && !installQuit) {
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
    if (workbench) workbenchPages.add(contents);
    if (workbench && updates) {
      const trusted = (/** @type {Electron.WebFrameMain | null} */ frame) => frame && frame === contents.mainFrame
        && frame.origin === origin && new URL(frame.url).pathname === '/';
      contents.ipc.handle('backyard:installed-update', async (event, action, value) => {
        if (!trusted(event.senderFrame)) throw new Error('当前页面无权管理本机安装更新');
        switch (action) {
          case 'state': return updates.state;
          case 'installation': return updates.installation();
          case 'retry': return updates.retry();
          case 'rollback': return updates.rollback(value);
          case 'check': return updates.check();
          case 'download': return updates.download();
          case 'restart': await updates.restart(); return;
          case 'cancel': return updates.cancel();
          case 'source': return updates.readSource();
          case 'set-source': return updates.setSource(value);
          default: throw new Error('不支持的安装更新操作');
        }
      });
      const unobserve = updates.observe((state, recovered) => {
        const frame = contents.mainFrame;
        if (trusted(frame)) frame.send('backyard:installed-update-state', state, recovered);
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
      if (allowClose) return;
      event.preventDefault();
      if (closing) return;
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
  /** @type {Promise<void> | undefined} */
  let notificationRegistration;
  function prepareNotification() {
    return notificationRegistration ??= registerNotification().catch(error => {
      notificationRegistration = undefined;
      throw error;
    });
  }
  async function registerNotification() {
    if (!process.env.SystemRoot) throw new Error('缺少 Windows 系统目录 SystemRoot');
    if (!Notification.isSupported()) throw new Error('Windows 通知不可用');
    const target = join(installRoot, 'Backyard.exe');
    const args = '--desktop --installed-tray --show-client';
    // Electron 45 在首次初始化时异步重写快捷方式，随后登记版本目录中的 COM 服务器。
    // 等它登记本进程后再将两个入口指回固定启动器，避免下一次更新删除通知目标。
    await promisify(execFile)(join(process.env.SystemRoot, 'System32/WindowsPowerShell/v1.0/powershell.exe'),
      ['-NoProfile', '-NonInteractive', '-Command',
        `$ErrorActionPreference='Stop';$h=[Microsoft.Win32.Registry]::CurrentUser;` +
        `$path='Software\\Classes\\CLSID\\${edition.windowsToastActivator}\\LocalServer32';` +
        `for($i=0;$i -lt 100;$i++){$k=$h.OpenSubKey($path,$true);` +
        `if($k -and $k.GetValue('') -eq $env:BACKYARD_TOAST_PROCESS){$k.SetValue('',$env:BACKYARD_TOAST_LAUNCH);exit 0};` +
        `if($k){$k.Close()};Start-Sleep -Milliseconds 100};throw 'Windows Toast registration timeout'`],
      { windowsHide: true, timeout: 15_000, env: { ...process.env, BACKYARD_TOAST_PROCESS: process.execPath,
        BACKYARD_TOAST_LAUNCH: `"${target}" ${args}` } });
    const shortcut = join(app.getPath('appData'), 'Microsoft/Windows/Start Menu/Programs', `${edition.name}.lnk`);
    if (!shell.writeShortcutLink(shortcut, 'create', {
      target, cwd: installRoot, args,
      appUserModelId: windowsAppId,
      toastActivatorClsid: edition.windowsToastActivator,
    })) throw new Error(`登记 Windows 新回复通知失败：${shortcut}`);
  }
  function createWorkbenchWindow() {
    const window = new BrowserWindow({ webPreferences, ...workbenchChrome, width: 1440, height: 960, title: 'Backyard', icon,
      show: true });
    mainWindow = window;
    window.on('closed', () => { mainWindow = null; });
    attachWindow(window, origin, true);
    if (taskbarBadge) attachThreadAttention(window, origin, icon, trayMode ? prepareNotification : undefined, () => showClient());
    return window;
  }
  showClient = () => {
    if (stopping) return;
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

  enableTray();
  if (trayMode && process.argv.some(arg => arg.toLowerCase() === '-embedding')) {
    void prepareNotification().catch(error => console.error('激活 Windows 通知失败', error));
  }
  if (showOnReady) showClient();
}
