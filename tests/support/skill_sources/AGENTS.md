# 目录用途

存放 Gateway、Workspace 和 Workbench 共用的 Skill 来源测试装具。

## 可修改内容

- `http_source.py` 的本地 HTTP 来源、条件获取观察及配置重载。
- `plugin_source.py` 的测试插件归档、绑定与来源发布观察。
- `model_replay.py` 的 Skill 工具调用回放和实际 Job 结果读取。

## 不可修改内容

- 不放产品 Skill 发现、发布或运行规则。
- 不在本目录保存制品或运行产物。

## 规范

- 隔离目录和端口由调用测试分配。以真实 Gateway／Workspace 响应核对配置、来源归属和请求 ID。
- 受控 HTTP 响应和模型回放只替代外部输入，插件安装和 Skill 访问走产品入口。
