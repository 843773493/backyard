import { execFile } from "node:child_process";
import { EventEmitter } from "node:events";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { promisify } from "node:util";
import { scheduleComponentUpdate } from "../../../../packages/launcher/src/configuration/component-update-schedule.mjs";
import { readComponentUpdateSource, writeComponentUpdateSource } from "../../../../packages/launcher/src/configuration/component-installation.mjs";
import { checkWindowsUpdate, readWindowsComponentInstallation, stageWindowsUpdate, windowsUpdateDefaultOrigin } from "../../../../packages/launcher/src/configuration/windows-component-plan.mjs";
import { readWindowsTrial, waitForWindowsUpdateExecutor, windowsTrialPath } from "../../../../packages/launcher/src/configuration/windows-trial.mjs";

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

/** @param {{ installRoot: string, backyardHome: string, userInstall: boolean, tray: import('electron').Tray, dialog: import('electron').Dialog, getWindow: () => import('electron').BrowserWindow | null, executeInstaller?: typeof execute }} options */
export function installedUpdates({ installRoot, backyardHome, userInstall, tray, dialog, getWindow, executeInstaller = execute }) {
  const changes = new EventEmitter();
  /** @type {InstalledUpdateState} */
  let state = { phase: "idle" };
  /** @type {Extract<Awaited<ReturnType<typeof checkWindowsUpdate>>, { status: "available" }> | undefined} */
  let plan;
  /** @type {Awaited<ReturnType<typeof stageWindowsUpdate>> | undefined} */
  let staged;
  /** @type {AbortController | undefined} */
  let operation;
  let changingSource = false;

  async function readSource() {
    const [source, installation] = await Promise.all([
      readComponentUpdateSource(backyardHome), readWindowsComponentInstallation(installRoot),
    ]);
    return { defaultUrl: windowsUpdateDefaultOrigin(installation?.trust.channel)?.href ?? null, sourceUrl: source?.href ?? null };
  }

  /** @param {string | null} value */
  async function setSource(value) {
    if (changingSource || operation || state.phase === "restarting") {
      throw new Error("更新操作正在执行，请先取消或等待结算");
    }
    changingSource = true;
    try {
      const { defaultUrl, sourceUrl } = await readSource();
      const saved = await writeComponentUpdateSource(backyardHome, value);
      if (saved !== sourceUrl) {
        plan = undefined;
        staged = undefined;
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
    if (changingSource || (previous.phase !== "idle" &&
        !(automatic && (previous.phase === "available" || previous.phase === "ready")))) return false;
    if (!userInstall) {
      publish({ phase: "idle", error: "在线更新需要当前用户的安装登记。旧的系统级安装请先卸载旧程序，保留 Home，再用完整安装包按用户安装。", backgroundError: automatic });
      return false;
    }
    const controller = new AbortController();
    operation = controller;
    publish({ phase: "checking" });
    try {
      readWindowsTrial(installRoot);
      const source = await readComponentUpdateSource(backyardHome);
      const result = await checkWindowsUpdate(installRoot, { signal: controller.signal, source });
      controller.signal.throwIfAborted();
      if (result.status === "available") {
        if (previous.phase === "ready" && plan?.index.digest === result.index.digest &&
            plan.installed.generation === result.installed.generation) {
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

  /** @param {NonNullable<typeof staged>} candidate @param {"--prepare" | "--restart" | "--when-idle"} mode */
  async function runInstaller(candidate, mode) {
    const runRoot = path.join(path.dirname(windowsTrialPath(installRoot)), candidate.id);
    try {
      await executeInstaller(path.join(installRoot, "Backyard.exe"), ["--request-component-update", candidate.descriptor, mode],
        { cwd: installRoot, windowsHide: true, env: { ...process.env, BACKYARD_HOME: backyardHome, BACKYARD_NO_PAUSE: "1" } });
    } catch (error) {
      throw new Error(await installerError(runRoot), { cause: error });
    }
    return runRoot;
  }

  /** @param {string} runRoot */
  async function installerError(runRoot) {
    try {
      const bytes = await readFile(path.join(runRoot, 'error.txt'));
      return bytes[0] === 0xff && bytes[1] === 0xfe ? bytes.subarray(2).toString('utf16le') : bytes.toString('utf8');
    } catch (error) {
      if (/** @type {{ code?: string }} */ (error).code !== 'ENOENT') throw error;
      return 'Windows 更新执行器未完成操作，请查看安装日志。';
    }
  }

  async function download(automatic = false) {
    if (changingSource || !plan || state.phase !== "available") return;
    const { release } = state;
    const controller = new AbortController();
    operation = controller;
    const started = Date.now();
    let nextProgressAt = 0;
    publish({ phase: "downloading", release, started });
    try {
      const candidate = await stageWindowsUpdate(plan, path.join(backyardHome, "installations", "windows-update"), {
        signal: controller.signal,
        onProgress(progress) {
          const now = performance.now();
          if (controller.signal.aborted || (now < nextProgressAt && progress.received < progress.planned)) return;
          nextProgressAt = now + 100;
          publish({ phase: "downloading", release, progress, started });
        },
      });
      controller.signal.throwIfAborted();
      publish({ phase: 'preparing', release });
      await runInstaller(candidate, '--prepare');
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
      const runRoot = await runInstaller(staged, whenIdle ? '--when-idle' : '--restart');
      if (!whenIdle) void observeInstaller(runRoot);
      return true;
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      publish({ phase: 'idle', error: detail });
      if (whenIdle) throw error;
      return false;
    }
  }

  /** @param {string} runRoot */
  async function observeInstaller(runRoot) {
    try {
      await waitForWindowsUpdateExecutor(runRoot);
      publish({ phase: 'idle', error: await installerError(runRoot) });
    } catch (error) {
      publish({ phase: 'idle', error: `读取更新结果失败：${String(error)}` });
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
    check, download, restart, cancel, readSource, setSource, startAutomaticChecks,
    installOnQuit: () => process.env.BACKYARD_AUTO_UPDATE === "0" ? false : restart(true),
    /** @param {(state: InstalledUpdateState) => void} listener */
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
