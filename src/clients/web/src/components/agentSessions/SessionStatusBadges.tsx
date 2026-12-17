import type { ReactNode } from "react";

/**
 * 行尾只显示一个状态，未读优先于运行中。
 * 徽标只承担视觉提示，状态文案由所属行按钮的 aria-description 提供给读屏。
 */
export default function SessionStatusBadges({
  unread,
  running,
}: {
  unread: boolean;
  running: boolean;
}): ReactNode {
  if (!unread && !running) return null;
  return (
    <span className={`session-activity-indicator ${unread ? "unread" : "running"}`} aria-hidden="true">
      {unread ? null : <span className="codicon codicon-loading codicon-modifier-spin" />}
    </span>
  );
}
