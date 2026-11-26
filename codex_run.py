#!/usr/bin/env python3
"""codex_run.py — 用 WorkBuddy 驱动本机 Codex 执行任务。

封装 `codex exec` 的非交互入口：喂 prompt、解析 JSONL 事件流、
把过程实时打到 stderr、把最终回复打到 stdout。

常用：
    # 一次性任务，允许改文件
    python codex_run.py -C E:/proj -s workspace-write -p "把 build 报错修掉"

    # 只读咨询
    python codex_run.py -C E:/proj -s read-only -p "解释一下这个模块的调用链"

    # 接上一次会话继续
    python codex_run.py -C E:/proj --resume-last -p "接着刚才的，把测试也补上"

    # prompt 从 stdin 传入（长 prompt 推荐）
    echo "..." | python codex_run.py -C E:/proj -s workspace-write -
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time

# ---------------------------------------------------------------- 基础设施

def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def find_codex() -> str:
    """定位 codex 可执行文件。Windows 下 npm 版是 codex.CMD，CreateProcess 可直接跑。"""
    override = os.environ.get("CODEX_BIN")
    if override and os.path.exists(override):
        return override
    for name in ("codex", "codex.cmd", "codex.exe"):
        hit = shutil.which(name)
        if hit:
            return hit
    raise SystemExit(
        "找不到 codex 可执行文件。请确认已安装 Codex CLI，"
        "或设置环境变量 CODEX_BIN 指向可执行文件。"
    )


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def shorten(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f" …(+{len(text) - limit}字)"


# ---------------------------------------------------------------- 事件渲染

class EventRenderer:
    """把 codex 的 JSONL 事件转成人能看懂的进度行，并收集最终回复。"""

    def __init__(self, quiet: bool = False, verbose: bool = False,
                 output_limit: int = 400) -> None:
        self.quiet = quiet
        self.verbose = verbose
        self.output_limit = output_limit
        self.last_message: str | None = None
        self.thread_id: str | None = None
        self.usage: dict = {}
        self.command_count = 0
        self.errors: list[str] = []
        self._started_items: set[str] = set()
        self._t0 = time.time()

    # -- 内部 --
    def _say(self, msg: str) -> None:
        if not self.quiet:
            log(msg)

    def feed(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # 非 JSON 行（极少见）原样透传，别丢信息
            if self.verbose:
                log(f"   {line}")
            return

        etype = event.get("type", "")
        item = event.get("item") or {}

        if etype == "thread.started":
            self.thread_id = event.get("thread_id")
            self._say(f"▸ 会话 {self.thread_id}")

        elif etype == "turn.started":
            self._say("▸ 开始处理")

        elif etype == "item.started":
            kind = item.get("type")
            if kind == "command_execution":
                self.command_count += 1
                self._say(f"▸ 执行命令 {self.command_count}: {shorten(item.get('command', ''), 160)}")
            elif kind == "reasoning":
                self._say("▸ 思考中…")

        elif etype == "item.completed":
            self._handle_completed(item)

        elif etype == "turn.completed":
            self.usage = event.get("usage") or {}
            self._say(f"▸ 完成，用时 {time.time() - self._t0:.1f}s")

        elif etype in ("turn.failed", "error"):
            err = event.get("error") or event.get("message") or event
            self.errors.append(str(err))
            log(f"✗ 出错：{shorten(str(err), 500)}")

    def _handle_completed(self, item: dict) -> None:
        kind = item.get("type")

        if kind == "agent_message":
            text = item.get("text") or ""
            if text.strip():
                self.last_message = text

        elif kind == "command_execution":
            code = item.get("exit_code")
            output = item.get("aggregated_output") or ""
            flag = "✓" if code == 0 else f"✗(exit {code})"
            if self.verbose:
                log(f"   {flag} 输出：{shorten(output, self.output_limit)}")
            elif code not in (0, None):
                log(f"   {flag} {shorten(output, self.output_limit)}")
            else:
                self._say(f"   {flag} 输出 {len(output)} 字符")

        elif kind == "file_change":
            path = item.get("path") or item.get("file") or ""
            change = item.get("change_type") or item.get("kind") or "修改"
            self._say(f"▸ {change} {path}")

        elif kind == "reasoning":
            if self.verbose:
                log(f"   推理：{shorten(item.get('text', ''), self.output_limit)}")

        elif kind == "mcp_tool_call":
            self._say(f"▸ 调用工具 {item.get('name') or item.get('tool') or '?'}")

        elif self.verbose:
            log(f"   [{kind}] {shorten(json.dumps(item, ensure_ascii=False), 300)}")

    def summary(self) -> str:
        parts = []
        if self.command_count:
            parts.append(f"{self.command_count} 条命令")
        if self.usage:
            tin = self.usage.get("input_tokens")
            tout = self.usage.get("output_tokens")
            bits = []
            if tin is not None:
                bits.append(f"入 {tin}")
            if tout is not None:
                bits.append(f"出 {tout}")
            if bits:
                parts.append("token " + "/".join(bits))
        return "，".join(parts)


# ---------------------------------------------------------------- 主流程

def build_command(args, codex: str) -> list[str]:
    # resume 子命令不支持 -s / -C，沙箱与目录沿用会话记录，这点必须区别对待
    if args.resume_last or args.session:
        cmd = [codex, "exec", "resume"]
        if args.session:
            cmd.append(args.session)
        else:
            cmd.append("--last")
        cmd.append("-")  # prompt 走 stdin
    else:
        cmd = [codex, "exec", "-"]
        if args.cwd:
            cmd += ["-C", args.cwd]
        if args.sandbox:
            cmd += ["-s", args.sandbox]

    if args.model:
        cmd += ["-m", args.model]
    if args.schema:
        cmd += ["--output-schema", args.schema]
    for extra_dir in args.add_dir or []:
        cmd += ["--add-dir", extra_dir]
    for image in args.image or []:
        cmd += ["-i", image]
    for cfg in args.config or []:
        cmd += ["-c", cfg]

    cmd.append("--skip-git-repo-check")
    cmd.append("--json")
    if args.ephemeral and not (args.resume_last or args.session):
        cmd.append("--ephemeral")
    if args.last_message:
        cmd += ["-o", args.last_message]
    return cmd


def read_prompt(args) -> str:
    if args.prompt and args.prompt != "-":
        return args.prompt
    # prompt 为空或显式 '-' → 读 stdin；stdin 是终端时报错，避免静默卡死
    if sys.stdin is None or sys.stdin.isatty():
        raise SystemExit(
            "没有提供 prompt，且 stdin 不是管道。请用 -p \"...\" 或通过管道传入。"
        )
    data = sys.stdin.read()
    if not data.strip():
        raise SystemExit("从 stdin 读到空 prompt，已中止。")
    return data


def main() -> int:
    parser = argparse.ArgumentParser(
        description="用本机 Codex 执行任务（封装 codex exec）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("-p", "--prompt", help="任务描述；用 '-' 或省略则从 stdin 读")
    parser.add_argument("-C", "--cwd", help="工作目录（codex 的工作根）")
    parser.add_argument(
        "-s", "--sandbox",
        choices=["read-only", "workspace-write", "danger-full-access"],
        default="workspace-write",
        help="沙箱策略，默认 workspace-write（resume 时忽略）",
    )
    parser.add_argument("-m", "--model", help="覆盖模型")
    parser.add_argument("--resume-last", action="store_true", help="续接当前目录最近的会话")
    parser.add_argument("--session", help="按 session id 续接指定会话")
    parser.add_argument("-o", "--last-message", help="把最终回复另存到文件")
    parser.add_argument("--schema", help="JSON Schema 文件，约束最终回复结构")
    parser.add_argument("--add-dir", action="append", help="额外可写目录（可重复）")
    parser.add_argument("--image", action="append", help="附带图片（可重复）")
    parser.add_argument("-c", "--config", action="append", help='配置覆盖，如 model_reasoning_effort="high"')
    parser.add_argument("--ephemeral", action="store_true", help="不落盘会话文件")
    parser.add_argument("--json-events", help="把原始 JSONL 事件另存到文件")
    parser.add_argument("--timeout", type=float, default=0, help="超时秒数，0 表示不限制")
    parser.add_argument("--quiet", action="store_true", help="不打印过程，只输出最终回复")
    parser.add_argument("--verbose", action="store_true", help="打印完整事件细节")
    parser.add_argument("--output-limit", type=int, default=400, help="命令输出截断长度")

    # 允许 `... -p -` 或结尾单独一个 `-` 表示"从 stdin 读 prompt"，与 codex 自身语义一致
    argv = [a for a in sys.argv[1:] if a != "-"]
    args = parser.parse_args(argv)
    if args.prompt == "-":
        args.prompt = None

    _utf8_stdio()
    prompt = read_prompt(args)
    codex = find_codex()
    cmd = build_command(args, codex)

    if args.verbose:
        log("$ " + " ".join(cmd))

    renderer = EventRenderer(
        quiet=args.quiet, verbose=args.verbose, output_limit=args.output_limit
    )

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=args.cwd if args.cwd and os.path.isdir(args.cwd) else None,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except FileNotFoundError:
        raise SystemExit(f"无法启动 codex：{cmd[0]}")

    # stderr 单独线程排走，否则管道写满会互锁
    stderr_lines: list[str] = []

    def drain_stderr() -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            raw = raw.rstrip("\n")
            stderr_lines.append(raw)
            if not raw.strip():
                continue
            # 已知无害告警：memories 写库缺表，过滤掉以免干扰判断
            if "codex_memories_write" in raw and "no such table: jobs" in raw:
                continue
            if "Reading additional input from stdin" in raw:
                continue
            if args.verbose or any(k in raw for k in ("ERROR", "error:", "WARN")):
                log(f"   [codex] {raw}")

    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
    stderr_thread.start()

    events_file = open(args.json_events, "w", encoding="utf-8") if args.json_events else None
    started = time.time()

    try:
        assert proc.stdin is not None
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass

        assert proc.stdout is not None
        for line in proc.stdout:
            if events_file:
                events_file.write(line)
            renderer.feed(line)
            if args.timeout and time.time() - started > args.timeout:
                proc.kill()
                log(f"✗ 超过 {args.timeout}s，已终止")
                break
    finally:
        if events_file:
            events_file.close()

    try:
        code = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = proc.wait()

    stderr_thread.join(timeout=2)

    # ---- 产出 ----
    message = renderer.last_message
    if message is None and args.last_message and os.path.exists(args.last_message):
        message = open(args.last_message, encoding="utf-8", errors="replace").read()

    if message:
        print(message, flush=True)

    tail = renderer.summary()
    if tail:
        log(f"▸ {tail}")

    if code != 0:
        log(f"✗ codex 退出码 {code}")
        if not message:
            bottom = [l for l in stderr_lines if l.strip()][-8:]
            if bottom:
                log("最后几行错误输出：")
                for line in bottom:
                    log(f"   {line}")
    return code


if __name__ == "__main__":
    sys.exit(main())
