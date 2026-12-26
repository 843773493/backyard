export interface WorkspaceFileSelection {
  startLine: number;
  endLine: number;
  startColumn?: number;
}

export interface WorkspaceFileReference {
  path: string;
  selection: WorkspaceFileSelection | null;
}

// 仅拆分后端已校验的文件 URI；grammar 与真实目录绑定仍由目标 owner 负责。
export function resourceFileRootUri(uri: string): string | null {
  const root = uri.startsWith("backyard://")
    ? /\/resources\/(?:files|attachments)\/[^/]+/.exec(uri)
    : null;
  return root ? uri.slice(0, root.index + root[0].length) : null;
}

export function isWorkspaceRootFileReference(uri: string): boolean {
  const root = resourceFileRootUri(uri);
  return Boolean(root?.startsWith("backyard://workspace/") && root.endsWith("/resources/files/root"));
}

export function workspaceFileSelectionSuffix(selection: WorkspaceFileSelection): string {
  const { startLine, endLine, startColumn } = selection;
  if (startColumn !== undefined) return `:${startLine}:${startColumn}`;
  return startLine === endLine ? `#L${startLine}` : `#L${startLine}-L${endLine}`;
}

interface MarkdownNode {
  type: string;
  value?: string;
  url?: string;
  children?: MarkdownNode[];
}

const GENERATED_REFERENCE_PREFIX = "/__backyard_workspace_file__?target=";
const PLAIN_FILE_PATH_RUN_PATTERN = /[^\s`*${}()<>,;!?、，。；：！？]+/gu;
const TRAILING_PUNCTUATION_PATTERN = /[,.!?;，。！？；]+$/u;
const COMMON_FILE_EXTENSIONS = new Set([
  "c", "cc", "cjs", "cpp", "css", "csv", "go", "h", "hpp", "html",
  "java", "js", "json", "jsonc", "jsx", "md", "mjs", "py", "rs", "scss",
  "sh", "sql", "svg", "toml", "ts", "tsx", "txt", "vue", "xml", "yaml", "yml",
]);
const NON_TEXT_FILE_EXTENSIONS = new Set([
  "7z", "avif", "bin", "bmp", "class", "dll", "doc", "docx", "exe", "flac",
  "gif", "gz", "ico", "jpeg", "jpg", "m4a", "mov", "mp3", "mp4", "ogg", "pdf",
  "odp", "ods", "odt", "pck", "png", "ppt", "pptx", "rar", "tar", "wasm", "wav",
  "webm", "webp", "woff", "woff2", "xls", "xlsx", "zip",
]);

function workspaceFileExtension(path: string): string {
  const pathWithoutSelection = path
    .replace(/#L?\d+(?:-L?\d+)?$/u, "")
    .replace(/:\d+(?::\d+)?$/u, "");
  const pathSegments = pathWithoutSelection
    .replace(/\\/g, "/")
    .split("/")
    .filter(Boolean);
  const fileName = pathSegments[pathSegments.length - 1] ?? "";
  const extensionSegments = fileName.split(".");
  return extensionSegments[extensionSegments.length - 1]?.toLowerCase() ?? "";
}

/** 仅分派到产物读取入口，URI、归属与时效交给浏览器 owner 校验。 */
export function isBrowserCaptureReference(path: string): boolean {
  return /^backyard:\/\/(?:[^/]+\/)?workspace\/[^/]+\/resources\/browser-captures\/[^/]+$/.test(path);
}

export function isHtmlFileReference(path: string): boolean {
  return /\.html?$/i.test(path) && /\/resources\/files\//.test(path);
}

export function isWorkspaceTextFilePath(path: string): boolean {
  return !NON_TEXT_FILE_EXTENSIONS.has(workspaceFileExtension(path));
}

export function isLikelyWorkspaceFileReference(target: string, explicitLink = false): boolean {
  const normalized = target.trim();
  if (!normalized || /[<>]/u.test(normalized)) {
    return false;
  }
  if (/^[a-z][a-z\d+.-]*:/i.test(normalized)
      && !/^(?:backyard|file):\/\//i.test(normalized) && !/^[A-Za-z]:/.test(normalized)) {
    return false;
  }
  if (isBrowserCaptureReference(normalized)) return true;
  // 二进制仅从显式 Markdown 链接进入下载动作；裸文本和行内代码保持原来的文本识别范围。
  if (!isWorkspaceTextFilePath(normalized) && !/[\\/]$/.test(normalized)) {
    return explicitLink;
  }
  if (isExplicitWorkspaceFileTarget(normalized) && !/^https?:/i.test(normalized)) {
    return true;
  }
  if (
    normalized.startsWith(GENERATED_REFERENCE_PREFIX) ||
    normalized.startsWith("./") ||
    normalized.startsWith("../")
  ) {
    return true;
  }
  if (normalized.includes("/")) {
    const pathWithoutSelection = normalized
      .replace(/#L?\d+(?:-L?\d+)?$/u, "")
      .replace(/:\d+(?::\d+)?$/u, "");
    const pathSegments = pathWithoutSelection.split("/").filter(Boolean);
    const fileName = pathSegments[pathSegments.length - 1];
    // 只有末段看起来像真实文件名时才探测内容；例如游戏说明中的
    // `WINDUP/STRIKE`、`A/D` 和 `.html/.wasm` 不是工作区文件路径。
    return Boolean(fileName && !fileName.startsWith(".") && /\.[a-z\d]+$/iu.test(fileName));
  }
  const match = /^[^./]+\.([a-z\d]+)(?::\d+(?::\d+)?)?(?:#L?\d+(?:-L?\d+)?)?$/iu.exec(
    normalized,
  );
  return match ? explicitLink || COMMON_FILE_EXTENSIONS.has(match[1].toLowerCase()) : false;
}

function parseSelection(value: string): {
  target: string;
  selection: WorkspaceFileSelection | null;
} {
  const hashMatch = /#L?(\d+)(?:-L?(\d+))?$/.exec(value);
  if (hashMatch) {
    const startLine = Number(hashMatch[1]);
    const endLine = Number(hashMatch[2] ?? hashMatch[1]);
    return {
      target: value.slice(0, hashMatch.index),
      selection: { startLine, endLine },
    };
  }

  const suffixMatch = /:(\d+)(?::(\d+))?$/.exec(value);
  if (!suffixMatch) {
    return { target: value, selection: null };
  }
  return {
    target: value.slice(0, suffixMatch.index),
    selection: {
      startLine: Number(suffixMatch[1]),
      endLine: Number(suffixMatch[1]),
      startColumn: suffixMatch[2] ? Number(suffixMatch[2]) : undefined,
    },
  };
}

export function isExplicitWorkspaceFileTarget(path: string): boolean {
  // 只区分是否允许相对文件名查找，不在浏览器解释目标平台或资源 URI。
  return path.startsWith("/") || path.startsWith("\\")
    || /^[A-Za-z]:/.test(path) || path.includes("://");
}

export function parseWorkspaceFileReference(
  rawTarget: string,
): WorkspaceFileReference | null {
  const target = unwrapWorkspaceFileReferenceHref(rawTarget.trim());
  if (!target || target.startsWith("#") || target.includes("\0")) {
    return null;
  }
  const { target: pathTarget, selection } = parseSelection(target);
  if (/^file:\/\//i.test(pathTarget)) {
    const url = new URL(pathTarget);
    if ((url.hostname && url.hostname !== "localhost") || url.search || url.hash) return null;
    const decoded = decodeURIComponent(url.pathname);
    const path = /^\/[A-Za-z]:\//.test(decoded) ? decoded.slice(1) : decoded;
    return { path, selection };
  }
  if (/^[a-z][a-z\d+.-]*:/i.test(pathTarget)
      && !pathTarget.startsWith("backyard://") && !/^[A-Za-z]:/.test(pathTarget)) {
    return null;
  }
  // 原生路径及 URI 保留原字节；解码、越界与目标平台语义都由后端 owner 决定。
  return { path: pathTarget, selection };
}

export function unwrapWorkspaceFileReferenceHref(href: string): string {
  return href.startsWith(GENERATED_REFERENCE_PREFIX)
    ? new URLSearchParams(href.slice(href.indexOf("?") + 1)).get("target") ?? ""
    : href;
}

export function workspaceFileReferenceHref(target: string): string {
  return `${GENERATED_REFERENCE_PREFIX}${encodeURIComponent(target)}`;
}

export function isImplicitWorkspaceFileReferenceHref(href: string): boolean {
  return href.startsWith(GENERATED_REFERENCE_PREFIX) && href.endsWith("&text=1");
}

export function plainWorkspaceFileReferences(value: string): Array<{
  start: number;
  end: number;
  target: string;
}> {
  const references: Array<{ start: number; end: number; target: string }> = [];
  for (const run of value.matchAll(PLAIN_FILE_PATH_RUN_PATTERN)) {
    const text = run[0];
    if (run.index === undefined || (text.includes("://") && !text.startsWith("backyard://"))) {
      continue;
    }
    // 路径形态要求点号两侧各留一个非分隔字符。原式 A+\.A+ 在整段没有点号
    // 时（超长中文段落、压缩成一行的文本）每个起始位置都要把整段消费完再逐字
    // 回退，扫描退化为 O(n²)：实测 1600 字中文段落需要 3.5 秒。这里直接判
    // 「整段里存在一个既不在首位、也不在末位的点号」，与原式完全等价。
    const dotIndex = text.indexOf(".", 1);
    if (dotIndex < 0 || dotIndex > text.length - 2) {
      continue;
    }
    const target = text.replace(TRAILING_PUNCTUATION_PATTERN, "");
    if (
      !target
      || target.startsWith("@")
      || target.includes("@")
      || !isLikelyWorkspaceFileReference(target)
    ) {
      continue;
    }
    references.push({
      start: run.index,
      end: run.index + target.length,
      target,
    });
  }
  return references;
}

function linkifyTextNode(node: MarkdownNode): MarkdownNode[] {
  const value = node.value ?? "";
  const references = plainWorkspaceFileReferences(value);
  if (references.length === 0) {
    return [node];
  }

  const result: MarkdownNode[] = [];
  let offset = 0;
  for (const reference of references) {
    if (reference.start > offset) {
      result.push({ type: "text", value: value.slice(offset, reference.start) });
    }
    result.push({
      type: "link",
      url: workspaceFileReferenceHref(reference.target) + "&text=1",
      children: [{ type: "text", value: reference.target }],
    });
    offset = reference.end;
  }
  if (offset < value.length) {
    result.push({ type: "text", value: value.slice(offset) });
  }
  return result;
}

function transformMarkdownChildren(node: MarkdownNode): void {
  // 在 Markdown 转 HTML 的 URL 编码之前封装文件目标，保留空格和字面百分号。
  // 协议清洗只看见内部链接；真实目标仍交统一文件入口验证。
  if (node.type === "link" && node.url
      && !node.url.startsWith(GENERATED_REFERENCE_PREFIX)
      && !node.url.startsWith("#")
      && !/^(?:https?:|mailto:|tel:)/i.test(node.url)
      && isLikelyWorkspaceFileReference(node.url, true)) {
    node.url = workspaceFileReferenceHref(node.url);
  }
  if (!node.children || ["code", "inlineCode", "link"].includes(node.type)) {
    return;
  }
  node.children = node.children.flatMap((child) => {
    if (child.type === "text") {
      return linkifyTextNode(child);
    }
    transformMarkdownChildren(child);
    return [child];
  });
}

export function remarkWorkspaceFileReferences() {
  return (tree: MarkdownNode) => {
    transformMarkdownChildren(tree);
  };
}
