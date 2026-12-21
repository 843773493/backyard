import { readFile, stat } from "node:fs/promises";
import { homedir, userInfo } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { prepareRuntimeGeneration } from "./component-installation.mjs";
import { productEdition } from "./product-edition.mjs";

const home = userInfo().homedir;
const uid = process.getuid?.();
const directory = fileURLToPath(new URL(".", import.meta.url));
const packageOwner = (await stat(directory)).uid;
// 提升或共享安装只布置入口，终端用户首次显式启动时准备自己的运行时代。
if (uid && packageOwner === uid && path.resolve(home) === path.resolve(homedir())) {
  const release = JSON.parse(await readFile(new URL("./component-release.json", import.meta.url), "utf8"));
  const backyardHome = path.resolve(process.env.BACKYARD_HOME?.trim() || path.join(home, productEdition(release.edition).homeDirectory));
  const container = await stat(backyardHome).catch((error) => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  if (!container || (container.isDirectory() && container.uid === uid)) {
    const root = await prepareRuntimeGeneration({ backyardHome, release: { ...release, directory } });
    console.log(`Backyard 运行时代已准备: ${release.version} ${root}`);
  }
}
