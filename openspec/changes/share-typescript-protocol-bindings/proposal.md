## Why

Node SDK 与 Web 分别保存相同的 92 个 TypeScript 和 JavaScript 协议生成文件，Workbench 也通过 Web 私有路径引用协议。根目录与 Web 的 Protobuf 运行库锁定版本不同，直接合并生成目录会让浏览器额外打入一份运行库。

## What Changes

- 以 `proto/backyard/` 为唯一公开协议源，Buf 的 Protobuf-ES 和 ts-proto JSON 绑定各生成一次，归入仓库私有 ESM 包 `@backyard/protocol`。Python 生成与安装边界保持不变。
- 将产品、Node SDK、共享协议包和自有插件使用的 `@bufbuild/protobuf` 精确统一到 2.16.0。检查锁文件、真实解析和打包结果，防止同版本从不同路径重复装入。
- Web、Workbench、共享客户端和 Node SDK 从同一来源消费绑定，移除 Web 和 SDK 下的重复生成源码。Node SDK 继续随制品交付原公开协议子路径及类型，独立插件无需安装私有包。
- 同步开发监听、构建缓存、离线装配和协议检查。保留应用侧 JSON Schema、事件验证器以及公开字段、JSON 和二进制语义。

## Capabilities

### New Capabilities

- `shared-typescript-protocol`：规定公开协议的单次生成、运行库版本与模块去重、开发和发行消费及兼容性验收。

### Modified Capabilities

无。继续遵守独立 SDK、插件装配和应用协议校验合同。

## Impact

涉及 Buf 模板、协议生成及审计脚本、Bun workspace 与各独立锁、Node SDK 构建和插件装配、Web 与 Workbench 导入、Vite 和正式构建。私有包无需发布到 npm。保留现有 SDK 使用者的包名和协议入口，用户数据、网络格式和 Python 运行库版本不变。
