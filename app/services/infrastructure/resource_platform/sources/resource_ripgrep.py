"""文件 owner 的短命 rg 管道；不提供另一搜索服务或资源定位入口。"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Literal

from backyard_plugin_sdk.failures import bounded_failure_text
from backyard_process_runtime import process_supervisor_path, spawn_owned_process

from app.schemas.internal_v2.resource_navigation import ResourceNavigationRequest


class SearchStopped(Exception):
    def __init__(self, reason: Literal["work_budget", "raw_output_limit", "scan_limit"]) -> None:
        self.reason = reason


class RipgrepError(ValueError):
    """真实进程或协议故障，不能投影为正常部分结果。"""

    def __init__(self, message: str, *, reason: str = "native_search") -> None:
        super().__init__(message)
        self.reason = reason


class Ripgrep:
    def __init__(self, project_root: Path, deadline: float, check: Callable[[], None]) -> None:
        self.supervisor = process_supervisor_path(project_root)
        self.executable = project_root / "out/native/ripgrep" / ("rg.exe" if os.name == "nt" else "rg")
        self.deadline, self.check = deadline, check
        self.output_bytes = 0

    def checkpoint(self) -> None:
        self.check()
        if time.monotonic() >= self.deadline:
            raise SearchStopped("work_budget")

    def frames(self, arguments: list[str], *, cwd: Path, separator: bytes | None = b"\n",
               data: bytes | None = None) -> Iterator[bytes]:
        """两个有界管道读者避免 Windows 匿名管道 select 差异，关闭迭代即回收。"""
        self.checkpoint()
        try:
            process = spawn_owned_process(
                self.supervisor, [str(self.executable), "--no-config", *arguments], cwd=cwd,
                stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                startup_timeout=max(0, self.deadline - time.monotonic()),
            )
        except TimeoutError as error:
            raise SearchStopped("work_budget") from error
        except RuntimeError as error:
            raise RipgrepError(f"ripgrep 启动失败: {error}") from error
        stdout, stderr, stdin = process.stdout, process.stderr, process.stdin
        assert stdout is not None and stderr is not None
        stopped = threading.Event()
        chunks: queue.Queue[bytes | BaseException | None] = queue.Queue(maxsize=8)
        errors = bytearray()
        pipe_errors: list[OSError] = []
        stderr_overflow = threading.Event()

        def enqueue(value: bytes | BaseException | None) -> None:
            while not stopped.is_set():
                try:
                    chunks.put(value, timeout=0.02)
                    return
                except queue.Full:
                    continue

        def read_stdout() -> None:
            try:
                while not stopped.is_set():
                    chunk = stdout.read1(65536)
                    if not chunk:
                        break
                    enqueue(chunk)
            except OSError as error:
                enqueue(error)
            finally:
                enqueue(None)

        def read_stderr() -> None:
            try:
                while chunk := stderr.read(4096):
                    if len(errors) + len(chunk) > 65536:
                        stderr_overflow.set()
                    errors.extend(chunk[:max(0, 65536 - len(errors))])
            except OSError as error:
                pipe_errors.append(error)
                enqueue(error)

        def write_stdin() -> None:
            assert stdin is not None and data is not None
            try:
                with stdin:
                    stdin.write(data)
            except BrokenPipeError:
                # 例如 --max-count 首次命中后正常退出；最终仍以进程退出及 stderr 为准。
                pass
            except OSError as error:
                pipe_errors.append(error)
                enqueue(error)

        readers = [threading.Thread(target=read_stdout, daemon=True), threading.Thread(target=read_stderr, daemon=True)]
        if data is not None:
            readers.append(threading.Thread(target=write_stdin, daemon=True))
        for reader in readers:
            reader.start()
        confirmed = False
        try:
            buffer = bytearray()
            while True:
                self.checkpoint()
                if stderr_overflow.is_set():
                    raise RipgrepError("ripgrep 错误输出超过 64KiB: " + bounded_failure_text(errors.decode("utf-8", errors="replace"), max_bytes=1024))
                try:
                    chunk = chunks.get(timeout=0.02)
                except queue.Empty:
                    continue
                if isinstance(chunk, BaseException):
                    raise chunk
                if chunk is None:
                    break
                self.output_bytes += len(chunk)
                if self.output_bytes > 20 * 1024 * 1024:
                    raise SearchStopped("raw_output_limit")
                if separator is None:
                    yield chunk
                    continue
                buffer.extend(chunk)
                while (index := buffer.find(separator)) >= 0:
                    if index > 1024 * 1024:
                        raise SearchStopped("raw_output_limit")
                    frame = bytes(buffer[:index])
                    del buffer[:index + len(separator)]
                    yield frame
                if len(buffer) > 1024 * 1024:
                    raise SearchStopped("raw_output_limit")
            if buffer:
                raise RipgrepError("ripgrep 返回不完整协议帧")
            # stdout EOF 不等于进程已退出，等待仍消费同一预算。
            while (returncode := process.poll()) is None:
                self.checkpoint()
                stopped.wait(0.01)
            confirmed = True
            for reader in readers:
                reader.join(timeout=max(0, min(1, self.deadline - time.monotonic())))
            if pipe_errors:
                raise pipe_errors[0]
            if stderr_overflow.is_set():
                raise RipgrepError("ripgrep 错误输出超过 64KiB: " + bounded_failure_text(errors.decode("utf-8", errors="replace"), max_bytes=1024))
            if returncode not in (0, 1) or errors:
                detail = bounded_failure_text(errors.decode("utf-8", errors="replace"), max_bytes=1024)
                if returncode == 2 and errors.startswith(b"rg: PCRE2: error compiling pattern"):
                    raise RipgrepError(f"ripgrep 正则编译失败: {detail}", reason="invalid_search_pattern")
                raise RipgrepError(f"ripgrep 执行失败: exit={returncode}, stderr={detail}")
        finally:
            stopped.set()
            end = time.monotonic() + 1
            if not confirmed:
                process.close_owner()
                try:
                    process.wait(timeout=max(0, end - time.monotonic()))
                except subprocess.TimeoutExpired as error:
                    raise RipgrepError("ripgrep 停止未确认") from error
            for reader in readers:
                reader.join(timeout=max(0, end - time.monotonic()))
            if any(reader.is_alive() for reader in readers):
                raise RipgrepError("ripgrep 管道释放未确认")
            stdout.close()
            stderr.close()
            if stdin is not None:
                stdin.close()

    def discover(self, root: Path, patterns: tuple[str, ...], excludes: tuple[str, ...],
                 ignore_mode: str) -> Iterator[Path]:
        arguments = ["--files", "--null", "--hidden", "--sort", "path", "--no-ignore-parent",
                     "--no-ignore-global", "--no-ignore-exclude", "--no-require-git"]
        if ignore_mode != "respect":
            arguments.append("--no-ignore")
        # 与原 **/pattern 一致；关闭 ignore 也不能恢复显式分区排除。
        # rg 的正向 -g 会覆盖 ignore 否定；respect 模式只原生剪枝排除项，
        # 正向模式交同一 owner 准入，避免恢复用户明确忽略的文件。
        # 正向规则是 OR；任一分支不能等价下推时，整组交给原 owner，不能丢掉该分支。
        if ignore_mode != "respect" and all(not any(char in pattern for char in "{[") for pattern in patterns):
            for pattern in patterns:
                arguments.extend(("--glob", "**/" + pattern.lstrip("/")))
        for pattern in excludes:
            arguments.extend(("--glob", "!" + pattern))
        arguments.extend(("--", "."))
        with closing(self.frames(arguments, cwd=root, separator=b"\0")) as frames:
            for frame in frames:
                yield root / os.fsdecode(frame)

    def search(self, files: list[Path | str], request: ResourceNavigationRequest, cwd: Path,
               *, data: bytes | None = None) -> Iterator[dict]:
        options = request.search_options
        mode = options.content_output if options is not None else "content"
        arguments = ["--threads", "2", "--no-ignore", "--hidden", "--encoding", "none"]
        # rg 的 --sort path 会强制单线程；文件命中模式由 owner 按候选顺序结算，允许原生并行。
        if mode != "files_with_matches":
            arguments.extend(("--sort", "path"))
        query = request.query
        if options is not None and options.whole_word:
            word = r"\w" if options.word_separators is None else r"[^\s" + re.escape(options.word_separators) + "]"
            query = f"(?<!{word})(?:{query if options.is_regex else re.escape(query)})(?!{word})"
        if options is not None and (options.is_regex or options.whole_word):
            arguments.extend(("--pcre2", "--multiline")) if options.is_multiline else arguments.append("--pcre2")
        else:
            arguments.append("--fixed-strings")
            if options is not None and options.is_multiline:
                arguments.append("--multiline")
        case_mode = options.case_mode if options is not None else "sensitive"
        capitals = re.sub(r"\\.", "", request.query) if options is not None and options.is_regex else request.query
        arguments.append("--ignore-case" if case_mode == "insensitive" or (case_mode == "smart" and capitals.lower() == capitals) else "--case-sensitive")
        # JSON end 同时携带原生计数与 binary_offset；-l/-c 的文本输出会丢掉后者。
        # 文件模式最多一个匹配，count只消费end的原生统计，不构造片段或Python计数器。
        arguments.extend(("--json", "--crlf"))
        if mode == "files_with_matches":
            arguments.extend(("--max-count", "1"))
        if mode == "content" and options is not None and options.context_lines:
            arguments.extend(("--context", str(options.context_lines)))
        arguments.extend(("--", query, *map(str, files)))
        with closing(self.frames(arguments, cwd=cwd, data=data)) as frames:
            yield from self._events(frames)

    @staticmethod
    def _events(frames: Iterator[bytes]) -> Iterator[dict]:
        for frame in frames:
            try:
                value = json.loads(frame)
            except (ValueError, UnicodeError) as error:
                raise RipgrepError("ripgrep 返回非法 JSON") from error
            if not isinstance(value, dict) or value.get("type") not in {"begin", "match", "context", "end", "summary"}:
                raise RipgrepError("ripgrep 返回未知事件")
            yield value
