import { expect, test } from "bun:test";
import { randomUUID } from "node:crypto";
import { copyFileSync, cpSync, existsSync, mkdirSync, readFileSync, renameSync, symlinkSync, writeFileSync } from "node:fs";
import path from "node:path";
import { create } from "tar";
import { componentObject, componentTargets, sha256 } from "../../packages/launcher/src/configuration/component-manifest.mjs";
import { packTeam } from "../../plugins/team/assemble.mjs";
import { git, gitText, repositoryContext } from "../launch/worktree/repository.mjs";
import { agentCapabilities, applyReviews, capabilityChanges } from "./agent-capabilities.mjs";

const output = path.resolve("out/tests/scripts/release/agent-capabilities");
const run = randomUUID();
const artifacts = path.join(output, "artifacts", run);
const target = "linux-x64";
const workspaceConfig = "configs/workspace_inline.jsonc";
const skill = "resources/skills/gateway-context/SKILL.md";

function repository(name) {
  const root = path.join(output, "workspace", run, name);
  mkdirSync(root, { recursive: true });
  git(root, ["init", "-q"]);
  const put = (file, value) => {
    mkdirSync(path.dirname(path.join(root, file)), { recursive: true });
    writeFileSync(path.join(root, file), value);
  };
  function commit(message) {
    git(root, ["add", "."]);
    git(root, ["-c", "user.name=Policy Test", "-c", "user.email=test@example.invalid", "commit", "-qm", message]);
    return gitText(root, ["rev-parse", "HEAD"]);
  }
  return { root, commit, put };
}

test("固定提交差异保留仅用户操作和参数不变的顺序变化，普通历史默认值自动覆盖", () => {
  const { root, commit, put } = repository("operations");
  const source = "app/agents/tools/connections.py";
  const config = turns => JSON.stringify({ settings: { workspace: { session_history: { loading: { initial: { turns } } } } } });
  put(workspaceConfig, config(5));
  put(source, "def register(request):\n    save(request)\n    approve(request)\n");
  const before = commit("首次声明");
  put(workspaceConfig, config(6));
  const automatic = commit("历史默认值");
  const coverage = { tools: { register: { factory: "app.agents.tools.connections:register" } }, skills: { "plugin-management": ["register"] } };
  expect(capabilityChanges(root, before, automatic, coverage).map(item => item.level)).toEqual(["INFO"]);
  put(source, "def register(request):\n    approve(request)\n    save(request)\n");
  put("src/clients/workbench/src/settings/permission.ts", "export function requestPermission() {}");
  put("plugins/example/plugin.jsonc", "{}");
  put("configs/gateway_schema.jsonc", "{}");
  const after = commit("仅供用户授权，先审批再保存");
  const changes = capabilityChanges(root, automatic, after, coverage);
  expect(changes.map(item => item.level)).toEqual(Array(4).fill("REVIEW"));
  expect(changes.find(item => item.id === source).relatedSkills).toEqual(["plugin-management"]);
  const permission = changes.find(item => item.id.endsWith("permission.ts"));
  const decision = { status: "user-only", reason: "系统授权弹窗只允许用户本人操作" };
  const evidence = path.join(artifacts, "permission.json");
  mkdirSync(artifacts, { recursive: true });
  writeFileSync(evidence, JSON.stringify({ reviews: { [target]: { fingerprint: "candidate", decisions: {
    [permission.id]: decision, [source]: { status: "verified", reason: " " },
  } } } }));
  applyReviews(changes, evidence, "windows-x64", "candidate");
  expect(permission.decision).toBeUndefined();
  applyReviews(changes, evidence, target, "candidate");
  expect(permission.decision).toEqual(decision);
  expect(changes.find(item => item.id === source).decision).toBeUndefined();
});

test("隔离候选检出旧 Skill 和权限问题，修正后只认可同一候选与装配资源", async () => {
  const { root, commit, put } = repository("candidate");
  mkdirSync(artifacts, { recursive: true });
  // 只复制发行检查所消费的 Git 文件，不读取本机插件库存，不创建验收基线。
  const inputs = ["package.json", "app", "configs", "resources/skills", "sdk/python/src", "packages/process-runtime/bindings/python",
    "src/shared", "plugins/team", "tests/unit/agents/tools/test_web_tools.py", "scripts/release/inspect_agent_capabilities.py"];
  for (const file of gitText(process.cwd(), ["ls-files", "-co", "--exclude-standard", "-z", "--", ...inputs]).split("\0")) {
    if (file && existsSync(file)) put(file, readFileSync(file));
  }
  put(".gitignore", "/out/\n/.venv\n");
  symlinkSync(path.resolve(".venv"), path.join(root, ".venv"), "junction");
  put("packaging/runtime/bundled-plugin-builds.json", JSON.stringify({ team: { registration: "default" } }));
  const config = JSON.parse(readFileSync(workspaceConfig, "utf8"));
  const workspace = config.settings.workspace;
  const custom = workspace.agents[workspace.default_agent].tools.custom;
  custom.splice(custom.findIndex(item => item.tool_id === "search_context"), 1);
  workspace.tooling.restrictions.execution_disabled.push("read_context");
  put(workspaceConfig, JSON.stringify(config));
  const modelSkill = "resources/skills/model-management/SKILL.md";
  const original = readFileSync(modelSkill, "utf8");
  const stale = original.replace('/llm/model_plans/default/name', '/llm/model_plans/default/retired_property')
    .replace('"domain":"model_plan"', '"domain":"retired_domain"');
  expect(stale).not.toEqual(original);
  put(modelSkill, stale);
  const broken = commit("未同步的发行说明");
  const context = repositoryContext(root);
  const evidence = path.join(artifacts, "review.json");
  const check = (name, component) => {
    const result = agentCapabilities(context, { target, evidence, component });
    writeFileSync(path.join(artifacts, name + ".json"), JSON.stringify(result, null, 2));
    return result;
  };
  const bad = check("broken");
  expect(bad.findings.find(item => item.id === skill)?.message).toContain("search_context");
  expect(bad.findings.find(item => item.id === skill)?.message).toContain("read_context");
  const invalid = bad.findings.filter(item => item.id === modelSkill).map(item => item.message).join(" ");
  expect(invalid).toContain("read_settings 参数约束");
  expect(invalid).toContain("preview_settings 字段");
  const approve = report => writeFileSync(evidence, JSON.stringify({ reviews: { [target]: {
    fingerprint: report.fingerprint, decisions: Object.fromEntries(report.findings.map(item =>
      [item.id, { status: "verified", reason: "隔离回归，核对工具、说明及校验结果" }])),
  } } }));
  approve(bad);
  expect(check("cannot-waive").passed).toBe(false);
  for (const file of [workspaceConfig, modelSkill]) copyFileSync(file, path.join(root, file));
  const fixed = commit("恢复工具和真实参数契约");
  expect(fixed).not.toBe(broken);
  const clean = check("fixed");
  expect(clean.findings.map(item => item.id)).toEqual(["missing-release-baseline"]);
  expect(clean.passed).toBe(false);
  approve(clean);

  const component = path.join(artifacts, "components");
  const stage = path.join(artifacts, "stage");
  const application = path.join(stage, "application");
  const runtime = { application_root: "application", skill_resources: "application/resources/skills",
    config_resources: {}, bundled_plugins: [], optional_plugins: [] };
  cpSync(path.join(root, "resources/skills"), path.join(application, "resources/skills"), { recursive: true });
  mkdirSync(path.join(application, "configs"));
  for (const key of ["gateway_inline", "gateway_schema", "workspace_inline", "workspace_schema"]) {
    const file = "configs/" + key + ".jsonc";
    copyFileSync(path.join(root, file), path.join(application, file));
    runtime.config_resources[key] = "application/" + file;
  }
  const archive = "application/resources/plugins/team.zip";
  runtime.bundled_plugins.push({ ...await packTeam({ output: path.join(stage, archive), bundled: true }), archive });
  writeFileSync(path.join(stage, "runtime-manifest.json"), JSON.stringify(runtime));
  mkdirSync(path.join(component, "components"), { recursive: true });
  async function assemble() {
    const file = path.join(component, "test.tar.gz");
    await create({ cwd: stage, file, gzip: true }, ["application", "runtime-manifest.json"]);
    const bytes = readFileSync(file);
    const digest = sha256(bytes);
    renameSync(file, path.join(component, componentObject(digest)));
    writeFileSync(path.join(component, "manifest.unsigned.json"), JSON.stringify({
      protocol: 1, ...componentTargets[target], target, version: JSON.parse(readFileSync("package.json")).version, commit: fixed,
      components: [{ id: "application", layout: 1, paths: ["application", "runtime-manifest.json"], archive: componentObject(digest),
        archive_sha256: digest, archive_bytes: bytes.length, content_sha256: digest, content_bytes: bytes.length }],
    }));
  }
  await assemble();
  const verified = check("verified", component);
  expect(verified.findings.filter(item => item.level === "ERROR")).toEqual([]);
  expect(verified.passed).toBe(true);
  writeFileSync(path.join(application, skill), "过期说明");
  await assemble();
  const changed = check("stale", component);
  expect(changed.passed).toBe(false);
  expect(changed.findings.at(-1).message).toContain(skill);
  expect(gitText(root, ["status", "--porcelain"])).toBe("");
}, 240_000);
