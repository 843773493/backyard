import { expect, test } from "bun:test";

import {
  isLikelyWorkspaceFileReference,
  isWorkspaceTextFilePath,
  parseWorkspaceFileReference,
  plainWorkspaceFileReferences,
  remarkWorkspaceFileReferences,
  resourceFileRootUri,
} from "./workspaceFileReferences";

test("文件与附件目录的已校验 URI 保留 scope、authority 和独立根", () => {
  for (const root of [
    "boxteam://workspace/ws-1/resources/files/root",
    "boxteam://gateway/gateway_01900000000070008000000000000001/resources/files/01900000000070008000000000000001",
    "boxteam://gateway_01900000000070008000000000000001/workspace/ws-1/resources/attachments/att_00000000000000000000000000000000",
  ]) {
    expect(resourceFileRootUri(root)).toBe(root);
    expect(resourceFileRootUri(`${root}/derived/%E4%B8%AD%E6%96%87.txt`)).toBe(root);
  }
  expect(resourceFileRootUri("/resources/files/root/a.txt")).toBeNull();
  expect(resourceFileRootUri("boxteam://workspace/ws-1/resources/session/ses-1")).toBeNull();
});

const relative = parseWorkspaceFileReference("src/main.py#L12-L14");
if (
  relative?.path !== "src/main.py" ||
  relative.selection?.startLine !== 12 ||
  relative.selection.endLine !== 14
) {
  throw new Error("相对文件路径或行范围解析失败");
}

const absolute = parseWorkspaceFileReference(
  "/home/user/project/src/app.ts:8:3",
);
if (
  absolute?.path !== "/home/user/project/src/app.ts" ||
  absolute.selection?.startLine !== 8 ||
  absolute.selection.startColumn !== 3
) {
  throw new Error("工作区绝对路径或行列解析失败");
}

if (parseWorkspaceFileReference("/etc/passwd")?.path !== "/etc/passwd") {
  throw new Error("工作区外绝对路径必须原样交目标后端");
}
if (parseWorkspaceFileReference("https://example.com/app.ts") !== null) {
  throw new Error("外部 URL 不应成为工作区文件引用");
}
if (parseWorkspaceFileReference("../secret.txt")?.path !== "../secret.txt") {
  throw new Error("相对目标的访问能力应由后端统一校验");
}

for (const target of [
  "running",
  "url",
  "ses_e878f6e0aade",
  "openBrowserPage",
  "包含 空格",
  "state.counter",
  "state.counter++",
  "<parameter=tool_name>unknown_tool</parameter>",
  "<function=invoke_extension_tool><parameter=tool_name>unknown_tool</parameter></function>",
  "WINDUP/STRIKE",
  "A/D",
  ".html/.wasm",
  "ftp://host/repo.ts",
  "vscode://file/native/app.ts",
]) {
  if (isLikelyWorkspaceFileReference(target)) {
    throw new Error(`普通 inline code 不应触发文件探测: ${target}`);
  }
}
for (const target of [
  "parry_arena/verification_artifacts/phase3-perfect-final.png",
  "parry_arena/verification_artifacts/phase3-feint-final.png",
  "parry_arena/godot_export/game.wasm",
  "parry_arena/verification_artifacts/phase3-perfect-final.png#L1",
  "parry_arena/verification_artifacts/phase3-perfect-final.png:1",
]) {
  if (isWorkspaceTextFilePath(target) || isLikelyWorkspaceFileReference(target)) {
    throw new Error(`二进制文件不应触发文本文件引用验证: ${target}`);
  }
}
for (const target of ["src/main.py", "AGENTS.md", "./README.md#L3"]) {
  if (!isLikelyWorkspaceFileReference(target)) {
    throw new Error(`文件形态的 inline code 应触发文件探测: ${target}`);
  }
}

for (const target of [".boxteam/skills/debugging/SKILL.md", "/.boxteam/skills/debugging/SKILL.md"]) {
  if (!isLikelyWorkspaceFileReference(target)) {
    throw new Error(`合法的点号目录或文件名应可解析: ${target}`);
  }
}

const plain = plainWorkspaceFileReferences(
  "查看 src/main.py、AGENTS.md 和 https://example.com/docs.html；不要把 state.counter++ 当文件",
);
if (plain.map((item) => item.target).join("|") !== "src/main.py|AGENTS.md") {
  throw new Error(`普通文本文件引用识别错误: ${JSON.stringify(plain)}`);
}

const tree = {
  type: "root",
  children: [
    { type: "paragraph", children: [{ type: "text", value: "打开 src/main.py 查看" }] },
    { type: "inlineCode", value: "src/keep.ts" },
    {
      type: "link",
      url: "https://example.com",
      children: [{ type: "text", value: "docs/example.md" }],
    },
  ],
};
remarkWorkspaceFileReferences()(tree);
const linkedParagraph = tree.children[0];
const linkedChild = linkedParagraph.children?.[1] as
  | { type: string; url?: string }
  | undefined;
if (
  !linkedParagraph.children ||
  linkedChild?.type !== "link" ||
  !linkedChild.url?.includes("src%2Fmain.py")
) {
  throw new Error("Markdown 普通文本没有转换成文件引用链接");
}
if (tree.children[1]?.type !== "inlineCode") {
  throw new Error("remark 插件不应改写 inlineCode 节点");
}
if (tree.children[2]?.children?.[0]?.type !== "text") {
  throw new Error("remark 插件不应改写已有外部链接的文本");
}


// 无空白的整段文本（超长中文段落、压缩成一行的文本）曾让 A+\.A+ 在每个起始
// 位置都把整段消费完再逐字回退，扫描退化为 O(n²)：1600 字中文段落实测 3.5 秒。
// 这里同时守住「结果不变」与「代价不退化」两条。
const LONG_WITHOUT_DOTS = "中文段落没有任何英文空格标点".repeat(100);

if (plainWorkspaceFileReferences(LONG_WITHOUT_DOTS).length !== 0) {
  throw new Error("无点号的整段文本不应产生文件引用");
}

const scanStartedAt = performance.now();
plainWorkspaceFileReferences(LONG_WITHOUT_DOTS);
const scanElapsedMs = performance.now() - scanStartedAt;
if (scanElapsedMs > 250) {
  throw new Error(`无点号整段文本的扫描代价退化: ${scanElapsedMs.toFixed(1)}ms`);
}

// 点号只在首位或末位时两侧不满足「各有非分隔字符」，不构成路径形态。
for (const boundary of [
  "abcdefghijklmnopqrstuvwxyz.",
  ".abcdefghijklmnopqrstuvwxyz",
  ".",
  "..",
  "ab",
]) {
  if (plainWorkspaceFileReferences(boundary).length !== 0) {
    throw new Error(`边界形态不应产生文件引用: ${JSON.stringify(boundary)}`);
  }
}

// 中位点号仍必须命中，末尾标点与行号后缀的既有口径不变。
if (
  plainWorkspaceFileReferences("见 a.ts 与 b.md.")
    .map((item) => item.target)
    .join("|") !== "a.ts|b.md"
) {
  throw new Error("中位点号的文件引用识别被破坏");
}
console.log("workspaceFileReferences tests passed");

// URI 编码和 Windows 分隔符不得先按浏览器平台改写。
const uri = "boxteam://workspace/ws-1/resources/files/root/空格%20%252F.txt";
for (const target of [uri, String.raw`C:\项目 目录\文件%.txt`, String.raw`\\server\share\文件.txt`, "/native/含 空格%.txt"]) {
  if (parseWorkspaceFileReference(`${target}#L2-L3`)?.path !== target
      || !isLikelyWorkspaceFileReference(target)) throw new Error(`显式文件目标被改写或丢弃: ${target}`);
}
if (parseWorkspaceFileReference("file:///tmp/a%20b%252F.txt:8")?.path !== "/tmp/a b%2F.txt") {
  throw new Error("file URL 只解码一次且保留原生绝对目标");
}
if (parseWorkspaceFileReference("file:///C:/path/file.txt")?.path !== "C:/path/file.txt"
    || parseWorkspaceFileReference("file://remote/path.txt") !== null) {
  throw new Error("file URL 的目标机器边界不正确");
}
const links = { type: "root", children: [{ type: "link", url: uri, children: [{ type: "text", value: "资源" }] }] };
remarkWorkspaceFileReferences()(links);
if (parseWorkspaceFileReference(links.children[0].url)?.path !== uri) throw new Error("Markdown URI 链接丢失编码");
for (const url of ["ftp://host/repo.ts", "vscode://file/native/app.ts", "https://example.com/file.ts", "#L2"]) {
  const tree = { type: "link", url };
  remarkWorkspaceFileReferences()(tree);
  if (tree.url !== url) throw new Error(`非文件引用链接被内部封装: ${url}`);
}

for (const name of ["a'b.ts", "a(b)!.ts", "空 格%.ts"]) {
  if (parseWorkspaceFileReference(name)?.path !== name) throw new Error("相对名称被前端转码");
}
