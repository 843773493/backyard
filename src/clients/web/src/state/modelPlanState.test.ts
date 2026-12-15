import { describe, expect, test } from "bun:test";
import { EMPTY_MODEL_PREFERENCES, updateModelPreference } from "./modelPlanState";

describe("模型方案展示偏好", () => {
  test("按稳定方案 ID 独立记录收藏与隐藏", () => {
    const favorite = updateModelPreference(EMPTY_MODEL_PREFERENCES, "primary-plan", "favorite");
    const both = updateModelPreference(favorite, "backup-plan", "hide");
    expect(both).toEqual({ favorites: ["primary-plan"], hidden: ["backup-plan"], recent: [] });
    expect(updateModelPreference(both, "backup-plan", "hide").hidden).toEqual([]);
    expect(EMPTY_MODEL_PREFERENCES.hidden).toEqual([]);
  });

  test("重复使用按最近顺序去重", () => {
    let preferences = updateModelPreference(EMPTY_MODEL_PREFERENCES, "primary-plan", "use");
    preferences = updateModelPreference(preferences, "backup-plan", "use");
    preferences = updateModelPreference(preferences, "primary-plan", "use");
    expect(preferences.recent).toEqual(["primary-plan", "backup-plan"]);
    expect(EMPTY_MODEL_PREFERENCES.recent).toEqual([]);
  });
});
