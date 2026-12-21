## Why

新增本地工作区目前等待另一个 Python 进程冷启动，显式加入共享组又会打断原成员。工作区已有独立的容器、数据和异步生命周期，不必为了增减成员而复制或换代进程。

## What Changes

- 同一 Gateway、同一 Backyard Home 的本地托管工作区默认使用一个常驻 Backend；不再为普通新增启动独立进程。停止和移除只排空目标，重启整个进程仍需确认完整影响范围。
- Gateway 持久登记和发布路由，Backend 在线装配和关闭目标工作区；启动恢复复用同一工作区生命周期。
- Workspace 生命周期负责检查自身业务目录。Gateway 的停止与移除沿进程和成员合同结算，避免新挂载所需的业务目录写入预检阻塞排空。
- 工作区列表与普通健康观察仅返回登记和探测结果。Workspace 配置状态按明确目标读取，整组路由退役由当前进程 owner 确认和发布。
- 保留外部管理、远程投影和磁盘数据边界。独立 Backend 创建选项如保留，不生效。

## Capabilities

### Modified Capabilities

- `managed-backend-lifecycle` 区分成员增减与进程级换代，默认使用共享 owner，明确业务目录预检、健康观察、整组故障和停止准入的归属。
- `multi-workspace-backend-mounting`: 运行时注册表可受控增减，未就绪成员不接收业务。
- `harness-operations-management`: 移除反馈仅覆盖被移除工作区。

## Impact

涉及 Gateway 注册、恢复、生命周期和路由，Backend 运行时注册表与工作区关闭，工作台生命周期操作及定向验收。不迁移工作区业务存储，不引入外部服务。
