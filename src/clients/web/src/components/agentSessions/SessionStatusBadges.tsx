import type { ReactNode } from "react";

/**
 * 折叠图标上的会话状态徽标：待看是左上角蓝点，运行中是右下角持续转圈的加载图标。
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
    <>
      {unread ? <span className="session-resource-status-unread" aria-hidden="true" /> : null}
      {running ? (
        <span className="session-resource-status-running" aria-hidden="true">
          <span className="codicon codicon-loading codicon-modifier-spin" />
        </span>
      ) : null}
    </>
  );
}
