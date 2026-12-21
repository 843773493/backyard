import actionButton from '@backyard/ui/action-button.css?text';
import dialogs from '../../../web/src/components/overlays/dialogs.css?text';
import product from '../../../web/src/index.css?text';
import panel from '../../../web/src/styles/foundation/panelShared.css?text';
import agentState from '../../../web/src/styles/session/agentState.css?text';
import eventQueue from '../../../web/src/styles/session/eventQueue.css?text';
import requestLog from '../../../web/src/styles/session/requestLog.css?text';
import resources from '../../../web/src/styles/workspace/resourcePanel.css?text';
import tasks from '../../../web/src/styles/workspace/persistentTasks.css?text';
import sessionTeams from '../../../web/src/styles/session/sessionTeams.css?text';
import childThread from '../../../web/src/styles/session/childThreadPanel.css?text';
import workspace from '../../../web/src/styles/workspace/workspaceDialogs.css?text';
import sessions from '../../../web/src/styles/session/agentSessionsPanel.css?text';
import sessionStatusIcon from '../../../web/src/styles/session/sessionStatusIcon.css?text';
import explorer from '../../../web/src/styles/workspace/sessionResourceExplorer.css?text';
import fileTree from '../../../web/src/styles/workspace/fileTree.css?text';
import layout from '../../../web/src/styles/foundation/workbenchLayout.css?text';
import preview from '../../../web/src/styles/workspace/workspacePreview.css?text';
import composer from '../../../web/src/styles/session/composer.css?text';
import composerPickers from '../../../web/src/styles/session/composerPickers.css?text';
import threadStatus from '../../../web/src/styles/session/threadStatus.css?text';
import chat from '../../../web/src/styles/session/chatMessages.css?text';
import diagnostics from '../../../web/src/styles/workspace/gatewayDiagnostics.css?text';
import connections from '../../../web/src/styles/workspace/gatewayConnections.css?text';
import channels from '../../../web/src/styles/workspace/gatewayChannels.css?text';
import gateway from '../../../web/src/styles/workspace/gatewayConsole.css?text';
import contextInspection from '../../../web/src/styles/inspection/contextInspection.css?text';
import resourceAppearance from '../../../../shared/resourceAppearance.css?text';
import composerOrnament from '../../../web/src/styles/session/composerOrnament.css?text';
import surfaces from '../../../web/src/styles/foundation/themeSurfaces.css?text';

/** 原 Web 的完整产品样式，统一限制在各个 React ShadowRoot 内。 */
export const productStyles = [product, composer, dialogs, actionButton, panel, agentState, eventQueue, requestLog, resources, tasks, childThread, sessionTeams,
  workspace, sessions, sessionStatusIcon, explorer, layout, fileTree, preview, composerPickers, threadStatus, chat, diagnostics, connections, channels, gateway, surfaces, composerOrnament, contextInspection, resourceAppearance];
