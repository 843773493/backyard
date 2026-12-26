# 目录用途

从 `proto/backyard/` 生成客户端与 Node SDK 共用的公开协议绑定。

# 可修改内容

包声明和导出。通过 `bun run gen:protocol` 更新 protobuf 和 json 子目录。

# 不可修改内容

不手改生成内容，不引入宿主、业务实现或平台 API。

# 规范

按需导入 `@backyard/protocol/protobuf/<域>/<版本>/<模块>` 或 `@backyard/protocol/json/<域>/<版本>/<模块>`。独立插件沿用 SDK 公开入口。运行库版本以本包的精确声明为准。
