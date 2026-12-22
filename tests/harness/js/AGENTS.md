# 目录用途

存放 Bun/Node 测试运行上下文和客户端进程资源管理。

```text
js/
├── run-context.mjs       测试输出路径、结构化结果与登记资源的逆序释放
└── run-context.test.mjs  路径边界、释放顺序、错误归属及并发关闭
```

上下文管理释放顺序，具体资源的回调只关闭自己持有的句柄。停止接收资源登记与全部释放完成是两个阶段：关闭开始立即拒绝新增登记；并发关闭共同等待唯一在途清理，失败向所有等待方保留同一个聚合错误。清理结束后的重复关闭不重试回调，不重新报告上一轮错误。

`fromTestFile`与构造器先确定显式`projectRoot`（缺省为cwd），再以它解析相对测试文件；绝对文件路径保持原目标。随后统一校验`tests/`边界并推导正式产物根；每次测试运行按`BACKYARD_TEST_RUN_ID`与pytest-xdist worker分隔。继承`PYTEST_CURRENT_TEST`的子进程再按当前 pytest 节点写入`outputRoot/runs/<run-id>/nodes/<node-id>/artifacts/`；独立 JS 测试脚本写入`outputRoot/runs/<run-id>/artifacts/`，防止同一 worker 的多个用例互相覆盖。原生临时目录与 Vite 缓存使用`runtimeDir`：`outputRoot/runtime/<run-id>/`，继承 pytest 节点时再进入`node-<node-id>/`。工作区和`BACKYARD_HOME`仍位于固定的`outputRoot/`子目录。不能把调用者的cwd当成另一个项目根；测试ID仍用正斜杠，真实路径沿宿主path规则。

## 可修改内容

- ESM 运行上下文、产物 manifest、进程和浏览器资源生命周期。
- `realtime-socket.ts` 是进程内测试的显式 WS 装具，逻辑订阅交给各用例的 owner HTTP fake；不能用于声称真实 Gateway 或网络验收。
- `workbench-locale.ts` 为没有产品 bootstrap 的进程内测试显式初始化中文资源；独立打包的组件入口也须在业务模块前导入它，不改变生产启动顺序。

## 不可修改内容

- 不要放具体业务场景。

## 规范

- 使用 Bun 和 ESM；错误必须保留原始上下文并导致非零退出。
