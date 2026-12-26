import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";
import { parse } from "jsonc-parser";
import { componentPath, componentTargets, readComponentManifest } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { commitFor, git, gitText, repositoryContext } from "../launch/worktree/repository.mjs";
import { releaseBaselines } from "./source-policy.mjs";

const inspector = "scripts/release/inspect_agent_capabilities.py";
const bundledBuilds = "packaging/runtime/bundled-plugin-builds.json";
const read = (root, commit, file) => gitText(root, ["cat-file", "blob", `${commit}:${file}`]);

function changedFields(before, after, key, visit) {
  if (isDeepStrictEqual(before, after)) return;
  const object = value => value && typeof value === "object" && !Array.isArray(value);
  if (object(before) && object(after)) {
    for (const field of new Set([...Object.keys(before), ...Object.keys(after)])) {
      changedFields(before[field], after[field], `${key}/${field.replaceAll("~", "~0").replaceAll("/", "~1")}`, visit);
    }
  } else visit(key, before, after);
}

export function capabilityChanges(root, from, to, coverage) {
  const changes = [];
  const add = (level, id, message, detail) => changes.push({ level, id, message, ...detail });
  const files = gitText(root, ["diff", "--no-renames", "--name-status", "-z", from, to, "--",
    "app", "configs", "plugins", "resources/skills", "proto", "sdk", "src/clients/workbench/src/settings",
    "src/clients/workbench/src/mcp", "src/clients/workbench/src/extensions", "src/clients/web/src/api",
    "src/clients/web/src/components/settings", "packaging/runtime/bundled-plugins.mjs", bundledBuilds,
  ]).split("\0").filter(Boolean);
  for (let index = 0; index < files.length; index += 2) {
    const [change, file] = files.slice(index, index + 2);
    if (/\/(tests?|__pycache__)\/|\.test\.|\/AGENTS.md$/.test(file)) continue;
    if (change === "M" && /^configs\/(gateway|workspace)_(inline|schema)\.jsonc$/.test(file)) {
      const docs = [from, to].map(commit => {
        const errors = [];
        const document = parse(read(root, commit, file), errors);
        if (errors.length) throw new Error(`${file} 无效 JSONC ${JSON.stringify(errors)}`);
        return document;
      });
      changedFields(...docs, "", (key, before, after) => {
        // 原历史窗口自动消费这些非授权默认值，Schema 核验通过后无需逐项人工审查。
        const automatic = file === "configs/workspace_inline.jsonc" &&
          /^\/settings\/workspace\/session_history\/loading\/(?:initial\/turns|anchor\/(?:before_turns|after_turns))$/.test(key) &&
          typeof before === "number" && typeof after === "number";
        add(automatic ? "INFO" : "REVIEW", `${file}#${key}`,
          automatic ? "读取窗口自动采用已校验的候选默认值" : "核对字段可见性、约束和操作权限");
      });
    } else if (/\.(py|[cm]?js|tsx?|proto|sql|jsonc?)$|\/SKILL.md$/.test(file)) {
      const relatedTools = Object.entries(coverage.tools).filter(([, tool]) => file ===
        tool.factory.split(":")[0].replaceAll(".", "/") + ".py").map(([name]) => name);
      const relatedSkills = Object.entries(coverage.skills).filter(([source, refs]) =>
        source === file || refs.some(name => relatedTools.includes(name))).map(([source]) => source);
      add("REVIEW", file, "核对业务动作、调用次序、授权、外发范围和关联 Skill", { change, relatedTools, relatedSkills });
    }
  }
  return changes;
}

function inspect(context, commit, target, component) {
  const root = path.join(context.checkout, "out/packaging");
  mkdirSync(root, { recursive: true });
  const directory = mkdtempSync(path.join(root, ".agent-capabilities-"));
  try {
    const archive = path.join(directory, "candidate.zip");
    git(context.checkout, ["archive", "--format=zip", `--output=${archive}`, commit, "--",
      "app", "configs", "resources/skills", "sdk/python/src", "packages/process-runtime/bindings/python",
      "src/shared", "plugins", "tests/unit/agents/tools/test_web_tools.py", inspector, bundledBuilds]);
    const shellEnvironment = ["Path", "PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "PATHEXT", "COMSPEC", "UV_PROJECT_ENVIRONMENT"];
    const env = Object.fromEntries(shellEnvironment.filter(key => process.env[key] !== undefined)
      .map(key => [key, process.env[key]]));
    const result = spawnSync("uv", ["run", "--offline", "--no-env-file", "--no-sync", "python", "-IB", "-c",
      `import runpy,sys,zipfile\nwith zipfile.ZipFile(sys.argv[1]) as archive: archive.extractall(sys.argv[2])\nrunpy.run_path(sys.argv[2] + '/${inspector}',run_name='__main__')`,
      archive, directory, target, component?.file ?? "", component?.digest ?? ""], {
      cwd: context.checkout,
      env: { ...env, BACKYARD_HOME: path.join(directory, "home"), UV_CACHE_DIR: path.join(directory, "uv-cache"),
        LITELLM_LOCAL_MODEL_COST_MAP: "True" },
      encoding: "utf8", timeout: 120_000, windowsHide: true, maxBuffer: 4 * 1024 * 1024,
    });
    if (result.error) throw result.error;
    if (result.status !== 0) throw new Error(`候选检查失败 exit=${result.status} ${result.stderr}`);
    const coverage = JSON.parse(result.stdout);
    if (!Object.keys(coverage.skills ?? {}).length || !coverage.plugins || !coverage.tools || !Array.isArray(coverage.errors)) {
      throw new Error("发行资源检查未完成");
    }
    return coverage;
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

function inspectionComponent(source, target, to, version) {
  const manifest = JSON.parse(readFileSync(path.join(source, "manifest.unsigned.json"), "utf8"));
  readComponentManifest(manifest, target, version);
  if (manifest.commit !== to) throw new Error("发行组件并非指定候选的构建");
  const part = manifest.components.find(item => item.id === "application");
  if (!part) throw new Error("发行清单中缺少应用组件");
  return { file: path.join(source, componentPath(part.archive, target)), digest: part.archive_sha256 };
}

export function applyReviews(findings, filename, target, fingerprint) {
  let document;
  try {
    document = JSON.parse(readFileSync(filename, "utf8"));
  } catch (error) {
    if (error.code === "ENOENT") return;
    throw new Error(`读取 Agent 能力审核证据失败: ${filename}`, { cause: error });
  }
  const review = document.reviews?.[target];
  if (review?.fingerprint !== fingerprint) return;
  for (const item of findings) {
    const decision = review.decisions?.[item.id];
    if (item.id === "missing-release-baseline" && decision?.status !== "verified") continue;
    if (item.level === "REVIEW" && ["user-only", "verified", "not-applicable"].includes(decision?.status) &&
        typeof decision.reason === "string" && decision.reason.trim()) item.decision = decision;
  }
}

export function agentCapabilities(context, { candidate = "HEAD", target, component, evidence } = {}) {
  if (!Object.hasOwn(componentTargets, target)) throw new Error("请用 --target 指定运行时或 Windows 完整桌面发行平台");
  const to = commitFor(context.checkout, candidate);
  const from = releaseBaselines(context)[0]?.commit ?? null;
  const findings = [];
  const add = (level, id, message, detail) => findings.push({ level, id, message, ...detail });
  if (!from) add("REVIEW", "missing-release-baseline", "缺少用户完整验收发布记录，须核对候选的全部业务与发行资源");
  const reviewFile = path.resolve(evidence ?? path.join(context.checkout, "out/packaging/agent-capabilities/reviews.json"));
  let coverage;
  let fingerprint;
  let applicationArchive;
  try {
    const { version } = JSON.parse(read(context.checkout, to, "package.json"));
    applicationArchive = component ? inspectionComponent(component, target, to, version) : undefined;
    coverage = inspect(context, to, target, applicationArchive);
    const { application_archive_sha256: archiveDigest, ...sourceCoverage } = coverage;
    if (applicationArchive && applicationArchive.digest !== archiveDigest) throw new Error("应用组件资源检查未完成");
    for (const issue of coverage.errors) add("ERROR", issue.source, issue.message);
    if (from) findings.push(...capabilityChanges(context.root, from, to, coverage));
    fingerprint = createHash("sha256").update(JSON.stringify({ from, to, target, sourceCoverage, findings })).digest("hex");
    applyReviews(findings, reviewFile, target, fingerprint);
  } catch (error) {
    add("ERROR", "candidate-input", error.message);
  }
  const passed = findings.every(item => item.level === "INFO" || (item.level === "REVIEW" && item.decision !== undefined));
  return { from, to, target, coverage, findings, fingerprint, evidence: reviewFile, passed };
}

export function requireAgentCapabilities(projectRoot, commit, target, evidence, component) {
  const report = agentCapabilities(repositoryContext(projectRoot), { candidate: commit, target, evidence, component });
  if (!report.passed) throw new Error("Agent 能力发布检查未通过\n" + JSON.stringify(report, null, 2));
  return report;
}
