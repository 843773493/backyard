import { execFile, spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { once } from "node:events";
import { lstat, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { createConnection } from "node:net";
import os from "node:os";
import path from "node:path";
import { promisify } from "node:util";
import { chromium } from "playwright";
import { browserLaunchOptions } from "../browserRuntime.js";

const runFile = promisify(execFile);
async function requireSecretService() {
  const call = (object, method, ...parameters) => runFile("gdbus", [
    "call", "--session", "--timeout", "3", "--dest", "org.freedesktop.secrets",
    "--object-path", object, "--method", method, ...parameters,
  ], { timeout: 4000 });
  const alias = await call("/org/freedesktop/secrets", "org.freedesktop.Secret.Service.ReadAlias", "default");
  const collection = alias.stdout.match(/objectpath '(\/[^']*)'/)?.[1];
  if (!collection || collection === "/") throw new Error("目标 Linux 账户没有默认 Secret Service 凭据库");
  const state = await call(collection, "org.freedesktop.DBus.Properties.Get", "org.freedesktop.Secret.Collection", "Locked");
  if (state.stdout.trim() !== "(<false>,)") throw new Error("请先解锁目标 Linux 账户的凭据库");
}

async function stopDisplay(child, exited) {
  if (child.pid && child.exitCode === null && child.signalCode === null) {
    child.kill("SIGTERM");
    const deadline = setTimeout(() => child.kill("SIGKILL"), 2000);
    try {
      await exited;
    } finally {
      clearTimeout(deadline);
    }
  }
}

export async function launchPersistentWindow(profile) {
  if (process.platform !== "linux") {
    throw Object.assign(new Error("持久浏览器完整窗口目前仅支持 Linux 目标"), {
      code: "browser_window_requires_linux",
    });
  }
  try {
    await requireSecretService();
  } catch (cause) {
    throw Object.assign(new Error("持久浏览器需要目标主机提供可用、已解锁的 Secret Service；不会改用明文保存", { cause }), {
      code: "browser_window_requires_unlocked_secret_service",
    });
  }
  await mkdir(profile, { recursive: true, mode: 0o700 });
  if (!(await lstat(profile)).isDirectory()) throw new Error("持久 Chromium 资料不是实际目录");
  // Unix socket 长度与业务工作区路径无关；X11 和 RFB 均不开放 TCP 监听。
  const directory = await mkdtemp(path.join(os.tmpdir(), "bt-browser-"));
  const authority = path.join(directory, "authority");
  const socket = path.join(directory, "rfb.sock");
  let display;
  let exited;
  try {
    // Xorg Xauthority 的 FamilyWild 记录。实际显示号由 X server 原子分配。
    await writeFile(authority, Buffer.concat([
      Buffer.from("ffff0000000000124d49542d4d414749432d434f4f4b49452d310010", "hex"),
      randomBytes(16),
    ]), { mode: 0o600 });
    display = spawn("Xtigervnc", [
      "-displayfd", "3", "-auth", authority, "-nolisten", "tcp",
      "-rfbport", "-1", "-rfbunixpath", "rfb.sock", "-rfbunixmode", "0600",
      "-SecurityTypes", "None", "-AlwaysShared", "-geometry", "1280x800", "-depth", "24",
    ], { cwd: directory, stdio: ["ignore", "ignore", "inherit", "pipe"] });
    // close 总在退出或 spawn 失败后发出；错误由 displayfd 的启动等待向调用方交付。
    exited = new Promise(resolve => display.once("close", resolve));
    const timeout = AbortSignal.timeout(5000);
    const [data] = await Promise.race([
      once(display.stdio[3], "data", { signal: timeout }),
      once(display, "close", { signal: timeout }).then(([code]) => {
        throw new Error(`Linux 私有图形服务在就绪前退出: exit=${code}`);
      }),
    ]);
    const number = data.toString("ascii").trim();
    if (!/^\d+$/.test(number) || !(await lstat(socket)).isSocket()) {
      throw new Error("原生窗口未交付有效的私有显示与 RFB socket");
    }
    const options = browserLaunchOptions();
    const context = await chromium.launchPersistentContext(profile, {
      ...options, headless: false, viewport: null,
      ignoreDefaultArgs: ["--enable-automation", "--disable-extensions", "--password-store=basic", "--use-mock-keychain"],
      args: [...options.args, "--password-store=gnome-libsecret", "--window-position=0,0", "--window-size=1280,800"],
      env: { ...process.env, DISPLAY: `:${number}`, XAUTHORITY: authority },
    });
    return {
      context,
      connect: () => createConnection(socket),
      exited,
      displayExited: () => display.exitCode !== null || display.signalCode !== null,
      async close() {
        // Chromium 自己结清资料并退出后才拆显示，不以 socket 断开替代进程关闭。
        try {
          await context.close();
        } finally {
          await stopDisplay(display, exited);
          await rm(directory, { recursive: true, force: true });
        }
      },
    };
  } catch (error) {
    if (display) await stopDisplay(display, exited);
    await rm(directory, { recursive: true, force: true });
    if (error.code === "ENOENT" && error.syscall === "spawn Xtigervnc") {
      throw Object.assign(new Error("目标 Linux 主机缺少可运行的 Xtigervnc", { cause: error }), {
        code: "browser_window_requires_tigervnc",
      });
    }
    throw error;
  }
}
