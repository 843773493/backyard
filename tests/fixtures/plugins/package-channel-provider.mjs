import { createHash } from "node:crypto";
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { parse as parseJsonc } from "jsonc-parser";

import { archivePluginDirectory, pluginDirectoryDigest } from "../../../scripts/plugins/artifact-directory.mjs";
import { buildPluginSdk } from "../../../scripts/plugins/build-sdk.mjs";

export const CHANNEL_PROVIDER_FIXTURES = Object.freeze({
  primary: Object.freeze({
    packageId: "proof.channel-fixture",
    pluginId: "fixture",
    providerId: "fixture.mock",
    fileName: "channel-provider.zip",
  }),
  telegram: Object.freeze({
    packageId: "proof.channel-telegram",
    pluginId: "telegram",
    providerId: "telegram.mock",
    fileName: "channel-provider-telegram.zip",
  }),
  alternate: Object.freeze({
    packageId: "proof.channel-fixture-alt",
    pluginId: "echo",
    providerId: "echo.mock",
    fileName: "channel-provider-alt.zip",
  }),
  historical: Object.freeze({
    packageId: "backyard.gateway-channels",
    pluginId: "channels",
    providerId: "channels.qq",
    fileName: "channel-provider-historical.zip",
  }),
});

function run(executable, args, cwd, environment) {
  const result = Bun.spawnSync([executable, ...args], {
    cwd,
    env: environment,
    stdout: "pipe",
    stderr: "pipe",
  });
  if (result.exitCode !== 0) {
    throw new Error(`Channel fixture 打包失败: ${path.basename(executable)} ${args[0]} exit=${result.exitCode}:\n`
      + result.stdout.toString("utf8") + result.stderr.toString("utf8"));
  }
}

function fixtureManifest(projectRoot, identity, target) {
  const source = path.join(projectRoot, "tests/fixtures/plugins/channel-provider/plugin.jsonc");
  const manifest = parseJsonc(readFileSync(source, "utf8"));
  const [plugin] = manifest.plugins;
  const [provider] = plugin.contributes.channels;
  manifest.package_id = identity.packageId;
  manifest.name = identity.packageId;
  manifest.target = target;
  plugin.id = identity.pluginId;
  plugin.name = identity.pluginId;
  provider.id = identity.providerId;
  provider.name = identity.providerId;
  if (identity === CHANNEL_PROVIDER_FIXTURES.telegram) {
    provider.registration_methods = ["credentials"];
    provider.credential_fields = [{ key: "bot_token", label: "Bot token", required: true, secret: true }];
    delete plugin.contributes.skills;
    plugin.requires = plugin.requires.filter(item => item.extension_point !== "skills");
    const schema = plugin.contributes.configuration.properties.channels.properties.accounts
      .properties.entries.additionalProperties.properties;
    schema.credentials.required = ["bot_token"];
    schema.credentials.properties = { bot_token: { type: "string", minLength: 1, writeOnly: true } };
  }
  if (identity === CHANNEL_PROVIDER_FIXTURES.historical) {
    // 接受没有私密输入的历史配置，运行仍使用本地平台替身。
    const schema = plugin.contributes.configuration.properties.channels.properties.accounts
      .properties.entries.additionalProperties.properties;
    delete schema.credentials.required;
  }
  return manifest;
}

export async function packChannelProviderFixture({
  projectRoot,
  output,
  identity,
  target,
  bunExecutable,
  nodeExecutable,
  sdk: suppliedSdk,
}) {
  if (!Object.values(CHANNEL_PROVIDER_FIXTURES).includes(identity)) {
    throw new Error("Channel fixture 身份必须来自固定测试身份清单");
  }
  if (!path.isAbsolute(output) || !output.endsWith(".zip") || existsSync(output)) {
    throw new Error(`Channel fixture 输出必须是未使用的绝对 ZIP 路径: ${output}`);
  }
  const sdk = suppliedSdk ?? buildPluginSdk({
    projectRoot, language: "node", bunExecutable, nodeExecutable,
  });
  mkdirSync(path.dirname(output), { recursive: true });
  const stage = mkdtempSync(path.join(path.dirname(output), ".channel-provider-"));
  const packageRoot = path.join(stage, "package");
  try {
    mkdirSync(packageRoot);
    cpSync(path.join(projectRoot, "tests/fixtures/plugins/channel-provider/entry.mjs"),
      path.join(packageRoot, "entry.mjs"));
    cpSync(path.join(projectRoot, "tests/fixtures/plugins/channel-provider/skills"),
      path.join(packageRoot, "skills"), { recursive: true });
    if (identity === CHANNEL_PROVIDER_FIXTURES.alternate) {
      const skill = path.join(packageRoot, "skills/channel-communication/SKILL.md");
      writeFileSync(skill, readFileSync(skill, "utf8").replace("name: channel-provider-communication", "name: alternate-channel-provider-communication"));
    }
    writeFileSync(path.join(packageRoot, "plugin.jsonc"),
      JSON.stringify(fixtureManifest(projectRoot, identity, target), null, 2) + "\n");
    const sdkPath = `vendor/sdk/${sdk.digest}/${path.basename(sdk.archive)}`;
    mkdirSync(path.dirname(path.join(packageRoot, sdkPath)), { recursive: true });
    cpSync(sdk.archive, path.join(packageRoot, sdkPath));
    writeFileSync(path.join(packageRoot, "package.json"), JSON.stringify({
      name: `backyard-${identity.packageId}`,
      version: "1.0.0",
      private: true,
      type: "module",
      dependencies: { "@backyard/plugin-sdk": `file:${sdkPath}` },
    }, null, 2) + "\n");
    const home = path.join(stage, "home");
    mkdirSync(home);
    const environment = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
      !/^(NPM_|UV_|PIP_|PYTHON|BUN_)/i.test(key)));
    environment.HOME = home;
    environment.USERPROFILE = home;
    environment.BUN_INSTALL_CACHE_DIR = process.env.BUN_INSTALL_CACHE_DIR
      ?? path.join(os.homedir(), ".bun/install/cache");
    run(bunExecutable, ["--no-env-file", "install", "--lockfile-only", "--ignore-scripts"],
      packageRoot, environment);
    run(bunExecutable, ["--no-env-file", "install", "--production", "--frozen-lockfile", "--ignore-scripts"],
      packageRoot, environment);
    rmSync(path.join(packageRoot, "node_modules/.bin"), { recursive: true, force: true });
    cpSync(path.join(projectRoot, "LICENSE"), path.join(packageRoot, "LICENSE"));
    await archivePluginDirectory(packageRoot, output);
  } finally {
    rmSync(stage, { recursive: true, force: true });
  }
  return output;
}

function parseArguments(args) {
  const values = new Map();
  for (let index = 0; index < args.length; index += 2) {
    const key = args[index], value = args[index + 1];
    if (!key?.startsWith("--") || !value || values.has(key)) {
      throw new Error("Channel fixture 打包参数必须是唯一的 --key value 对");
    }
    values.set(key, value);
  }
  for (const key of ["--out-dir", "--target-json", "--bun", "--node"]) {
    if (!values.has(key)) throw new Error(`Channel fixture 打包缺少 ${key}`);
  }
  return {
    outputDirectory: path.resolve(values.get("--out-dir")),
    target: JSON.parse(values.get("--target-json")),
    bunExecutable: path.resolve(values.get("--bun")),
    nodeExecutable: path.resolve(values.get("--node")),
  };
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const args = process.argv.slice(2);
  const verify = args[0] === "--verify";
  const options = parseArguments(verify ? args.slice(1) : args);
  const projectRoot = process.cwd();
  const sdk = buildPluginSdk({
    projectRoot, language: "node", bunExecutable: options.bunExecutable,
    nodeExecutable: options.nodeExecutable,
  });
  const sourceDirectory = path.join(projectRoot, "tests/fixtures/plugins/channel-provider");
  const receiptPath = path.join(options.outputDirectory, "build-receipt.json");
  const sourceDigest = () => createHash("sha256").update(pluginDirectoryDigest(sourceDirectory))
    .update(readFileSync(import.meta.path)).update(readFileSync(path.join(projectRoot, "LICENSE"))).digest("hex");
  const source = sourceDigest();
  const inputs = { source, sdk: sdk.digest, target: options.target };
  const archiveDigests = {};
  for (const identity of Object.values(CHANNEL_PROVIDER_FIXTURES)) {
    const output = path.join(options.outputDirectory, identity.fileName);
    if (!verify) await packChannelProviderFixture({ projectRoot, output, identity, sdk, ...options });
    archiveDigests[identity.fileName] = createHash("sha256").update(readFileSync(output)).digest("hex");
  }
  const receipt = JSON.stringify({ inputs, archiveDigests });
  if (verify) {
    if (readFileSync(receiptPath, "utf8").trim() !== receipt) {
      throw new Error(`预备通道测试插件与当前输入或构建回执不符: ${options.outputDirectory}`);
    }
  } else {
    if (source !== sourceDigest()) throw new Error("通道测试插件源码在装配期间发生变化");
    writeFileSync(receiptPath, receipt + "\n", { flag: "wx" });
  }
  console.log(receipt);
}
