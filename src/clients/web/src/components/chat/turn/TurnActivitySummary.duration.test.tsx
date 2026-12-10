import { expect, test } from "bun:test";
import { formatActivityDuration } from "./TurnActivitySummary";

test("耗时按 3 位有效数字逐档进位，单位切换和跳字不改变数值字符数", () => {
  expect(formatActivityDuration(null)).toBe("耗时 —");
  expect(formatActivityDuration(undefined)).toBe("耗时 —");
  // 毫秒整数保 3 位以内的有效数字，从 1 秒起补足 3 位。
  expect(formatActivityDuration(600)).toBe("耗时 600ms");
  expect(formatActivityDuration(1_000)).toBe("耗时 1.00s");
  expect(formatActivityDuration(3_450)).toBe("耗时 3.45s");
  expect(formatActivityDuration(7_100)).toBe("耗时 7.10s");
  expect(formatActivityDuration(9_900)).toBe("耗时 9.90s");
  expect(formatActivityDuration(10_000)).toBe("耗时 10.0s");
  expect(formatActivityDuration(16_000)).toBe("耗时 16.0s");
  expect(formatActivityDuration(59_900)).toBe("耗时 59.9s");
  // 60 秒起换成分，60 分起换成时，24 时起换成天。
  expect(formatActivityDuration(60_000)).toBe("耗时 1.00m");
  expect(formatActivityDuration(90_000)).toBe("耗时 1.50m");
  expect(formatActivityDuration(599_400)).toBe("耗时 9.99m");
  expect(formatActivityDuration(3_600_000)).toBe("耗时 1.00h");
  expect(formatActivityDuration(3_660_000)).toBe("耗时 1.02h");
  expect(formatActivityDuration(86_400_000)).toBe("耗时 1.00d");
  expect(formatActivityDuration(172_800_000)).toBe("耗时 2.00d");
  // 取整后越界直接进下一档，不出现 60.0s、60.0m、24.0h。
  expect(formatActivityDuration(59_960)).toBe("耗时 1.00m");
  expect(formatActivityDuration(3_599_600)).toBe("耗时 1.00h");
  expect(formatActivityDuration(86_399_600)).toBe("耗时 1.00d");
  // 进位改变有效数字档位时按新档位取整，不出现 10.00s。
  expect(formatActivityDuration(9_999)).toBe("耗时 10.0s");
  expect(formatActivityDuration(599_960)).toBe("耗时 10.0m");
  // 小数毫秒取整后再分档，避免出现 0.5ms 这类小数毫秒。
  expect(formatActivityDuration(999.6)).toBe("耗时 1.00s");
});
