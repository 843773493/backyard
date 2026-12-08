import React from "react";
import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import ComposerAgentControl from "./ComposerAgentControl";

describe("ComposerAgentControl", () => {
  test("菜单置顶工作区默认 Agent，仍标记当前 Thread 的 Agent", () => {
    const html = renderToStaticMarkup(
      <ComposerAgentControl
        controlRef={React.createRef<HTMLDivElement>()}
        agents={[
          {
            agent_id: "reviewer",
            name: "Code Reviewer",
            description: "审查代码",
            default_model_plan_id: "primary",
            tools: [],
            capabilities: [],
            workspace_default: false,
          },
          {
            agent_id: "coder",
            name: "Coding Assistant",
            description: "实现代码",
            default_model_plan_id: "primary",
            tools: [],
            capabilities: [],
            workspace_default: true,
          },
        ]}
        currentAgent="reviewer"
        invalid={false}
        pending={false}
        open
        onToggle={() => undefined}
        onClose={() => undefined}
        onSelect={() => undefined}
        onManage={() => undefined}
        onKeyDown={() => undefined}
      />,
    );

    const defaultRow = 'aria-pressed="false" aria-description="实现代码"';
    const currentRow = 'aria-pressed="true" aria-description="审查代码"';
    expect(html).toContain(defaultRow);
    expect(html).toContain(currentRow);
    expect(html.indexOf(defaultRow)).toBeLessThan(html.indexOf(currentRow));
    expect(html).toContain('class="composer-agent-menu-manage"');
  });
});
