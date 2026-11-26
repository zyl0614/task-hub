"""
pywebview 桌面窗口：弹原生窗口，内嵌 H5 浅色页面，通过桥接 API 读写 bug 数据。
支持：生成任务 MD、驱动本机 Claude CLI 只读分析（后台线程，实时进度）。
用法：python desktop.py
"""
import json
import os
import subprocess
import threading
from datetime import datetime
import webview

ROOT = os.path.dirname(os.path.abspath(__file__))
OUTPUT = os.path.join(ROOT, "output")
CLASSIFIED = os.path.join(OUTPUT, "classified-bugs.json")
SELECTED = os.path.join(OUTPUT, "selected.json")
HTML = os.path.join(ROOT, "public", "index.html")
CREATE_NO_WINDOW = 0x08000000  # 无控制台启动时子进程不再弹黑框
HUB_CONFIG = os.path.join(os.path.dirname(os.path.dirname(ROOT)), "config.json")


def hub_config():
    """读取任务台根配置；文件不存在时返回空字典。"""
    try:
        with open(HUB_CONFIG, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def hub_zentao_cfg():
    """读取任务系统里的禅道交接配置，避免两处写死路径。"""
    return hub_config().get("zentao") or {}


def bring_task_hub_front():
    """把任务台窗口置前；未运行则返回 False，不影响交接写入。"""
    try:
        import ctypes
        u = ctypes.windll.user32
        h = u.FindWindowW(None, "开发任务管理台")
        if not h:
            return False
        if u.IsIconic(h):
            u.ShowWindow(h, 9)   # SW_RESTORE
        else:
            u.ShowWindow(h, 5)   # SW_SHOW
        u.BringWindowToTop(h)
        u.SetForegroundWindow(h)
        return True
    except Exception:
        return False

# Claude CLI 可执行文件（走 npm 全局安装的真实 exe，避开 PATH 问题）
CLAUDE_EXE = os.environ.get("CLAUDE_EXE") or os.path.join(
    os.environ.get("APPDATA", os.path.join(os.path.expanduser("~"), "AppData", "Roaming")),
    "npm", "node_modules", "@anthropic-ai", "claude-code", "bin", "claude.exe",
)
REPO = str(hub_config().get("repo") or os.environ.get("TASK_HUB_REPO") or "")

# 常用搜索目录：从任务台配置读取，避免写死本机目录。
QUICK_DIRS = [("代码根目录", REPO)] if REPO else []

# 分析任务状态（后台线程写入，H5 轮询读取）
ANALYSIS = {
    "status": "idle",
    "md": "",
    "result": "",
    "error": "",
    "bug": "",
    "progress": [],
    "session_id": "",
    "code_dir": "",
    "chat": [],
    "result_path": "",
    "chat_running": False,
}

# 子进程句柄和中断标记（不暴露给 JS）
PROCS = {"analysis": None, "chat": None}
INTERRUPTED = {"analysis": False, "chat": False}

# 禅道重新拉取状态
REFRESH = {"running": False, "ok": False, "progress": [], "error": ""}

# 禅道截图目录：作为 Claude 的额外可访问目录
IMAGES_DIR = os.path.join(OUTPUT, "images")


def image_access_args():
    """截图目录存在时，生成 --add-dir 参数，让 Claude 能 Read 目录外截图。"""
    return ["--add-dir", IMAGES_DIR] if os.path.isdir(IMAGES_DIR) else []


def read_json(path, default):
    """读 JSON，失败返回默认值。"""
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def extract_session_id(ev):
    """从 Claude stream-json 事件里尽量取出 session_id。"""
    if not isinstance(ev, dict):
        return ""
    for key in ("session_id", "sessionId", "sessionID"):
        if ev.get(key):
            return str(ev[key])
    msg = ev.get("message")
    if isinstance(msg, dict):
        for key in ("session_id", "sessionId", "sessionID"):
            if msg.get(key):
                return str(msg[key])
    return ""


class Api:
    """暴露给 H5 页面的桥接接口。"""

    def get_bugs(self):
        """返回分类后的 bug 列表。"""
        bugs = read_json(CLASSIFIED, None)
        if not isinstance(bugs, list):
            return {"error": "没有数据，请先运行 npm run run"}
        return bugs

    def refresh_bugs(self):
        """后台重新登录、抓取、补详情、分类出报告。"""
        if REFRESH["running"]:
            return {"ok": False, "error": "正在重新拉取中"}
        if ANALYSIS.get("status") == "running" or ANALYSIS.get("chat_running"):
            return {"ok": False, "error": "分析进行中，请等它完成或先中断"}
        REFRESH.update(
            running=True,
            ok=False,
            progress=["▸ 开始重新拉取禅道 Bug"],
            error="",
        )
        threading.Thread(target=self._run_refresh, daemon=True).start()
        return {"ok": True}

    def _run_refresh(self):
        try:
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.Popen(
                ["npm.cmd", "run", "refresh"],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                shell=False,
                creationflags=CREATE_NO_WINDOW,
            )
            for raw in proc.stdout:
                line = raw.rstrip()
                if line:
                    REFRESH["progress"].append(line)
                    if len(REFRESH["progress"]) > 200:
                        REFRESH["progress"] = REFRESH["progress"][-200:]
            returncode = proc.wait()
            REFRESH["ok"] = returncode == 0
            if returncode != 0:
                REFRESH["error"] = "刷新失败，退出码 " + str(returncode)
                REFRESH["progress"].append("▸ 刷新失败")
            else:
                REFRESH["progress"].append("▸ 刷新完成")
        except Exception as e:
            REFRESH["ok"] = False
            REFRESH["error"] = str(e)
            REFRESH["progress"].append("▸ 刷新出错：" + str(e))
        finally:
            REFRESH["running"] = False

    def get_refresh(self):
        """H5 轮询刷新进度。"""
        return {
            "running": REFRESH["running"],
            "ok": REFRESH["ok"],
            "progress": REFRESH["progress"][:],
            "error": REFRESH["error"],
        }

    def get_selected(self):
        """返回已保存的选中编号，用于回填。"""
        chosen = read_json(SELECTED, [])
        return [b["id"] for b in chosen if isinstance(b, dict) and "id" in b]

    def save_selection(self, ids):
        """保存勾选的 bug 到 selected.json。"""
        if not isinstance(ids, list):
            return {"ok": False, "error": "ids 必须是数组"}
        all_bugs = read_json(CLASSIFIED, [])
        chosen = [b for b in all_bugs if b.get("id") in ids]
        os.makedirs(OUTPUT, exist_ok=True)
        with open(SELECTED, "w", encoding="utf-8") as f:
            json.dump(chosen, f, ensure_ascii=False, indent=2)
        return {"ok": True, "count": len(chosen)}

    def send_to_task_hub(self, bug_id):
        """把当前选中的单条 Bug 写入交接文件，由任务系统预填新建任务表单。"""
        try:
            all_bugs = read_json(CLASSIFIED, [])
            bug = next((b for b in all_bugs if str(b.get("id")) == str(bug_id)), None)
            if not bug:
                return {"ok": False, "error": "找不到 Bug " + str(bug_id)}
            cfg = hub_zentao_cfg()
            base = str(cfg.get("base_url") or os.environ.get("ZENTAO_BASE_URL") or "").rstrip("/")
            handoff = str(cfg.get("handoff") or os.path.join(os.path.dirname(HUB_CONFIG), "handoff", "from_chandao.json"))
            link = str(bug.get("link") or "")
            full_link = link if link.startswith("http") else (base + "/" + link.lstrip("/") if link else "")

            title = "【禅道#" + str(bug_id) + "】" + str(bug.get("title") or "")
            cls = bug.get("classification") or {}
            pri = bug.get("priority") or {}
            lines = [
                "## 原始 Bug",
                "- 编号：" + str(bug_id),
                "- 标题：" + str(bug.get("title") or ""),
                "- 模块：" + str(bug.get("module") or ""),
                "- 优先级：" + str(bug.get("pri") or ""),
                "- 禅道状态：" + str(bug.get("status") or ""),
                "- 链接：" + full_link,
                "",
                "## 重现步骤 / 结果 / 期望",
                str(bug.get("steps") or "（禅道未填写）"),
                "",
                "## AI 分析结论",
                "- 分类：" + str(cls.get("category") or "未分类"),
                "- 判断：" + str(cls.get("verdict") or "unknown"),
            ]
            reasons = cls.get("reasons") or []
            for reason in reasons:
                lines.append("- 依据：" + str(reason))
            lines.append("- 建议：" + str(cls.get("suggestion") or "（无）"))
            lines.extend([
                "",
                "## 优先级评估",
                "- 等级：" + str(pri.get("level") or "未评估"),
                "- 分数：" + str(pri.get("score") or ""),
                "- 理由：" + str(pri.get("reason") or "（无）"),
            ])

            image_paths = []
            for img in bug.get("images") or []:
                p = str((img or {}).get("path") or "")
                if p and os.path.isfile(p):
                    image_paths.append(p)

            payload = {
                "token": datetime.now().isoformat(),
                "source": "zentao",
                "bug_id": str(bug_id),
                "bug_title": str(bug.get("title") or ""),
                "bug_link": full_link,
                "bug_priority": str(bug.get("pri") or ""),
                "zentao_status": str(bug.get("status") or ""),
                "title": title[:180],
                "description": "\n".join(lines),
                "code_dirs": [REPO],
                "image_paths": image_paths,
            }
            os.makedirs(os.path.dirname(handoff), exist_ok=True)
            with open(handoff, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            fronted = bring_task_hub_front()
            return {"ok": True, "bug_id": str(bug_id),
                    "images": len(image_paths), "fronted": fronted}
        except Exception as e:
            return {"ok": False, "error": "写入任务系统交接失败：" + str(e)}

    def generate_md(self, ids):
        """为勾选的 bug 生成任务书 MD，返回路径列表和所在目录。"""
        try:
            import task_md
            paths = task_md.generate(ids)
            return {
                "ok": bool(paths),
                "paths": paths,
                "count": len(paths),
                "folder": OUTPUT,
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _latest_md(self):
        """返回 output 目录里最新的一份任务书 MD。"""
        if not os.path.isdir(OUTPUT):
            return None
        files = [
            os.path.join(OUTPUT, f)
            for f in os.listdir(OUTPUT)
            if f.startswith("task_") and f.lower().endswith(".md")
        ]
        if not files:
            return None
        return max(files, key=os.path.getmtime)

    def get_latest_md(self):
        """给 H5 启动时显示最新任务书路径用。"""
        path = self._latest_md()
        if not path:
            return {"ok": False, "error": "还没有任务书"}
        return {"ok": True, "path": path, "folder": OUTPUT}

    def open_latest_md(self):
        """没有 currentMd 时，直接打开最新一份任务书。"""
        path = self._latest_md()
        if not path:
            return {"ok": False, "error": "还没有任务书"}
        result = self.open_file(path)
        result["path"] = path
        return result

    def open_file(self, path):
        """MD 是纯文本，直接用记事本打开；系统关联作为兜底。"""
        try:
            path = os.path.abspath(path) if path else ""
            if not path or not os.path.exists(path):
                return {"ok": False, "error": "文件不存在：" + str(path)}
            try:
                subprocess.Popen(["notepad.exe", path], shell=False)
                return {"ok": True, "path": path, "openedWith": "notepad"}
            except Exception:
                try:
                    os.startfile(path)
                    return {"ok": True, "path": path, "openedWith": "default"}
                except Exception as e:
                    return {"ok": False, "error": "记事本和系统关联都打不开：" + str(e)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def open_folder(self, path=None):
        """打开任务书所在目录。"""
        target = path or OUTPUT
        try:
            if not os.path.isdir(target):
                return {"ok": False, "error": "目录不存在：" + str(target)}
            try:
                os.startfile(target)
            except Exception:
                subprocess.Popen(["explorer.exe", target], shell=False)
            return {"ok": True, "path": target}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def _write_result_md(self):
        """把当前分析结果和完整对话写成 MD，返回路径。"""
        os.makedirs(OUTPUT, exist_ok=True)
        bug = ANALYSIS.get("bug") or "unknown"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = ANALYSIS.get("result_path") or os.path.join(OUTPUT, f"result_{bug}_{stamp}.md")

        lines = [
            "# Claude 分析结果",
            "",
            f"- Bug：#{bug}",
            f"- 任务书：{ANALYSIS.get('md') or '（无）'}",
            f"- 搜索目录：{ANALYSIS.get('code_dir') or '（无）'}",
            f"- session_id：{ANALYSIS.get('session_id') or '（未获取）'}",
            f"- 导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
            "## 分析结论",
            "",
            ANALYSIS.get("result") or "（无）",
            "",
            "## 对话记录",
            "",
        ]
        for i, msg in enumerate(ANALYSIS.get("chat", []), 1):
            role = "你" if msg.get("role") == "user" else "Claude"
            lines.extend([f"### {i}. {role}", "", msg.get("text", ""), ""])

        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        ANALYSIS["result_path"] = path
        return path

    def _latest_result(self):
        if not os.path.isdir(OUTPUT):
            return None
        files = [
            os.path.join(OUTPUT, f)
            for f in os.listdir(OUTPUT)
            if f.startswith("result_") and f.lower().endswith(".md")
        ]
        if not files:
            return None
        return max(files, key=os.path.getmtime)

    def get_latest_result(self):
        path = self._latest_result()
        if not path:
            return {"ok": False, "error": "还没有分析结果"}
        return {"ok": True, "path": path, "folder": OUTPUT}

    def open_latest_result(self):
        path = self._latest_result()
        if not path:
            return {"ok": False, "error": "还没有分析结果"}
        result = self.open_file(path)
        result["path"] = path
        return result

    def save_result(self):
        """手动导出当前分析结果。"""
        if not ANALYSIS.get("result") and not ANALYSIS.get("chat"):
            return {"ok": False, "error": "还没有分析结果"}
        try:
            path = self._write_result_md()
            return {"ok": True, "path": path, "folder": OUTPUT}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def open_claude_desktop(self):
        """调起 Claude 续聊；桌面版不可用时回退到新终端。"""
        session_id = ANALYSIS.get("session_id")
        if not session_id:
            return {"ok": False, "error": "当前分析没有可续的会话，请重新分析一次"}
        if not os.path.exists(CLAUDE_EXE):
            return {"ok": False, "error": "找不到 Claude CLI：" + CLAUDE_EXE}

        # 初次分析还没跑完时，session 尚未稳定，不能同时开外部会话
        if ANALYSIS.get("status") == "running":
            return {"ok": False, "error": "分析还在进行中，请等它完成或先点中断"}
        # 主窗口续聊还在跑：先移交，避免两个进程 resume 同一 session 冲突
        handoff = False
        if ANALYSIS.get("chat_running"):
            self.stop_analysis()
            handoff = True

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        cwd = ANALYSIS.get("code_dir") or REPO
        flags = subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP

        # --desktop 要求交互式控制台；必须用 CREATE_NEW_CONSOLE，否则会立即退出
        try:
            desktop = subprocess.Popen(
                [CLAUDE_EXE, "--desktop", "--resume", session_id] + image_access_args(),
                cwd=cwd,
                env=env,
                shell=False,
                creationflags=flags,
            )
            try:
                rc = desktop.wait(timeout=3)
            except subprocess.TimeoutExpired:
                return {
                    "ok": True,
                    "mode": "desktop",
                    "session": session_id,
                    "handoff": handoff,
                }
            if rc == 0:
                return {
                    "ok": True,
                    "mode": "desktop",
                    "session": session_id,
                    "handoff": handoff,
                }
        except Exception:
            pass

        # 桌面版不可用：直接新开一个 Claude Code 交互控制台，续上同一 session。
        # 不经过 cmd /k，避免 Windows 对带引号路径二次转义成非法命令。
        try:
            subprocess.Popen(
                [CLAUDE_EXE, "--resume", session_id] + image_access_args(),
                cwd=cwd,
                env=env,
                shell=False,
                creationflags=flags,
            )
            return {
                "ok": True,
                "mode": "terminal",
                "desktopFailed": True,
                "session": session_id,
                "handoff": handoff,
            }
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def get_repo(self):
        """返回默认分析目录和快捷目录列表（过滤掉不存在的）。"""
        quick = [{"name": n, "path": p} for n, p in QUICK_DIRS if os.path.isdir(p)]
        return {"default": REPO, "quick": quick}

    def pick_folder(self):
        """调原生文件夹选择框，返回用户选中的路径（取消返回空）。"""
        try:
            if not WINDOW:
                return {"ok": False, "error": "窗口未就绪"}
            result = WINDOW.create_file_dialog(
                webview.FOLDER_DIALOG,
                directory=REPO,
                allow_multiple=False,
            )
            if not result:
                return {"ok": True, "path": "", "cancelled": True}
            path = result[0] if isinstance(result, (list, tuple)) else str(result)
            return {"ok": True, "path": path}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def analyze(self, ids, folder=None):
        """启动 Claude 只读分析（后台线程），folder 限定搜索目录。"""
        if ANALYSIS["status"] == "running" or ANALYSIS.get("chat_running"):
            return {
                "ok": False,
                "error": "已有分析正在进行中",
                "alreadyRunning": True,
            }
        if not isinstance(ids, list) or not ids:
            return {"ok": False, "error": "请先勾选 bug"}

        # 校验目录
        code_dir = folder or REPO
        if not os.path.isdir(code_dir):
            return {"ok": False, "error": "目录不存在：" + code_dir}

        # 先生成任务书（带限定目录）
        import task_md
        paths = task_md.generate(ids, code_dir)
        if not paths:
            return {"ok": False, "error": "生成任务书失败"}

        # 多条 bug 只分析第一条（避免一次喂太多）
        md_path = paths[0]
        bug_id = ids[0]
        ANALYSIS.update(
            status="running",
            md=md_path,
            result="",
            error="",
            bug=bug_id,
            progress=[],
            session_id="",
            code_dir=code_dir,
            chat=[],
            result_path="",
            chat_running=False,
        )
        INTERRUPTED["analysis"] = False
        PROCS["analysis"] = None

        thread = threading.Thread(
            target=self._run_claude, args=(md_path, code_dir), daemon=True
        )
        thread.start()
        return {
            "ok": True,
            "bug": bug_id,
            "md": md_path,
            "folder": code_dir,
            "mdFolder": OUTPUT,
        }

    def _run_claude(self, md_path, code_dir):
        """后台线程：调用 Claude CLI 只读分析，实时把过程写到 ANALYSIS['progress']。"""
        try:
            if not os.path.exists(CLAUDE_EXE):
                raise FileNotFoundError("找不到 Claude CLI：" + CLAUDE_EXE)

            with open(md_path, "r", encoding="utf-8") as f:
                prompt = f.read()

            ANALYSIS["progress"] = ["▸ 搜索范围：" + code_dir]

            # -p 后面直接传 prompt 文本；参数列表方式不经 shell，中文和特殊字符安全
            cmd = [
                CLAUDE_EXE,
                "-p", prompt,
                "--output-format", "stream-json",
                "--verbose",
            ] + image_access_args()
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=code_dir,   # 只在用户选定的目录里工作，缩小搜索范围
                creationflags=CREATE_NO_WINDOW,
            )
            PROCS["analysis"] = proc

            final_result = [""]

            # 逐行解析 stream-json 事件：实时进度 + 最终方案
            def drain_stdout():
                for raw in proc.stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    etype = ev.get("type")
                    if etype == "system" and ev.get("subtype") == "init":
                        sid = extract_session_id(ev)
                        if sid:
                            ANALYSIS["session_id"] = sid
                        ANALYSIS["progress"].append("▸ 会话已建立，开始分析")
                    elif etype == "assistant":
                        msg = ev.get("message", {})
                        content = msg.get("content", []) if isinstance(msg, dict) else []
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            bt = block.get("type")
                            if bt == "tool_use":
                                name = block.get("name", "工具")
                                inp = block.get("input", {})
                                detail = ""
                                if isinstance(inp, dict):
                                    detail = inp.get("command") or inp.get("pattern") or inp.get("file_path") or ""
                                ANALYSIS["progress"].append("▸ 调用 " + name + (("：" + str(detail)[:100]) if detail else ""))
                            elif bt == "text" and block.get("text", "").strip():
                                ANALYSIS["progress"].append("▸ " + block["text"].strip()[:120])
                    elif etype == "result":
                        final_result[0] = ev.get("result", "") or ""

            # stderr 单独排走（证书警告等），避免管道写满互锁
            def drain_stderr():
                for raw in proc.stderr:
                    pass  # 忽略警告，不影响分析

            to = threading.Thread(target=drain_stdout, daemon=True)
            te = threading.Thread(target=drain_stderr, daemon=True)
            to.start(); te.start()

            returncode = proc.wait(timeout=1200)  # 大仓库定位慢，留足 20 分钟
            to.join(timeout=3); te.join(timeout=3)
            PROCS["analysis"] = None
            if INTERRUPTED.get("analysis"):
                return

            result = final_result[0]
            if not result.strip():
                result = "(Claude 没有返回内容)"
            if returncode != 0 and result.startswith("(Claude"):
                raise RuntimeError("Claude 退出码 " + str(returncode))

            ANALYSIS["result"] = result
            ANALYSIS["chat"] = [{"role": "assistant", "text": result}]
            try:
                ANALYSIS["result_path"] = self._write_result_md()
            except Exception:
                ANALYSIS["result_path"] = ""
            ANALYSIS["status"] = "done"
        except Exception as e:
            ANALYSIS["error"] = str(e)
            ANALYSIS["status"] = "error"

    def continue_chat(self, message):
        """在同一 session 上继续对话，默认仍是只读分析。"""
        if ANALYSIS.get("status") == "running":
            return {"ok": False, "error": "分析还在进行中，请等它完成"}
        if ANALYSIS.get("chat_running"):
            return {"ok": False, "error": "Claude 正在回复中"}
        session_id = ANALYSIS.get("session_id")
        if not session_id:
            return {"ok": False, "error": "当前分析没有可续的会话，请重新分析一次"}
        text = (message or "").strip()
        if not text:
            return {"ok": False, "error": "请输入要继续追问的内容"}

        INTERRUPTED["chat"] = False
        PROCS["chat"] = None
        ANALYSIS["chat"].append({"role": "user", "text": text})
        ANALYSIS["progress"].append("▸ 你：" + text[:120])
        ANALYSIS["chat_running"] = True
        threading.Thread(target=self._run_continue, args=(text,), daemon=True).start()
        return {"ok": True}

    def _run_continue(self, message):
        """后台线程：用 --resume 续聊，流式解析后追加到对话记录。"""
        try:
            if not os.path.exists(CLAUDE_EXE):
                raise FileNotFoundError("找不到 Claude CLI：" + CLAUDE_EXE)

            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            cmd = [
                CLAUDE_EXE,
                "-p", message,
                "--resume", ANALYSIS["session_id"],
                "--output-format", "stream-json",
                "--verbose",
            ] + image_access_args()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=ANALYSIS.get("code_dir") or REPO,
                creationflags=CREATE_NO_WINDOW,
            )
            PROCS["chat"] = proc

            final_result = [""]

            def drain_stdout():
                for raw in proc.stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    etype = ev.get("type")
                    if etype == "system" and ev.get("subtype") == "init":
                        sid = extract_session_id(ev)
                        if sid:
                            ANALYSIS["session_id"] = sid
                    elif etype == "assistant":
                        msg = ev.get("message", {})
                        content = msg.get("content", []) if isinstance(msg, dict) else []
                        for block in content:
                            if isinstance(block, dict) and block.get("type") == "text":
                                if block.get("text", "").strip():
                                    final_result[0] += block["text"]
                    elif etype == "result":
                        final_result[0] = ev.get("result", "") or final_result[0]

            def drain_stderr():
                for raw in proc.stderr:
                    pass

            to = threading.Thread(target=drain_stdout, daemon=True)
            te = threading.Thread(target=drain_stderr, daemon=True)
            to.start(); te.start()
            returncode = proc.wait(timeout=1200)
            to.join(timeout=3); te.join(timeout=3)
            PROCS["chat"] = None
            if INTERRUPTED.get("chat"):
                return

            answer = final_result[0].strip() or "(Claude 没有返回内容)"
            if returncode != 0 and answer.startswith("(Claude"):
                raise RuntimeError("Claude 退出码 " + str(returncode))

            ANALYSIS["chat"].append({"role": "assistant", "text": answer})
            ANALYSIS["result"] = answer
            ANALYSIS["progress"].append("▸ 续聊完成")
            ANALYSIS["result_path"] = self._write_result_md()
        except Exception as e:
            ANALYSIS["chat"].append({"role": "assistant", "text": "续聊失败：" + str(e)})
            ANALYSIS["error"] = str(e)
        finally:
            ANALYSIS["chat_running"] = False

    def stop_analysis(self):
        """中断正在运行的分析或续聊。"""
        was_analysis = ANALYSIS.get("status") == "running"
        was_chat = ANALYSIS.get("chat_running", False)
        stopped = []

        for key in ("analysis", "chat"):
            proc = PROCS.get(key)
            if proc is not None and proc.poll() is None:
                INTERRUPTED[key] = True
                try:
                    proc.terminate()
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                stopped.append(key)

        if not stopped and not (was_analysis or was_chat):
            return {"ok": False, "error": "当前没有正在运行的任务"}

        if was_analysis:
            ANALYSIS["progress"].append("▸ 已中断分析")
            ANALYSIS["status"] = "error"
            ANALYSIS["error"] = "已中断分析"
        if was_chat:
            ANALYSIS["progress"].append("▸ 已中断续聊")
            ANALYSIS["chat"].append({"role": "assistant", "text": "已中断续聊"})
            ANALYSIS["chat_running"] = False

        return {"ok": True, "stopped": stopped}

    def get_analysis(self):
        """H5 轮询分析结果。"""
        return {
            "status": ANALYSIS.get("status"),
            "bug": ANALYSIS.get("bug"),
            "md": ANALYSIS.get("md"),
            "result": ANALYSIS.get("result"),
            "error": ANALYSIS.get("error"),
            "progress": ANALYSIS.get("progress", [])[:],
            "session_id": ANALYSIS.get("session_id"),
            "code_dir": ANALYSIS.get("code_dir"),
            "chat": [dict(m) for m in ANALYSIS.get("chat", [])],
            "result_path": ANALYSIS.get("result_path"),
            "chat_running": ANALYSIS.get("chat_running", False),
        }

    def reset_analysis(self):
        """重置分析状态，便于下一次分析。"""
        ANALYSIS.update(
            status="idle", md="", result="", error="", bug="", progress=[],
            session_id="", code_dir="", chat=[], result_path="", chat_running=False,
        )
        return {"ok": True}


WINDOW = None  # 全局窗口引用，pick_folder 要用


def main():
    global WINDOW
    if not os.path.exists(CLASSIFIED):
        print("错误：没有数据，请先运行 npm run run 生成 classified-bugs.json")
        return

    api = Api()
    WINDOW = webview.create_window(
        "Bug 处理清单",
        "file:///" + HTML.replace("\\", "/"),
        js_api=api,
        width=1180,
        height=860,
        min_size=(900, 600),
        background_color="#F4F6FB",
    )
    webview.start(gui="edgechromium", debug=False)


if __name__ == "__main__":
    main()
