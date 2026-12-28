# 目录用途

存放用户明确提出的浏览器 Web UI 完整业务流程验收，覆盖页面初始化、交互和可量化性能行为。

## 职责树

```text
clients/web/
├── test_live_voice.py                    短句听写和实时委派，复用本机场景或显式录制、现场验证
│   ├── live_voice.mjs                    合成麦克风、编辑回填与挂断，真实通话另核播放轨道
│   └── voice_playback.mjs                全段本地播放识别，桌面合成候选和干扰词等权
├── test_cua_voice.py                     隔离 Xvfb、真实桌面 MCP 与同一通话的联合录放，复用 live_voice.mjs
│   └── cua_voice_inputs.py              核对隔离窗口、当前观察和嵌套工具引用
├── test_session_information.py           会话信息展示
│   └── session_information.mjs          对应真实浏览器操作
├── test_quick_access_catalog_targets.py  快速访问中的 Session、精确 child 与目录定位
│   └── quick_access_catalog_targets.mjs  产品 API 创建历史及目录，真实打开与过期命中验证
│       └── quick_access_pagination.mjs   原 Quick Input 的独立 cursor、续页及过期重查
└── test_session_physical_tree.py         会话树、工作区导航与物理删除
    └── session_physical_tree.mjs        对应真实浏览器操作
```

## 可修改内容

- Playwright 浏览器测试驱动
- Web UI E2E 所需的隔离数据准备与指标断言
- 与本目录测试直接相关的 fixture 和辅助函数

## 不可修改内容

- 产品前端与后端实现
- `asset/` 中的只读测试模板
- 项目根目录或其他 E2E 的运行数据
- 不以测试页面、伪造产品状态或替代 Gateway/后端冒充被验收的产品链路；模型 HTTP 响应允许显式真实调用、上游重放或手工 SSE，并注明替换边界。

## 规范

- 每个测试使用 `out/tests/e2e/clients/web/<测试文件名>/workspace/` 和 `artifacts/`
- 无模型请求的会话诊断场景只复制 `.bkyd/workspace-identity.json`；通用 `e2e_workspace_config_path` 会安装工作区配置。确需文件、Skill 或多媒体输入时，再显式复制对应 `template_items`，避免默认复制整个 `default_test_workspace` 和全部共享 Skill
- 只参与会话或导航行为的附加工作区使用空模板；确需文件内容时，通过 `template_items` 只复制断言依赖的条目，避免复制无关资源
- 性能测试必须输出机器可读 JSON，并在断言失败时保留截图
- `test_interactive_latency.py`／`interactive_latency.mjs` 验真实Gateway下32会话目录导航、两个空历史Session打开和128KiB普通文件打开；API至少20个暖样本，不自动重跑。500ms API p95、1500ms单次、1000/2000ms导航组合与2000ms可用UI为独立断言，矩阵300秒只防进程挂死。数据准备／启动单列，不减掉交互内部校验。小目录场景不代替128Turn深历史或Electron验收。
  两种显示语言使用各自隔离工作区与 Home，英文只从原语言 Quick Pick 切换并重载，不预写偏好。语言选择器、冷启动／重载单列，翻译外网请求必须为零；显式复用本批不可变产物时保留版本与主包指纹。
- 指标必须同时覆盖响应时间、数据传输量和页面节点规模，不能只依赖固定等待时间
- 浏览器必须连接本测试启动的隔离 Gateway，不得复用开发环境端口
- 使用 fork deadline watchdog 的 browser driver 在 POSIX 由 owner 设置 `start_new_session=True`；Windows 由外置 Python watchdog 校验 matrix runner 祖先并按进程树回收
- 纯 Web 是当前唯一实现的客户端 E2E；不得据此宣称 Electron、VS Code 或 React Native 已通过
- 缺少 Chromium 或真实服务时明确报告未满足前置条件，不得切换到替身
- 子 Thread 委派场景保留在 `tests/integration/clients/web/test_child_thread_panel.py`，不因模型模式或本次语义调整迁移，也不保留重复入口。
- 会话目录场景使用 `web_workbench_assets` 和真实 Gateway，保留目录操作 acceptance/commit、拖拽、跨工作区、真实模型历史与 fork 原期限；按完整 owner 核新编辑器，删除 Session 后核所有所属标签关闭，其他 Session 不受影响。

- 持久资源生命周期既有 owner 保留在 `tests/integration/clients/web/test_persistent_resource_lifecycle.py`，不保留旧扩展窗口测试入口。

- `test_quick_access_file_cache.py` 使用真实 Gateway、两个托管后端和原图片编辑器；只准备普通文件并通过实际外部文件改写触发更新。CDP记录实际条件头、网络200／304／206和正文传输量，不能以浏览器合成的fetch200或图片可见代替缓存证明。原watcher可能在建连后再验证，每次暖读都必须304及零正文；认证、错误owner、删除、原保存CAS及两个HTTP寻址载体继续按真实产品验证，不用响应替身或预写缓存。
  - POSIX撤销真实文件权限后核原延迟I/O的500及no-store、原图片撤下和错误可见，恢复权限后原Pane重新显示；删除及重建同样核失败与恢复。权限始终在finally恢复，不将原生I/O失败改称API授权403，不代替断连、认证切换、Webview或Electron验收。
  - 文本模型场景复用同一正式页面及 A/B 后端；真实键盘编辑和剪贴板证明分屏正文共享、选区独立、关闭一组保留 dirty、外部改写冲突及最后关闭后重读。原 FileService 可以在 PUT 前拒绝 modified-since，核精确冲突提示与两侧正文，不强造网络写入；只读历史／Diff 和 Electron 另行验收。

- Section 8 唯一 owner 保留在 `tests/integration/clients/web/conversation_lifecycle/`，不因模型模式迁移或复制；现有 E2E suite 不要求 Section 8 focus。

- `test_quick_access_file_coverage.py` 经正式 Workbench、真实 Gateway 和 A/B 后端验证未保存模型的负命中覆盖、小配额分支及原 cursor。通过原命令关闭上一轮干净预览，保留 dirty 正文；核磁盘未保存、实际请求排除集与后端 request_id 分发，不以 UI 不显示 B 代替零读取证明。搜索／设置观察复用 `tests/support/workbench/`，不使用网络或业务替身。
