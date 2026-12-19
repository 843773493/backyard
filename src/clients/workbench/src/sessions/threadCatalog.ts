import { HttpRequestError } from '../../../web/src/api/http.js';
import { getSessionCatalogBreadcrumb } from '../../../web/src/api/session/sessionCatalog.js';
import { streamSessionCatalogSnapshots, type SessionCatalogSnapshot } from '../../../web/src/api/session/sessionCatalogOperations.js';
import type { GatewayWorkspaceRequestTarget } from '../../../web/src/api/workspaceIdentity.js';
import type { SessionCatalogNode } from '../../../web/src/types/backend.js';

/** 只保留打开的会话路径。子树折叠或导航视图卸载都不影响标签。 */
export class ThreadCatalog {
  private readonly controller = new AbortController();
  private readonly pending = new Map<string, object>();
  private revision?: number;
  readonly paths = new Map<string, readonly SessionCatalogNode[] | undefined>();

  constructor(private readonly target: GatewayWorkspaceRequestTarget, private readonly publish: () => void,
    private readonly onError: (error: unknown) => void) {
    void streamSessionCatalogSnapshots(0, target, {
      signal: this.controller.signal,
      onConnected: () => { this.revision = undefined; },
      onSnapshot: snapshot => this.refresh(snapshot),
    }).catch(error => {
      if (this.controller.signal.aborted) return;
      this.revision = undefined;
      this.pending.clear();
      for (const id of this.paths.keys()) this.paths.set(id, undefined);
      this.publish();
      this.onError(error);
    });
  }

  setSessions(ids: ReadonlySet<string>): void {
    let removed = false;
    for (const id of this.paths.keys()) {
      if (ids.has(id)) continue;
      this.paths.delete(id);
      this.pending.delete(id);
      removed = true;
    }
    for (const id of ids) {
      if (this.paths.has(id)) continue;
      this.paths.set(id, undefined);
      if (this.revision !== undefined) this.read(id, this.revision);
    }
    if (removed) this.publish();
  }

  dispose(): void { this.controller.abort(); }

  private refresh(snapshot: SessionCatalogSnapshot): void {
    const previous = this.revision;
    const next = this.revision = snapshot.catalog_revision;
    if (previous === next) return;
    const change = previous !== undefined && next === previous + 1 ? snapshot.node_update : undefined;
    const insertion = previous !== undefined && next === previous + 1 ? snapshot.session_insertion : undefined;
    for (const [id, path] of this.paths) {
      // 只有连续增量可以缩小补读范围；断线、批量变更或删除重读已打开的路径。
      if (path && change && !path.some(node => node.node_id === change.node.node_id
        || change.parents.some(parent => parent.node_id === node.node_id))) continue;
      if (path && insertion && path.at(-1)?.node_id !== insertion.node.parent_node_id) continue;
      this.read(id, next);
    }
  }

  private read(id: string, revision: number): void {
    const ticket = {};
    this.pending.set(id, ticket);
    const signal = this.controller.signal;
    const finish = (path: readonly SessionCatalogNode[] | undefined): boolean => {
      if (signal.aborted || this.pending.get(id) !== ticket) return false;
      this.pending.delete(id);
      this.paths.set(id, path);
      this.publish();
      return true;
    };
    void getSessionCatalogBreadcrumb(0, this.target, id, { minimumCatalogRevision: revision, signal })
      .then(({ items }) => { finish(items); }, error => {
        // 归档和删除后的会话已经不在活动目录。
        if (error instanceof HttpRequestError && error.status === 404) finish([]);
        else if (finish(undefined)) this.onError(error);
      });
  }
}
