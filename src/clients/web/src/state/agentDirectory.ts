import { watchConfigChanges } from "../api/configSources";
import { getApiBaseUrl, HttpRequestError } from "../api/http";
import { listAgents } from "../api/workspace";
import { gatewayWorkspaceKey, workspaceOwnerFromKey, type GatewayWorkspaceRequestTarget } from "../api/workspaceIdentity";
import type { Agent } from "../types/backend";

type Snapshot = { agents?: Agent[]; error?: unknown };
const directories = new Map<string, AgentDirectory>();

/** 分屏和 Settings 共用工作区的已生效目录。 */
export class AgentDirectory {
  static forWorkspace(port: number, owner: string | GatewayWorkspaceRequestTarget): AgentDirectory {
    const workspace = typeof owner === "string" ? owner : gatewayWorkspaceKey(owner);
    const identity = workspaceOwnerFromKey(workspace);
    const target = typeof owner === "string"
      ? { gateway_id: identity.gatewayId, workspace_id: identity.workspaceId } : owner;
    const key = JSON.stringify([getApiBaseUrl(port), workspace, target.gateway_connection_id]);
    const existing = directories.get(key);
    if (existing) return existing;
    return new AgentDirectory(port, target, key);
  }

  private snapshot: Snapshot = {};
  private readonly listeners = new Set<() => void>();
  private observation?: AbortController;
  private inFlight?: Promise<void>;
  private revision = 0;
  private constructor(private readonly port: number, private readonly target: GatewayWorkspaceRequestTarget, private readonly key: string) {
    directories.set(key, this);
  }

  getSnapshot = (): Snapshot => this.snapshot;

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    if (!this.observation) {
      directories.set(this.key, this);
      const observation = this.observation = new AbortController();
      void watchConfigChanges(this.target, observation.signal, event => {
        // 初始订阅建立后取快照，重连同样补读，以免在订阅建立窗口遗漏一次发布。
        if (!event || event.source === "session-defaults" || (event.result === "applied"
          && (!event.applied_paths.length || event.applied_paths.some(path => /^\/(agents|default_agent|llm)(\/|$)/.test(path))))) {
          void this.refresh();
        }
      }).catch(error => {
        if (observation.signal.aborted) return;
        if (error instanceof HttpRequestError && error.status === 403) {
          // 远程对话可以读取 Agent 目录，即使连接没有配置管理权限。
          void this.refresh();
        } else {
          this.publish({ ...this.snapshot, error });
        }
      });
    }
    return () => {
      this.listeners.delete(listener);
      if (this.listeners.size) return;
      this.observation?.abort();
      this.observation = undefined;
      this.inFlight = undefined;
      if (directories.get(this.key) === this) directories.delete(this.key);
    };
  };

  private publish(snapshot: Snapshot): void {
    this.snapshot = snapshot;
    for (const listener of this.listeners) listener();
  }

  refresh = async (): Promise<void> => {
    this.revision++;
    if (!this.observation || this.inFlight) return this.inFlight;
    const { signal } = this.observation;
    const revision = this.revision;
    this.inFlight = listAgents(this.port, this.target, signal).then(agents => {
      if (!signal.aborted && this.revision === revision) this.publish({ agents });
    }).catch(error => {
      if (!signal.aborted && this.revision === revision) this.publish({ ...this.snapshot, error });
    }).finally(() => {
      if (signal.aborted) return;
      this.inFlight = undefined;
      if (this.revision !== revision) void this.refresh();
    });
    return this.inFlight;
  };

  async mutate(action: () => Promise<Agent[]>): Promise<void> {
    const observation = this.observation;
    const revision = this.revision;
    try {
      const agents = await action();
      if (observation && !observation.signal.aborted && this.revision === revision) {
        this.revision++;
        this.publish({ agents });
      }
    } catch (error) {
      if (observation && !observation.signal.aborted) await this.refresh();
      throw error;
    }
  }
}
