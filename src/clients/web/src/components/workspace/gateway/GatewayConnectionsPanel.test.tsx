import { afterEach, expect, spyOn, test } from "bun:test";
import { act, create, type ReactTestRenderer } from "react-test-renderer";
import * as gatewayApi from "../../../gatewayApi";
import type { GatewayManagementDirectoryDTO } from "@backyard/protocol/json/gateway/v2/public";
import { apiSuccessResponse, installGatewayFetch, restoreGatewayTestEnvironment } from "../../../tests/fixtures/session/gatewayEnvironment";
import WarmConfirmProvider from "../../shell/WarmConfirmProvider";
import GatewayConnectionsPanel from "./GatewayConnectionsPanel";

const restores: Array<() => void> = [];
afterEach(() => { restores.splice(0).forEach(restore => restore()); restoreGatewayTestEnvironment(); });
const directory: GatewayManagementDirectoryDTO = { local_gateway_id: "gateway_local", instance_id: "entry", sequence: 1, revision: 1, items: [
  { gateway_id: "gateway_manual", name: "开发机", connection_kind: "remote_gateway", gateway_connection_id: "rgw_manual", source_owner: "manual", enabled: true,
    configuration_revision: "draft-1", host: "dev.invalid", port: 22, username: "developer", ssh_config_host: "dev", remote_gateway_port: 9014, generation: 1, attempt: 0, actions: ["reconnect"], status: "connected" },
  { gateway_id: "gateway_config", name: "配置连接", connection_kind: "remote_gateway", gateway_connection_id: "rgw_config", source_owner: "config", enabled: true, generation: 1, attempt: 0, actions: ["reconnect"], status: "connected" },
] };
const noop = async () => undefined;
async function flush() { for (let index = 0; index < 12; index++) await Promise.resolve(); }
function button(renderer: ReactTestRenderer, label: string) {
  return renderer.root.findAllByType("button").find(item => item.children.join("") === label)!;
}
function observe() {
  let publish!: (data: GatewayManagementDirectoryDTO) => void;
  const watcher = spyOn(gatewayApi, "watchGatewayManagementTargets").mockImplementation(async (_port, accept) => { publish = accept; accept(directory); });
  restores.push(() => watcher.mockRestore());
  return { publish: (data: GatewayManagementDirectoryDTO) => publish(data), watcher };
}
async function render(refresh = noop, reveal?: { id: string }) {
  let renderer!: ReactTestRenderer;
  await act(async () => {
    renderer = create(<WarmConfirmProvider><GatewayConnectionsPanel apiPort={8014} gatewayId="gateway_local" workspaces={[]}
      revision={0} reveal={reveal} adding={false} onCloseAdd={() => {}} mutateWorkspaceDirectory={noop} refreshWorkspaceDirectory={refresh}
      onOpenConfiguration={noop} onOpenLogs={() => {}} onShowActions={() => {}} /></WarmConfirmProvider>);
    await flush();
  });
  return renderer;
}
function sshList(path: string) {
  if (path === "/api/gateway/ssh-connections") return apiSuccessResponse({ config_path: "/test/config", items: [{ connection_id: "ssh-config:dev", source: "ssh_config", label: "dev", ssh_config_host: "dev" }] });
  if (path === "/api/gateway/ssh-connections/resolve") return apiSuccessResponse({ connection_id: "ssh-config:dev", source: "ssh_config", label: "dev", host: "dev.invalid", port: 22, username: "developer", ssh_config_host: "dev" });
}

test("查看指定连接时打开该连接的详情", async () => {
  observe();
  const renderer = await render(noop, { id: "rgw_config" });
  try {
    expect(renderer.root.findByType("h3").children).toEqual(["配置连接"]);
    expect(button(renderer, "打开 Gateway 来源设置")).toBeDefined();
  } finally { await act(async () => renderer.unmount()); }
});

test("改名只提交原连接修订；成功不补读目录，配置来源不出现手工编辑", async () => {
  observe();
  const writes: unknown[] = [], reads: string[] = [];
  installGatewayFetch(({ path, method, init }) => {
    reads.push(path);
    if (path === "/api/gateway/remote-gateways/rgw_manual" && method === "PATCH") {
      writes.push(JSON.parse(String(init?.body)));
      return apiSuccessResponse({ ...directory, sequence: 2, revision: 2, items: [{ ...directory.items[0], name: "修改后", configuration_revision: "draft-2" }, directory.items[1]] });
    }
    return sshList(path);
  });
  const renderer = await render();
  try {
    await act(async () => { button(renderer, "编辑连接").props.onClick(); await flush(); });
    const input = renderer.root.findByType("form").findAllByType("input")[0];
    await act(async () => { input.props.onChange({ target: { value: "修改后" } }); });
    await act(async () => { renderer.root.findByType("form").props.onSubmit({ preventDefault() {} }); await flush(); });
    expect(writes).toEqual([{ name: "修改后", expected_revision: "draft-1" }]);
    expect(reads).not.toContain("/api/gateway/management/gateways");
    expect(renderer.root.findAllByType("form")).toHaveLength(0);
    await act(async () => { renderer.root.findAllByType("button").find(item => item.props['aria-pressed'] === false)!.props.onClick(); });
    expect(button(renderer, "编辑连接")).toBeUndefined();
    expect(button(renderer, "打开 Gateway 来源设置")).toBeDefined();
  } finally { await act(async () => renderer.unmount()); }
});

test("已提交参数与界面刷新失败分开；目录推送不抹掉提示也不恢复旧草稿", async () => {
  const stream = observe();
  installGatewayFetch(({ path, method }) => path === "/api/gateway/remote-gateways/rgw_manual" && method === "PATCH"
    ? apiSuccessResponse({ ...directory, sequence: 2, revision: 2, items: [{ ...directory.items[0], remote_gateway_port: 9914, configuration_revision: "draft-2" }] }) : sshList(path));
  const renderer = await render(async () => { throw new Error("工作区目录读取失败"); });
  try {
    await act(async () => { button(renderer, "编辑连接").props.onClick(); await flush(); });
    const port = renderer.root.findAllByType("input").find(item => item.props.value === "9014")!;
    await act(async () => { port.props.onChange({ target: { value: "9914" } }); });
    await act(async () => { renderer.root.findByType("form").props.onSubmit({ preventDefault() {} }); await flush(); });
    expect(renderer.root.findAllByType("form")).toHaveLength(0);
    expect(renderer.root.findByProps({ role: "alert" }).children.join("")).toContain("已连接，但界面同步失败");
    await act(async () => { stream.publish({ ...directory, sequence: 3, revision: 3 }); });
    expect(renderer.root.findByProps({ role: "alert" }).children.join("")).toContain("工作区目录读取失败");
    await act(async () => { stream.publish({ ...directory, revision: 1, items: [] }); });
    expect(button(renderer, "编辑连接")).toBeDefined();
  } finally { await act(async () => renderer.unmount()); }
  expect(stream.watcher.mock.calls[0][2].aborted).toBe(true);
});

test("目录订阅失败明确展示，不能伪装成空连接成功状态", async () => {
  const watcher = spyOn(gatewayApi, "watchGatewayManagementTargets").mockRejectedValue(new Error("目录不可读"));
  restores.push(() => watcher.mockRestore());
  const renderer = await render();
  try {
    expect(renderer.root.findByProps({ role: "alert" }).children.join("")).toBe("目录不可读");
    expect(JSON.stringify(renderer.toJSON())).not.toContain("暂无远程 Gateway 连接");
  } finally { await act(async () => renderer.unmount()); }
});
