import { spawn } from 'node:child_process';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { setTimeout as delay } from 'node:timers/promises';
import { getSystemErrorName } from 'node:util';

export function processSupervisorPath(runtimeRoot) {
  return join(runtimeRoot, 'out/native/process-runtime', process.platform === 'win32' ? 'supervise.exe' : 'supervise');
}

async function collectStream(stream, limit) {
  const chunks = [];
  let size = 0;
  for await (const chunk of stream) {
    size += chunk.length;
    if (size > limit) throw new Error(`命令输出超出大小限制: limit=${limit}`);
    chunks.push(chunk);
  }
  return Buffer.concat(chunks, size).toString('utf8');
}

export async function spawnOwnedProcess(executable, command, {
  cwd, env, stdin = 'pipe', stdout = 'pipe', stderr = 'pipe', startupTimeout = 10_000, pty,
  requireProcessTree = false, allowWindowsBreakaway = false, extraPipes = false, windowsVerbatimArguments = false,
} = {}) {
  if (!command.length) throw new TypeError('受管进程命令不能为空');
  const ptyFlags = pty ? ['--pty', ...ptyDimensions(pty.cols, pty.rows).map(String)] : [];
  if (pty && (stdin !== 'pipe' || stdout !== 'pipe')) throw new TypeError('PTY 需要 stdin 和 stdout 管道');
  if (pty && extraPipes) throw new TypeError('PTY 不支持额外的协议管道');
  if (requireProcessTree && allowWindowsBreakaway) throw new TypeError('强隔离进程不可允许 Job 脱离');
  const isolationFlags = requireProcessTree ? ['--require-process-tree']
    : allowWindowsBreakaway ? ['--allow-breakaway'] : [];
  const controlFd = extraPipes ? 5 : 3;
  const extra = extraPipes ? ['pipe', 'pipe'] : [];
  const startedAt = performance.now();
  const process = spawn(executable, [String(controlFd), String(controlFd + 1), ...isolationFlags,
    ...(extraPipes ? ['--extra-pipes'] : []), ...ptyFlags, '--', ...command], {
    // 原样传递调用方已编码的 Windows 命令行时，监督器自身的路径仍需单独引用。
    ...(windowsVerbatimArguments && globalThis.process.platform === 'win32'
      ? { windowsVerbatimArguments: true, argv0: `"${executable}"` } : {}),
    cwd, env, detached: true, windowsHide: true, stdio: [stdin, stdout, stderr, ...extra, 'pipe', 'pipe'],
  });
  const owner = process.stdio[controlFd];
  let controlError;
  owner.on('error', error => {
    if (error.code !== 'EPIPE' && error.code !== 'ECONNRESET') controlError = error;
  });
  const closed = Promise.withResolvers();
  const streamsClosed = new Promise(resolve => process.once('close', resolve));
  process.once('error', error => closed.resolve({ error }));
  process.once('exit', (code, signal) => closed.resolve({ code, signal, controlError }));
  const receipt = createInterface({ input: process.stdio[controlFd + 1] });
  const receiptEnded = Promise.withResolvers();
  let reaped = false;
  receipt.on('line', line => { if (line === 'closed') reaped = true; });
  receipt.once('close', receiptEnded.resolve);
  receipt.once('error', receiptEnded.resolve);
  let deadline;
  try {
    const reply = await Promise.race([
      new Promise((resolve, reject) => {
        receipt.once('line', resolve);
        receipt.once('close', () => reject(new Error('原生运行时未交付进程身份')));
        receipt.once('error', reject);
      }),
      new Promise((_, reject) => {
        deadline = setTimeout(() => reject(new Error('原生进程启动回执超时')), startupTimeout);
      }),
    ]);
    const [status, value] = reply.split(' ');
    const number = Number(value);
    if (status === 'error' && Number.isSafeInteger(number)) {
      if (globalThis.process.platform === 'win32') {
        const code = number === 2 || number === 3 ? 'ENOENT' : undefined;
        throw Object.assign(new Error(`Windows 原生进程启动失败: ${code ? `${code}, ` : ''}winerror=${number}: ${command[0]}`),
          { code, winerror: number, path: command[0], creationSettled: true });
      }
      const code = getSystemErrorName(-number);
      const reason = requireProcessTree && ['ENOTSUP', 'EOPNOTSUPP'].includes(code)
        ? '当前目标不支持约束可脱离进程组的后代' : '原生进程启动失败';
      throw Object.assign(new Error(`${reason}: ${code}: ${command[0]}`),
        { code, path: command[0], creationSettled: true });
    }
    if (status !== 'ok' || !Number.isSafeInteger(number) || number <= 0) {
      throw new Error('原生运行时未交付进程身份');
    }
    const exited = Promise.all([closed.promise, receiptEnded.promise]).then(([outcome]) => {
      if (outcome.error || reaped) return outcome;
      return {
        error: new Error(`原生监督器未确认进程组退出: pid=${number}, supervisor_exit=${outcome.code ?? outcome.signal}`),
      };
    });
    return {
      pid: number, supervisorPid: process.pid, stdin: process.stdin, stdout: process.stdout, stderr: process.stderr,
      ...(extraPipes ? { protocolPipes: process.stdio.slice(3, 5) } : {}),
      exited, closed: Promise.all([exited, streamsClosed]).then(([outcome]) => outcome),
      terminate: () => owner.write('T'),
      kill: () => owner.write('K'),
      closeOwner: () => owner.destroy(),
      resize: pty && ((cols, rows) => {
        const [width, height] = ptyDimensions(cols, rows);
        const packet = Buffer.alloc(5);
        packet[0] = 0x52;
        packet.writeUInt16LE(width, 1);
        packet.writeUInt16LE(height, 3);
        owner.write(packet);
      }),
      async capture({ timeout, maxBuffer = 1024 * 1024 } = {}) {
        if (!process.stdout || !process.stderr) throw new Error('有界命令需要 stdout 和 stderr 管道');
        const timer = new AbortController();
        try {
          const complete = Promise.all([
            this.exited, collectStream(process.stdout, maxBuffer), collectStream(process.stderr, maxBuffer),
          ]);
          const result = timeout === undefined ? await complete : await Promise.race([
            complete, delay(Math.max(0, timeout + startedAt - performance.now()), null, { signal: timer.signal }),
          ]);
          if (!result) throw new Error(`命令超过执行期限: timeout_ms=${timeout}`);
          const [outcome, stdout, stderr] = result;
          if (outcome.error) throw outcome.error;
          if (outcome.code !== 0) {
            throw Object.assign(new Error(`命令失败: ${command[0]}, exit=${outcome.code ?? outcome.signal}`), {
              code: outcome.code, signal: outcome.signal, stdout, stderr,
            });
          }
          return { stdout, stderr };
        } catch (error) {
          owner.destroy();
          process.stdout.destroy();
          process.stderr.destroy();
          const cleanupTimer = new AbortController();
          try {
            const outcome = await Promise.race([this.exited, delay(5000, null, { signal: cleanupTimer.signal })]);
            const cleanupError = outcome ? outcome.error : new Error(`命令退出未确认: pid=${number}`);
            if (cleanupError && cleanupError !== error) {
              throw new AggregateError([error, cleanupError], '有界命令及其清理失败');
            }
          } finally {
            cleanupTimer.abort();
          }
          throw error;
        } finally {
          timer.abort();
          owner.destroy();
        }
      },
    };
  } catch (error) {
    owner.destroy();
    receipt.close();
    clearTimeout(deadline);
    const outcome = await Promise.race([
      closed.promise,
      new Promise(resolve => {
        deadline = setTimeout(() => resolve({ error: new Error('原生进程启动失败后的退出等待超时') }), startupTimeout);
      }),
    ]);
    if (outcome.error) {
      if (process.pid === undefined) {
        throw Object.assign(outcome.error, { creationSettled: true });
      }
      throw new AggregateError([error, outcome.error], '原生进程无法启动');
    }
    throw error;
  } finally {
    clearTimeout(deadline);
  }
}

function ptyDimensions(cols, rows) {
  if (![cols, rows].every(value => Number.isInteger(value) && value > 0 && value <= 32767)) {
    throw new RangeError('PTY 宽高必须为 1 至 32767 的整数');
  }
  return [cols, rows];
}
