import { execFile } from "node:child_process";
import { EventEmitter } from "node:events";
import path from "node:path";
import { promisify } from "node:util";
import { scheduleComponentUpdate } from "../../../../packages/launcher/src/configuration/component-update-schedule.mjs";
import { readComponentUpdateSource, writeComponentUpdateSource } from "../../../../packages/launcher/src/configuration/component-installation.mjs";
import { checkWindowsUpdate, readWindowsDefaultUpdateSource, stageWindowsUpdate } from "../../../../packages/launcher/src/configuration/windows-component-plan.mjs";
import { readWindowsTrial } from "../../../../packages/launcher/src/configuration/windows-trial.mjs";

const execute = promisify(execFile);

/**
 * @typedef {{ version: string, commit: string, bytes: number }} UpdateRelease
 * @typedef {{ received: number, planned: number, reused: number }} DownloadProgress
 * @typedef {{ phase: "idle", current?: boolean, error?: string } |
 *   { phase: "checking" | "cancelling" } |
 *   { phase: "available" | "ready" | "installing", release: UpdateRelease, error?: string } |
 *   { phase: "downloading", release: UpdateRelease, progress?: DownloadProgress, started: number }} InstalledUpdateState
 */

const size = new Intl.NumberFormat();

/** @param {{ installRoot: string, boxteamHome: string, userInstall: boolean, tray: import('electron').Tray, dialog: import('electron').Dialog }} options */
export function installedUpdates({ installRoot, boxteamHome, userInstall, tray, dialog }) {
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
    const defaultUrl = await readWindowsDefaultUpdateSource(installRoot);
    const source = await readComponentUpdateSource(boxteamHome);
    return { defaultUrl, sourceUrl: source?.href ?? null };
  }

  /** @param {string | null} value */
  async function setSource(value) {
    if (changingSource || operation || state.phase === "installing") {
      throw new Error("更新操作正在执行，请先取消或等待结算");
    }
    changingSource = true;
    try {
      const { defaultUrl, sourceUrl } = await readSource();
      const saved = await writeComponentUpdateSource(boxteamHome, value);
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
    if (!tray.isDestroyed()) tray.setToolTip(next.phase === "downloading" && next.progress?.planned
      ? `BoxTeam ${next.release.version} 下载中（${Math.floor(next.progress.received * 100 / next.progress.planned)}%）`
      : "BoxTeam");
    changes.emit("state", next);
  }

  async function check(automatic = false) {
    const previous = state;
    if (changingSource || (previous.phase !== "idle" &&
        !(automatic && (previous.phase === "available" || previous.phase === "ready")))) return;
    if (!userInstall) {
      publish({ phase: "idle", error: "在线更新仅支持当前用户的安装，请使用按用户安装的完整安装包。" });
      return;
    }
    const controller = new AbortController();
    operation = controller;
    publish({ phase: "checking" });
    try {
      readWindowsTrial(installRoot);
      const source = await readComponentUpdateSource(boxteamHome);
      const result = await checkWindowsUpdate(installRoot, { signal: controller.signal, source });
      controller.signal.throwIfAborted();
      if (result.status === "available") {
        if (previous.phase === "ready" && plan?.index.digest === result.index.digest &&
            plan.installed.generation === result.installed.generation) {
          publish({ ...previous, error: undefined });
          return;
        }
        plan = result;
        staged = undefined;
        publish({ phase: "available", release: {
          version: result.manifest.version, commit: result.manifest.commit, bytes: result.bytes,
        } });
      } else {
        plan = undefined;
        staged = undefined;
        publish(result.status === "current" ? { phase: "idle", current: true } :
          { phase: "idle", error: "当前安装需要先用完整离线安装包建立在线更新基线。" });
      }
    } catch (error) {
      const detail = controller.signal.aborted ? undefined : String(error);
      if ((previous.phase === "ready" || previous.phase === "available") &&
          plan && Date.parse(plan.index.expires_at) > Date.now()) {
        publish({ ...previous, error: detail });
      } else {
        plan = undefined;
        staged = undefined;
        publish({ phase: "idle", error: detail });
      }
    } finally {
      operation = undefined;
    }
  }

  async function download() {
    if (changingSource || !plan || state.phase !== "available") return;
    const { release } = state;
    const controller = new AbortController();
    operation = controller;
    const started = Date.now();
    let nextProgressAt = 0;
    publish({ phase: "downloading", release, started });
    try {
      staged = await stageWindowsUpdate(plan, path.join(boxteamHome, "installations", "windows-update"), {
        signal: controller.signal,
        onProgress(progress) {
          const now = performance.now();
          if (controller.signal.aborted || (now < nextProgressAt && progress.received < progress.planned)) return;
          nextProgressAt = now + 100;
          publish({ phase: "downloading", release, progress, started });
        },
      });
      controller.signal.throwIfAborted();
      publish({ phase: "ready", release });
    } catch (error) {
      publish(controller.signal.aborted
        ? { phase: "available", release }
        : { phase: "idle", error: String(error) });
    } finally {
      operation = undefined;
    }
  }

  async function install(whenIdle = false) {
    if (changingSource || !plan || !staged || state.phase !== "ready") return false;
    if (Date.parse(plan.index.expires_at) <= Date.now()) {
      plan = undefined;
      staged = undefined;
      publish({ phase: "idle", error: "准备好的 Windows 更新已经过期，请重新检查更新。" });
      return false;
    }
    const { release } = state;
    publish({ phase: "installing", release });
    try {
      readWindowsTrial(installRoot);
      if (!whenIdle) {
        const action = await dialog.showMessageBox({
          type: "info", title: "BoxTeam 更新", message: `退出并安装 BoxTeam ${release.version}？`,
          detail: "请先保存工作。安装器会先校验更新，随后关闭并重新打开 BoxTeam。",
          buttons: ["退出并安装", "稍后"], cancelId: 1, defaultId: 1,
        });
        if (action.response !== 0) {
          publish({ phase: "ready", release });
          return false;
        }
      }
      await execute(path.join(installRoot, "BoxTeam.exe"), ["--request-component-update", staged.descriptor,
        ...(whenIdle ? ["--when-idle"] : [])],
        { cwd: installRoot, windowsHide: true, env: { ...process.env, BOXTEAM_HOME: boxteamHome, BOXTEAM_NO_PAUSE: "1" } });
      // 引导程序已接收，安装事务负责切换和失败反馈。
      if (!whenIdle) publish({ phase: "ready", release });
      return true;
    } catch (error) {
      publish({ phase: "ready", release, error: String(error) });
      if (whenIdle) throw error;
      return false;
    }
  }

  function cancel() {
    if (!operation || (state.phase !== "checking" && state.phase !== "downloading")) return;
    publish({ phase: "cancelling" });
    operation.abort();
  }

  function startAutomaticChecks() {
    if (process.env.BOXTEAM_AUTO_UPDATE === "0") return () => {};
    const stop = scheduleComponentUpdate(async () => {
      await check(true);
      if (state.phase === "available") await download();
    }, { onError: error => console.error("Windows 后台检查更新失败", error) });
    return () => {
      stop();
      cancel();
    };
  }

  async function fromTray() {
    if (state.phase === "idle") await check();
    const current = state;
    if (current.phase === "checking" || current.phase === "downloading") {
      const running = operation;
      const action = await dialog.showMessageBox({
        type: "info", title: "BoxTeam 更新", message: "正在准备更新。",
        buttons: ["继续", "取消更新"], cancelId: 0,
      });
      if (action.response === 1 && operation === running) cancel();
    } else if (current.phase === "available") {
      const action = await dialog.showMessageBox({
        type: "info", title: "BoxTeam 更新", message: `发现 BoxTeam ${current.release.version}`,
        detail: `最多下载 ${size.format(current.release.bytes)} 字节。下载时可继续使用工作台。`,
        buttons: ["下载", "稍后"], cancelId: 1,
      });
      if (action.response === 0 && state === current) await download();
    } else if (current.phase === "ready") {
      await install();
      if (state.phase === "ready" && state.error) dialog.showErrorBox("BoxTeam 更新未启动", state.error);
    } else if (current.phase === "idle" && (current.error || current.current)) {
      await dialog.showMessageBox({
        type: current.error ? "error" : "info", title: "BoxTeam 更新", message: current.error ?? "当前已是最新版。",
      });
    }
  }

  return {
    get state() { return state; },
    check, download, install, cancel, readSource, setSource, startAutomaticChecks,
    installOnQuit: () => process.env.BOXTEAM_AUTO_UPDATE === "0" ? false : install(true),
    /** @param {(state: InstalledUpdateState) => void} listener */
    observe(listener) {
      changes.on("state", listener);
      return () => changes.off("state", listener);
    },
    /** @type {import('electron').MenuItemConstructorOptions} */
    menu: { label: "检查更新…", click: () => {
      void fromTray().catch(error => dialog.showErrorBox("BoxTeam 更新失败", String(error)));
    } },
  };
}
