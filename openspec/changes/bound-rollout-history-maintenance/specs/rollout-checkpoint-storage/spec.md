## ADDED Requirements

### Requirement: rollout 历史存储按到期待办维护

Workspace SHALL 以有界批次处理到期的 SessionThread。写入方 SHALL 在可能产生可回收数据的原写入边界登记，保留同一 Thread 的后续登记及未来过期时间。空闲维护 SHALL 无须遍历历史会话目录或打开无待办的 rollout 库。既有已物化历史 SHALL 通过一次性有界补登记进入相同回收链。回收前 MUST 沿原 owner 校验引用、版本及生命周期。

#### Scenario: 一个活跃 Thread 与大量冷会话

- **WHEN** 旧数据补登记已完成且只有一个 Thread 的待办到期
- **THEN** 维护只访问对应的 rollout，保留续聊和历史引用所需数据

#### Scenario: 空 Thread 与损坏的 rollout

- **WHEN** 目录含从未物化的 Thread，或到期 Thread 的权威文件缺失
- **THEN** 前者不打开历史库，后者报告故障并保留待办，同批其他 Thread 照常处理

#### Scenario: 清理期间产生了新的写入

- **WHEN** 清理读取了登记后，同一 Thread 有后续登记
- **THEN** 清理结果不能覆盖后续登记，重启后仍能继续处理

#### Scenario: 一个到期 Session 持有生命周期独占锁

- **WHEN** 同一批中一个 Session 正持有生命周期独占锁
- **THEN** 该项留待下轮重试，同批可取得共享锁的 Thread 照常回收

#### Scenario: 回收因暂停或批次上限延后

- **WHEN** 队列解除暂停，或本轮限量解除了旧请求的激活绑定
- **THEN** 维护保留后续待办，直至当前可回收数据处理完成

#### Scenario: 复制历史后进程在发布边界退出

- **WHEN** Fork 或工作区复制发布已物化的目标历史
- **THEN** 目录提交前已有持久待办。清理复用目标 Session 发布锁，目录已提交时接续清理，未发布目标的待办可结算，由原创建重试重新登记
