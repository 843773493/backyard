import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { extractComponent } from "../../packages/launcher/src/configuration/component-files.mjs";
import { readComponentManifest } from "../../packages/launcher/src/configuration/component-manifest.mjs";

import { installedComponentMatches } from "../../packages/launcher/src/configuration/component-roots.mjs";
import { readWindowsInstallation, readWindowsVersionManifest, windowsVersionRoot } from "../../packages/launcher/src/configuration/windows-installation.mjs";

const [root, payload, id, installation, home] = process.argv.slice(2);
const manifest = JSON.parse(await readFile(path.join(payload, "payload.json"), "utf8"));
const release = readComponentManifest(manifest, "windows-x64", manifest.version);
if (id === "--plan") {
  // 标记只存在于本次 NSIS 私有目录。必须在 File 指令之前判断，避免先释放再丢掉。
  const state = await readWindowsInstallation(installation).catch(error => {
    if (error.code !== "ENOENT") throw error;
    return null;
  });
  if (state) {
    if (state.pending || state.home !== home || state.edition !== (release.edition ?? "stable")) {
      throw new Error("离线维护的安装归属或待结算事务不一致");
    }
    const current = await readWindowsVersionManifest(installation, state.current, state.edition);
    const source = windowsVersionRoot(installation, state.current);
    for (const component of release.components) {
      if (!current.components.some(previous => previous.id === component.id &&
          previous.layout === component.layout && previous.content_sha256 === component.content_sha256)) continue;
      if (await installedComponentMatches(installation, source, component, release.target)) {
        await writeFile(path.join(payload, 'reuse-' + component.id), state.current.manifest_sha256, { flag: "wx" });
        console.log("复用组件", component.id);
      }
    }
  }
} else {
  const component = release.components.find(item => item.id === id);
  if (!component) throw new Error(`安装包缺少组件：${id}`);
  const archive = path.join(payload, `${id}.tar.gz`);
  // nsExec 按最后一次输出计算超时。只在实际解包有进度时续期。
  await extractComponent(archive, root, component, release.target, count => console.log(id, count));
}
