import { t } from '../../../shared/core/i18n/index.js';
import { APPEARANCE_SETTING } from '../../../web/src/theme/backgroundImage.js';
import { requireGatewayWorkspaceRequestTarget, type GatewayRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import type { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { matchesFuzzy } from '../../upstream/src/vs/base/common/filters.js';
import { DisposableStore, toDisposable } from '../../upstream/src/vs/base/common/lifecycle.js';
import { Action2, registerAction2 } from '../../upstream/src/vs/platform/actions/common/actions.js';
import { ICommandService } from '../../upstream/src/vs/platform/commands/common/commands.js';
import { Extensions as Config, type IConfigurationRegistry } from '../../upstream/src/vs/platform/configuration/common/configurationRegistry.js';
import type { ServicesAccessor } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { IFileService } from '../../upstream/src/vs/platform/files/common/files.js';
import { SettingsEditor2Input } from '../../upstream/src/vs/workbench/services/preferences/common/preferencesEditorInput.js';
import { configSourceFiles, configSourceScheme } from './sources/sourceEditor.js';
import { INotificationService } from '../../upstream/src/vs/platform/notification/common/notification.js';
import { Extensions, type IQuickAccessProvider, type IQuickAccessRegistry } from '../../upstream/src/vs/platform/quickinput/common/quickAccess.js';
import { IQuickInputService, type IQuickPickItem } from '../../upstream/src/vs/platform/quickinput/common/quickInput.js';
import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { IEditorGroupsService } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { IPreferencesService } from '../../upstream/src/vs/workbench/services/preferences/common/preferences.js';
import { IUserDataProfileService } from '../../upstream/src/vs/workbench/services/userDataProfile/common/userDataProfile.js';
import { bindSearchInvocation, type SearchInvocationOptions } from '../search/target.js';
import { workspaceContext } from '../workspace/workspaceContext.js';
import { openConfigurationSourceCommand } from './sources/commands.js';
import { ConfigurationSourceOwner, sourceEditorChoice } from './sources/sourceOwner.js';

const prefix = 'settings ', commandId = 'backyard.quickAccess.settings';
interface Pick extends IQuickPickItem {
  id: string;
  open?: () => Promise<unknown>;
  more?: () => void;
}

class SettingsQuickAccess implements IQuickAccessProvider {
  constructor(
    @IFileService private readonly files: IFileService,
    @ICommandService private readonly commands: ICommandService,
    @IEditorGroupsService private readonly groups: IEditorGroupsService,
    @IUserDataProfileService private readonly profiles: IUserDataProfileService,
    @IPreferencesService private readonly preferences: IPreferencesService,
    @INotificationService private readonly notifications: INotificationService,
  ) {}

  provide(picker: Parameters<IQuickAccessProvider['provide']>[0], token: CancellationToken, options: SearchInvocationOptions = {}) {
    const lifetime = new DisposableStore(), profile = this.profiles.currentProfile;
    const groupId = options.searchGroup ?? this.groups.activeGroup.id;
    const snapshot = workspaceContext.getSnapshot(), editor = this.groups.getGroup(groupId)?.activeEditor;
    const source = editor instanceof SettingsEditor2Input ? editor.currentSettingsLocation(groupId)
      : editor?.resource?.scheme === configSourceScheme ? configSourceFiles(this.files).currentTarget(editor.resource) : undefined;
    const selected = source?.workspace_id ? { gatewayId: source.gateway_id, workspaceId: source.workspace_id,
      gatewayConnectionId: source.gateway_connection_id } : source ? undefined : options.searchOwner;
    let current: AbortController | undefined;
    const invalidate = () => {
      lifetime.dispose();
      picker.busy = false;
      picker.activeItems = picker.selectedItems = [];
      picker.items = [{ label: t('quickAccess.identityChangedReopen') }];
    };
    const invocation = bindSearchInvocation(options, lifetime, invalidate);
    lifetime.add(this.profiles.onDidChangeCurrentProfile(invalidate));
    lifetime.add(token.onCancellationRequested(() => lifetime.dispose()));
    lifetime.add(toDisposable(() => current?.abort()));
    picker.matchOnLabel = picker.matchOnDescription = picker.matchOnDetail = picker.sortByLabel = false;
    lifetime.add(picker.onDidAccept(() => {
      const item = (picker.selectedItems[0] ?? picker.activeItems[0]) as Pick | undefined;
      if (!item || !picker.items.includes(item)) return;
      if (item.more) return item.more();
      if (!item.open) return;
      void invocation.run(() => {
        if (!this.groups.getGroup(groupId)) throw new Error(t('workbench.settings.originGroupClosed'));
        picker.hide();
        return item.open!();
      }).catch(error => this.notifications.error(error));
    }));

    const refresh = () => {
      current?.abort();
      if (lifetime.isDisposed || token.isCancellationRequested) return;
      current = new AbortController();
      const { signal } = current, query = picker.value.slice(prefix.length).trim();
      const batches = new Map<string, Pick[]>();
      let pending = 0;
      const publish = (id: string, rows: Pick[]) => {
        if (signal.aborted) return;
        const active = picker.activeItems[0]?.id;
        batches.set(id, rows);
        const items = [...batches.values()].flat();
        picker.items = items;
        if (active) picker.activeItems = items.filter(item => item.id === active);
      };
      picker.activeItems = picker.selectedItems = [];
      const local: Pick[] = [];
      for (const [key, definition] of Object.entries(Registry.as<IConfigurationRegistry>(Config.Configuration).getConfigurationProperties())) {
        const description = definition.description ?? definition.markdownDescription ?? '';
        const label = key === APPEARANCE_SETTING ? t('appearance.title') : key;
        const match = matchesFuzzy(query, label), detail = matchesFuzzy(query, description);
        const alias = definition.tags?.find(tag => query && matchesFuzzy(query, tag));
        if (query && !match && !detail && !alias && !matchesFuzzy(query, key)) continue;
        const settingsSection = key === APPEARANCE_SETTING ? 'appearance' : key.startsWith('backyard.notifications.') ? 'notifications' : 'editorAll';
        const open = { groupId, settingsCategory: 'client', settingsSection, jsonEditor: false,
          query: settingsSection === 'editorAll' ? '@id:' + key : undefined };
        local.push({ id: JSON.stringify([profile.id, key]), label, description: profile.name, detail: alias ?? description,
          highlights: { label: match ?? undefined, detail: alias ? matchesFuzzy(query, alias) ?? undefined : detail ?? undefined },
          open: () => this.preferences.openSettings(open) });
        if (local.length === 20) break;
      }
      publish('profile', local);
      const request = async (id: string, action: () => Promise<void>) => {
        pending++;
        picker.busy = true;
        try { await action(); }
        catch (error) { publish(id, [{ id, label: error instanceof Error ? error.message : String(error) }]); }
        finally { if (!signal.aborted) picker.busy = --pending > 0; }
      };
      const lookup = (target: GatewayRequestTarget, name: string) => {
        const owner = new ConfigurationSourceOwner(target);
        void request(JSON.stringify(target), async () => {
          const { sources } = await owner.list(signal);
          signal.throwIfAborted();
          for (const source of sources) {
            if (!source.source_key || source.layer === 'runtime_override') continue;
            const sourceKey = source.source_key, id = JSON.stringify([owner.target, sourceKey]);
            const rows: Pick[] = [], description = name + ' · ' + sourceEditorChoice(owner.target, source).label;
            const location = { ...owner.target, version: 2, source_key: sourceKey, name };
            const load = (offset: number) => void request(id, async () => {
              const page = await owner.searchFields(sourceKey, query, offset, signal);
              signal.throwIfAborted();
              for (const field of page.items) {
                const detail = field.match === 'path' ? field.id : field.id + ' · ' + field.evidence;
                rows.push({ id: id + field.id, label: field.name, description, detail,
                  highlights: { label: matchesFuzzy(query, field.name) ?? undefined, detail: matchesFuzzy(query, detail) ?? undefined },
                  open: async () => {
                    await this.commands.executeCommand(openConfigurationSourceCommand, { location, groupId, definitionPath: field.definition_path });
                    if (!field.definition_path) this.notifications.info(t('quickAccess.settings.missing', field.id));
                  } });
              }
              const next = page.next_offset;
              publish(id, next == null ? rows : [...rows, { id: id + ':more', label: t('quickAccess.settings.more'), description,
                more: () => { publish(id, rows); load(next); } }]);
            });
            load(0);
          }
        });
      };
      picker.busy = false;
      if (!selected && !source) {
        publish('workspace', [{ id: 'workspace', label: options.searchOwnerError ?? t('quickAccess.search.workspaceRequired') }]);
        return;
      }
      const timer = setTimeout(() => {
        try {
          if (!selected) {
            if (source) lookup(source, source.gateway_id);
            return;
          }
          const target = requireGatewayWorkspaceRequestTarget(snapshot.workspaces, selected);
          const route = source ?? options.searchRoute ?? target;
          lookup(route, target.name);
          lookup({ gateway_id: route.gateway_id, gateway_connection_id: route.gateway_connection_id }, route.gateway_id);
        } catch (error) { publish('workspace', [{ id: 'workspace', label: String(error) }]); }
      }, 160);
      signal.addEventListener('abort', () => clearTimeout(timer), { once: true });
    };
    lifetime.add(picker.onDidChangeValue(refresh));
    refresh();
    return lifetime;
  }
}

Registry.as<IQuickAccessRegistry>(Extensions.Quickaccess).registerQuickAccessProvider({
  ctor: SettingsQuickAccess, prefix, placeholder: t('quickAccess.settings.title'),
  helpEntries: [{ description: t('quickAccess.settings.title'), commandId, commandCenterOrder: 46 }],
});
registerAction2(class extends Action2 {
  constructor() { super({ id: commandId, title: { value: t('quickAccess.settings.title'), original: 'Find Settings' }, f1: true }); }
  run(accessor: ServicesAccessor): void { accessor.get(IQuickInputService).quickAccess.show(prefix); }
});
