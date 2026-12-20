import { readFile } from "node:fs/promises";
import path from "node:path";
import { extractComponent, verifyComponentArchive } from "../../packages/launcher/src/configuration/component-files.mjs";
import { readComponentManifest } from "../../packages/launcher/src/configuration/component-manifest.mjs";

const [root, payload, id] = process.argv.slice(2);
const manifest = JSON.parse(await readFile(path.join(payload, "payload.json"), "utf8"));
const release = readComponentManifest(manifest, "windows-x64", manifest.version);
const component = release.components.find(item => item.id === id);
if (!component) throw new Error(`安装包缺少组件：${id}`);
const archive = path.join(payload, `${id}.tar.gz`);
await verifyComponentArchive(archive, component);
await extractComponent(archive, root, component, release.target);
