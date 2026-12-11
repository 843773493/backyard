/** Gateway 升级/维护只读状态（`GET /api/gateway/maintenance/status`）。 */

export type GatewayMaintenanceState = 'current' | 'pending' | 'running' | 'paused' | 'error' | 'unavailable';
export type GatewayMaintenanceTier = 'artifact' | 'schema' | 'content';
export type GatewayMaintenanceResource = 'gateway' | 'workspace' | 'session';

export interface GatewayMaintenanceUnit {
  owner_id: string;
  tier: GatewayMaintenanceTier;
  resource: GatewayMaintenanceResource;
  workspace_id: string | null;
  /** Gateway 汇总时补齐的工作区名；Gateway 自身单元为 null。 */
  workspace_name: string | null;
  current: string | null;
  target: string | null;
  state: GatewayMaintenanceState;
  error: string | null;
  blocked_by: string[];
}

export interface GatewayMaintenanceStatus {
  units: GatewayMaintenanceUnit[];
  /** 自动维护是否被用户暂停；只影响新的后台维护回合。 */
  paused: boolean;
}
