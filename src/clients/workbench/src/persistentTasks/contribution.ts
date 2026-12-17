import { Registry } from '../../upstream/src/vs/platform/registry/common/platform.js';
import { t } from '../../../shared/core/i18n/index.js';
import { SyncDescriptor } from '../../upstream/src/vs/platform/instantiation/common/descriptors.js';
import { EditorPaneDescriptor, IEditorPaneRegistry } from '../../upstream/src/vs/workbench/browser/editor.js';
import { EditorExtensions } from '../../upstream/src/vs/workbench/common/editor.js';
import { PersistentTasksInput } from './input.js';
import { PersistentTaskPane } from './pane.js';
import './actions.js';
import './quickAccess.js';

Registry.as<IEditorPaneRegistry>(EditorExtensions.EditorPane).registerEditorPane(
  EditorPaneDescriptor.create(PersistentTaskPane, PersistentTaskPane.ID, t('workbench.persistentTasks.editorTitle')), [new SyncDescriptor(PersistentTasksInput)],
);
