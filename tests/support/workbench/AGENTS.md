# 目录用途

复用真实 Workbench 的设置操作、会话 Thread 导航、搜索网络观察和客户运行环境，供 Integration 和 E2E 使用。

# 可修改内容

原命令与设置编辑器输入、会话标签页资源栏中的 Thread 索引导航、Quick Input 的真实滚轮操作、真实请求及联邦回执断言；`realtime.mjs` 直接观察产品 WebSocket 的订阅、响应头和结构化 JSON 文本事件，不能把它们伪装为 HTTP 网络请求。

`service_plugin_controls.mjs` 供 Web 联调与打包验收复用实际工作台的插件菜单、详情和范围选择。

`metadata.py` 提供工作区初始化和 Gateway，`view_backend.py` 提供会话视图用的真实 Backend 和模型回放，`electron_package.py` 管理原生 Electron 产物及驱动进程。各用例的数据准备与场景断言留在测试文件。

`file_identity.py`、`recent_history.py`、`webview_cache.py`、`localization.py` 提供 Web 和 Electron 共用的文件身份、历史缓存、Webview 缓存及语言回放装具。两种宿主共用的结果断言与对应装具相邻。

`scenarios/` 保存两种宿主共同执行的页面步骤。各宿主继续持有自己的启动、重载和退出流程。

`file-preview.mjs` 通过当前 Thread 的预览槽定位原版 Monaco，并复用正常编辑操作。
`history-cache.mjs` 按完整 Thread 身份只读核对 IndexedDB 中的历史展示镜像。

# 不可修改内容

不放搜索故障替身、生产业务规则或测试用例，不直接写入工作台存储替代产品行为。

# 规范

局部 Workbench 源码 bundle 统一由 `build.mjs` 注入当前源码的产品编译常量。各用例保留自己的入口、转换、资源和输出路径。

搜索观察复用唯一 SSE 分帧器，校验实际 request_id、事件序号及终态；用户及工作区设置按配置 scope 选择原入口，共用编辑器输入与保存操作，保存后只读核对各自存储。浏览器操作使用调用方持有的页面；Python fixture 通过调用用例的 `TestRunContext` 持有并释放各自运行环境。
