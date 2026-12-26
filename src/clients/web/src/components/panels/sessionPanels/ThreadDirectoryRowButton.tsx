import type { ComponentProps } from "react";
import { useChatItemMenu, type ChatItemMenuAction } from "../../chat/itemContextMenu";
import TooltipButton from "../../overlays/TooltipButton";

export default function ThreadDirectoryRowButton({ actions, onMenuVisibility, ...props }: ComponentProps<typeof TooltipButton> & {
  actions?: () => ChatItemMenuAction[];
  onMenuVisibility?: (visible: boolean) => void;
}) {
  const menu = useChatItemMenu(() => actions?.() ?? [], Boolean(actions), undefined, onMenuVisibility);
  return <TooltipButton tooltipMode="list" {...props} {...menu} />;
}
