import { dialog } from "electron";
import { execFile } from "node:child_process";
import path from "node:path";
import { promisify } from "node:util";
import { checkWindowsUpdate, stageWindowsUpdate } from "../../../../packages/launcher/src/configuration/windows-component-plan.mjs";

const execute = promisify(execFile);

/**
 * @param {{ installRoot: string, boxteamHome: string, tray: import('electron').Tray }} options
 * @returns {import('electron').MenuItemConstructorOptions}
 */
export function installedUpdateMenu({ installRoot, boxteamHome, tray }) {
  /** @type {AbortController | null} */
  let operation = null;
  let tooltip = "";
  const check = async () => {
    if (operation) {
      const { response } = await dialog.showMessageBox({
        type: "info", title: "BoxTeam 更新", message: tooltip || "正在检查更新。",
        buttons: ["继续", "取消更新"], cancelId: 0,
      });
      if (response === 1) operation?.abort();
      return;
    }
    const controller = new AbortController();
    operation = controller;
    try {
      const plan = await checkWindowsUpdate(installRoot, { signal: controller.signal });
      if (plan.status !== "available") {
        await dialog.showMessageBox({
          type: "info", title: "BoxTeam 更新",
          message: plan.status === "current" ? `当前版本 ${plan.installed.version} 已是最新版。` :
            "当前安装需要先用完整离线安装包建立在线更新基线。",
        });
        return;
      }
      const download = await dialog.showMessageBox({
        type: "info", title: "BoxTeam 更新", message: `发现 BoxTeam ${plan.manifest.version}`,
        detail: `当前版本 ${plan.installed.version}。预计下载 ${new Intl.NumberFormat().format(plan.bytes)} 字节。下载时可继续使用工作台。`,
        buttons: ["下载", "稍后"], cancelId: 1,
      });
      if (download.response !== 0) return;
      let displayedPercent = -1;
      const staged = await stageWindowsUpdate(plan, path.join(boxteamHome, "installations", "windows-update"), {
        signal: controller.signal,
        onProgress({ received, planned }) {
          const percent = Math.floor(received * 100 / planned);
          if (displayedPercent === percent) return;
          displayedPercent = percent;
          tooltip = `BoxTeam ${plan.manifest.version} 下载中（${percent}%）`;
          tray.setToolTip(tooltip);
        },
      });
      controller.signal.throwIfAborted();
      const install = await dialog.showMessageBox({
        type: "info", title: "BoxTeam 更新", message: `BoxTeam ${plan.manifest.version} 已准备好`,
        detail: "请先保存工作。切换前会校验更新，随后自动关闭并重新打开 BoxTeam。",
        buttons: ["退出并安装", "稍后"], cancelId: 1,
      });
      if (install.response !== 0) return;
      await execute(path.join(installRoot, "BoxTeam.exe"), ["--request-component-update", staged.descriptor],
        { cwd: installRoot, windowsHide: true, env: { ...process.env, BOXTEAM_HOME: boxteamHome, BOXTEAM_NO_PAUSE: "1" } });
    } catch (error) {
      if (!controller.signal.aborted) {
        dialog.showErrorBox("BoxTeam 更新失败", String(error));
      }
    } finally {
      operation = null;
      tooltip = "";
      if (!tray.isDestroyed()) tray.setToolTip("BoxTeam");
    }
  };
  return { label: "检查更新…", click: () => { void check(); } };
}
