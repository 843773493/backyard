import React from "react";
import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { t } from "../../../../shared/core/i18n/index.js";
import ComposerReasoningControl from "./ComposerReasoningControl";

describe("ComposerReasoningControl", () => {
  const base = {
    controlRef: React.createRef<HTMLDivElement>(),
    disabled: false,
    onToggle: () => undefined,
    onClose: () => undefined,
    onSelect: () => undefined,
  };

  test("默认显示不覆盖 Agent 与模型配置", () => {
    const html = renderToStaticMarkup(<ComposerReasoningControl {...base} open={false} />);
    expect(html).toContain(t("composer.reasoning.default"));
  });

  test("菜单列出默认与全部档位，并标记当前选择", () => {
    const html = renderToStaticMarkup(<ComposerReasoningControl {...base} value="xhigh" open />);
    expect(html).toContain(t("configuration.reasoningEffort.xhigh"));
    for (const level of ["none", "minimal", "low", "medium", "high", "max"]) {
      expect(html).toContain(t(`configuration.reasoningEffort.${level}`));
    }
    expect(html).toContain('aria-pressed="true"');
  });
});
