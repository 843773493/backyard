import { readFile, stat } from "node:fs/promises";
import { homedir, userInfo } from "node:os";
import path from "node:path";
import { prepareRuntimeGeneration } from "./component-installation.mjs";

const home = userInfo().homedir;
const uid = process.getuid?.();
const packageOwner = (await stat(process.cwd())).uid;
// 提升或共享安装只布置入口，终端用户首次显式启动时准备自己的运行时代。
if (uid && packageOwner === uid && path.resolve(home) === path.resolve(homedir())) {
  const boxteamHome = path.resolve(process.env.BOXTEAM_HOME?.trim() || path.join(home, ".boxteams"));
  const container = await stat(boxteamHome).catch((error) => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  if (!container || (container.isDirectory() && container.uid === uid)) {
    const release = JSON.parse(await readFile(new URL("./component-release.json", import.meta.url), "utf8"));
    const root = await prepareRuntimeGeneration({ boxteamHome, release });
    console.log(`BoxTeam 运行时代已准备: ${release.version} ${root}`);
  }
}
