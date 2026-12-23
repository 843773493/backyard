import { execFile } from "node:child_process";
import { randomUUID } from 'node:crypto';
import { EventEmitter } from "node:events";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { promisify } from "node:util";
import { scheduleComponentUpdate } from "../../../../packages/launcher/src/configuration/component-update-schedule.mjs";
import { readComponentUpdateSource, writeComponentUpdateSource } from "../../../../packages/launcher/src/configuration/component-installation.mjs";
import { checkWindowsUpdate, readWindowsComponentInstallation, stageWindowsUpdate, windowsUpdateDefaultOrigin } from "../../../../packages/launcher/src/configuration/windows-component-plan.mjs";
import { readWindowsTrial, windowsTrialPath } from "../../../../packages/launcher/src/configuration/windows-trial.mjs";
import { readWindowsInstallation } from '../../../../packages/launcher/src/configuration/windows-installation.mjs';

const execute = promisify(execFile);

/**
 * @typedef {{ version: string, commit: string, bytes: number }} UpdateRelease
 * @typedef {{ received: number, planned: number, reused: number }} DownloadProgress
 * @typedef {{ phase: "idle", error?: string, backgroundError?: boolean } |
 *   { phase: "checking" | "cancelling" } |
 *   { phase: "available" | "preparing" | "ready" | "restarting", release: UpdateRelease, error?: string } |
 *   { phase: "downloading", release: UpdateRelease, progress?: DownloadProgress, started: number }} InstalledUpdateState
 */

const size = new Intl.NumberFormat();
const offlineInstallNotice = '在线更新需要当前用户的安装登记。旧的系统级安装请先从 Windows 设置卸载旧程序，保留 Home，再用完整安装包按用户安装。';

/** @param {{ installRoot: string, backyardHome: string, userInstall: boolean, tray: import('electron').Tray, dialog: import('electron').Dialog, getWindow: () => import('electron').BrowserWindow | null, getBackendStatus?: () => { status: string, error: string | null }, retryBackend?: () => Promise<boolean>, executeLauncher?: typeof execute }} options */
export function installedUpdates({ installRoot, backyardHome, userInstall, tray, dialog, getWindow,
  getBackendStatus = () => ({ status: 'unknown', error: null }), retryBackend = async () => false,
  executeLauncher = execute }) {
  const changes = new EventEmitter();
  /** @type {InstalledUpdateState} */
  let state = { phase: "idle" };
  /** @type {Extract<Awaited<ReturnType<typeof checkWindowsUpdate>>, { status: "available" }> | undefined} */
  let plan;
  /** @type {Awaited<ReturnType<typeof stageWindowsUpdate>> | undefined} */
  let staged;
  /** @type {AbortController | undefined} */
  let operation;
  /** @type {string | undefined} */
  let operationId;
  let changingSource = false;

  async function readSource() {
    const [source, installation] = await Promise.all([
      readComponentUpdateSource(backyardHome), readWindowsComponentInstallation(installRoot),
    ]);
    return { defaultUrl: windowsUpdateDefaultOrigin(installation?.trust.channel)?.href ?? null, sourceUrl: source?.href ?? null };
  }

  async function installation() {
    if (!userInstall) {
      return { status: 'unsupported', operation: null, version: null,
        backend_status: getBackendStatus().status, error: offlineInstallNotice };
    }
    const [selected, source] = await Promise.all([readWindowsInstallation(installRoot), readSource()]);
    if (selected.home !== backyardHome || !selected.current) {
      throw new Error('Windows 安装选择与当前桌面不一致');
    }
    const backend = getBackendStatus();
    const failed = state.phase === 'idle' && !state.error && !operationId ? selected.failure : undefined;
    return { current_version: selected.current.version, previous_version: selected.previous?.version ?? null,
      backend_status: backend.status, error: ('error' in state ? state.error : null) ?? backend.error ?? failed?.error ?? null,
      stage: null,
      status: failed ? 'failed' : state.phase,
      operation: selected.pending?.id ?? failed?.operation ?? operationId ?? staged?.id ?? selected.committed_operation ?? null,
      version: 'release' in state ? state.release.version : failed?.version ?? selected.current.version,
      source_url: source.sourceUrl ?? source.defaultUrl,
      rollback_blocked_reason: null,
      ...('progress' in state && state.progress ? { received_bytes: state.progress.received,
        planned_bytes: state.progress.planned, reused_bytes: state.progress.reused } : {}) };
  }

  /** @param {string} version */
  async function rollback(version) {
    if (changingSource || operation || !['idle', 'available', 'ready'].includes(state.phase)) throw new Error('安装操作进行中');
    const id = randomUUID();
    const previousState = state;
    const previousId = operationId;
    operationId = id;
    publish({ phase: 'preparing', release: { version, commit: '', bytes: 0 } });
    try {
      const selected = await readWindowsInstallation(installRoot);
      if (!selected.previous || selected.previous.version !== version) throw new Error('回退目标不属于本安装上一版');
      await runUpdate(id, '--prepare-rollback', `${id}:${version}`);
      await runUpdate(id, '--rollback');
    } catch (error) {
      operationId = previousId;
      publish(previousState);
      throw error;
    }
  }

  /** @param {string | null} value */
  async function setSource(value) {
    if (changingSource || operation || state.phase === "restarting" || state.phase === "preparing") {
      throw new Error("更新操作正在执行，请先取消或等待结算");
    }
    changingSource = true;
    try {
      const { defaultUrl, sourceUrl } = await readSource();
      const saved = await writeComponentUpdateSource(backyardHome, value);
      if (saved !== sourceUrl) {
        plan = undefined;
        staged = undefined;
        operationId = undefined;
        publish({ phase: "idle" });
      }
      return { defaultUrl, sourceUrl: saved };
    } finally {
      changingSource = false;
    }
  }
  /** @param {InstalledUpdateState} next */
  function publish(next) {
    state = next;
    if (!tray.isDestroyed()) {
      const label = next.phase === 'preparing' ? 'Backyard · 正在准备更新' :
        next.phase === 'ready' ? 'Backyard · 更新已准备好' : 'Backyard';
      tray.setToolTip(next.phase === 'downloading' && next.progress?.planned
        ? `Backyard ${next.release.version} 下载中（${Math.floor(next.progress.received * 100 / next.progress.planned)}%）` : label);
    }
    changes.emit("state", next);
  }

  async function check(automatic = false) {
    const previous = state;
    const previousId = operationId;
    if (changingSource || (previous.phase !== "idle" &&
        !(automatic && (previous.phase === "available" || previous.phase === "ready")))) return false;
    operationId = randomUUID();
    if (!userInstall) {
      publish({ phase: "idle", error: offlineInstallNotice, backgroundError: automatic });
      return false;
    }
    const controller = new AbortController();
    operation = controller;
    publish({ phase: "checking" });
    try {
      readWindowsTrial(installRoot);
      const source = await readComponentUpdateSource(backyardHome);
      const result = await checkWindowsUpdate(installRoot, { signal: controller.signal, source, automatic });
      controller.signal.throwIfAborted();
      if (result.status === "available") {
        if (previous.phase === "ready" && plan?.index.digest === result.index.digest &&
            plan.installed.generation === result.installed.generation) {
          operationId = previousId;
          publish({ ...previous, error: undefined });
          return false;
        }
        plan = result;
        staged = undefined;
        publish({ phase: "available", release: {
          version: result.manifest.version, commit: result.manifest.commit, bytes: result.bytes,
        } });
      } else {
        plan = undefined;
        staged = undefined;
        publish(result.status === "source-required" && !automatic
          ? { phase: "idle", error: "请在「设置 → 软件更新」填写 Insiders 镜像或 GitHub 预发行地址。" }
          : result.status !== "offline-required" ? { phase: "idle" } :
          { phase: "idle", error: "当前安装需要先用完整离线安装包建立在线更新基线。", backgroundError: automatic });
      }
      return result.status === "current";
    } catch (error) {
      const detail = controller.signal.aborted ? undefined : String(error);
      if ((previous.phase === "ready" || previous.phase === "available") &&
          plan && Date.parse(plan.index.expires_at) > Date.now()) {
        operationId = previousId;
        publish({ ...previous, error: detail });
      } else {
        plan = undefined;
        staged = undefined;
        publish(detail === undefined ? { phase: "idle" } : { phase: "idle", error: detail, backgroundError: automatic });
      }
    } finally {
      operation = undefined;
    }
    return false;
  }

  /**
   * @param {string} id
   * @param {"--prepare" | "--restart" | "--when-idle" | "--prepare-rollback" | "--rollback"} mode
   */
  async function runUpdate(id, mode, descriptor = id) {
    const runRoot = path.join(path.dirname(windowsTrialPath(installRoot)), id);
    try {
      await executeLauncher(path.join(installRoot, "Backyard.exe"), ["--request-component-update", descriptor, mode],
        { cwd: installRoot, windowsHide: true, env: { ...process.env, BACKYARD_HOME: backyardHome, BACKYARD_NO_PAUSE: "1" } });
    } catch (error) {
      const detail = await readFile(path.join(runRoot, 'error.txt'), 'utf8').catch(readError => {
        if (readError.code !== 'ENOENT') throw readError;
        return error instanceof Error ? error.message : String(error);
      });
      throw new Error(detail, { cause: error });
    }
    return runRoot;
  }

  async function download(automatic = false) {
    if (changingSource || !plan || state.phase !== "available") return;
    let { release } = state;
    const controller = new AbortController();
    operation = controller;
    const started = Date.now();
    let nextProgressAt = 0;
    publish({ phase: "downloading", release, started });
    try {
      const candidate = await stageWindowsUpdate(plan, path.join(backyardHome, "installations", "windows-update"), {
        signal: controller.signal, id: operationId,
        onProgress(progress) {
          const now = performance.now();
          if (controller.signal.aborted || (now < nextProgressAt && progress.received < progress.planned)) return;
          release = { ...release, bytes: progress.planned + progress.reused };
          nextProgressAt = now + 100;
          publish({ phase: "downloading", release, progress, started });
        },
      });
      controller.signal.throwIfAborted();
      publish({ phase: 'preparing', release });
      const runRoot = await runUpdate(candidate.id, '--prepare', candidate.descriptor);
      const prepared = JSON.parse(await readFile(path.join(runRoot, 'receipt-plan.json'), 'utf8'));
      if (prepared.id !== candidate.id || prepared.to !== plan.manifest.version) {
        throw new Error('更新准备回执与当前候选不一致');
      }
      staged = candidate;
      publish({ phase: "ready", release });
    } catch (error) {
      publish(controller.signal.aborted
        ? { phase: "available", release }
        : { phase: "idle", error: String(error), backgroundError: automatic });
    } finally {
      operation = undefined;
    }
  }

  async function restart(whenIdle = false) {
    if (changingSource || !plan || !staged || state.phase !== "ready") return false;
    if (Date.parse(plan.index.expires_at) <= Date.now()) {
      plan = undefined;
      staged = undefined;
      publish({ phase: "idle", error: "准备好的 Windows 更新已经过期，请重新检查更新。" });
      return false;
    }
    const { release } = state;
    publish({ phase: "restarting", release });
    try {
      readWindowsTrial(installRoot);
      await runUpdate(staged.id, whenIdle ? '--when-idle' : '--restart');
      return true;
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      publish({ phase: 'idle', error: detail });
      if (whenIdle) throw error;
      return false;
    }
  }

  let showingReady = false;
  async function showReady() {
    if (state.phase !== 'ready' || showingReady) return;
    const candidate = staged;
    const version = state.release.version;
    showingReady = true;
    try {
      const window = getWindow();
      /** @type {import('electron').MessageBoxOptions} */
      const prompt = {
        type: 'info', title: 'Backyard 更新', message: `Backyard ${version} 更新已准备好`,
        detail: '立即重启将保存并关闭工作台，然后启用新版。',
        buttons: ['立即重启', '稍后'], cancelId: 1, defaultId: 1,
      };
      const result = await (window ? dialog.showMessageBox(window, prompt) : dialog.showMessageBox(prompt));
      if (result.response === 0 && state.phase === 'ready' && staged === candidate && !await restart()) {
        const current = /** @type {InstalledUpdateState} */ (state);
        if ('error' in current && current.error) dialog.showErrorBox('Backyard 未能重启', current.error);
      }
    } finally {
      showingReady = false;
    }
  }

  function cancel() {
    if (!operation || (state.phase !== "checking" && state.phase !== "downloading")) return;
    publish({ phase: "cancelling" });
    operation.abort();
  }

  function startAutomaticChecks() {
    if (process.env.BACKYARD_AUTO_UPDATE === "0") return () => {};
    const stop = scheduleComponentUpdate(async () => {
      await check(true);
      if (state.phase === "available") await download(true);
    }, { onError: error => console.error("Windows 后台检查更新失败", error) });
    return () => {
      stop();
      cancel();
    };
  }

  async function fromTray() {
    const noUpdate = state.phase === "idle" && await check();
    const current = state;
    if (current.phase === "checking" || current.phase === "downloading") {
      const running = operation;
      const action = await dialog.showMessageBox({
        type: "info", title: "Backyard 更新", message: "正在准备更新。",
        buttons: ["继续", "取消更新"], cancelId: 0,
      });
      if (action.response === 1 && operation === running) cancel();
    } else if (current.phase === 'preparing' || current.phase === 'restarting') {
      await dialog.showMessageBox({ type: 'info', title: 'Backyard 更新', message: current.phase === 'preparing' ? '正在校验并准备更新。' : '正在重启以启用更新。' });
    } else if (current.phase === "available") {
      const action = await dialog.showMessageBox({
        type: "info", title: "Backyard 更新", message: `发现 Backyard ${current.release.version}`,
        detail: `最多下载 ${size.format(current.release.bytes)} 字节。下载时可继续使用工作台。`,
        buttons: ["更新", "稍后"], cancelId: 1,
      });
      if (action.response === 0 && state === current) {
        await download();
        const settled = /** @type {InstalledUpdateState} */ (state);
        if (settled.phase === 'idle' && settled.error) dialog.showErrorBox('Backyard 更新失败', settled.error);
      }
    } else if (current.phase === "ready") {
      await showReady();
    } else if (current.phase === "idle" && (current.error || noUpdate)) {
      await dialog.showMessageBox({
        type: current.error ? "error" : "info", title: "Backyard 更新", message: current.error ?? "当前没有可用更新。",
      });
    }
  }

  return {
    get state() { return state; },
    check, download, restart, cancel, readSource, setSource, installation, rollback,
    backendChanged: (recovered = false) => changes.emit("state", state, recovered),
    retry: retryBackend, startAutomaticChecks,
    installOnQuit: () => process.env.BACKYARD_AUTO_UPDATE === "0" ? false : restart(true),
    /** @param {(state: InstalledUpdateState, recovered?: boolean) => void} listener */
    observe(listener) {
      changes.on("state", listener);
      return () => changes.off("state", listener);
    },
    /** @type {import('electron').MenuItemConstructorOptions} */
    menu: { label: "检查更新…", click: () => {
      void fromTray().catch(error => dialog.showErrorBox("Backyard 更新失败", String(error)));
    } },
  };
}
