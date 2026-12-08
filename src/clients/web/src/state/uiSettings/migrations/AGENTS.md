# 目录用途

保存浏览器 UI 偏好的有版本 IndexedDB 转换。当前用户明确授权 views v1 中 delivery_policy_default 的迁移；来源字段及值核对自 9bf39ca2c 的父提交。

# 可修改内容

本 owner 的版本化迁移及对应测试，复用 browserViewStore 的 versionchange 事务。

# 不可修改内容

不迁移 Gateway 配置、业务队列、草稿或历史，不在普通设置解析中双读旧字段。

# 规范

迁移文件按来源版本／格式到目标版本／格式命名，由原数据库 owner 显式调用。备份原值、转换和目标校验在同一事务完成；未知策略或冲突保留原件并报错，不猜测策略。v2 重开不重复迁移或备份。
