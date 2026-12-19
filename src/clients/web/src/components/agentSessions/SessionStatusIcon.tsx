/** 状态文案由所属按钮提供，图标只承担视觉提示。 */
export default function SessionStatusIcon({
  iconClass,
  unread,
  running,
}: {
  iconClass: string;
  unread?: boolean;
  running?: boolean;
}) {
  return (
    <span className={`session-status-icon${unread ? " session-status-unread" : ""}${running ? " session-status-running" : ""}`} aria-hidden="true">
      <span className={`codicon ${iconClass}`} />
    </span>
  );
}
