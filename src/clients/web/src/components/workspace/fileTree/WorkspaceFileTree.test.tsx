import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { readFilePathTextFromClipboardData } from "./fileClipboard";
import WorkspaceFileTree from "./WorkspaceFileTree";
import { fileTreePathLabel, parseClipboardFilePaths } from "./workspaceFileTreePaths";

describe("工作区文件树根节点", () => {
  test("路径提示沿用目标文件系统根标签并解码文件名", () => {
    const uri = "backyard://gateway/gw/resources/files/volume/data1/a%20b/%E6%96%87.txt";
    expect(fileTreePathLabel(uri, "/")).toBe("/data1/a b/文.txt");
    expect(fileTreePathLabel(uri, "J:\\")).toBe("J:\\data1\\a b\\文.txt");
  });

  test("根 URI 尚未返回时显示加载态并禁止操作", () => {
    const html = renderToStaticMarkup(
      <WorkspaceFileTree
        active
        apiPort={8014}
        workspaceId="gw_workspace"
        workspaceName="project"
        activeFilePath={null}
        searchOpen={false}
        collapseVersion={0}
        expandedPaths={[""]}
        onExpandedPathsChange={() => {}}
        onCloseSearch={() => {}}
        onOpenFile={() => {}}
        onStatusChange={() => {}}
      />,
    );

    expect(html).toContain("project");
    expect(html).toContain('role="tree" aria-label="工作区文件树" aria-busy="true"');
    expect(html).toContain("文件系统");
    expect(html).toContain('disabled=""');

  });

  test("解析纯路径、file URI 和多文件剪贴板", () => {
    expect(parseClipboardFilePaths("/home/hyf/.cache/model.bin")).toEqual([
      "/home/hyf/.cache/model.bin",
    ]);
    expect(parseClipboardFilePaths(
      "copy\nfile:///home/hyf/torch%20home\nfile:///home/hyf/data",
    )).toEqual([
      "/home/hyf/torch home",
      "/home/hyf/data",
    ]);
  });

  test("拒绝把普通文本当成可粘贴路径", () => {
    expect(() => parseClipboardFilePaths("not-a-path")).toThrow("绝对文件路径");
  });

  test("file 地址无法被 URL 解析时给出中文错误而不是原生 TypeError", () => {
    expect(() => parseClipboardFilePaths("file://%zz")).toThrow(
      "剪贴板中的 file 地址无法解析: file://%zz",
    );
  });

  test("file 地址含非法百分号转义时给出中文错误而不是原生 URIError", () => {
    expect(() => parseClipboardFilePaths("file:///a%")).toThrow(
      "剪贴板中的 file 地址包含非法百分号转义: file:///a%",
    );
    expect(() => parseClipboardFilePaths("file:///a%2")).toThrow("非法百分号转义");
  });

  test("file 地址解码后含空字符时在入口拒绝", () => {
    // %00 会被 decodeURIComponent 还原成 NUL，后端 Path.resolve 只会抛英文
    // "embedded null byte"，必须在剪贴板入口拦下并说明原始输入。
    expect(() => parseClipboardFilePaths("file:///tmp/x%00y")).toThrow(
      "剪贴板中的文件路径包含空字符: file:///tmp/x%00y",
    );
  });

  test("从浏览器原生 paste 事件读取文件路径", () => {
    const values: Record<string, string> = {
      "text/uri-list": "file:///home/hyf/project%20one\nfile:///home/hyf/project-two",
      "text/plain": "/ignored/plain/path",
    };
    const text = readFilePathTextFromClipboardData({
      types: Object.keys(values),
      getData: (type) => values[type] ?? "",
    });

    expect(parseClipboardFilePaths(text)).toEqual([
      "/home/hyf/project one",
      "/home/hyf/project-two",
    ]);
  });
});
