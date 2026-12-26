import { t } from "../../../../../shared/core/i18n/index.js";
import type { TranscriptNodeKey } from "../../../state/timeline/transcriptNodes";
import { messageSkills, referenceLabel } from "../../../api/composerReferences";
import type { ChatItemTarget } from "../itemContextMenu";
import TranscriptSourceDisclosure from "../TranscriptSourceDisclosure";

export default function MessageSkillSnapshots({ metadata, target, userNode }: {
  metadata: Record<string, unknown> | undefined;
  target?: ChatItemTarget;
  userNode: TranscriptNodeKey;
}) {
  const skills = messageSkills(metadata);
  if (!skills.length) return null;

  const entries = skills.map(skill => {
    const label = referenceLabel(skill);
    return { id: skill.id, label, target, contentName: label };
  });
  return <TranscriptSourceDisclosure node={{ ...userNode, slot: "user_skills" }}
    className="chat-user-skill-sources" markerClass="chat-user-skill-marker" title={t("chat.itemMenu.skillSnapshots")}
    label={t("chat.itemMenu.skillSnapshotHint", entries.map(entry => entry.label).join(" · "))}
    rule={<span className="chat-user-skill-rule" aria-hidden="true"><span /><span /><span /></span>} entries={entries} />;
}
