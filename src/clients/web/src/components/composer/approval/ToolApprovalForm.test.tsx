import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import type { ToolApprovalAction } from "../../../types/backend";
import ToolApprovalForm from "./ToolApprovalForm";

const preview = {
  target: "workspace-alpha", scope: "agent-one", source_diff: "unset → enabled",
  effective_diff: "false → true", outbound: "messages to provider-one", activation: "next job",
};

function form(description: string | null, settings = true) {
  const action: ToolApprovalAction = {
    tool_call_id: "call", name: settings ? "renamed_tool" : "apply_settings",
    review_presentation: settings ? "settings" : undefined, args: { preview_id: "opaque-id", target: "forged" },
    description, allowed_decisions: ["approve", "reject", "edit", "respond"],
  };
  return renderToStaticMarkup(<ToolApprovalForm disabled={false} onSubmit={async () => {}}
    approvals={[{ approval_id: "approval", job_id: "job", session_id: "session",
      thread_id: "thread", checkpoint_id: "checkpoint", actions: [action] }]} />);
}

test("设置审批展示完整可信差异，只允许批准或拒绝", () => {
  const html = form(JSON.stringify(preview));
  for (const value of Object.values(preview)) expect(html).toContain(value);
  expect(html).not.toContain("forged");
  expect(html).not.toContain("opaque-id");
  expect(html).toContain('value="approve"');
  expect(html).toContain('value="reject"');
  expect(html).not.toContain('value="edit"');
  expect(html).not.toContain('value="respond"');
});

test("预览损坏或缺少外发信息时只允许拒绝，不影响普通工具的审批", () => {
  for (const value of [null, "{", JSON.stringify({ ...preview, outbound: " " })]) {
    const html = form(value);
    expect(html).toContain('role="alert"');
    expect(html).toContain('value="reject"');
    expect(html).not.toContain('value="approve"');
  }
  const ordinary = form(null, false);
  expect(ordinary).toContain("opaque-id");
  expect(ordinary).toContain('value="edit"');
  expect(ordinary).toContain('value="respond"');
});
