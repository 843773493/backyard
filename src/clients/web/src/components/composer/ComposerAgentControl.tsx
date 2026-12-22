import { t } from "../../../../shared/core/i18n/index.js";
import React, { useEffect, useState } from "react";
import type { Agent } from "../../types/backend";
import { useChatHover } from "../chat/itemContextMenu";
import AnchoredOverlay from "../overlays/AnchoredOverlay";
import TooltipButton from "../overlays/TooltipButton";

function AgentOption({ agent, selected, onSelect }: {
  agent: Agent;
  selected: boolean;
  onSelect: (agentId: string) => void;
}) {
  const name = agent.name || agent.agent_id;
  const hoverRef = useChatHover([
    { label: t("resources.input.agent"), value: name },
    ...(agent.description ? [{ label: t("configuration.entities.description"), value: agent.description }] : []),
  ], "side");
  return (
    <button ref={hoverRef} type="button" className="composer-agent-menu-item"
      aria-pressed={selected} aria-description={agent.description || undefined}
      onClick={() => onSelect(agent.agent_id)}>
      <span className="codicon codicon-check" aria-hidden="true" />
      <span className="composer-agent-menu-label">{name}</span>
    </button>
  );
}

export default function ComposerAgentControl({
  controlRef,
  buttonId,
  disabled,
  agents,
  currentAgent,
  invalid,
  pending,
  open,
  onToggle,
  onClose,
  onSelect,
  onKeyDown,
  onManage,
  onManageTools,
  onRestoreIdleTiming,
}: {
  controlRef: React.RefObject<HTMLDivElement>;
  buttonId?: string;
  disabled?: boolean;
  agents: Agent[];
  currentAgent?: string;
  invalid: boolean;
  pending: boolean;
  open: boolean;
  onToggle: () => void;
  onClose: () => void;
  onSelect: (agentId: string) => void;
  onKeyDown: (event: React.KeyboardEvent<HTMLDivElement>) => void;
  onManage?: () => void;
  onManageTools?: () => void;
  onRestoreIdleTiming?: () => void;
}): React.ReactNode {
  const [query, setQuery] = useState("");
  useEffect(() => { if (!open) setQuery(""); }, [open]);
  const name = agents.find(agent => agent.agent_id === currentAgent)?.name ?? currentAgent;
  const label = name ? t("composer.agent.select", name) : t("workbench.settings.agents");
  const hint = invalid ? `${label} · ${t("composer.agent.unavailable")}` : label;
  const blocked = pending || disabled;
  const searchLabel = t("composer.agent.search");
  const filter = query.trim().toLocaleLowerCase();
  const matching = agents
    .filter(agent => [agent.name, agent.agent_id, agent.description].some(
      value => value?.toLocaleLowerCase().includes(filter),
    ))
    .sort((left, right) => Number(right.workspace_default) - Number(left.workspace_default));
  return (
    <div
      ref={controlRef}
      className="composer-agent-control"
      onKeyDown={onKeyDown}
    >
      <TooltipButton
        id={buttonId}
        type="button"
        className="composer-agent-button button-with-icon"
        tooltip={open ? undefined : hint}
        aria-label={hint}
        aria-busy={pending}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-disabled={blocked}
        tabIndex={blocked ? -1 : undefined}
        onClick={() => { if (!blocked) onToggle(); }}
      >
        <span
          className={`codicon codicon-${pending ? "loading codicon-modifier-spin" : invalid ? "warning composer-picker-warning" : "robot"} composer-picker-button-icon`}
          aria-hidden="true"
        />
        <span className="composer-agent-label button-label">{name ?? t("workbench.settings.agents")}</span>
        <span className="codicon codicon-chevron-down composer-picker-chevron" aria-hidden="true" />
      </TooltipButton>
      <AnchoredOverlay
        open={open}
        anchorRef={controlRef}
        placement="top-end"
        manageFocus
        onClose={onClose}
      >
        <div className="composer-agent-menu" role="dialog" aria-label={label}>
          <div className="composer-agent-menu-filter">
            <input type="search" aria-label={searchLabel} placeholder={searchLabel} value={query}
              onChange={event => setQuery(event.currentTarget.value)}
              onKeyDown={event => {
                if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
                event.preventDefault();
                if (matching[0]) onSelect(matching[0].agent_id);
              }} />
            {onManage && <button type="button" className="composer-agent-menu-manage"
              title={t("workbench.settings.agents")} aria-label={t("workbench.settings.agents")} onClick={onManage}>
              <span className="codicon codicon-gear" aria-hidden="true" />
            </button>}
          </div>
          <div className="composer-agent-menu-list">
            {matching.map(agent => <AgentOption key={agent.agent_id} agent={agent}
              selected={agent.agent_id === currentAgent} onSelect={onSelect} />)}
            {matching.length === 0 && <div className="composer-agent-menu-empty" role="status">
              {t(agents.length ? "composer.agent.noMatches" : "composer.agent.empty")}
            </div>}
          </div>
          {(onManageTools || onRestoreIdleTiming) && <div className="composer-agent-menu-footer">
            {onManageTools && <button type="button" className="composer-agent-menu-item" onClick={onManageTools}>
              <span className="codicon codicon-tools" aria-hidden="true" />
              <span className="composer-agent-menu-label">{t("configuration.entities.manageAgentTools")}</span>
            </button>}
            {onRestoreIdleTiming && <button type="button" className="composer-agent-menu-item" onClick={onRestoreIdleTiming}>
              <span className="codicon codicon-history" aria-hidden="true" />
              <span className="composer-agent-menu-label">{t("composer.agent.restoreIdleTiming")}</span>
            </button>}
          </div>}
        </div>
      </AnchoredOverlay>
    </div>
  );
}
