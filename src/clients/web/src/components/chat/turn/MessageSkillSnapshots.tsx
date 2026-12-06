import { useContext } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import { messageSkills } from "../../composer/ComposerReferences";
import TooltipButton, { TooltipText } from "../../overlays/TooltipButton";
import { ChatItemOwnerContext, OpenChatItemContentContext, type ChatItemTarget } from "../itemContextMenu";

export default function MessageSkillSnapshots({ metadata, target }: {
  metadata: Record<string, unknown> | undefined;
  target?: ChatItemTarget;
}) {
  const owner = useContext(ChatItemOwnerContext);
  const open = useContext(OpenChatItemContentContext);
  const skills = messageSkills(metadata);
  if (!skills.length) return null;

  const names = skills.map(skill => `$${skill.name}`);
  const label = names.join(" · ");
  const hint = t("chat.itemMenu.skillSnapshotHint", label);
  const line = <span className="chat-user-skill-rule" aria-hidden="true"><span /><span /><span /></span>;
  return owner && open && target
    ? <TooltipButton className="chat-user-skill-marker" type="button" tooltip={hint}
      aria-label={t("chat.itemMenu.openSkillSnapshot", label)} onClick={() => open({ ...target, ...owner }, names)}>
      {line}
    </TooltipButton>
    : <TooltipText className="chat-user-skill-marker" tooltip={hint} role="img" aria-label={hint}>{line}</TooltipText>;
}
