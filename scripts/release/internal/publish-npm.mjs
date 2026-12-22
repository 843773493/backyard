import { createHash } from "node:crypto";
import { createReadStream } from "node:fs";
import { readFile } from "node:fs/promises";
import { parseArgs } from "node:util";
import { setTimeout as sleep } from "node:timers/promises";
import crossSpawn from "cross-spawn";
import { t as listTar } from "tar";
import { compareReleaseVersions } from "../../../packages/launcher/src/configuration/component-manifest.mjs";
import { npmRuntimePackage } from "../../../packages/launcher/src/configuration/npm-component-packages.mjs";
import { productEdition } from "../../../packages/launcher/src/configuration/product-edition.mjs";

export async function packageMetadata(archive) {
  let entry;
  await listTar({
    file: archive,
    filter: name => name === "package/package.json",
    onReadEntry: value => { entry = value.concat(); },
  });
  if (!entry) throw new Error(`npm 包缺少 package.json：${archive}`);
  return JSON.parse((await entry).toString("utf8"));
}

function npm(args, { allowMissing = false } = {}) {
  const result = crossSpawn.sync("npm", args, { encoding: "utf8", windowsHide: true });
  if (result.error) throw result.error;
  if (result.status === 0) return result.stdout.trim();
  if (allowMissing && /\bE404\b/.test(result.stderr)) return "";
  throw new Error(`npm ${args.join(" ")} 失败：${result.stderr.trim()}`);
}

export async function packageIntegrity(archive) {
  const hash = createHash("sha512");
  for await (const chunk of createReadStream(archive)) hash.update(chunk);
  return "sha512-" + hash.digest("base64");
}

async function publish(archive, name, version, tag) {
  const spec = `${name}@${version}`;
  const integrity = await packageIntegrity(archive);
  const lookup = () => npm(["view", spec, "dist.integrity", "--prefer-online"], { allowMissing: true });
  const previous = lookup();
  if (previous && previous !== integrity) throw new Error(`npm 已有同版异内容：${spec}`);
  if (tag === "latest") {
    const latest = npm(["view", `${name}@latest`, "version", "--prefer-online"], { allowMissing: true });
    if (latest && compareReleaseVersions(version, latest) < 0) throw new Error(`拒绝回退 npm latest：${spec} < ${latest}`);
  }
  if (!previous) npm(["publish", archive, "--access", "public", "--tag", tag]);
  for (const delay of [0, 1_000, 2_000, 4_000, 8_000]) {
    if (delay) await sleep(delay);
    if (lookup() !== integrity) continue;
    if (tag === "latest" && npm(["view", `${name}@latest`, "version", "--prefer-online"], { allowMissing: true }) !== version) {
      npm(["dist-tag", "add", spec, "latest"]);
    }
    return;
  }
  throw new Error(`npm 未返回预期包摘要：${spec}`);
}

export async function publishNpmRelease({ launcher, records, edition, version }) {
  const product = productEdition(edition);
  const targets = ["linux-x64", "windows-x64"];
  const launcherPackage = await packageMetadata(launcher);
  const platforms = await Promise.all(records.map(async (record) => {
    const archive = record.platform_tarball;
    const platform = await packageMetadata(archive);
    const components = await Promise.all(record.component_tarballs.map(async archive => ({
      archive, ...await packageMetadata(archive),
    })));
    const runtimeDependencies = Object.entries(platform.dependencies ?? {}).filter(([name]) => name.startsWith("@backyard/"));
    if (platform.version !== version || !components.length || runtimeDependencies.length !== components.length ||
        new Set(components.map(component => component.name)).size !== components.length ||
        components.some(component => !component.name.startsWith(platform.name + "-") ||
          !/^0\.0\.0-sha256\.h[a-f\d]{64}$/.test(component.version) ||
          platform.dependencies[component.name] !== component.version)) {
      throw new Error(`平台包和组件依赖不匹配：${archive}`);
    }
    return { archive, name: platform.name, components };
  }));
  if (launcherPackage.name !== product.npmPackage || launcherPackage.version !== version ||
      platforms.length !== targets.length || !targets.every(target => {
        const name = npmRuntimePackage(target, product.id);
        return launcherPackage.optionalDependencies?.[name] === version && platforms.some(platform => platform.name === name);
      })) {
    throw new Error(`主包与待发布的两份平台包不匹配：${product.npmPackage}@${version}`);
  }
  for (const platform of platforms) {
    for (const component of platform.components) {
      await publish(component.archive, component.name, component.version, "runtime");
    }
    await publish(platform.archive, platform.name, version, "latest");
  }
  await publish(launcher, product.npmPackage, version, "latest");
}

if (import.meta.main) {
  const { values } = parseArgs({ options: {
    launcher: { type: "string" }, publication: { type: "string", multiple: true },
    edition: { type: "string" }, version: { type: "string" },
  } });
  const records = await Promise.all(values.publication.map(async file => JSON.parse(await readFile(file, "utf8"))));
  await publishNpmRelease({ launcher: values.launcher, records, edition: values.edition, version: values.version });
}
