import { expect, test } from "bun:test";
import { emptySelection, orderedTreeKeys, reconcileSelection, selectTreeRows, type TreeSelection } from "./treeSelection";

const rows = [..."ABCDEFGH"].map((key, index) => ({
  key, scope: index === 7 ? "other" : "here", segment: Number(index > 5),
}));

test("空集修饰键选择不借用当前会话，范围追加遵守树序、分页与归属", () => {
  let state: TreeSelection = emptySelection;
  for (const key of ["B", "D", "F", "E"]) {
    const next = selectTreeRows(rows, state, key, key === "F" ? "extend" : "toggle");
    if (typeof next === "string") throw new Error(next);
    state = next;
  }
  expect(orderedTreeKeys(rows, state, "D")).toEqual(["B", "D", "F"]);
  expect(orderedTreeKeys(rows, state, "A")).toEqual(["A"]);
  expect(selectTreeRows(rows, state, "G", "range")).toBe("partial");
  expect(selectTreeRows(rows, state, "H", "toggle")).toBe("scope");
  expect(selectTreeRows(rows, state, "B", "all")).toMatchObject({ keys: new Set([..."ABCDEFG"]) });
});

test("选择跟随仍可见的稳定身份，隐藏再展开不会恢复已清除的来源", () => {
  const state = { focus: "B", anchor: "B", keys: new Set(["B", "C"]) };
  const next = reconcileSelection(rows.filter(row => row.key !== "B"), state);
  expect(next).toEqual({ focus: "C", anchor: "C", keys: new Set(["C"]) });
  expect(reconcileSelection(rows, next)).toBe(next);
  expect(orderedTreeKeys([...rows].reverse(), state, "B")).toEqual(["C", "B"]);
});
