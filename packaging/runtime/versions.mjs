import { readFileSync } from "node:fs";
import path from "node:path";

const projectRoot = path.resolve(
  process.env.BOXTEAM_PROJECT_ROOT?.trim() || process.cwd(),
);
const projectPackagePath = path.join(projectRoot, "package.json");
const projectPackage = JSON.parse(
  readFileSync(projectPackagePath, "utf8"),
);
if (
  typeof projectPackage.version !== "string" ||
  projectPackage.version.trim() === ""
) {
  throw new Error(`根 package.json 缺少有效 version: ${projectPackagePath}`);
}

export const BOXTEAM_VERSION = projectPackage.version;

export const BOXTEAM_GITHUB_REPOSITORY =
  "843773493/vscode-graph-agent-opencode";

export const RUNTIME_DOWNLOADER_DEPENDENCIES = Object.freeze({
  tar: "7.5.22",
});

export const PYTHON_RUNTIME = Object.freeze({
  version: "3.12.13",
  release: "20260510",
  archive:
    "cpython-3.12.13+20260510-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz",
  url:
    "https://github.com/astral-sh/python-build-standalone/releases/download/" +
    "20260510/cpython-3.12.13%2B20260510-x86_64-unknown-linux-gnu-" +
    "install_only_stripped.tar.gz",
  sha256: "d480f5d5878910ecbae212bf23bd7c25d7b209eb8cf5e98823c977384d272e88",
  license: "MPL-2.0（构建系统）与 Python-2.0（CPython）",
});

export const PYTHON_RUNTIME_WINDOWS_X64 = Object.freeze({
  version: "3.12.13",
  release: "20260510",
  archive:
    "cpython-3.12.13+20260510-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
  url:
    "https://github.com/astral-sh/python-build-standalone/releases/download/" +
    "20260510/cpython-3.12.13%2B20260510-x86_64-pc-windows-msvc-" +
    "install_only_stripped.tar.gz",
  sha256: "24168aff2e7d93784c6a436124c4ebb79b076a4e289bde4902c08333507b71d0",
  license: "MPL-2.0（构建系统）与 Python-2.0（CPython）",
});

export const NODE_RUNTIME_LINUX_X64 = Object.freeze({
  version: "22.17.0",
  abi: "127",
  archive: "node-v22.17.0-linux-x64.tar.gz",
  url: "https://nodejs.org/dist/v22.17.0/node-v22.17.0-linux-x64.tar.gz",
  sha256: "0fa01328a0f3d10800623f7107fbcd654a60ec178fab1ef5b9779e94e0419e1a",
  license: "Node.js 使用 MIT License",
});

export const NODE_RUNTIME_WINDOWS_X64 = Object.freeze({
  version: "22.17.0",
  abi: "127",
  archive: "node-v22.17.0-win-x64.zip",
  url: "https://nodejs.org/dist/v22.17.0/node-v22.17.0-win-x64.zip",
  sha256: "721ab118a3aac8584348b132767eadf51379e0616f0db802cc1e66d7f0d98f85",
  license: "Node.js 使用 MIT License",
});

export const POSIX_RUNTIMES = Object.freeze({
  "linux-x64": { python: PYTHON_RUNTIME, node: NODE_RUNTIME_LINUX_X64, nodePlatform: "linux-x64" },
  ...Object.fromEntries([
    ["x64", "x86_64", "6bab7fa97d4f2ddba86da0e05acff66c53b5edaca1df8edcf00ddca785a9c59b", "c39c8ec3cdadedfcc75de0cb3305df95ae2aecebc5db8d68a9b67bd74616d2ad"],
    ["arm64", "aarch64", "55bc1a5edbc8ac4da0081f4f5731ed2d1ed10c57cb37a820b2a0dbc7cad742e9", "615dda58b5fb41fad2be43940b6398ca56554cbe05800953afadc724729cb09e"],
  ].map(([arch, pythonArch, pythonSha, nodeSha]) => {
    const pythonArchive = `cpython-${PYTHON_RUNTIME.version}+${PYTHON_RUNTIME.release}-${pythonArch}-apple-darwin-install_only_stripped.tar.gz`;
    const nodePlatform = `darwin-${arch}`;
    const nodeArchive = `node-v${NODE_RUNTIME_LINUX_X64.version}-${nodePlatform}.tar.gz`;
    return [`macos-${arch}`, {
      python: { ...PYTHON_RUNTIME, archive: pythonArchive, sha256: pythonSha,
        url: `https://github.com/astral-sh/python-build-standalone/releases/download/${PYTHON_RUNTIME.release}/${encodeURIComponent(pythonArchive)}` },
      node: { ...NODE_RUNTIME_LINUX_X64, archive: nodeArchive, sha256: nodeSha,
        url: `https://nodejs.org/dist/v${NODE_RUNTIME_LINUX_X64.version}/${nodeArchive}` },
      nodePlatform,
    }];
  })),
});

export const NODE_RUNTIME_DEPENDENCIES = Object.freeze({
  "@bufbuild/protobuf": "2.14.0",
  ajv: "8.20.0",
  playwright: "1.61.1",
  ws: "8.18.0",
});
