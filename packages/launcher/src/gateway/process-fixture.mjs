import { once } from "node:events";

// Gateway 测试以真实监听器替代 Python，仍经过 Launcher 的启动和退出回执路径。
export function ownedProcessFixture(child) {
  const outcome = event => once(child, event).then(([code, signal]) => ({ code, signal }), error => ({ error }));
  return {
    pid: child.pid, stdin: child.stdin, stdout: child.stdout, stderr: child.stderr,
    exited: outcome("exit"), closed: outcome("close"),
    kill: () => child.kill("SIGKILL"),
  };
}
