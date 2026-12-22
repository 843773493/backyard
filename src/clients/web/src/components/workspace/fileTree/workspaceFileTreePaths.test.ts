import { describe, expect, test } from "bun:test";

import {
  changedPathToTreePath,
  isExpandedBranch,
  isTreePathInside,
  parentFileTreePath,
  parseClipboardFilePaths,
  referenceForTreePath,
  shortWorkspaceLabel,
} from "./workspaceFileTreePaths";

const workspaceRoot = "backyard://workspace/ws-1/resources/files/root";
const workspaceSource = `${workspaceRoot}/src`;
const gatewayId = "gateway_0123456789abcdef0123456789abcdef";
const gatewayRoot = `backyard://${gatewayId}/gateway/${gatewayId}/resources/files/0123456789ab7abc8abc012345678901`;
const attachmentRoot = `backyard://${gatewayId}/workspace/ws-1/resources/attachments/att_00000000000000000000000000000000`;

describe("文件树 URI 路径语义", () => {
  test("主根折叠时只观察独立书签的展开分支", () => {
    const child = `${workspaceSource}/components`;
    const sibling = `${workspaceRoot}/tests`;
    const shortcuts = new Set([workspaceSource]);
    const expanded = new Set([workspaceSource, child, sibling]);
    expect(isExpandedBranch(child, expanded, shortcuts)).toBe(true);
    expect(isExpandedBranch(sibling, expanded, shortcuts)).toBe(false);
    expanded.delete(workspaceSource);
    expect(isExpandedBranch(child, expanded, shortcuts)).toBe(false);
  });

  test("文件与根目录的父级按 URI segment 收敛，根停在自身", () => {
    const sourceDirectory = `${workspaceSource}/components`;
    const sourceFile = `${sourceDirectory}/%E4%B8%AD%E6%96%87%20file.ts`;

    expect(parentFileTreePath(workspaceRoot)).toBe(workspaceRoot);
    expect(parentFileTreePath(sourceDirectory)).toBe(workspaceSource);
    expect(parentFileTreePath(sourceFile)).toBe(sourceDirectory);
    expect(parentFileTreePath(gatewayRoot)).toBe(gatewayRoot);
    expect(parentFileTreePath(attachmentRoot)).toBe(attachmentRoot);
    expect(parentFileTreePath(`${attachmentRoot}/original/content`)).toBe(`${attachmentRoot}/original`);
    expect(parentFileTreePath(`${attachmentRoot}/derived`)).toBe(attachmentRoot);
  });

  test("祖先判断使用 URI segment 边界并隔离不同资源根", () => {
    const child = `${workspaceSource}/a.ts`;

    expect(isTreePathInside(child, workspaceSource)).toBe(true);
    expect(isTreePathInside(workspaceSource, workspaceSource)).toBe(true);
    expect(isTreePathInside(`${workspaceRoot}/srcs/a.ts`, workspaceSource)).toBe(false);
    expect(isTreePathInside(child, workspaceRoot)).toBe(true);
    expect(isTreePathInside(child, gatewayRoot)).toBe(false);
    expect(isTreePathInside(`${attachmentRoot}/derived/result.md`, attachmentRoot)).toBe(true);
    expect(isTreePathInside(`${attachmentRoot}1/derived/result.md`, attachmentRoot)).toBe(false);
    expect(isTreePathInside(`${attachmentRoot}/derived/result.md`, workspaceRoot)).toBe(false);
    expect(isTreePathInside(
      "backyard://workspace/ws-2/resources/files/root/src/a.ts",
      workspaceSource,
    )).toBe(false);
  });

  test("变更路径只接受并原样保留资源 URI", () => {
    const encodedFile = `${workspaceSource}/%E4%B8%AD%E6%96%87%20file.ts`;

    expect(changedPathToTreePath(encodedFile)).toBe(encodedFile);
    expect(changedPathToTreePath(gatewayRoot)).toBe(gatewayRoot);
    expect(() => changedPathToTreePath("/workspace/src/a.ts"))
      .toThrow("文件变更事件缺少资源 URI");
  });

  test("文件引用原样保留 URI，拒绝原生路径", () => {
    const encodedFile = `${workspaceSource}/%E4%B8%AD%E6%96%87%20file.ts`;

    expect(referenceForTreePath(encodedFile)).toBe(encodedFile);
    expect(() => referenceForTreePath("C:/workspace/src/a.ts"))
      .toThrow("文件树尚未取得资源 URI");
  });

  test("剪贴板保留资源 URI 与原生路径入口的既有语义", () => {
    expect(parseClipboardFilePaths(`${workspaceSource}/a.ts\n/workspace/b.ts`))
      .toEqual([`${workspaceSource}/a.ts`, "/workspace/b.ts"]);
  });

  test.each(["file", "FILE", "FiLe"])("剪贴板按不区分大小写的协议解析 %s URI", (scheme) => {
    expect(parseClipboardFilePaths(`copy\n${scheme}:///tmp/%E4%B8%AD%E6%96%87%20a%252F.txt\n${scheme}:///C:/work/a.txt`))
      .toEqual(["/tmp/中文 a%2F.txt", "C:/work/a.txt"]);
    expect(() => parseClipboardFilePaths(`${scheme}:///tmp/a%zz.txt`)).toThrow("非法百分号转义");
    expect(() => parseClipboardFilePaths(`${scheme}:///tmp/a%00b.txt`)).toThrow("空字符");
  });

  test("工作区标签使用显示名，缺失时显示通用名称", () => {
    expect(shortWorkspaceLabel("/a/b", "project")).toBe("project");
    expect(shortWorkspaceLabel("/a/b", null)).toBe("workspace");
    expect(shortWorkspaceLabel(null, null)).toBe("workspace");
  });
});
