import { createContext, useContext, useSyncExternalStore } from "react";
import { t } from "../../../../../shared/core/i18n/index.js";
import TooltipButton from "../../overlays/TooltipButton";

export interface FileTreePreferences {
  read: () => boolean;
  subscribe: (listener: () => void) => () => void;
  toggle: () => void;
  showMenu: (anchor: HTMLElement) => void;
}

export const FileTreePreferenceContext = createContext<FileTreePreferences | undefined>(undefined);

const noPreference = () => false;
const noSubscription = () => () => {};
export function useCompactFolders() {
  const preferences = useContext(FileTreePreferenceContext);
  const compact = useSyncExternalStore(preferences?.subscribe ?? noSubscription, preferences?.read ?? noPreference, noPreference);
  return { compact, toggleCompact: preferences?.toggle };
}

export function FileTreeOptions() {
  const preferences = useContext(FileTreePreferenceContext);
  if (!preferences) return null;
  return <TooltipButton type="button" className="resource-icon-button" aria-haspopup="menu"
    aria-label={t("tree.moreFiles")} tooltip={t("tree.moreFiles")}
    onClick={event => preferences.showMenu(event.currentTarget)}>
    <span className="codicon codicon-ellipsis" aria-hidden="true" />
  </TooltipButton>;
}
