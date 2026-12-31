import { IInstantiationService } from '../../upstream/src/vs/platform/instantiation/common/instantiation.js';
import { EditorPane } from '../../upstream/src/vs/workbench/browser/parts/editor/editorPane.js';
import { t } from '../../../shared/core/i18n/index.js';
import { EditorInput } from '../../upstream/src/vs/workbench/common/editor/editorInput.js';
import type { IEditorOpenContext } from '../../upstream/src/vs/workbench/common/editor.js';
import type { IEditorOptions } from '../../upstream/src/vs/platform/editor/common/editor.js';
import { IEditorService } from '../../upstream/src/vs/workbench/services/editor/common/editorService.js';
import { IEditorGroup } from '../../upstream/src/vs/workbench/services/editor/common/editorGroupsService.js';
import { ITelemetryService } from '../../upstream/src/vs/platform/telemetry/common/telemetry.js';
import { IThemeService } from '../../upstream/src/vs/platform/theme/common/themeService.js';
import { IStorageService } from '../../upstream/src/vs/platform/storage/common/storage.js';
import type { Dimension } from '../../upstream/src/vs/base/browser/dom.js';
import type { CancellationToken } from '../../upstream/src/vs/base/common/cancellation.js';
import { gatewayWorkspaceKey, type GatewayWorkspaceRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import type { PersistentTaskDTO } from '../../../web/src/api/persistentTasks.js';
import { gateway } from '../workspace/agentApi.js';
import { ReactSurface } from '../react/surface.js';
import { TaskView } from '../sessions/taskView.js';
import { productStyles } from '../react/productStyles.js';
import { PersistentTasksInput, type TaskPresentationAction } from './input.js';
import { ILogService } from '../../upstream/src/vs/platform/log/common/log.js';

export interface PersistentTaskEditorOptions extends IEditorOptions { taskAction?: TaskPresentationAction; task?: PersistentTaskDTO; route?: GatewayWorkspaceRequestTarget }

/** 只托管原任务产品；底部面板继续属于导航中的当前工作区。 */
export class PersistentTaskPane extends EditorPane {
  static readonly ID = 'backyard.editor.persistentTaskPane';
  private container!: HTMLElement;
  private surface?: ReactSurface;
  private current?: PersistentTasksInput;
  private sequence = 0;
  private route?: GatewayWorkspaceRequestTarget;
  private action: TaskPresentationAction = 'details';
  private task?: PersistentTaskDTO;
  constructor(group: IEditorGroup,
    @IInstantiationService private readonly instantiation: IInstantiationService,
    @ITelemetryService telemetry: ITelemetryService, @IThemeService themes: IThemeService,
    @IStorageService storage: IStorageService, @IEditorService private readonly editors: IEditorService,
    @ILogService private readonly log: ILogService,
  ) { super(PersistentTaskPane.ID, group, telemetry, themes, storage); }
  protected override createEditor(parent: HTMLElement): void {
    this.container = document.createElement('section');
    this.container.style.cssText = 'height:100%;overflow:auto';
    parent.append(this.container);
  }
  override async setInput(input: EditorInput, options: PersistentTaskEditorOptions | undefined, context: IEditorOpenContext, token: CancellationToken): Promise<void> {
    this.clearInput();
    await super.setInput(input, options, context, token);
    if (!(input instanceof PersistentTasksInput)) throw new Error(t('workbench.persistentTasks.ownerRequired'));
    await gateway.resolveWorkspace(input.owner);
    if (token.isCancellationRequested || this.input !== input) return;
    this.current = input;
    this.surface = this.instantiation.createInstance(ReactSurface, this.container, productStyles, message => this.log.error(message));
    this.setOptions(options);
  }
  override setOptions(options: PersistentTaskEditorOptions | undefined): void {
    super.setOptions(options);
    this.action = options?.taskAction ?? 'details';
    if (options?.taskAction) this.route = options.route;
    this.task = options?.task ?? this.current?.task;
    ++this.sequence; this.render();
  }
  protected override setEditorVisible(visible: boolean): void { super.setEditorVisible(visible); this.render(); }
  private render(): void {
    if (!this.current) return;
    const { owner } = this.current;
    const task = this.task ?? this.current.task;
    this.surface?.render(<TaskView owner={{ workspaceKey: gatewayWorkspaceKey(owner), workspaceId: owner.workspaceId }} route={this.route}
      editors={this.editors} active={this.isVisible()} intent={{ task, action: this.action, sequence: this.sequence }} />);
  }
  override clearInput(): void { this.surface?.dispose(); this.surface = undefined; this.current = undefined; this.task = undefined; this.route = undefined; super.clearInput(); }
  override layout(dimension: Dimension): void { this.container.style.width = `${dimension.width}px`; this.container.style.height = `${dimension.height}px`; }
  override focus(): void { this.surface?.focus('.persistent-task-detail :is(button,input)'); }
  override dispose(): void { this.clearInput(); super.dispose(); }
}
