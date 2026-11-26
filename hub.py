"""
任务管理系统主程序：pywebview 原生窗口 + H5 浅色页面 + Api 桥接。
- 派发 Codex：调用 codex-driver 的 codex_run.py，后台线程 + 进度轮询 + 中断。
- 审核：按设置调用 Codex CLI 或 Claude CLI 只读打分，输出 review.md。
- 手动方式：界面可复制提示词，用户自行粘到客户端。
运行：python hub.py
"""
import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse

import webview

import cards
import knowledge
import prompt_gen
import task_store as store

ROOT = os.path.dirname(os.path.abspath(__file__))
HTML = os.path.join(ROOT, "public", "index.html")
CONFIG = store.load_config()

# 单实例锁：重复双击时不再新开托盘，而是通知已运行的窗口显示
MUTEX_NAME = "Local\\TaskHub_SingleInstance"
SHOW_REQUEST = os.path.join(ROOT, ".show_request")
INSTANCE_MUTEX = None

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
CREATE_NO_WINDOW = 0x08000000  # 无控制台启动时子进程不能再弹新黑框
DETACHED_PROCESS = 0x00000008
HANDOFF_PATH = str((CONFIG.get("zentao") or {}).get(
    "handoff") or os.path.join(ROOT, "handoff", "from_chandao.json"))


def bring_self_front():
    """把任务台窗口置前（收到禅道交接时调用）。"""
    try:
        u = ctypes.windll.user32
        h = u.FindWindowW(None, "开发任务管理台")
        if not h:
            return
        if u.IsIconic(h):
            u.ShowWindow(h, 9)   # SW_RESTORE
        else:
            u.ShowWindow(h, 5)   # SW_SHOW
        u.BringWindowToTop(h)
        u.SetForegroundWindow(h)
    except Exception:
        pass


def image_dir(task_id):
    """任务图片固定放在任务档案袋下的 images 目录。"""
    return os.path.join(store.task_folder(task_id), "images")


def sync_task_images(meta):
    """扫描任务图片目录，把实际存在的图片名写回 meta；后放进去的图也能被派发时读到。"""
    folder = image_dir(meta["id"])
    if not os.path.isdir(folder):
        return []
    names = sorted(
        f for f in os.listdir(folder)
        if os.path.isfile(os.path.join(folder, f)) and os.path.splitext(f)[1].lower() in IMAGE_EXTS
    )
    store.update_task(meta["id"], images=names)
    return names

# 当前正在跑的任务状态；H5 轮询读取
import contextlib

# ===== G06 多任务队列：按任务隔离的运行时 =====
# 每个执行线程只服务一个任务，用线程本地记录它属于哪个任务；
# STATE/PROCS/INTERRUPTED 仍是字典式访问，但通过代理读写该任务的槽，
# 使原有执行/审核链路无需逐行改写即可并发运行。
_TLS = threading.local()
RUNS = {}          # task_id -> {"state":..., "procs":..., "interrupted":...}
RUNS_LOCK = threading.RLock()
QUEUE = []          # 等待执行的 task_id（FIFO，只存内存，不持久化）
QUEUE_ACTIONS = {}  # task_id -> dispatch / review，补位时决定启动哪种链路
QUEUE_LOCK = threading.RLock()
TERMINAL_STATUSES = (store.STATUS_PASSED, store.STATUS_REJECTED,
                     store.STATUS_FAILED, store.STATUS_SCOPE_BLOCKED,
                     store.STATUS_PLAN_REVIEW)


def new_run_slot(task_id):
    return {
        "state": {
            "task_id": task_id, "phase": "idle", "status": "idle",
            "progress": [], "error": "", "review_result": None,
        },
        "procs": {"codex": None, "review": None},
        "interrupted": {"codex": False, "review": False},
    }


def _active_slot():
    """当前线程绑定的任务槽；主线程或未绑定时回退到主任务槽，保持旧调用可用。"""
    task_id = getattr(_TLS, "task_id", "")
    with RUNS_LOCK:
        if task_id and task_id in RUNS:
            return RUNS[task_id]
        return RUNS.get("__main__") or RUNS.setdefault("__main__", new_run_slot(""))


@contextlib.contextmanager
def task_context(task_id):
    """把一段代码绑定到指定任务，退出时恢复原绑定。"""
    before = getattr(_TLS, "task_id", "")
    _TLS.task_id = task_id
    try:
        yield
    finally:
        _TLS.task_id = before


class _SlotProxy:
    def __init__(self, field):
        self._field = field

    def _data(self):
        return _active_slot()[self._field]

    def __getitem__(self, key):
        return self._data()[key]

    def __setitem__(self, key, value):
        self._data()[key] = value

    def get(self, key, default=None):
        return self._data().get(key, default)

    def update(self, *args, **kwargs):
        self._data().update(*args, **kwargs)


STATE = _SlotProxy("state")
PROCS = _SlotProxy("procs")
INTERRUPTED = _SlotProxy("interrupted")
WINDOW = None

# A7 任务完成通知：未读计数 + 最近 50 条，未读角标与托盘气泡共用
NOTIFY = {"unread": 0, "items": []}


def kill_proc_tree(pid):
    """结束进程及其全部子进程。claude/codex 可能 spawn 子进程，
    只 terminate 主进程会留孤儿（审核完成后挂着、任务台退出后继续跑的根源）。"""
    try:
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


def any_proc_alive(task_id=None):
    """是否有真实存活的子进程；传 task_id 只查该任务，不传则查全部运行任务。
    以进程对象为准做二次保护，防止中断后残留进程被当成空闲。"""
    with RUNS_LOCK:
        slots = ([RUNS[task_id]] if task_id in RUNS else []) if task_id else list(RUNS.values())
    for slot in slots:
        for key in ("codex", "review"):
            p = slot["procs"].get(key)
            if p is not None and p.poll() is None:
                return key
    return None


def running_count():
    with RUNS_LOCK:
        return len([t for t, s in RUNS.items()
                    if t != "__main__" and s["state"]["status"] == "running"])


def max_concurrency():
    try:
        n = int(CONFIG.get("max_concurrency", 3))
    except (TypeError, ValueError):
        n = 3
    return max(1, min(n, 8))


def _norm_cwd(path):
    return os.path.normcase(os.path.abspath(path or ""))


def queue_position(task_id):
    with QUEUE_LOCK:
        return QUEUE.index(task_id) + 1 if task_id in QUEUE else 0


def task_busy(task_id):
    """该任务是否正在执行/审核（只影响自身，不阻塞其它任务）。"""
    with RUNS_LOCK:
        slot = RUNS.get(task_id)
        return bool(slot and slot["state"]["status"] == "running")


def can_start(task_id, cwd):
    """准入判断：并发上限 + 同目录互斥。返回 (ok, 原因)。"""
    if running_count() >= max_concurrency():
        return False, "并行任务已达上限（" + str(max_concurrency()) + "），已排队"
    key = _norm_cwd(cwd)
    with RUNS_LOCK:
        for tid, slot in RUNS.items():
            if tid in ("__main__", task_id):
                continue
            if slot["state"]["status"] != "running":
                continue
            if _norm_cwd(slot["state"].get("cwd")) == key:
                return False, "同一代码目录已有任务在运行，已排队（避免改动互相覆盖）"
    return True, ""


def enqueue(task_id, reason, action="dispatch"):
    with QUEUE_LOCK:
        if task_id not in QUEUE:
            QUEUE.append(task_id)
        QUEUE_ACTIONS[task_id] = action
        pos = QUEUE.index(task_id) + 1
    return pos


def dequeue(task_id):
    with QUEUE_LOCK:
        if task_id in QUEUE:
            QUEUE.remove(task_id)
        QUEUE_ACTIONS.pop(task_id, None)


def log_progress(line):
    line = str(line).rstrip()
    if not line:
        return
    state = _active_slot()["state"]
    state["progress"].append(line)
    if len(state["progress"]) > 300:
        state["progress"] = state["progress"][-300:]


def audit_event(task_id, action, payload=None, actor="system"):
    """统一写入审计事件；审计异常留在进度中，不覆盖任务原始结果。"""
    try:
        return store.append_audit_event(task_id, action, payload or {}, actor)
    except Exception as e:
        log_progress("✗ 审计记录失败：" + str(e))
        return None


def push_notification(kind, meta, message):
    """A7：把任务终态推成一条通知。kind: passed / rejected / failed。
    同时更新未读计数（前端角标）和托盘气泡（窗口隐藏时也能看到）。"""
    if not CONFIG.get("notify_enabled", True):
        return
    token = str(meta.get("id")) + "-" + kind + "-" + str(int(time.time() * 1000))
    item = {
        "token": token,
        "task_id": meta.get("id", ""),
        "title": meta.get("title", ""),
        "kind": kind,
        "message": str(message),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    NOTIFY["items"].insert(0, item)
    if len(NOTIFY["items"]) > 50:
        NOTIFY["items"] = NOTIFY["items"][:50]
    NOTIFY["unread"] += 1
    icon = TRAY.get("icon")
    if icon is not None:
        try:
            icon.title = "开发任务管理台 · " + str(NOTIFY["unread"]) + " 条未读"
        except Exception:
            pass
        try:
            icon.notify(item["title"] + "：" + item["message"], "开发任务管理台")
        except Exception:
            pass
    log_progress("▸ 完成通知：" + item["title"] + " — " + item["message"])


def safe_dir(path):
    """把配置里的 E:/... 转成系统可用的绝对路径。"""
    return os.path.abspath(path) if path else ROOT


def svn_decode(data):
    """SVN 在 Windows 中文环境常输出 GBK，UTF-8 解码会乱码，逐个尝试容错。"""
    if isinstance(data, str):
        return data
    for enc in ("utf-8", "gbk", "cp936"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def svn_revision(cwd):
    """取工作副本当前 revision（纯数字），失败返回空串。"""
    try:
        r = subprocess.run(["svn", "info", "--show-item", "revision"], cwd=cwd,
                           capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
        return svn_decode(r.stdout).strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def svn_build_diff(cwd, base_revision=None):
    """生成审核用的改动材料：本地未提交改动 diff + 变更文件列表。
    用 svn diff（工作副本 vs 本地 BASE）抓 Codex 的改动——这是未提交的本地修改，
    不受仓库历史版本落后影响；基线 revision 另作记录，供追溯/回滚参考。"""
    parts = []
    parts.append("## 代码改动（svn diff，本地未提交改动）\n")
    if base_revision:
        parts.append("> 派发前 SVN 基线：r" + str(base_revision) + "\n")
    try:
        r = subprocess.run(["svn", "diff"], cwd=cwd, capture_output=True, timeout=60,
                           creationflags=CREATE_NO_WINDOW)
        diff = svn_decode(r.stdout)
        parts.append(diff if diff.strip() else "（无已跟踪文件的改动）")
    except Exception as e:
        parts.append("（获取 svn diff 失败：" + str(e) + "）")
    # svn status 只列受版本控制变更(M/A/D/R) + 未跟踪(?)，未跟踪的多为缓存文件，
    # 单独分组展示，让审核方区分哪些是本次可能改的代码文件
    try:
        r = subprocess.run(["svn", "status"], cwd=cwd, capture_output=True, timeout=60,
                           creationflags=CREATE_NO_WINDOW)
        lines = svn_decode(r.stdout).splitlines()
        tracked = [l for l in lines if l[:1].strip() in ("M", "A", "D", "R", "C")]
        untracked = [l for l in lines if l[:1] == "?"]
        parts.append("\n\n## 受版本控制的变更文件（M/A/D，本次改动重点）\n")
        parts.append("\n".join(tracked) if tracked else "（无）")
        parts.append("\n\n## 未跟踪文件（?，多为缓存/临时文件，仅供参考）\n")
        parts.append("\n".join(untracked[:50]) if untracked else "（无）")
        if len(untracked) > 50:
            parts.append("（还有 " + str(len(untracked)-50) + " 个未跟踪文件已省略）")
    except Exception as e:
        parts.append("\n（获取 svn status 失败：" + str(e) + "）")
    return "\n".join(parts)


def working_dir_for(task):
    """多个代码目录时取第一个存在的作为 codex 工作根。"""
    for d in task.get("code_dirs") or []:
        if d and os.path.isdir(d):
            return d
    return safe_dir(CONFIG.get("repo"))


def normalize_paths(values):
    """规范化目录清单并去重，避免斜杠、大小写和 .. 造成边界判断不一致。"""
    out, seen = [], set()
    for value in values or []:
        raw = str(value or "").strip()
        if not raw:
            continue
        path = os.path.abspath(os.path.normpath(raw))
        key = os.path.normcase(path)
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def _knowledge_candidates(exclude_id):
    """可作为参考的历史任务：仅「已完成」、未归档、且总结有实质内容。"""
    candidates = []
    for row in store.list_tasks():
        tid = str(row.get("id") or "")
        if not tid or tid == str(exclude_id or ""):
            continue
        if row.get("status") != store.STATUS_PASSED:
            continue
        meta = store.get_task(tid)
        if not meta:
            continue
        summary = store.read_text(meta.get("summary_path") or "").strip()
        if len(summary) < 40:
            continue
        candidates.append({
            "id": tid,
            "title": meta.get("title") or "",
            "description": meta.get("description") or "",
            "summary": summary,
        })
    return candidates


def refresh_knowledge_refs(task_id):
    """重算任务的历史参考并写进 meta；不自动改提示词正文。"""
    meta = store.get_task(task_id)
    if not meta:
        return []
    refs = knowledge.match_tasks(meta, _knowledge_candidates(task_id))
    store.update_task(task_id, knowledge_refs=refs, knowledge_inserted=False)
    audit_event(task_id, "knowledge_matched", {
        "count": len(refs), "refs": [r["id"] for r in refs]
    })
    return refs


# ---------- 第 3 步：代码目录经验卡 ----------
CARDS_DIR = os.path.join(ROOT, "knowledge", "cards")
CARD_JOBS = {}          # task_id -> "running"；抽取在后台线程跑，结果落在任务文件夹
CARD_JOBS_LOCK = threading.RLock()


def codex_sessions_dir():
    """Codex 客户端会话目录；同事机器路径不同时在 config.json 的 codex_sessions_dir 里改。"""
    value = str(CONFIG.get("codex_sessions_dir") or "").strip()
    return os.path.expandvars(os.path.expanduser(value)) if value else cards.default_sessions_dir()


def card_candidates_path(meta):
    return os.path.join(os.path.dirname(meta["prompt_path"]), "card-candidates.json")


def with_cards(meta, text):
    """生成提示词时按代码目录带上经验卡；没有命中的卡就去掉旧段。"""
    hits = cards.cards_for_dirs(CARDS_DIR, meta.get("code_dirs") or [])
    return cards.apply_block(text, cards.prompt_block(hits))


def sync_cards_prompt(task_id):
    """待派发任务在复制、打开客户端、派发前按最新经验卡刷新提示词；内容没变不写文件。"""
    meta = store.get_task(task_id)
    if not meta or meta.get("status") != store.STATUS_DRAFT or task_busy(task_id):
        return False
    old = store.read_text(meta.get("prompt_path") or "")
    if not old.strip():
        return False
    new = with_cards(meta, old)
    if new.rstrip() == old.rstrip():
        return False
    store.write_text(meta["prompt_path"], new)
    return True


def sync_all_draft_cards():
    """卡片增删后刷新所有待派发任务的提示词，详情页看到的就是最终发出去的内容。"""
    changed = 0
    for row in store.list_tasks():
        if row.get("status") == store.STATUS_DRAFT and sync_cards_prompt(str(row.get("id") or "")):
            changed += 1
    return changed


def card_dir_options(meta):
    existing = [c["name"] for c in cards.list_cards(CARDS_DIR)]
    return cards.dir_options(meta.get("code_dirs") or [], existing)


def run_claude_json(prompt, required_key, model="", timeout=180):
    """纯文本调用 Claude CLI（禁用全部工具），返回 (dict 或 None, 错误信息)。"""
    claude = resolve_executable(CONFIG.get("claude_exe"), "claude")
    if not claude or not os.path.exists(claude):
        return None, "找不到 Claude CLI：" + str(claude)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    last_err = ""
    for m in ([model, ""] if model else [""]):
        cmd = [claude, "-p", prompt, "--disallowedTools", POLISH_DENY_TOOLS]
        if m:
            cmd += ["--model", m]
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace",
                                  cwd=ROOT, env=env, timeout=timeout,
                                  creationflags=CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            last_err = "Claude 归纳超时（" + str(timeout) + " 秒）"
            continue
        except Exception as e:
            last_err = "Claude 调用失败：" + str(e)
            continue
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out:
            data = parse_json_loose(out, required_key)
            if data is not None:
                return data, ""
            last_err = "Claude 返回的不是合法 JSON"
            continue
        last_err = (proc.stderr or proc.stdout or "").strip()[:300] or "Claude 未返回内容"
    return None, last_err


def extract_cards_job(task_id):
    """后台抽取：定位会话 → 规则过滤 → Claude 归纳；Claude 不可用时退回到原句列表。"""
    try:
        meta = store.get_task(task_id)
        if not meta:
            return
        collected = cards.collect_messages(codex_sessions_dir(), task_id)
        options = card_dir_options(meta)
        messages = collected["messages"]
        result = {"status": "done", "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                  "sessions": [{"id": x["id"], "started_at": x["started_at"], "turns": x.get("turns", 0)}
                               for x in collected["sessions"]],
                  "message_count": len(messages), "dropped": collected["dropped"],
                  "mode": "", "error": "", "candidates": []}
        if not collected["sessions"]:
            result["error"] = "没有找到这个任务的客户端会话（按首条消息里的任务编号匹配，目录：" + codex_sessions_dir() + "）"
        elif not messages:
            result["error"] = "客户端会话里除了任务提示词，没有可整理的用户消息"
        else:
            prompt = cards.build_prompt(meta.get("title") or "", messages, options)
            data, err = run_claude_json(prompt, "items", str(CONFIG.get("cards_model") or "").strip(),
                                        int(CONFIG.get("cards_timeout_seconds", 180)))
            if data is not None:
                result["mode"] = "llm"
                result["candidates"] = cards.candidates_from_llm(data, messages, options)
            else:
                result["mode"] = "rules"
                result["error"] = "Claude 归纳失败，已改为列出原话，请自行改写后再勾选：" + err
                result["candidates"] = cards.candidates_from_rules(messages, options)
        store.write_json(card_candidates_path(meta), result)
        audit_event(task_id, "cards_extracted", {
            "sessions": len(result["sessions"]), "messages": len(messages),
            "candidates": len(result["candidates"]), "mode": result["mode"]})
    except Exception as e:
        meta = store.get_task(task_id)
        if meta:
            store.write_json(card_candidates_path(meta), {
                "status": "error", "error": "抽取失败：" + str(e), "candidates": [],
                "generated_at": time.strftime("%Y-%m-%d %H:%M:%S")})
    finally:
        with CARD_JOBS_LOCK:
            CARD_JOBS.pop(task_id, None)


def declared_write_dirs(task):
    """任务声明的可写目录；任务档案目录始终自动允许写入。"""
    dirs = normalize_paths(task.get("write_dirs") or task.get("code_dirs") or [])
    folder = os.path.abspath(os.path.normpath(store.task_folder(task["id"])))
    if os.path.normcase(folder) not in {os.path.normcase(d) for d in dirs}:
        dirs.append(folder)
    return dirs


def is_path_under(path, roots):
    path = os.path.normcase(os.path.abspath(path))
    for root in roots:
        root = os.path.normcase(os.path.abspath(root))
        if path == root or path.startswith(root.rstrip("\\/") + os.sep):
            return True
    return False


def svn_status_paths(cwd):
    """读取工作副本状态的绝对路径；失败时返回空集合，不阻断普通任务。"""
    if not cwd or not os.path.isdir(cwd):
        return set()
    try:
        r = subprocess.run(["svn", "status", "--xml"], cwd=cwd,
                           capture_output=True, timeout=60,
                           creationflags=CREATE_NO_WINDOW)
        if r.returncode != 0:
            return set()
        import xml.etree.ElementTree as ET
        root = ET.fromstring(r.stdout or b"<status/>" )
        paths = set()
        for entry in root.findall(".//entry"):
            item = entry.find("./wc-status")
            if item is None or item.get("item") in (None, "normal", "none"):
                continue
            value = entry.get("path") or ""
            if value:
                paths.add(os.path.normcase(os.path.abspath(os.path.join(cwd, value))))
        return paths
    except Exception:
        return set()


def declared_scope_roots(task):
    """任务声明过的代码目录/可写目录；空表示没有可判定范围。"""
    return normalize_paths((task.get("code_dirs") or []) + (task.get("write_dirs") or []))


def capture_scope_baseline(task):
    """记录派发前各代码目录的 SVN 状态，排除此前已存在的本地改动。"""
    if not declared_scope_roots(task):
        return []  # 未声明目录时不扫整个仓库，避免大工作副本冷扫描卡住
    roots = normalize_paths(task.get("code_dirs") or [working_dir_for(task)])
    baseline = set()
    for root in roots:
        baseline.update(svn_status_paths(root))
    return sorted(baseline)


def ensure_scope_baseline(task_id):
    """手动客户端开始干活前补抓基线；已抓过或未声明目录时不做事。"""
    meta = store.get_task(task_id)
    if not meta or meta.get("status") != store.STATUS_DRAFT:
        return False
    if meta.get("scope_baseline_captured") or not declared_scope_roots(meta):
        return False
    baseline = capture_scope_baseline(meta)
    store.update_task(task_id, scope_baseline=baseline, scope_baseline_captured=True)
    return True


def svn_commit_suggestion(task):
    """生成本轮 SVN 提交信息与手动命令；只读取工作副本，不执行提交。"""
    if not task.get("scope_baseline_captured") or not declared_scope_roots(task):
        return {"ok": False, "error": "任务没有声明代码目录或执行前 SVN 基线，无法区分本轮改动"}
    roots = normalize_paths((task.get("code_dirs") or [working_dir_for(task)]) +
                            (task.get("write_dirs") or []))
    baseline = {os.path.normcase(os.path.abspath(str(p))) for p in (task.get("scope_baseline") or [])}
    groups, untracked, blocked = {}, [], []
    import xml.etree.ElementTree as ET
    for root in roots:
        try:
            result = subprocess.run(["svn", "status", "--xml"], cwd=root,
                                    capture_output=True, timeout=60,
                                    creationflags=CREATE_NO_WINDOW)
            if result.returncode != 0:
                continue
            xml_root = ET.fromstring(result.stdout or b"<status/>")
            for entry in xml_root.findall(".//entry"):
                status = entry.find("./wc-status")
                raw_path = entry.get("path") or ""
                if status is None or not raw_path:
                    continue
                path = os.path.normcase(os.path.abspath(os.path.join(root, raw_path)))
                item = status.get("item", "")
                if item in ("normal", "none", "ignored") or path in baseline:
                    continue
                if item == "unversioned":
                    untracked.append(path)
                    continue
                if item not in ("modified", "added", "deleted", "replaced"):
                    blocked.append(path)
                    continue
                wc = subprocess.run(["svn", "info", "--show-item", "wc-root", path],
                                    capture_output=True, timeout=30,
                                    creationflags=CREATE_NO_WINDOW)
                wc_root = svn_decode(wc.stdout).strip() if wc.returncode == 0 else root
                groups.setdefault(wc_root or root, set()).add(path)
        except Exception:
            continue
    if not groups and not untracked:
        return {"ok": False, "error": "没有发现可提交的本轮已版本控制改动",
                "untracked": [], "blocked": sorted(set(blocked))}
    message = "任务：" + str(task.get("title") or "未命名任务").replace("\r", " ").replace("\n", " ").strip()
    if task.get("source") == "zentao" and task.get("bug_id"):
        message = "禅道 Bug #" + str(task["bug_id"]) + "：" + message
    commands = []
    for wc_root, paths in sorted(groups.items()):
        argv = ["svn", "commit", "--message", message] + sorted(paths)
        commands.append(subprocess.list2cmdline(argv))
    return {"ok": True, "message": message, "commands": commands,
            "paths": sorted(path for paths in groups.values() for path in paths),
            "untracked": sorted(set(untracked)), "blocked": sorted(set(blocked))}


def check_execution_scope(task):
    """只检查本轮新增的 SVN 状态路径是否落在可写声明内。"""
    if not task.get("scope_baseline_captured") or not declared_scope_roots(task):
        return {"checked": False, "new_paths": [], "violations": [],
                "allowed": declared_write_dirs(task)}
    roots = normalize_paths((task.get("code_dirs") or [working_dir_for(task)]) +
                            (task.get("write_dirs") or []))
    current = set()
    for root in roots:
        current.update(svn_status_paths(root))
    baseline = {os.path.normcase(os.path.abspath(str(p))) for p in (task.get("scope_baseline") or [])}
    new_paths = sorted(current - baseline)
    allowed = declared_write_dirs(task)
    violations = [p for p in new_paths if not is_path_under(p, allowed)]
    return {"checked": bool(current or baseline), "new_paths": new_paths,
            "violations": violations, "allowed": allowed}


def rollback_snapshot(task):
    """生成回滚预览：只包含本轮新增状态路径，并保护派发前已有改动。"""
    if not task.get("scope_baseline_captured") or not declared_scope_roots(task):
        return {"ok": False, "error": "任务没有声明代码目录或执行前基线，无法安全回滚"}
    roots = normalize_paths((task.get("code_dirs") or [working_dir_for(task)]) +
                            (task.get("write_dirs") or []))
    current = set()
    for root in roots:
        current.update(svn_status_paths(root))
    baseline = {os.path.normcase(os.path.abspath(str(p))) for p in (task.get("scope_baseline") or [])}
    changed = sorted(current - baseline)
    protected = sorted(current & baseline)
    entries = []
    for path in changed:
        is_untracked = False
        try:
            status = subprocess.run(["svn", "status", "--xml", path], capture_output=True,
                                    timeout=30, creationflags=CREATE_NO_WINDOW)
            if status.returncode == 0:
                import xml.etree.ElementTree as ET
                root = ET.fromstring(status.stdout or b"<status/>")
                item = root.find(".//wc-status")
                is_untracked = item is not None and item.get("item") == "unversioned"
        except Exception:
            pass
        entries.append({"path": path, "kind": "untracked" if is_untracked else "versioned"})
    return {"ok": True, "task_id": task["id"], "entries": entries,
            "protected": protected, "current": sorted(current),
            "baseline": sorted(baseline)}


def execute_rollback(task, snapshot):
    """按预览执行回滚；状态变化后立即中止，避免覆盖预览后新产生的修改。"""
    if not isinstance(snapshot, dict) or snapshot.get("task_id") != task.get("id"):
        return {"ok": False, "error": "回滚预览无效或不属于当前任务"}
    latest = rollback_snapshot(task)
    if not latest.get("ok"):
        return latest
    expected = [(e.get("path"), e.get("kind")) for e in snapshot.get("entries") or []]
    actual = [(e.get("path"), e.get("kind")) for e in latest.get("entries") or []]
    if expected != actual:
        return {"ok": False, "error": "预览后工作区发生变化，请重新生成回滚预览"}
    task_root = store.task_folder(task["id"])
    backup_dir = os.path.join(task_root, "rollback-backups", time.strftime("%Y%m%d-%H%M%S"))
    restored, backed_up, failed = [], [], []
    for entry in snapshot.get("entries") or []:
        path, kind = entry.get("path"), entry.get("kind")
        try:
            if kind == "untracked":
                if os.path.exists(path):
                    relative = os.path.relpath(path, working_dir_for(task))
                    if relative.startswith(".."):
                        relative = os.path.basename(path)
                    target = os.path.join(backup_dir, relative)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    if os.path.isdir(path):
                        shutil.copytree(path, target)
                    else:
                        shutil.copy2(path, target)
                    backed_up.append(path)
                    if os.path.isdir(path):
                        shutil.rmtree(path)
                    else:
                        os.remove(path)
                restored.append(path)
            else:
                r = subprocess.run(["svn", "revert", "--quiet", path], capture_output=True,
                                   timeout=60, creationflags=CREATE_NO_WINDOW)
                if r.returncode != 0:
                    raise RuntimeError(svn_decode(r.stderr).strip() or "svn revert 失败")
                restored.append(path)
        except Exception as e:
            failed.append({"path": path, "error": str(e)})
            break
    return {"ok": not failed, "restored": restored, "backed_up": backed_up,
            "failed": failed, "backup_dir": backup_dir if backed_up else ""}


def selected_client():
    value = str(CONFIG.get("client_app") or "codex").strip().lower()
    return value if value in {"codex", "deepseek", "workbuddy"} else "codex"


def selected_reviewer():
    value = str(CONFIG.get("review_cli") or "claude").strip().lower()
    return value if value in {"codex", "claude"} else "claude"


def selected_dispatcher():
    value = str(CONFIG.get("dispatch_cli") or "codex").strip().lower()
    return value if value in {"codex", "claude"} else "codex"


def resolve_executable(value, fallback):
    value = str(value or fallback).strip()
    if os.path.isabs(value):
        return value
    return shutil.which(value) or value


def plain_text_for_client(text):
    """把 Markdown 提示词转换成纯文本，避免客户端按富文本渲染标题和加粗。"""
    import re

    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    # 保留内容，去掉常见的 Markdown 展示标记；代码路径、命令和普通下划线不受影响。
    text = re.sub(r"^\s{0,3}#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*>\s?", "", text, flags=re.MULTILINE)
    text = re.sub(r"!\[([^]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^]]+)\]\(([^)]+)\)", r"\1（\2）", text)
    text = re.sub(r"(```+|~~~+)", "", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"~~([^~]+)~~", r"\1", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", text)
    # 删除不可见控制字符，保留换行和制表符，确保剪贴板只写入纯文字。
    text = "".join(
        ch for ch in text
        if ch in "\n\t" or ord(ch) >= 32
    )
    return text


def review_points(report):
    """从审核报告里摘出问题清单（最多 10 条）；识别不到章节清单时返回空。"""
    import re

    points = []
    capture = False
    heads = ("问题", "缺陷", "建议", "改进", "不足", "遗漏", "清单")
    for line in str(report or "").splitlines():
        s = line.strip()
        if not s:
            continue
        # 阿拉伯数字开头的行交给下面的 bullet 处理，否则「1. 问题描述」会被误判成章节标题
        is_head = s.startswith("#") or bool(re.match(r"^[一二三四五六七八九十]+[、.]", s))
        if is_head:
            if any(h in s for h in heads):
                capture = True
                continue
            if capture and points:
                break
            capture = False
        if capture:
            bullet = re.match(r"^([-*+]|\d+[.、．]|[①②③④⑤⑥])\s*", s)
            if not bullet:
                if points:
                    break  # 章节里的非列表行（如「结论：…」）说明清单结束
                continue
            item = s[bullet.end():].strip()
            if len(item) >= 4 and not item.startswith("TOTAL_SCORE"):
                points.append(item)
    return points[:10]


CLIENT_CONVENTION = "客户端对话约定.md"


def with_client_convention(prompt):
    """客户端模式专用：在提示词末尾拼上「客户端对话约定」（先出方案、口令切换阶段）。
    自动派发、审核、返工不调用，提示词文件本身不改。"""
    extra = store.read_text(os.path.join(ROOT, "templates", CLIENT_CONVENTION)).strip()
    if not extra or "客户端对话约定" in str(prompt or "")[-3000:]:
        return prompt
    return str(prompt or "").rstrip() + "\n\n" + extra + "\n"


def plan_gate_on(meta):
    """自动派发是否先出方案。任务上勾了就按任务；没设置时简单任务跳过，其余（含未评估）都先出方案。"""
    gate = meta.get("plan_gate")
    if gate is True or gate is False:
        return gate
    if not CONFIG.get("plan_gate_enabled", True):
        return False
    return str(meta.get("complexity") or "").strip().lower() != "simple"


def plan_path_of(meta):
    """老任务 meta 里没有 plan_path，按 prompt.md 同目录定位。"""
    return meta.get("plan_path") or os.path.join(os.path.dirname(meta["prompt_path"]), "plan.md")


def safe_plan_gate(value):
    """前端传 on/off/空；只认这三种，其它一律按「跟随复杂度」处理。"""
    if value is True or value is False:
        return value
    v = str(value or "").strip().lower()
    return True if v == "on" else (False if v == "off" else None)


def focus_process_window(process_names, timeout=8.0):
    """查找并置前指定进程的可见主窗口，返回窗口句柄。"""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SW_RESTORE = 9
    deadline = time.time() + float(timeout)
    names = {str(x).lower() for x in process_names}
    found = {"hwnd": None}
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def process_name(pid):
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return ""
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
        finally:
            kernel32.CloseHandle(h)
        return ""

    while time.time() < deadline:
        found["hwnd"] = None

        def callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if process_name(pid.value) in names:
                found["hwnd"] = hwnd
                return False
            return True

        user32.EnumWindows(EnumWindowsProc(callback), 0)
        hwnd = found["hwnd"]
        if hwnd:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            user32.ShowWindow(hwnd, 5)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            return hwnd
        time.sleep(0.2)
    return None


def format_codex_review_progress(raw):
    """过滤 Codex 审核 stderr，只显示有用的进度，不把原始噪声刷进界面。"""
    line = str(raw or "").strip()
    if not line:
        return ""
    low = line.lower()
    if any(noise in low for noise in (
        "reading additional input", "读钟额外输入", "analytics", "deprecat",
        "mcp server", "no such table", "codex_memories_write",
    )):
        return ""
    if line.startswith(("{", "[")):
        return ""
    return "· " + line[:160]


def format_claude_progress(obj):
    """把 Claude stream-json 事件转成进度窗可读文字；原始 JSON 只留文件不显示。"""
    if not isinstance(obj, dict):
        return ""

    def short(value, limit=140):
        text = " ".join(str(value or "").split())
        return text[:limit] + ("…" if len(text) > limit else "")

    event_type = obj.get("type")
    if event_type == "system":
        subtype = obj.get("subtype")
        if subtype == "task_started":
            return "▸ 后台任务：" + short(obj.get("description") or obj.get("task_id"))
        if subtype == "task_notification":
            return "▸ 后台任务完成：" + short(obj.get("summary") or obj.get("task_id"))
        return ""
    if event_type == "assistant":
        for block in (obj.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                text = short(block.get("text"))
                return "· " + text if text else ""
            if kind == "tool_use":
                params = block.get("input") or {}
                detail = (params.get("description") or params.get("file_path")
                          or params.get("pattern") or params.get("command")
                          or params.get("url") or "")
                return "▸ 调用 " + str(block.get("name") or "工具") + "：" + short(detail)
        return ""
    if event_type == "user":
        for block in (obj.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                result = short(block.get("content"), 120)
                return "· 工具结果：" + result if result else ""
        return ""
    if event_type == "result":
        return "▸ Claude CLI 本轮执行结束"
    return ""


def window_text(hwnd):
    """读取窗口标题，确认 DeepSeek 是否已切换到新会话。"""
    import ctypes
    text = ctypes.create_unicode_buffer(512)
    ctypes.windll.user32.GetWindowTextW(hwnd, text, len(text))
    return text.value


def send_input_chord(modifier_vk, key_vk):
    """用 SendInput 发送带硬件扫描码的快捷键；Chromium 只认带 code 的按键。"""
    import ctypes
    from ctypes import wintypes

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.c_void_p)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_void_p)]

    class INPUTUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", INPUTUNION)]

    user32 = ctypes.windll.user32

    def item(vk, up):
        x = INPUT(1)
        x.u.ki.wVk = vk
        x.u.ki.wScan = user32.MapVirtualKeyW(vk, 0)
        x.u.ki.dwFlags = 0x0002 if up else 0
        x.u.ki.time = 0
        x.u.ki.dwExtraInfo = None
        return x

    size = ctypes.sizeof(INPUT)
    down = (INPUT * 2)(item(modifier_vk, False), item(key_vk, False))
    up = (INPUT * 2)(item(key_vk, True), item(modifier_vk, True))
    if user32.SendInput(2, down, size) != 2 or user32.SendInput(2, up, size) != 2:
        raise RuntimeError("快捷键输入失败")


def paste_into_deepseek(prompt):
    """新建 DeepSeek 会话并粘贴纯文本；无法确认新会话时停止，避免粘错。"""
    set_clipboard_unicode(prompt)
    hwnd = focus_process_window(["DeepSeek Harness.exe"])
    if not hwnd:
        raise RuntimeError("DeepSeek 窗口未就绪，无法自动粘贴")
    before = window_text(hwnd).strip()
    switched = False
    for _attempt in range(2):
        send_input_chord(0x11, 0x4E)  # Ctrl+N
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            time.sleep(0.15)
            if window_text(hwnd).strip() != before:
                switched = True
                break
        if switched:
            break
    if before != "DeepSeek Harness" and not switched:
        raise RuntimeError("未能确认已切换到新对话，已停止粘贴，避免写入当前对话")
    time.sleep(0.3)
    send_input_chord(0x11, 0x56)  # Ctrl+V


def paste_into_client(prompt, process_names, timeout=8.0):
    """唤起客户端、创建新会话，并把纯文本粘贴到新会话输入框。"""
    set_clipboard_unicode(prompt)
    hwnd = focus_process_window(process_names, timeout=timeout)
    if not hwnd:
        raise RuntimeError("客户端窗口未就绪，无法自动粘贴")
    import ctypes
    user32 = ctypes.windll.user32
    VK_CONTROL = 0x11
    VK_N = 0x4E
    VK_V = 0x56
    KEYEVENTF_KEYUP = 0x0002
    # DeepSeek Harness 与 WorkBuddy 都把 Ctrl+N 注册为新建会话。
    time.sleep(0.35)
    user32.keybd_event(VK_CONTROL, 0, 0, 0)
    user32.keybd_event(VK_N, 0, 0, 0)
    user32.keybd_event(VK_N, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
    time.sleep(0.5)
    user32.keybd_event(VK_CONTROL, 0, 0, 0)
    user32.keybd_event(VK_V, 0, 0, 0)
    user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
    return hwnd


def set_clipboard_unicode(text):
    """只写入 CF_UNICODETEXT，避免剪贴板携带字体、字号等富文本格式。"""
    import ctypes
    import time
    from ctypes import wintypes

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    data = (text + "\x00").encode("utf-16le")
    # 剪贴板偶尔被其它程序占用，重试几次
    for _ in range(8):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("剪贴板被占用，无法打开")

    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h:
            raise RuntimeError("分配剪贴板内存失败")
        ptr = kernel32.GlobalLock(h)
        if not ptr:
            kernel32.GlobalFree(h)
            raise RuntimeError("锁定剪贴板内存失败")
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(CF_UNICODETEXT, h):
            kernel32.GlobalFree(h)
            raise RuntimeError("写入剪贴板失败")
        # 成功后句柄归剪贴板所有，不能再 GlobalFree
    finally:
        user32.CloseClipboard()


def extract_score(text):
    """从审核报告里解析总分：优先 TOTAL_SCORE: 数字，其次「总分 XX」。"""
    import re
    m = re.search(r"TOTAL_SCORE\s*[:：]\s*(\d+(?:\.\d+)?)", text or "")
    if not m:
        m = re.search(r"总分\s*[:：]?\s*(\d+(?:\.\d+)?)", text or "")
    if not m:
        m = re.search(r"(\d+(?:\.\d+)?)\s*分", text or "")
    return float(m.group(1)) if m else None


def parse_structured_summary(text):
    """从 Codex 最终回复解析结构化总结 JSON。兼容 Markdown 代码块包裹。"""
    import re
    raw = (text or "").strip()
    if not raw:
        return None
    # 去掉 ```json ... ``` 包裹
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw)
    if m:
        raw = m.group(1).strip()
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and "completed" in obj:
            return obj
    except (json.JSONDecodeError, ValueError):
        pass
    # 退而求其次：找文本里第一个 {...} 块
    m = re.search(r"\{[\s\S]*\}", raw)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and "completed" in obj:
                return obj
        except (json.JSONDecodeError, ValueError):
            pass
    return None


def read_structured_summary(meta):
    """A4：从任务文件夹里的 structured.json 读取结构化总结。
    JSON 只落文件、不占对话回复；按 schema 的 required 字段做轻量校验。"""
    raw = store.read_text(prompt_gen.structured_path(meta)).strip()
    if not raw:
        return None
    obj = parse_json_loose(raw, "completed")
    if not obj:
        return None
    schema_rel = CONFIG.get("summary_schema", "schema/summary.schema.json")
    schema_path = schema_rel if os.path.isabs(schema_rel) else os.path.join(ROOT, schema_rel)
    try:
        with open(schema_path, "r", encoding="utf-8") as f:
            required = (json.load(f) or {}).get("required") or []
        if any(k not in obj for k in required):
            return None
    except Exception:
        pass
    return obj


def parse_json_loose(text, required_key=None):
    """容错解析文本里的 JSON 对象（兼容 ```json 代码块、前后夹杂说明文字）。"""
    import re
    raw = (text or "").strip()
    if not raw:
        return None
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw)
    if m:
        raw = m.group(1).strip()
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and (not required_key or required_key in obj):
            return obj
    except (json.JSONDecodeError, ValueError):
        pass
    m = re.search(r"\{[\s\S]*\}", raw)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and (not required_key or required_key in obj):
                return obj
        except (json.JSONDecodeError, ValueError):
            pass
    return None


POLISH_PROMPT = """你是一个「开发任务描述润色器」。把用户写的原始开发任务描述改写成对 AI 编码助手更友好的表述，并估计任务复杂度。

要求：
1. 只做改写和结构化表达，不要臆造需求、不要添加用户没提到的功能、不要改成另一件事。
2. 补足「目标 / 涉及范围 / 期望结果 / 验收方式」：原文已有的原样保留；原文没有的用「按现有实现验证」这类中性表述，不要编造具体数值指标。
3. 原文里的专有名词、路径、类名、函数名、文件名一个字都不要改。
4. 用中文输出，简洁段落或短列表，不要套 Markdown 大标题。
5. 复杂度三档：simple=单文件小改动；medium=多文件或单模块逻辑调整；complex=跨模块、架构/算法改动或大范围重构。

原始描述：
\"\"\"
{{原文}}
\"\"\"

任务涉及的代码目录（仅作复杂度判断参考）：
{{代码目录}}

只输出一个 JSON 对象，不要代码块标记、不要任何额外解释，字段：
{"polished": "润色后的任务描述", "complexity": "simple|medium|complex", "reason": "一句话说明复杂度判断理由"}
"""

# 润色是纯文本变换，禁止调用任何工具（顺便保证几秒内返回、不读用户代码）
POLISH_DENY_TOOLS = ("Read Glob Grep Bash Write Edit NotebookEdit Task "
                     "WebFetch WebSearch KillShell BashOutput")


def review_hardening_args(config):
    """E1：审核 Agent 只读工具白名单——靠 CLI 权限约束，不靠提示词自觉。
    config.review_hardening=False 时返回空列表（一键回退到旧行为）。"""
    if not config.get("review_hardening", True):
        return []
    allowed = [str(x).strip() for x in (config.get("claude_allowed_tools") or []) if str(x).strip()]
    denied = [str(x).strip() for x in (config.get("claude_disallowed_tools") or []) if str(x).strip()]
    args = []
    if allowed:
        args += ["--allowedTools", " ".join(allowed)]
    if denied:
        args += ["--disallowedTools", " ".join(denied)]
    return args


class Api:
    """暴露给 H5 页面的桥接接口。"""

    # ---------- 任务列表 / 详情 ----------
    def config(self):
        return {
            "repo": CONFIG.get("repo", ""),
            "pass_score": CONFIG.get("pass_score", 80),
            "codex_runner": CONFIG.get("codex_runner", ""),
            "claude_exe": CONFIG.get("claude_exe", ""),
            "polish_enabled": bool(CONFIG.get("polish_enabled", True)),
            "complexity_models": CONFIG.get("complexity_models", {}),
            "auto_rework": bool(CONFIG.get("auto_rework", False)),
            "rework_mode": self._safe_rework_mode(CONFIG.get("rework_mode"),
                                                  bool(CONFIG.get("auto_rework", False))),
            "max_reworks": int(CONFIG.get("max_reworks", 2)),
            "notify_enabled": bool(CONFIG.get("notify_enabled", True)),
            "client_app": selected_client(),
            "review_cli": selected_reviewer(),
            "dispatch_cli": selected_dispatcher(),
            "max_concurrency": max_concurrency(),
            "queue_len": len(QUEUE),
            "plan_gate_enabled": bool(CONFIG.get("plan_gate_enabled", True)),
        }

    def save_settings(self, client_app, review_cli, dispatch_cli=None):
        """保存客户端、审核工具和自动派发工具选择，不修改任务档案。"""
        client = str(client_app or "").strip().lower()
        reviewer = str(review_cli or "").strip().lower()
        dispatcher = str(dispatch_cli or CONFIG.get("dispatch_cli") or "codex").strip().lower()
        if client not in {"codex", "deepseek", "workbuddy"}:
            return {"ok": False, "error": "客户端选择无效"}
        if reviewer not in {"codex", "claude"}:
            return {"ok": False, "error": "审核工具选择无效"}
        if dispatcher not in {"codex", "claude"}:
            return {"ok": False, "error": "自动派发工具选择无效"}
        try:
            cfg = store.read_json(store.CONFIG_PATH, {}) or {}
            cfg["client_app"] = client
            cfg["review_cli"] = reviewer
            cfg["dispatch_cli"] = dispatcher
            store.write_json(store.CONFIG_PATH, cfg)
            CONFIG["client_app"] = client
            CONFIG["review_cli"] = reviewer
            CONFIG["dispatch_cli"] = dispatcher
            return {"ok": True, "client_app": client, "review_cli": reviewer,
                    "dispatch_cli": dispatcher}
        except Exception as e:
            return {"ok": False, "error": "保存设置失败：" + str(e)}

    def get_notifications(self):
        """A7：返回未读数和最近通知列表，供角标与通知面板读取。"""
        return {"ok": True, "unread": NOTIFY["unread"], "items": NOTIFY["items"][:]}

    def mark_notifications_read(self):
        """A7：界面角标点击后清空未读数，并复位托盘标题。"""
        NOTIFY["unread"] = 0
        icon = TRAY.get("icon")
        if icon is not None:
            try:
                icon.title = "开发任务管理台"
            except Exception:
                pass
        return {"ok": True}

    def set_auto_rework(self, enabled):
        """设置「新建任务」默认是否自动多轮审核；已建任务不受影响，它们只看自己的 auto_rework 字段。"""
        try:
            val = bool(enabled)
            CONFIG["auto_rework"] = val
            cfg = store.read_json(store.CONFIG_PATH, {}) or {}
            cfg["auto_rework"] = val
            store.write_json(store.CONFIG_PATH, cfg)
            return {"ok": True, "auto_rework": val}
        except Exception as e:
            return {"ok": False, "error": "保存开关失败：" + str(e)}

    @staticmethod
    def _rework_history_path(meta):
        """返工历史放在任务档案袋里，与 prompt.md 同级；老任务没有 meta 新字段也能定位。"""
        return os.path.join(os.path.dirname(meta["prompt_path"]), "rework-history.md")

    def _append_rework_history(self, meta, round_no, review_text, rework_prompt, mode=None):
        """每轮返工都留痕：轮次、时间、模式、审核意见摘要、本轮返工提示词全文。
        写历史失败不影响返工主流程，只在进度里提示。"""
        try:
            import re
            path = self._rework_history_path(meta)
            mode = self._safe_rework_mode(
                mode or meta.get("rework_mode", ""),
                bool(meta.get("auto_rework", False)), fallback="manual")
            mode_cn = {"manual": "手动返工", "notify": "只通知", "auto": "自动返工", "client": "客户端续改"}[mode]
            m = re.search(r"TOTAL_SCORE:\s*(\d+)", review_text or "", re.I)
            score_txt = " · 得分 " + m.group(1) if m else ""
            block = (
                "\n\n---\n\n## 第 %d 轮返工 · %s · %s%s\n\n"
                "### 审核意见（摘要）\n\n%s\n\n### 本轮返工提示词\n\n%s\n"
            ) % (round_no, time.strftime("%Y-%m-%d %H:%M:%S"), mode_cn, score_txt,
                 (review_text or "（无审核报告）")[:4000].strip(),
                 (rework_prompt or "（无提示词）").strip())
            old = store.read_text(path)
            store.write_text(path, (old.rstrip() + block).lstrip("\n"))
            return path
        except Exception as e:
            log_progress("▸ 写返工历史失败：" + str(e))
            return ""

    def gen_rework_prompt(self, task_id):
        """审核打回后手动生成返工提示词：写进 prompt.md（原件备份为 .original），
        不派发、不改状态——由用户复制到当前执行工具或客户端自己重做。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        review_text = store.read_text(meta["review_path"]).strip()
        if not review_text:
            return {"ok": False, "error": "没有审核报告，无法生成返工提示词"}
        summary_text = store.read_text(meta["summary_path"]).strip()
        round_no = int(meta.get("rework_count") or 0) + 1
        try:
            original_path = meta["prompt_path"] + ".original"
            if not os.path.exists(original_path) and os.path.exists(meta["prompt_path"]):
                with open(meta["prompt_path"], "r", encoding="utf-8") as f:
                    with open(original_path, "w", encoding="utf-8") as g:
                        g.write(f.read())
            text = with_cards(meta, prompt_gen.make_rework_prompt(meta, review_text, summary_text, round_no, CONFIG))
            store.write_text(meta["prompt_path"], text)
            store.update_task(task_id, rework_count=round_no, rework_prompt_ready=True)
            audit_event(task_id, "rework_prompt_generated", {"round": round_no, "mode": "manual"})
            self._append_rework_history(meta, round_no, review_text, text)
            return {"ok": True, "round": round_no, "text": text}
        except Exception as e:
            return {"ok": False, "error": "生成返工提示词失败：" + str(e)}

    def rework_and_dispatch(self, task_id):
        """生成返工提示词后立即按自动派发工具继续修复。"""
        r = self.gen_rework_prompt(task_id)
        if not r.get("ok"):
            return r
        d = self.dispatch(task_id, mode="rework")
        if not d.get("ok"):
            return {"ok": False, "round": r.get("round"), "prompt_ready": True,
                    "error": "返工提示词已生成，但自动派发失败：" + str(d.get("error") or "未知原因")}
        return {"ok": True, "task_id": task_id, "round": r.get("round")}

    def list_tasks(self, keyword="", status=""):
        return {"ok": True, "rows": store.search_tasks(keyword, status)}

    def list_archived(self):
        """归档任务列表（只含简要字段，前端只显示标题）。"""
        rows = store.list_tasks(archived=True)
        return {"ok": True, "rows": [
            {"id": r["id"], "title": r.get("title", ""), "status": r.get("status", ""),
             "score": r.get("score"), "created_at": r.get("created_at", ""),
             "archived_at": r.get("archived_at", "")} for r in rows
        ]}

    def archive_task(self, task_id):
        meta = store.set_archived(task_id, True)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        audit_event(task_id, "task_archived", {"archived_at": meta.get("archived_at", "")})
        return {"ok": True, "archived_at": meta.get("archived_at", "")}

    def unarchive_task(self, task_id):
        meta = store.set_archived(task_id, False)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        audit_event(task_id, "task_unarchived", {})
        return {"ok": True}

    def stats(self):
        return {"ok": True, **store.stats()}

    def get_detail(self, task_id):
        d = store.get_task_detail(task_id)
        return {"ok": d is not None, "data": d}

    def refresh_knowledge(self, task_id):
        """手动重算历史参考，返回当前引用列表供前端刷新。"""
        if not store.get_task(task_id):
            return {"ok": False, "error": "任务不存在"}
        return {"ok": True, "refs": refresh_knowledge_refs(task_id)}

    def insert_knowledge(self, task_id, refs=None):
        """把用户确认的参考写进提示词；重复调用替换旧段，不叠加。"""
        if task_busy(task_id):
            return {"ok": False, "error": "任务正在执行或审核，不能改提示词"}
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        if meta.get("status") != store.STATUS_DRAFT:
            return {"ok": False, "error": "只有「待派发」任务可以插入历史参考"}
        available = {str(r.get("id")): r for r in (meta.get("knowledge_refs") or [])}
        chosen = []
        for item in refs or []:
            rid = str((item or {}).get("id") or "")
            if rid in available and rid not in chosen:
                chosen.append(rid)
        if not chosen:
            return {"ok": False, "error": "没有选中的有效历史参考"}

        lines = [
            "<!-- G07-knowledge-start -->",
            "## 附：历史任务参考（仅供思路借鉴）",
            "",
            "> 以下由系统按相似度匹配自已完成任务的总结。可能不完全适用于本任务，"
            "请以本任务描述与实际代码为准；不要照搬其中的具体结论。",
            "",
        ]
        for idx, rid in enumerate(chosen, 1):
            ref = available[rid]
            lines.append("### " + str(idx) + ". " + str(ref.get("title") or rid) +
                         "（匹配 " + str(ref.get("score", 0)) + " 项）")
            lines.append(str(ref.get("excerpt") or "").strip())
            lines.append("")
        lines.append("<!-- G07-knowledge-end -->")

        text = store.read_text(meta["prompt_path"])
        start = text.find("<!-- G07-knowledge-start -->")
        if start >= 0:
            text = text[:start].rstrip()
        store.write_text(meta["prompt_path"], text.rstrip() + "\n\n" + "\n".join(lines))
        store.update_task(task_id, knowledge_inserted=True)
        audit_event(task_id, "knowledge_inserted", {"refs": chosen})
        return {"ok": True, "refs": chosen}

    # ---------- 第 3 步：经验卡 ----------
    def extract_cards(self, task_id):
        """从客户端会话抽取候选经验（后台线程），前端轮询 get_card_candidates 取结果。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        with CARD_JOBS_LOCK:
            if task_id in CARD_JOBS:
                return {"ok": True, "running": True}
            CARD_JOBS[task_id] = "running"
        threading.Thread(target=extract_cards_job, args=(task_id,), daemon=True).start()
        return {"ok": True, "running": True}

    def get_card_candidates(self, task_id):
        """返回上次抽取的候选；每条标出是否已在卡里（已入库的前端置灰）。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        with CARD_JOBS_LOCK:
            running = task_id in CARD_JOBS
        data = store.read_json(card_candidates_path(meta), None) or {}
        stored = {}
        for c in cards.list_cards(CARDS_DIR):
            for e in c["entries"]:
                stored.setdefault(e["id"], c["name"])
        for item in data.get("candidates") or []:
            item["stored_in"] = stored.get(item.get("id")) or item.get("saved_to") or ""
        return {"ok": True, "running": running, "data": data,
                "dirs": card_dir_options(meta),
                "hits": [c["name"] for c in cards.cards_for_dirs(CARDS_DIR, meta.get("code_dirs") or [])]}

    def save_cards(self, task_id, items):
        """把勾选的条目写进对应目录的经验卡，随后刷新所有待派发任务的提示词。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        groups = {}
        for it in items or []:
            it = it or {}
            name = str(it.get("card") or "").strip()
            text = str(it.get("text") or "").strip()
            if not text:
                continue
            if not cards.valid_card_name(name):
                return {"ok": False, "error": "归属目录名不合法：" + (name or "（空）")}
            groups.setdefault(name, []).append({"type": it.get("type"), "text": text})
        if not groups:
            return {"ok": False, "error": "没有勾选要入库的条目"}
        added = skipped = 0
        for name, rows in groups.items():
            a, k = cards.add_entries(CARDS_DIR, name, rows, task_id)
            added += a
            skipped += k
        # 记下已入库的候选：用户改过字时文字对不上，靠这个标记置灰
        cand_path = card_candidates_path(meta)
        data = store.read_json(cand_path, None)
        if isinstance(data, dict):
            saved = {str((it or {}).get("id") or ""): str((it or {}).get("card") or "")
                     for it in items or [] if str((it or {}).get("text") or "").strip()}
            for c in data.get("candidates") or []:
                if c.get("id") in saved:
                    c["saved_to"] = saved[c["id"]]
            store.write_json(cand_path, data)
        refreshed = sync_all_draft_cards()
        audit_event(task_id, "cards_saved", {"added": added, "skipped": skipped,
                                             "cards": sorted(groups)}, actor="user")
        return {"ok": True, "added": added, "skipped": skipped, "cards": sorted(groups),
                "refreshed": refreshed}

    def list_cards(self):
        return {"ok": True, "dir": CARDS_DIR, "cards": cards.list_cards(CARDS_DIR)}

    def delete_card_entry(self, name, entry_id):
        if not cards.delete_entry(CARDS_DIR, str(name or ""), str(entry_id or "")):
            return {"ok": False, "error": "没有找到这条经验（可能已被手动改过，请刷新）"}
        return {"ok": True, "refreshed": sync_all_draft_cards()}

    def open_card(self, name=""):
        """打开某张卡片文件；不传名字时打开卡片目录。"""
        name = str(name or "").strip()
        if name and not cards.valid_card_name(name):
            return {"ok": False, "error": "卡片名不合法"}
        path = cards.card_path(CARDS_DIR, name) if name else CARDS_DIR
        try:
            os.makedirs(CARDS_DIR, exist_ok=True)
            if not os.path.exists(path):
                return {"ok": False, "error": "卡片文件不存在：" + path}
            os.startfile(path)
            return {"ok": True, "path": path}
        except Exception as e:
            return {"ok": False, "error": "打开失败：" + str(e)}

    def refresh_cards_prompts(self):
        """用户手动编辑卡片文件后，点「刷新」让待派发任务的提示词跟上。"""
        return {"ok": True, "refreshed": sync_all_draft_cards()}

    def generate_svn_commit_message(self, task_id):
        """生成手动 SVN 提交信息与命令，不自动执行 commit。"""
        if task_busy(task_id):
            return {"ok": False, "error": "该任务正在执行或审核，暂不能生成提交信息"}
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        audit = store.verify_audit_chain(task_id)
        if audit.get("enabled") and not audit.get("valid"):
            return {"ok": False, "error": "审计链校验失败，拒绝生成：" + str(audit.get("error") or "未知错误")}
        result = svn_commit_suggestion(meta)
        if result.get("ok"):
            audit_event(task_id, "svn_commit_message_generated", {
                "paths": result.get("paths") or [],
                "command_count": len(result.get("commands") or [])
            }, actor="user")
            text = "提交说明：\\n" + result["message"] + "\\n\\n手动提交命令（本工具不会执行）：\\n" + "\\n".join(result["commands"])
            if result.get("untracked"):
                text += "\\n\\n未跟踪文件（SVN add 后再自行纳入提交）：\\n" + "\\n".join(result["untracked"])
            if result.get("blocked"):
                text += "\\n\\n未纳入命令的其他状态文件：\\n" + "\\n".join(result["blocked"])
            try:
                set_clipboard_unicode(text)
            except Exception as e:
                result["clipboard_error"] = str(e)
        return result

    def preview_rollback(self, task_id):
        """只读生成回滚清单，不修改工作区。"""
        if task_busy(task_id):
            return {"ok": False, "error": "任务正在执行或审核中，不能回滚"}
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        audit = store.verify_audit_chain(task_id)
        if audit.get("enabled") and not audit.get("valid"):
            return {"ok": False, "error": "审计链校验失败，不能安全回滚：" + str(audit.get("error") or "未知错误")}
        result = rollback_snapshot(meta)
        if result.get("ok"):
            audit_event(task_id, "rollback_previewed", {
                "entry_count": len(result.get("entries") or []),
                "protected_count": len(result.get("protected") or [])
            })
        return result

    def rollback_task(self, task_id, snapshot):
        """在用户明确确认后执行回滚，并把结果写入审计链。"""
        if task_busy(task_id):
            return {"ok": False, "error": "该任务正在执行或审核，请先等待结束"}
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        audit = store.verify_audit_chain(task_id)
        if audit.get("enabled") and not audit.get("valid"):
            return {"ok": False, "error": "审计链校验失败，拒绝回滚：" + str(audit.get("error") or "未知错误")}
        expected = len((snapshot or {}).get("entries") or [])
        audit_event(task_id, "rollback_started", {"entry_count": expected})
        result = execute_rollback(meta, snapshot)
        if not result.get("ok"):
            error = (result.get("failed") or [{"error": "回滚失败"}])[0].get("error", "回滚失败")
            store.update_task(task_id, status=store.STATUS_FAILED, error="回滚失败：" + str(error))
            audit_event(task_id, "rollback_failed", {
                "restored": result.get("restored") or [],
                "failed": result.get("failed") or []
            })
            return {"ok": False, "error": "回滚失败：" + str(error), "result": result}
        store.update_task(task_id, status=store.STATUS_DRAFT, score=None, error="",
                          scope_violations=[], rollback_count=int(meta.get("rollback_count") or 0) + 1,
                          last_rollback_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                          rollback_backup_dir=result.get("backup_dir") or "")
        audit_event(task_id, "rollback_finished", {
            "restored": result.get("restored") or [],
            "backed_up": result.get("backed_up") or [],
            "backup_dir": result.get("backup_dir") or "",
            "status": store.STATUS_DRAFT
        })
        return {"ok": True, "result": result, "status": store.STATUS_DRAFT}

    def get_templates(self):
        folder = os.path.join(ROOT, "templates")
        names = [f for f in os.listdir(folder)
                 if f.lower().endswith(".md") and f not in (CLIENT_CONVENTION, prompt_gen.PLAN_TEMPLATE)] if os.path.isdir(folder) else []
        return {"ok": True, "names": names}

    def get_quick_dirs(self):
        """返回快捷目录列表（过滤掉不存在的路径），每项含 name 和 dirs。
        前端点击后把这些目录填进「代码目录」框，最终写进提示词给 Codex 读。"""
        quick = []
        for item in CONFIG.get("quick_dirs", []):
            dirs = [d for d in (item.get("dirs") or []) if d and os.path.isdir(d)]
            if dirs:
                quick.append({"name": item.get("name", ""), "dirs": dirs})
        return {"ok": True, "quick": quick}

    # ---------- 新建 / 生成提示词 ----------
    def polish_description(self, text, code_dirs=None):
        """G1：用 Claude CLI 快速润色任务描述 + 估复杂度（纯文本、不读代码、不用工具）。
        返回 {polished, complexity, reason, model}；model 取自 config.complexity_models，
        未配置时返回空串由界面提示「未配置」，绝不写死模型名。"""
        raw = (text or "").strip()
        if not raw:
            return {"ok": False, "error": "请先填写任务描述"}
        if not CONFIG.get("polish_enabled", True):
            return {"ok": False, "error": "润色功能已在 config.json 中关闭（polish_enabled）"}
        claude = CONFIG.get("claude_exe")
        if not claude or not os.path.exists(claude):
            return {"ok": False, "error": "找不到 Claude CLI：" + str(claude)}

        dirs = "\n".join("- " + str(d) for d in (code_dirs or []) if str(d).strip()) or "（未指定，按描述判断）"
        prompt = POLISH_PROMPT.replace("{{原文}}", raw).replace("{{代码目录}}", dirs)
        model = str(CONFIG.get("polish_model") or "").strip()
        timeout = int(CONFIG.get("polish_timeout_seconds", 90))
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        out, last_err = "", ""
        # 先试快速模型；模型名不被本机支持时回退到账号默认模型，保证功能可用
        for m in ([model, ""] if model else [""]):
            cmd = [claude, "-p", prompt, "--disallowedTools", POLISH_DENY_TOOLS]
            if m:
                cmd += ["--model", m]
            try:
                proc = subprocess.run(
                    cmd, stdin=subprocess.DEVNULL, capture_output=True,
                    text=True, encoding="utf-8", errors="replace",
                    cwd=ROOT, env=env, timeout=timeout,
                    creationflags=CREATE_NO_WINDOW,
                )
            except subprocess.TimeoutExpired:
                last_err = "润色超时（" + str(timeout) + " 秒），可缩短描述或调大 polish_timeout_seconds"
                continue
            except Exception as e:
                last_err = "润色调用失败：" + str(e)
                continue
            if proc.returncode == 0 and (proc.stdout or "").strip():
                out = proc.stdout.strip()
                break
            last_err = (proc.stderr or proc.stdout or "").strip()[:300] or "Claude 未返回内容"
        if not out:
            return {"ok": False, "error": last_err or "润色失败"}

        data = parse_json_loose(out, "polished")
        if not data:
            return {"ok": False, "error": "润色结果不是合法 JSON，可重试", "raw": out[:500]}
        polished = str(data.get("polished") or "").strip()
        if not polished:
            return {"ok": False, "error": "润色结果为空，可重试", "raw": out[:500]}
        level = str(data.get("complexity") or "medium").strip().lower()
        if level not in ("simple", "medium", "complex"):
            level = "medium"
        models = CONFIG.get("complexity_models") or {}
        return {"ok": True, "polished": polished, "complexity": level,
                "reason": str(data.get("reason") or "").strip(),
                "model": str(models.get(level) or "").strip()}

    def pick_images(self):
        """系统图片选择框：支持多选，只返回原路径；生成任务时由后端复制进任务文件夹。"""
        try:
            if not WINDOW:
                return {"ok": False, "error": "窗口尚未就绪"}
            paths = WINDOW.create_file_dialog(
                webview.OPEN_DIALOG,
                allow_multiple=True,
                file_types=(
                    "图片文件 (*.png;*.jpg;*.jpeg;*.gif;*.webp;*.bmp)",
                    "所有文件 (*.*)",
                ),
            )
            if not paths:
                return {"ok": True, "paths": []}
            if isinstance(paths, str):
                paths = [paths]
            return {"ok": True, "paths": [str(p) for p in paths]}
        except Exception as e:
            return {"ok": False, "error": "选择图片失败：" + str(e)}

    def save_pasted_image(self, data_url):
        """任务描述框里 Ctrl+V 的截图：存到系统临时目录，返回路径；生成任务时照常复制进 images。"""
        import base64
        import tempfile
        exts = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
                "image/webp": ".webp", "image/bmp": ".bmp"}
        try:
            head, _, body = str(data_url or "").partition(",")
            mime = head[5:].split(";", 1)[0].lower() if head.startswith("data:") else ""
            if mime not in exts or ";base64" not in head:
                return {"ok": False, "error": "剪贴板里不是支持的图片格式"}
            raw = base64.b64decode(body, validate=False)
            if not raw:
                return {"ok": False, "error": "图片内容为空"}
            if len(raw) > 30 * 1024 * 1024:
                return {"ok": False, "error": "图片超过 30MB，请改用「添加图片」"}
            folder = os.path.join(tempfile.gettempdir(), "task-hub-paste")
            os.makedirs(folder, exist_ok=True)
            # 顺手清掉 3 天前的旧截图（生成任务时已复制进任务目录）
            cutoff = time.time() - 3 * 86400
            for f in os.listdir(folder):
                p = os.path.join(folder, f)
                try:
                    if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                        os.remove(p)
                except OSError:
                    pass
            stamp = time.strftime("%H%M%S")
            name = "截图_" + stamp + exts[mime]
            n = 2
            while os.path.exists(os.path.join(folder, name)):
                name = "截图_" + stamp + "_" + str(n) + exts[mime]
                n += 1
            path = os.path.join(folder, name)
            with open(path, "wb") as f:
                f.write(raw)
            return {"ok": True, "path": path, "name": name}
        except Exception as e:
            return {"ok": False, "error": "保存粘贴的图片失败：" + str(e)}

    def pick_code_dirs(self):
        """系统文件夹选择框：默认打开仓库 src 目录，可多选；不在快捷目录里的也能选。"""
        try:
            if not WINDOW:
                return {"ok": False, "error": "窗口尚未就绪"}
            start = safe_dir(CONFIG.get("repo", ""))
            if not os.path.isdir(start):
                start = ROOT
            dialog_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", 20)
            paths = WINDOW.create_file_dialog(
                dialog_type,
                allow_multiple=True,
                directory=start,
            )
            if not paths:
                return {"ok": True, "paths": []}
            if isinstance(paths, str):
                paths = [paths]
            return {"ok": True, "paths": [str(p) for p in paths]}
        except Exception as e:
            return {"ok": False, "error": "选择文件夹失败：" + str(e)}

    def open_task_folder(self, task_id, subdir=""):
        """打开任务文件夹或其中的 images 目录，方便手动放图/换图。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        path = store.task_folder(task_id)
        if subdir == "images":
            path = image_dir(task_id)
        elif subdir:
            return {"ok": False, "error": "不支持的目录"}
        try:
            os.makedirs(path, exist_ok=True)
            os.startfile(path)
            return {"ok": True, "path": path}
        except Exception as e:
            return {"ok": False, "error": "打开文件夹失败：" + str(e)}

    def refresh_images(self, task_id):
        """重新扫描任务图片目录（用户手动放图后调用），更新 meta 里的图片清单。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        names = sync_task_images(meta)
        return {"ok": True, "images": names}

    def open_chandao(self):
        """直接用 pythonw 启动禅道 Bug 监测系统，绕开 cmd/start 的黑框和内存报错。"""
        cfg = CONFIG.get("zentao") or {}
        bat = str(cfg.get("launcher") or "")
        zroot = os.path.dirname(bat) if bat else ""
        script = os.path.join(zroot, "desktop.py") if zroot else ""
        if not script or not os.path.exists(script):
            return {"ok": False, "error": "找不到禅道监测系统 desktop.py：" + str(script)}
        pyw = str(cfg.get("pythonw") or os.path.join(os.path.dirname(sys.executable), "pythonw.exe"))
        if not os.path.exists(pyw):
            return {"ok": False, "error": "找不到 pythonw.exe：" + pyw}
        try:
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            node_dir = str(cfg.get("node_dir") or "").strip()
            if node_dir and os.path.isdir(node_dir):
                env["PATH"] = node_dir + os.pathsep + env.get("PATH", "")
            subprocess.Popen(
                [pyw, script], cwd=zroot, env=env,
                creationflags=CREATE_NO_WINDOW,
            )
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": "打开禅道监测系统失败：" + str(e)}

    def consume_handoff(self):
        """读取并消费禅道传来的 Bug 交接文件；文件不存在返回 None。"""
        if not os.path.exists(HANDOFF_PATH):
            return None
        try:
            with open(HANDOFF_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            os.remove(HANDOFF_PATH)
            return data if isinstance(data, dict) else None
        except Exception:
            try:
                os.remove(HANDOFF_PATH)
            except OSError:
                pass
            return None

    @staticmethod
    def _safe_rework_mode(mode, auto_rework=False, fallback="manual"):
        """返工模式规范化：manual/notify/auto 用于配置；client 仅用于续改历史留痕。老任务只传布尔时据此兼容。"""
        v = str(mode or "").strip().lower()
        if v in ("manual", "notify", "auto", "client"):
            return v
        if v:  # 传了非法值，回退
            return fallback
        return "auto" if auto_rework else fallback

    @staticmethod
    def _safe_template(name):
        """模板名白名单：只允许 templates 目录里的纯文件名 .md，否则回退通用模板。"""
        chosen = str(name or "").strip()
        if chosen and os.path.basename(chosen) == chosen and chosen.lower().endswith(".md"):
            if os.path.isfile(os.path.join(ROOT, "templates", chosen)):
                return chosen
        return "通用开发任务.md"

    def get_edit_data(self, task_id):
        """给「修改任务」回填表单用：返回可编辑字段，图片给绝对路径。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        if meta.get("status") != store.STATUS_DRAFT:
            return {"ok": False, "error": "只有「待派发」状态的任务可以修改"}
        folder = image_dir(task_id)
        paths = [os.path.join(folder, n) for n in (meta.get("images") or []) if n]
        data = {
            "task_id": task_id,
            "title": meta.get("title", ""),
            "description": meta.get("description", ""),
            "code_dirs": list(meta.get("code_dirs") or []),
            "write_dirs": list(meta.get("write_dirs") or meta.get("code_dirs") or []),
            "must_read_docs": list(meta.get("must_read_docs") or []),
            "auto_rework": bool(meta.get("auto_rework", False)),
            "rework_mode": self._safe_rework_mode(meta.get("rework_mode"),
                                                  bool(meta.get("auto_rework", False))),
            "template_name": self._safe_template(meta.get("template_name") or "通用开发任务.md"),
            "plan_gate": meta.get("plan_gate"),
            "image_paths": paths,
            "image_dir": folder,
        }
        # 润色信息一并回填，避免修改后丢失复杂度/模型建议
        for key in ("original_description", "polished_description", "complexity",
                    "complexity_reason", "recommended_model", "chosen_model"):
            if key in meta:
                data[key] = meta[key]
        return {"ok": True, "data": data}

    def update_task(self, task_id, title, description, code_dirs, must_read_docs,
                    auto_rework=False, template_name="", images_json="", polish_json="",
                    rework_mode="", write_dirs=None, plan_gate=""):
        """修改草稿任务：仅「待派发」可改。改前把旧提示词备份为 prompt.md.bak，
        更新字段后按新模板重新生成提示词。不派发、不改状态。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        if meta.get("status") != store.STATUS_DRAFT:
            return {"ok": False, "error": "只有「待派发」状态的任务可以修改"}
        missing = prompt_gen.validate({"title": title, "description": description},
                                      ["title", "description"])
        if missing:
            return {"ok": False, "error": "缺少必填项：" + "、".join(missing)}

        # 改前备份旧提示词（覆盖式，保留最近一次修改前的版本）
        prompt_path = meta["prompt_path"]
        if os.path.isfile(prompt_path):
            try:
                shutil.copy2(prompt_path, prompt_path + ".bak")
            except OSError as e:
                return {"ok": False, "error": "备份旧提示词失败：" + str(e)}

        # 更新基础字段
        fields = {
            "title": str(title).strip(),
            "description": str(description).strip(),
            "code_dirs": normalize_paths(code_dirs),
            "write_dirs": normalize_paths(write_dirs if write_dirs is not None else code_dirs),
            "must_read_docs": list(must_read_docs or []),
            "auto_rework": bool(auto_rework),
            "rework_mode": self._safe_rework_mode(rework_mode, bool(auto_rework)),
            "plan_gate": safe_plan_gate(plan_gate),
            "scope_baseline": [],
            "scope_baseline_captured": False,
        }
        tpl = self._safe_template(template_name)
        if str(meta.get("source") or "") != "zentao":
            fields["template_name"] = tpl
        else:
            tpl = "禅道bug修复.md"
        meta = store.update_task(task_id, **fields) or meta

        # 图片：只新增，不删除目录里已有的文件（用户可能自己放过图）
        dest = image_dir(task_id)
        os.makedirs(dest, exist_ok=True)
        current = list(meta.get("images") or [])
        if images_json:
            try:
                incoming = json.loads(images_json) if isinstance(images_json, str) else list(images_json or [])
            except (ValueError, TypeError):
                incoming = []
            for src in incoming or []:
                src = str(src or "").strip()
                if not src or not os.path.isfile(src):
                    continue
                ext = os.path.splitext(src)[1].lower()
                if ext not in IMAGE_EXTS:
                    continue
                # 已是本任务目录里的图，跳过（保留原文件名）
                if os.path.dirname(os.path.abspath(src)) == os.path.abspath(dest):
                    name = os.path.basename(src)
                    if name not in current:
                        current.append(name)
                    continue
                idx = len(current) + 1
                name = str(idx).zfill(2) + "_" + os.path.basename(src)
                name = "".join(ch for ch in name if ch not in '\\/:*?"<>|')
                shutil.copy2(src, os.path.join(dest, name))
                current.append(name)
        meta = store.update_task(task_id, images=current) or meta

        # 润色信息：有就更新，没有就保留原值
        polish = {}
        if polish_json:
            try:
                polish = json.loads(polish_json) if isinstance(polish_json, str) else dict(polish_json or {})
            except (ValueError, TypeError):
                polish = {}
        if polish.get("complexity"):
            model = str(polish.get("model") or "").strip()
            meta = store.update_task(task_id, **{
                "original_description": str(polish.get("original") or description).strip(),
                "polished_description": str(polish.get("polished") or "").strip(),
                "complexity": str(polish.get("complexity") or "").strip(),
                "complexity_reason": str(polish.get("reason") or "").strip(),
                "recommended_model": model,
                "chosen_model": model,
            }) or meta

        # 重新生成提示词（不备份二次，旧版已在开头备份）
        refresh_knowledge_refs(task_id)
        meta = store.get_task(task_id) or meta
        text = with_cards(meta, prompt_gen.make_task_prompt(meta, CONFIG, tpl))
        store.write_text(prompt_path, text)
        return {"ok": True, "task": meta, "template": tpl,
                "backup": prompt_path + ".bak"}

    def create_task(self, title, description, code_dirs, must_read_docs, polish_json="",
                    auto_rework=False, images_json="", handoff_json="", template_name="",
                    rework_mode="", write_dirs=None, plan_gate=""):
        required = {"title": title, "description": description}
        missing = prompt_gen.validate(required, ["title", "description"])
        if missing:
            return {"ok": False, "error": "缺少必填项：" + "、".join(missing)}
        # G4：润色结果随任务落档（前端传 JSON 字符串；不传的旧调用完全兼容）
        polish = {}
        if polish_json:
            try:
                polish = json.loads(polish_json) if isinstance(polish_json, str) else dict(polish_json or {})
            except (ValueError, TypeError):
                polish = {}
        meta = store.create_task(
            title=title.strip(),
            description=description.strip(),
            code_dirs=normalize_paths(code_dirs),
            must_read_docs=must_read_docs or CONFIG.get("must_read_docs", []),
            write_dirs=normalize_paths(write_dirs if write_dirs is not None else code_dirs),
            summary_path_hint="",
            auto_rework=bool(auto_rework),
        )
        meta = store.update_task(meta["id"],
                                 rework_mode=self._safe_rework_mode(rework_mode, bool(auto_rework)),
                                 plan_gate=safe_plan_gate(plan_gate)) or meta
        if polish.get("complexity"):
            model = str(polish.get("model") or "").strip()
            meta = store.update_task(meta["id"], **{
                "original_description": str(polish.get("original") or description).strip(),
                "polished_description": str(polish.get("polished") or "").strip(),
                "complexity": str(polish.get("complexity") or "").strip(),
                "complexity_reason": str(polish.get("reason") or "").strip(),
                "recommended_model": model,
                "chosen_model": model,
            }) or meta
        # 任务图片：复制进任务档案袋的 images 目录，保证路径稳定、档案自包含。
        # 即使本次没选图也先把目录建好，之后用户可自己往里放图。
        dest = image_dir(meta["id"])
        os.makedirs(dest, exist_ok=True)
        copied = []
        originals = []
        if images_json:
            try:
                originals = json.loads(images_json) if isinstance(images_json, str) else list(images_json or [])
            except (ValueError, TypeError):
                originals = []
        for i, src in enumerate(originals or [], 1):
            src = str(src or "").strip()
            if not src or not os.path.isfile(src):
                continue
            ext = os.path.splitext(src)[1].lower()
            if ext not in IMAGE_EXTS:
                continue
            name = str(i).zfill(2) + "_" + os.path.basename(src)
            name = "".join(ch for ch in name if ch not in '\\/:*?"<>|')
            shutil.copy2(src, os.path.join(dest, name))
            copied.append(name)
        meta = store.update_task(meta["id"], images=copied,
                                  image_original_paths=list(originals or [])) or meta

        # 禅道来源：把交接信息落进 meta，并用禅道修复模板生成提示词
        handoff = {}
        if handoff_json:
            try:
                handoff = json.loads(handoff_json) if isinstance(handoff_json, str) else dict(handoff_json or {})
            except (ValueError, TypeError):
                handoff = {}
        # 手动任务：使用用户在下拉里选的模板；非法/空值回退到通用模板。
        # 模板名只允许纯文件名，防止路径穿越。
        chosen = str(template_name or "").strip()
        if chosen and os.path.basename(chosen) == chosen and chosen.lower().endswith(".md"):
            tpl_path = os.path.join(ROOT, "templates", chosen)
            if os.path.isfile(tpl_path):
                template_name = chosen
            else:
                template_name = "通用开发任务.md"
        else:
            template_name = "通用开发任务.md"
        if str(handoff.get("source") or "") == "zentao":
            meta = store.update_task(meta["id"], **{
                "source": "zentao",
                "bug_id": str(handoff.get("bug_id") or ""),
                "bug_title": str(handoff.get("bug_title") or ""),
                "bug_link": str(handoff.get("bug_link") or ""),
                "bug_priority": str(handoff.get("bug_priority") or ""),
                "zentao_status": str(handoff.get("zentao_status") or ""),
            }) or meta
            template_name = "禅道bug修复.md"

        # 记录本次用的模板，供后续「修改任务」回填
        meta = store.update_task(meta["id"], template_name=template_name) or meta
        refresh_knowledge_refs(meta["id"])
        meta = store.get_task(meta["id"]) or meta
        prompt = with_cards(meta, prompt_gen.make_task_prompt(meta, CONFIG, template_name))
        store.write_text(meta["prompt_path"], prompt)
        return {"ok": True, "task": meta}

    def continue_task(self, task_id, message):
        """在原有 CLI 会话里追加需求：不改 prompt.md，只留追加记录并续接执行。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        text = str(message or "").strip()
        if not text:
            return {"ok": False, "error": "请填写要追加的需求"}
        if len(text) > 8000:
            return {"ok": False, "error": "追加需求太长，请控制在 8000 字以内"}
        if task_busy(task_id):
            return {"ok": False, "error": "该任务正在执行或审核中，请等结束后再追加"}
        sid = str(meta.get("session_id") or "")
        if not sid:
            return {"ok": False, "error": "这个任务没有可续接的 CLI 会话，请先自动派发一次"}
        current = selected_dispatcher()
        if str(meta.get("session_dispatcher") or "") != current:
            return {"ok": False, "error": "原会话属于 " + str(meta.get("session_dispatcher") or "未知") +
                    "，当前自动派发工具是 " + current + "，请在设置里切回后再继续对话"}
        try:
            path = os.path.join(store.task_folder(task_id), "followup.md")
            old = store.read_text(path)
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            block = "\n\n---\n\n## 追加需求 · " + now + "\n\n" + text + "\n"
            store.write_text(path, (old.rstrip() + block).lstrip("\n"))
            round_no = int(meta.get("followup_count") or 0) + 1
            store.update_task(task_id, followup_message=text, followup_count=round_no,
                              last_followup_at=now)
            audit_event(task_id, "followup_requested",
                        {"round": round_no, "chars": len(text), "session": sid[:8]})
            return self.dispatch(task_id, mode="followup")
        except Exception as e:
            return {"ok": False, "error": "继续对话失败：" + str(e)}

    def get_prompt(self, task_id):
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        return {"ok": True, "text": store.read_text(meta["prompt_path"])}

    def copy_prompt(self, task_id):
        """把提示词写入剪贴板，供手动粘到 codex 客户端。用 Unicode API 避免中文乱码。"""
        sync_cards_prompt(task_id)
        ensure_scope_baseline(task_id)  # 手动客户端开始前补抓基线，任务生成时不再等 SVN
        r = self.get_prompt(task_id)
        if not r.get("ok"):
            return r
        plain = plain_text_for_client(with_client_convention(r["text"]))
        try:
            set_clipboard_unicode(plain)
            return {"ok": True, "text": plain}
        except Exception as e:
            return {"ok": False, "error": "复制失败：" + str(e), "text": plain}

    def open_codex_client(self, task_id):
        """按设置打开客户端；Codex 预填会话，其它客户端打开应用并复制纯文本提示词。"""
        sync_cards_prompt(task_id)
        ensure_scope_baseline(task_id)  # 手动客户端开始前补抓基线，任务生成时不再等 SVN
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        cwd = working_dir_for(meta)
        if not os.path.isdir(cwd):
            return {"ok": False, "error": "代码目录不存在：" + cwd}
        prompt = plain_text_for_client(
            with_client_convention(store.read_text(meta.get("prompt_path", "")))
        ).strip()
        if not prompt:
            return {"ok": False, "error": "任务提示词为空，无法打开客户端"}
        try:
            client = selected_client()
            if client == "codex":
                uri = "codex://threads/new?" + urllib.parse.urlencode(
                    {"path": os.path.abspath(cwd), "prompt": prompt},
                    quote_via=urllib.parse.quote,
                )
                os.startfile(uri)
                label = "Codex"
            else:
                protocol = "dsh://open" if client == "deepseek" else "workbuddy://home"
                os.startfile(protocol)
                if client == "deepseek":
                    paste_into_deepseek(prompt)
                else:
                    paste_into_client(prompt, ["WorkBuddy.exe"])
                label = "DeepSeek Harness" if client == "deepseek" else "WorkBuddy"
            log_progress("▸ 已打开 " + label + " 客户端并自动粘贴任务：" + cwd)
            return {"ok": True, "client": client, "client_app": client, "cwd": cwd,
                    "prompt_length": len(prompt), "copied": client != "codex"}
        except Exception as e:
            return {"ok": False, "error": "打开客户端失败：" + str(e)}

    def copy_rework_instruction(self, task_id):
        """从审核报告里摘出问题清单，生成一句可直接粘到 Codex 客户端的精简返工指令。
        不写任何任务文件、不改状态；只把短指令放进剪贴板。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        report = store.read_text(meta["review_path"]).strip()
        if not report:
            return {"ok": False, "error": "没有审核报告，无法生成精简指令"}
        try:
            points = review_points(report)
            if points:
                numbered = "\n".join("%d. %s" % (i + 1, p) for i, p in enumerate(points))
                instruction = (
                    "请按下面的审核意见修改本任务代码：\n%s\n\n"
                    "完整审核报告：%s\n"
                    "要求：只改原提示词里列出的代码目录，严格遵守必读文档；"
                    "改完把总结写回 %s，没做的如实写，不要虚报完成。"
                ) % (numbered, meta["review_path"], meta["summary_path"])
            else:
                instruction = (
                    "请读取 %s 的审核意见，逐条修复其中列出的问题；"
                    "只改 %s 里列出的代码目录，严格遵守必读文档；"
                    "改完把总结写回 %s，没做的如实写，不要虚报完成。"
                ) % (meta["review_path"], meta["prompt_path"], meta["summary_path"])
            instruction = plain_text_for_client(instruction)
            set_clipboard_unicode(instruction)
            return {"ok": True, "text": instruction, "points": len(points)}
        except Exception as e:
            return {"ok": False, "error": "复制精简指令失败：" + str(e)}

    def copy_client_rework_instruction(self, task_id):
        """审核打回后给客户端原会话用的续改指令：只复制文字，不改 prompt.md；
        同一份审核报告重复复制不重复计轮，新一轮审核才记一轮返工历史。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        report = store.read_text(meta["review_path"]).strip()
        if not report:
            return {"ok": False, "error": "没有审核报告，无法生成续改指令"}
        try:
            points = review_points(report)
            if points:
                numbered = "\n".join("%d. %s" % (i + 1, p) for i, p in enumerate(points))
                issue_text = "审核意见（逐条修复）：\n" + numbered
            else:
                issue_text = "审核意见：请打开完整审核报告，逐条修复其中列出的问题。"
            instruction = (
                "继续修改本任务（贴到客户端原会话，不要新开任务）。\n\n"
                + issue_text + "\n\n"
                + "完整审核报告：" + str(meta["review_path"]) + "\n\n"
                + "请按客户端对话约定继续：\n"
                + "1. 先逐条说明你打算怎么改，停下来等我确认；不要直接改代码。\n"
                + "2. 我说「按方案实施」后才开始修改，只改原提示词列出的代码目录，严格遵守必读文档。\n"
                + "3. 实施阶段不要写 summary.md 和 structured.json。\n"
                + "4. 我说「提交成果」时，才覆盖式重写 summary.md 和 structured.json；"
                "总结要写清本轮修了审核意见里的哪几条，以及任务的最终状态。\n"
                + "5. 没做的如实写，不要虚报完成；写完后提醒我回任务台点「审核」。\n"
            )
            instruction = plain_text_for_client(instruction)
            set_clipboard_unicode(instruction)
            # 同一份审核报告重复点按钮只复制指令，不重复加轮次；报告更新才算新一轮。
            try:
                st = os.stat(meta["review_path"])
                review_key = "%s|%s|%s" % (meta["review_path"], int(st.st_mtime), st.st_size)
            except OSError:
                review_key = meta["review_path"] + "|" + str(len(report))
            same_review = meta.get("client_rework_key") == review_key
            round_no = int(meta.get("rework_count") or 0)
            if not same_review:
                round_no += 1
                store.update_task(task_id, rework_count=round_no, client_rework_key=review_key)
                self._append_rework_history(meta, round_no, report, instruction, "client")
            audit_event(task_id, "client_rework_instruction_copied",
                        {"round": round_no, "points": len(points), "duplicate": same_review})
            return {"ok": True, "text": instruction, "points": len(points), "round": round_no}
        except Exception as e:
            return {"ok": False, "error": "复制续改指令失败：" + str(e)}

    def open_folder(self, task_id=None):
        target = store.task_folder(task_id) if task_id else ROOT
        if not os.path.isdir(target):
            return {"ok": False, "error": "目录不存在：" + target}
        try:
            os.startfile(target)
        except Exception:
            subprocess.Popen(["explorer.exe", target], shell=False)
        return {"ok": True, "path": target}

    def delete_task(self, task_id):
        """删除任务（含文件夹与索引）。运行中的任务不允许删除。"""
        if task_busy(task_id) or queue_position(task_id):
            return {"ok": False, "error": "任务正在执行或排队中，无法删除"}
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        audit_event(task_id, "task_delete_requested", {"title": meta.get("title", "")})
        ok = store.delete_task(task_id)
        return {"ok": ok, "error": "" if ok else "删除失败"}

    # ---------- 自动派发 ----------
    @staticmethod
    def _stage_for(meta, mode):
        """派发模式 → 执行阶段。dispatch 按方案关卡决定先出方案（plan）还是直接实施（full）。"""
        if mode in ("plan_revise", "impl", "rework", "followup"):
            return mode
        return "plan" if plan_gate_on(meta) else "full"

    def dispatch(self, task_id, mode="dispatch"):
        """派发任务：空闲且满足互斥条件就立即启动，否则进入内存队列等待补位。
        mode：dispatch=新派发 / plan_revise=修改方案 / impl=批准后实施 / rework=返工。"""
        if mode == "dispatch":
            sync_cards_prompt(task_id)
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        if mode in ("dispatch", "followup") and meta.get("status") == store.STATUS_PLAN_REVIEW:
            return {"ok": False, "error": "这个任务的方案正在等你审阅，请到详情的「方案」页批准或修改"}
        if mode == "followup":
            sid = str(meta.get("session_id") or "")
            if not sid:
                return {"ok": False, "error": "这个任务没有可续接的 CLI 会话，请先自动派发一次"}
            current = selected_dispatcher()
            if str(meta.get("session_dispatcher") or "") != current:
                return {"ok": False, "error": "原会话属于 " + str(meta.get("session_dispatcher") or "未知") +
                        "，当前自动派发工具是 " + current + "，请在设置里切回后再继续对话"}
        with RUNS_LOCK:
            slot = RUNS.get(task_id)
            if slot and slot["state"]["status"] == "running":
                return {"ok": False, "error": "该任务已在执行中"}
        if any_proc_alive(task_id):
            return {"ok": False, "error": "该任务上一次的进程还没退出，请稍候或先中断"}
        cwd = working_dir_for(meta)
        if not os.path.isdir(cwd):
            return {"ok": False, "error": "代码目录不存在：" + cwd}
        ok, reason = can_start(task_id, cwd)
        if not ok:
            pos = enqueue(task_id, reason, action=mode)
            store.update_task(task_id, status=store.STATUS_QUEUED, error=reason,
                              queue_reason=reason, queue_pos=pos)
            audit_event(task_id, "task_queued", {"reason": reason, "action": mode, "queue_pos": pos})
            return {"ok": True, "task_id": task_id, "queued": True,
                    "queue_pos": pos, "reason": reason}
        return self._launch(task_id, mode)

    def _launch(self, task_id, mode="dispatch"):
        """真正启动一个任务：建立独立运行槽，并把执行线程绑定到该任务。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        stage = self._stage_for(meta, mode)
        dispatcher = selected_dispatcher()
        if dispatcher == "codex":
            runner = CONFIG.get("codex_runner")
            if not runner or not os.path.exists(runner):
                return {"ok": False, "error": "找不到 codex_run.py：" + str(runner)}
        elif not resolve_executable(CONFIG.get("claude_exe"), "claude"):
            return {"ok": False, "error": "找不到 Claude CLI"}
        cwd = working_dir_for(meta)
        if not os.path.isdir(cwd):
            return {"ok": False, "error": "代码目录不存在：" + cwd}
        dequeue(task_id)

        # 派发前记录 SVN 基线与文件状态，供审核和 G01 范围检查使用。
        # 方案阶段只读；批准实施时会再记录一次，基线以实施开始时为准。
        base_rev = svn_revision(cwd)
        scope_baseline = capture_scope_baseline(meta)
        fields = dict(svn_base_revision=base_rev, scope_baseline=scope_baseline,
                      scope_baseline_captured=True, queue_reason="", queue_pos=0,
                      write_dirs=normalize_paths(meta.get("write_dirs") or meta.get("code_dirs")))
        if stage == "plan":
            # 新派发出方案：新开会话，轮次从 1 开始
            fields.update(plan_round=1, plan_approved=False, plan_notes="",
                          session_id="", session_dispatcher="")
        elif stage == "plan_revise":
            fields.update(plan_round=int(meta.get("plan_round") or 0) + 1)
        elif stage == "impl":
            fields.update(plan_impl_pending=False)
        elif stage == "full":
            fields.update(session_id="", session_dispatcher="")
        elif stage == "followup":
            fields.update(score=None, scope_violations=[])
        store.update_task(task_id, **fields)
        meta = store.get_task(task_id) or meta
        if stage == "followup":
            store.write_text(meta["summary_path"], "")
            store.write_text(meta.get("structured_path") or
                             os.path.join(os.path.dirname(meta["summary_path"]), "structured.json"), "")
        if stage == "plan" and store.read_text(self._plan_history_path(meta)).strip():
            self._append_plan_history(meta, "## 重新派发，重新出方案 · " + time.strftime("%Y-%m-%d %H:%M:%S"))
        planning = stage in ("plan", "plan_revise")
        dispatcher_label = "Codex CLI" if dispatcher == "codex" else "Claude CLI"
        stage_text = {
            "plan": "出方案（只读）",
            "plan_revise": "修改方案（只读，第 " + str(meta.get("plan_round") or 0) + " 版）",
            "impl": "按已批准的方案实施",
            "rework": "返工",
            "followup": "继续对话（追加需求）",
            "full": "直接实施",
        }[stage]
        # 先改任务状态再换运行槽：否则轮询回收可能看到旧的终态（如「方案待审」）把新槽回收掉
        store.update_task(task_id, status=store.STATUS_PLANNING if planning else store.STATUS_RUNNING,
                          error="", svn_base_revision=base_rev)
        with RUNS_LOCK:
            slot = new_run_slot(task_id)
            slot["state"].update(
                task_id=task_id, phase="plan" if planning else "codex", status="running", cwd=cwd,
                progress=["▸ 准备派发 " + dispatcher_label + " · " + stage_text,
                          "▸ 工作目录：" + cwd,
                          "▸ SVN 基线：r" + (base_rev or "未取得")], error="")
            RUNS[task_id] = slot
        audit_event(task_id, "dispatch_started", {
            "dispatcher": dispatcher, "cwd": cwd, "svn_base_revision": base_rev, "stage": stage
        })

        def worker():
            with task_context(task_id):
                self._run_stage(meta, stage, cwd)

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "task_id": task_id, "queued": False, "stage": stage}

    def _reap_finished(self):
        """统一回收已到终态且无存活进程的任务槽，再补位队列。
        放在轮询里集中处理，覆盖执行失败、审核完成、越界、中断等全部终结分支。"""
        finished = []
        with RUNS_LOCK:
            for tid, slot in list(RUNS.items()):
                if tid == "__main__":
                    continue
                meta = store.get_task(tid)
                if meta and meta.get("status") not in TERMINAL_STATUSES:
                    continue
                if any_proc_alive(tid):
                    continue
                RUNS.pop(tid, None)
                finished.append(tid)
        if finished:
            self._drain_queue()
        return finished

    def _drain_queue(self):
        """从队列取可启动的任务补位，直到槽位满或队列为空。"""
        while running_count() < max_concurrency():
            with QUEUE_LOCK:
                candidate = None
                for tid in QUEUE:
                    meta = store.get_task(tid)
                    if not meta:
                        continue
                    ok, reason = can_start(tid, working_dir_for(meta))
                    if ok:
                        candidate = tid
                        break
                    store.update_task(tid, queue_reason=reason)
                if candidate is None:
                    return
            action = QUEUE_ACTIONS.get(candidate, "dispatch")
            dequeue(candidate)  # 先出队，避免启动失败时同一任务被反复补位
            result = (self._launch_review(candidate) if action == "review"
                      else self._launch(candidate, action))
            if not result.get("ok"):
                back = (store.STATUS_PLAN_REVIEW if action in ("plan_revise", "impl")
                        else store.STATUS_FAILED)
                store.update_task(candidate, status=back,
                                  error=result.get("error", "队列启动失败"))

    def cancel_queue(self, task_id):
        """取消排队中的任务，回到待派发。"""
        with QUEUE_LOCK:
            if task_id not in QUEUE:
                return {"ok": False, "error": "该任务不在排队队列中"}
            action = QUEUE_ACTIONS.pop(task_id, "dispatch")
            QUEUE.remove(task_id)
        if action in ("plan_revise", "impl"):
            store.update_task(task_id, status=store.STATUS_PLAN_REVIEW, error="",
                              queue_reason="", queue_pos=0,
                              plan_approved=False, plan_impl_pending=False)
        else:
            store.update_task(task_id, status=store.STATUS_DRAFT, error="",
                              queue_reason="", queue_pos=0)
        audit_event(task_id, "task_dequeued", {})
        self._drain_queue()
        back = store.STATUS_PLAN_REVIEW if action in ("plan_revise", "impl") else store.STATUS_DRAFT
        return {"ok": True, "task_id": task_id, "status": back}

    def _finalize_execution(self, meta, code, summary_text, reply, label):
        """执行完成后的公共收尾：总结兜底、结构化数据、进入审核。"""
        if INTERRUPTED.get("codex"):
            store.update_task(meta["id"], status=store.STATUS_FAILED, error="已中断")
            STATE.update(status="error", error="已中断")
            return
        if code != 0:
            raise RuntimeError(label + " 退出码 " + str(code) + (("：" + summary_text[:120]) if summary_text else ""))
        structured = read_structured_summary(meta) if CONFIG.get("structured_summary", True) else None
        reply_json = parse_structured_summary(reply)
        if not structured and reply_json:
            structured = reply_json
        if not summary_text:
            if reply_json:
                parts = ["## 任务总结（由结构化数据生成）", ""]
                parts.append("**完成情况**：" + ("已完成" if reply_json.get("completed") else "未完成"))
                parts.append("**做了什么**：" + str(reply_json.get("summary", "")))
                cf = reply_json.get("changed_files") or []
                parts.append("**改动文件**：" + ("、".join(cf) if cf else "无"))
                parts.append("**验证**：" + str(reply_json.get("verification", "无")))
                parts.append("**遗留问题**：" + str(reply_json.get("remaining_issues", "无")))
                parts.append("**风险等级**：" + str(reply_json.get("risk_level", "未知")))
                summary_text = "\n".join(parts)
            elif reply:
                summary_text = reply
            if summary_text:
                store.write_text(meta["summary_path"], summary_text)
                log_progress("▸ summary.md 未写入，已用 " + label + " 回复兜底归档")
        if not summary_text:
            raise RuntimeError(label + " 未写总结（summary.md 与最终回复均为空），判为执行失败")
        store.update_task(meta["id"], structured_summary=structured)
        audit_event(meta["id"], "execution_finished", {
            "runner": label, "exit_code": code, "summary_exists": bool(summary_text)
        })
        scope = check_execution_scope(meta)
        if scope["violations"]:
            detail = "；".join(scope["violations"][:20])
            if len(scope["violations"]) > 20:
                detail += "；另有 " + str(len(scope["violations"]) - 20) + " 个文件"
            error = "发现任务声明外改动，已暂停审核：" + detail
            store.update_task(meta["id"], status=store.STATUS_SCOPE_BLOCKED,
                              error=error, scope_violations=scope["violations"])
            audit_event(meta["id"], "scope_violation_detected", {
                "paths": scope["violations"][:50]
            })
            STATE.update(status="error", error=error,
                         progress=list(STATE.get("progress") or []) + ["✗ " + error])
            push_notification("failed", meta, "越界改动，已暂停审核")
            return
        store.update_task(meta["id"], status=store.STATUS_REVIEWING,
                          scope_violations=[])
        audit_event(meta["id"], "review_started", {"trigger": "automatic"})
        log_progress("▸ " + label + " 完成，总结已归档，范围检查通过，准备审核")
        self._start_review(meta)

    # ---------- 执行阶段（方案 / 实施 / 返工）----------
    def _stage_message(self, meta, stage, resume):
        """生成本轮发给执行工具的内容。续接会话只发增量指令；新开会话要带全上下文。"""
        base = store.read_text(meta["prompt_path"])
        notes = str(meta.get("plan_notes") or "")
        round_no = int(meta.get("plan_round") or 1)
        if stage == "plan":
            return prompt_gen.make_plan_prompt(base)
        if stage == "plan_revise":
            if resume:
                return prompt_gen.make_plan_revise_message(notes, round_no)
            return prompt_gen.make_plan_prompt(base, store.read_text(plan_path_of(meta)), notes, round_no)
        if stage == "impl":
            if resume:
                return prompt_gen.make_plan_approved_message(meta, notes)
            return prompt_gen.make_plan_approved_message(meta, notes, base, store.read_text(plan_path_of(meta)))
        if stage == "followup":
            extra = str(meta.get("followup_message") or "").strip()
            if not extra:
                raise RuntimeError("继续对话缺少追加需求内容")
            return (
                "用户在原会话里追加了新需求，请接着刚才已经完成的工作继续：\n\n"
                + extra + "\n\n"
                + "要求：\n"
                + "1. 先简要确认追加要求，然后直接继续修改，不要重复已经完成的工作。\n"
                + "2. 只改任务声明的可写目录，严格遵守必读文档，保持原有编码和换行。\n"
                + "3. 完成后覆盖式重写 summary.md 和 structured.json，总结要同时覆盖原始任务和这次追加后的最终状态。\n"
                + "4. 没做的如实写，不要虚报完成。"
            )
        return base  # full / rework：prompt.md 本身就是完整指令

    def _run_stage(self, meta, stage, cwd):
        """统一执行入口。方案阶段只读，跑完存 plan.md；其余阶段可写，跑完进入总结与审核。"""
        planning = stage in ("plan", "plan_revise")
        try:
            meta = store.get_task(meta["id"]) or meta
            dispatcher = selected_dispatcher()
            label = "Codex" if dispatcher == "codex" else "Claude CLI"
            sid = str(meta.get("session_id") or "")
            can_resume = (stage in ("plan_revise", "impl", "rework", "followup") and sid
                          and meta.get("session_dispatcher") == dispatcher)
            resume_id = sid if can_resume else ""
            if stage == "followup" and not resume_id:
                raise RuntimeError("继续对话需要有效的原会话，请重新自动派发后再试")
            if stage in ("plan_revise", "impl", "rework", "followup"):
                log_progress("▸ 续接原会话 " + sid[:8] if resume_id
                             else "▸ 没有可续接的会话，新开会话并带上完整上下文")
            message = self._stage_message(meta, stage, bool(resume_id))
            started = time.time()
            code, reply, new_sid = self._exec_dispatcher(meta, dispatcher, cwd, message,
                                                         planning, resume_id)
            # 续接很快就失败且没有回复，多半是会话已失效；跑了很久才失败的不重试，避免时间翻倍
            if (resume_id and stage != "followup" and code != 0 and not reply and not INTERRUPTED.get("codex")
                    and time.time() - started < 90):
                log_progress("▸ 续接会话失败，改为新开会话重试一次")
                message = self._stage_message(meta, stage, False)
                code, reply, new_sid = self._exec_dispatcher(meta, dispatcher, cwd, message,
                                                             planning, "")
            if new_sid:
                store.update_task(meta["id"], session_id=new_sid, session_dispatcher=dispatcher)
            meta = store.get_task(meta["id"]) or meta
            if planning:
                self._finalize_plan(meta, stage, code, reply, label)
                return
            if reply:
                store.write_text(meta["agent_reply_path"], reply)
            summary_text = store.read_text(meta["summary_path"]).strip()
            self._finalize_execution(meta, code, summary_text, reply, label)
        except Exception as e:
            if stage == "plan_revise" and store.read_text(plan_path_of(meta)).strip():
                # 修改方案失败时保留上一版方案，仍可批准或再改
                store.update_task(meta["id"], status=store.STATUS_PLAN_REVIEW,
                                  plan_round=max(1, int(meta.get("plan_round") or 1) - 1),
                                  error="修改方案失败，已保留上一版方案：" + str(e))
            else:
                store.update_task(meta["id"], status=store.STATUS_FAILED, error=str(e))
            STATE.update(status="error", error=str(e))
            push_notification("failed", meta, ("出方案失败：" if planning else "执行失败：") + str(e))

    def _exec_dispatcher(self, meta, dispatcher, cwd, message, read_only, resume_id):
        if dispatcher == "codex":
            runner = str(CONFIG.get("codex_runner") or "").strip()
            if runner and not os.path.isabs(runner):
                runner = os.path.join(ROOT, runner)
            return self._exec_codex(meta, runner, cwd, message, read_only, resume_id)
        exe = resolve_executable(CONFIG.get("claude_exe"), "claude")
        if not exe:
            raise RuntimeError("找不到 Claude CLI")
        return self._exec_claude(meta, exe, cwd, message, read_only, resume_id)

    def _exec_claude(self, meta, claude_exe, cwd, prompt, read_only, resume_id):
        """跑一次 Claude CLI，返回 (退出码, 最终回复, 会话号)。"""
        task_folder = store.task_folder(meta["id"])
        sync_task_images(meta)
        sandbox = "read-only" if read_only else str(CONFIG.get("claude_sandbox") or "workspace-write").strip().lower()
        if sandbox == "read-only":
            permission = "default"
            tools = "Read,Glob,Grep"
        elif sandbox == "danger-full-access":
            permission = "bypassPermissions"
            tools = "Read,Write,Edit,Glob,Grep,Bash"
        else:
            permission = "acceptEdits"
            tools = "Read,Write,Edit,Glob,Grep,Bash"
        cmd = [claude_exe, "-p", prompt]
        if resume_id:
            cmd += ["--resume", resume_id]
        cmd += ["--output-format", "stream-json", "--verbose",
                "--permission-mode", permission,
                "--allowedTools", tools,
                "--add-dir", task_folder]
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", cwd=cwd, env=env, bufsize=1,
            creationflags=CREATE_NO_WINDOW,
        )
        PROCS["codex"] = proc

        def drain_err():
            for raw in proc.stderr:
                line = raw.rstrip()
                if line:
                    log_progress("· " + line[:160])

        te = threading.Thread(target=drain_err, daemon=True)
        te.start()
        events = []
        reply = ""
        sid = ""
        for raw in proc.stdout:
            line = raw.rstrip()
            if not line:
                continue
            events.append(line)
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    sid = str(obj.get("session_id") or sid)
                    if obj.get("type") == "result":
                        reply = str(obj.get("result") or "")
                message = format_claude_progress(obj)
            except Exception:
                message = "· " + line[:160]
            if message:
                log_progress(message)
        code = proc.wait()
        te.join(timeout=2)
        PROCS["codex"] = None
        name = "claude-plan-events.jsonl" if read_only else "claude-events.jsonl"
        store.write_text(os.path.join(task_folder, name), "\n".join(events))
        return code, reply, sid

    def _exec_codex(self, meta, runner, cwd, prompt, read_only, resume_id):
        """跑一次 Codex（经 codex_run.py），返回 (退出码, 最终回复, 线程号)。
        续接时 exec resume 不接受 -s/--add-dir，沙箱和额外可写目录改用 -c 覆盖。"""
        if not runner or not os.path.exists(runner):
            raise RuntimeError("找不到 codex_run.py：" + str(runner))
        py = CONFIG.get("python_exe", "python")
        task_folder = store.task_folder(meta["id"])
        task_images = sync_task_images(meta)
        image_folder = image_dir(meta["id"])
        sandbox = "read-only" if read_only else CONFIG.get("codex_sandbox", "workspace-write")
        reply_path = os.path.join(task_folder, "plan-reply.md") if read_only else meta["agent_reply_path"]
        events_path = os.path.join(task_folder, "codex-plan-events.jsonl" if read_only else "codex-events.jsonl")
        if os.path.exists(reply_path):
            os.remove(reply_path)  # 防止读到上一轮的旧回复
        cmd = [py, runner, "-C", cwd]
        if resume_id:
            cmd += ["--session", resume_id, "-c", 'sandbox_mode="' + sandbox + '"']
            if sandbox == "workspace-write":
                roots = json.dumps([task_folder.replace("\\", "/")], ensure_ascii=False)
                cmd += ["-c", "sandbox_workspace_write.writable_roots=" + roots]
        else:
            cmd += ["-s", sandbox]
            if not read_only:
                # 任务文件夹不在代码仓库内，需显式开放为额外可写目录，否则 Codex 写不了 summary.md
                cmd += ["--add-dir", task_folder]
        cmd += ["-o", reply_path,
                "--json-events", events_path,
                "--timeout", str(CONFIG.get("timeout_seconds", 1200))]
        # 不再传 --output-schema：它会强制 Codex 的最终回复变成 JSON。
        # 结构化 JSON 改由提示词要求写进任务文件夹的 structured.json，
        # 对话回复保持正常中文自然语言（见 prompt_gen.structured_tail）。
        # 续接会话时图片已在原会话上下文里，不重复附带。
        if not resume_id:
            for name in task_images:
                cmd += ["--image", os.path.join(image_folder, name)]
        cmd += ["-"]
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", cwd=cwd, env=env, bufsize=1,
            creationflags=CREATE_NO_WINDOW,
        )
        PROCS["codex"] = proc

        def drain_err():
            for raw in proc.stderr:
                line = raw.rstrip()
                if not line:
                    continue
                if any(k in line for k in ("codex_memories_write", "Reading additional input", "no such table")):
                    continue
                if line.startswith("▸") or line.startswith("✗") or "ERROR" in line or "error:" in line:
                    log_progress(line[:200])

        te = threading.Thread(target=drain_err, daemon=True)
        te.start()
        proc.stdin.write(prompt)
        proc.stdin.close()
        for raw in proc.stdout:
            line = raw.strip()
            if line:
                log_progress("· " + line[:160])
        code = proc.wait()
        te.join(timeout=2)
        PROCS["codex"] = None
        reply = store.read_text(reply_path).strip()
        thread_id = ""
        for line in store.read_text(events_path).splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "thread.started":
                thread_id = str(obj.get("thread_id") or "")
                break
        return code, reply, thread_id

    # ---------- 方案阶段 ----------
    @staticmethod
    def _plan_history_path(meta):
        return os.path.join(os.path.dirname(meta["prompt_path"]), "plan-history.md")

    def _append_plan_history(self, meta, block):
        """方案每一版、每条批注、批准记录都追加进 plan-history.md；失败只提示不影响主流程。"""
        try:
            path = self._plan_history_path(meta)
            old = store.read_text(path).rstrip()
            store.write_text(path, ((old + "\n\n---\n\n") if old else "") + block.strip() + "\n")
        except Exception as e:
            log_progress("▸ 写方案历史失败：" + str(e))

    def _finalize_plan(self, meta, stage, code, reply, label):
        """方案阶段收尾：最终回复存为 plan.md，转入「方案待审」并通知用户。"""
        round_no = int(meta.get("plan_round") or 1)
        has_old = bool(store.read_text(plan_path_of(meta)).strip())
        if INTERRUPTED.get("codex"):
            if stage == "plan_revise" and has_old:
                store.update_task(meta["id"], status=store.STATUS_PLAN_REVIEW,
                                  plan_round=max(1, round_no - 1),
                                  error="修改方案已中断，保留上一版方案")
            else:
                store.update_task(meta["id"], status=store.STATUS_FAILED, error="已中断")
            STATE.update(status="error", error="已中断")
            return
        if code != 0:
            raise RuntimeError(label + " 退出码 " + str(code) + (("：" + reply[:120]) if reply else ""))
        if not reply.strip():
            raise RuntimeError(label + " 没有返回方案内容")
        store.write_text(plan_path_of(meta), reply.strip() + "\n")
        self._append_plan_history(meta, "## 第 %d 版方案 · %s · %s\n\n%s" % (
            round_no, time.strftime("%Y-%m-%d %H:%M:%S"), label, reply.strip()))
        store.update_task(meta["id"], status=store.STATUS_PLAN_REVIEW, plan_approved=False,
                          plan_impl_pending=False, error="")
        audit_event(meta["id"], "plan_ready", {"round": round_no, "runner": label,
                                               "chars": len(reply)})
        STATE.update(status="done", phase="plan",
                     progress=list(STATE.get("progress") or []) + ["▸ 第 " + str(round_no) + " 版方案已生成，等待审阅"])
        push_notification("plan", meta, "第 " + str(round_no) + " 版方案已生成，请审阅")

    def approve_plan(self, task_id, notes=""):
        """批准方案：续接原会话切到可写，按方案实施；批注一起发给执行工具。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        if meta.get("status") != store.STATUS_PLAN_REVIEW:
            return {"ok": False, "error": "只有「方案待审」状态的任务可以批准方案"}
        if not store.read_text(plan_path_of(meta)).strip():
            return {"ok": False, "error": "方案文件为空，无法批准"}
        notes = str(notes or "").strip()
        store.update_task(task_id, plan_approved=True, plan_impl_pending=True, plan_notes=notes)
        self._append_plan_history(meta, "## 批准实施（第 %s 版）· %s\n\n%s" % (
            meta.get("plan_round") or 1, time.strftime("%Y-%m-%d %H:%M:%S"),
            ("附加批注：\n\n" + notes) if notes else "无附加批注"))
        audit_event(task_id, "plan_approved", {"round": meta.get("plan_round"), "notes": notes[:500]},
                    actor="user")
        r = self.dispatch(task_id, mode="impl")
        if not r.get("ok"):
            store.update_task(task_id, plan_approved=False, plan_impl_pending=False)
        return r

    def revise_plan(self, task_id, notes):
        """修改方案：续接原会话，只读，把批注发过去要求输出完整的新一版方案。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        if meta.get("status") != store.STATUS_PLAN_REVIEW:
            return {"ok": False, "error": "只有「方案待审」状态的任务可以修改方案"}
        notes = str(notes or "").strip()
        if not notes:
            return {"ok": False, "error": "请先写批注，说明方案要怎么改"}
        round_no = int(meta.get("plan_round") or 1)
        store.update_task(task_id, plan_notes=notes)
        self._append_plan_history(meta, "## 对第 %d 版方案的批注 · %s\n\n%s" % (
            round_no, time.strftime("%Y-%m-%d %H:%M:%S"), notes))
        audit_event(task_id, "plan_revise_requested", {"round": round_no, "notes": notes[:500]},
                    actor="user")
        r = self.dispatch(task_id, mode="plan_revise")
        if r.get("ok"):
            r["round"] = round_no + 1
            r["suggest_client"] = round_no + 1 >= 3
        return r

    # ---------- 审核 ----------
    def review(self, task_id):
        """单独触发审核（用于手动派发后补审），同样受并发上限与同目录互斥约束。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        if not store.read_text(meta["summary_path"]).strip():
            return {"ok": False, "error": "没有总结文件，无法审核"}
        with RUNS_LOCK:
            slot = RUNS.get(task_id)
            if slot and slot["state"]["status"] == "running":
                return {"ok": False, "error": "该任务正在执行或审核中"}
        if any_proc_alive(task_id):
            return {"ok": False, "error": "该任务上一次的进程还没退出，请稍候"}
        cwd = working_dir_for(meta)
        ok, reason = can_start(task_id, cwd)
        if not ok:
            pos = enqueue(task_id, reason, action="review")
            store.update_task(task_id, status=store.STATUS_QUEUED, error=reason,
                              queue_reason=reason, queue_pos=pos)
            audit_event(task_id, "task_queued", {"reason": reason, "action": "review", "queue_pos": pos})
            return {"ok": True, "task_id": task_id, "queued": True,
                    "queue_pos": pos, "reason": reason}
        return self._launch_review(task_id)

    def _launch_review(self, task_id):
        """真正启动一次独立审核，建立独立运行槽并绑定审核线程。"""
        meta = store.get_task(task_id)
        if not meta:
            return {"ok": False, "error": "任务不存在"}
        if CONFIG.get("structured_summary", True) and not meta.get("structured_summary"):
            obj = read_structured_summary(meta)
            if obj:
                store.update_task(task_id, structured_summary=obj)
        cwd = working_dir_for(meta)
        dequeue(task_id)
        with RUNS_LOCK:
            slot = new_run_slot(task_id)
            slot["state"].update(task_id=task_id, phase="review", status="running",
                                 cwd=cwd, progress=["▸ 准备启动审核"], error="")
            RUNS[task_id] = slot
        store.update_task(task_id, status=store.STATUS_REVIEWING)
        audit_event(task_id, "review_started", {"trigger": "manual"})
        with task_context(task_id):
            self._start_review(meta)
        return {"ok": True, "task_id": task_id, "queued": False}

    def _start_rework(self, meta, review_text, round_no):
        """审核打回后自动生成返工提示词并重新派发 Codex（形成 执行→审核→返工 闭环）。"""
        try:
            # 保留原始提示词（只保留第一次，后续返工不覆盖）
            original_path = meta["prompt_path"] + ".original"
            if not os.path.exists(original_path) and os.path.exists(meta["prompt_path"]):
                with open(meta["prompt_path"], "r", encoding="utf-8") as f:
                    with open(original_path, "w", encoding="utf-8") as g:
                        g.write(f.read())
            summary_text = store.read_text(meta["summary_path"])
            rework_prompt = with_cards(meta, prompt_gen.make_rework_prompt(meta, review_text, summary_text, round_no, CONFIG))
            store.write_text(meta["prompt_path"], rework_prompt)
            self._append_rework_history(meta, round_no, review_text, rework_prompt, "auto")
            # 清空上一轮总结，避免本轮 Codex 误以为是已完成的总结；
            # 同时重置基线到当前 revision，让本轮改动可精确追踪
            store.write_text(meta["summary_path"], "")
            fresh = store.get_task(meta["id"])
            new_rev = svn_revision(working_dir_for(fresh))
            # 直接设「执行中」：返工不经过 dispatch，否则整轮返工期间状态会停在「待派发」，
            # 与进度不一致，且崩溃时 A5 恢复逻辑无法识别这个中间态
            fresh = store.update_task(meta["id"], status=store.STATUS_RUNNING,
                                      rework_count=round_no,
                                      svn_base_revision=new_rev,
                                      scope_baseline=capture_scope_baseline(meta),
                                      scope_baseline_captured=True,
                                      scope_violations=[], error="")
            audit_event(meta["id"], "rework_started", {"round": round_no})
            # 重置派发相关状态（平时由 dispatch 做，这里直接调 _run_stage 需自己重置）
            INTERRUPTED["codex"] = False
            PROCS["codex"] = None
            dispatcher_label = "Codex CLI" if selected_dispatcher() == "codex" else "Claude CLI"
            STATE.update(task_id=meta["id"], phase="codex", status="running",
                         progress=["▸ 第 " + str(round_no) + " 轮返工，重新派发 " + dispatcher_label], error="",
                         review_result=None)
            log_progress("▸ 第 " + str(round_no) + " 轮返工提示词已生成，重新派发 " + dispatcher_label)
            # 直接复用派发链路（会再次触发审核，直至通过或达上限）
            self._run_stage(fresh, "rework", working_dir_for(fresh))
        except Exception as e:
            store.update_task(meta["id"], status=store.STATUS_FAILED, error="返工启动失败：" + str(e))
            STATE.update(status="error", error="返工启动失败：" + str(e))

    def _start_review(self, meta):
        sync_task_images(meta)  # 用户可能在任务建好后才手动放图，审核前同步一次
        audit = store.verify_audit_chain(meta["id"])
        if audit.get("enabled") and not audit.get("valid"):
            err = "审计链校验失败，已暂停审核：" + str(audit.get("error") or "未知错误")
            store.update_task(meta["id"], status=store.STATUS_FAILED, error=err)
            audit_event(meta["id"], "review_blocked_audit_invalid", {"error": audit.get("error", "")})
            STATE.update(status="error", phase="review", error=err)
            push_notification("failed", meta, "审计链异常，已暂停审核")
            return
        reviewer = selected_reviewer()
        if reviewer == "codex":
            reviewer_exe = resolve_executable(CONFIG.get("codex_exe"), "codex")
            reviewer_label = "Codex CLI"
        else:
            reviewer_exe = CONFIG.get("claude_exe")
            reviewer_label = "Claude CLI"
        if not reviewer_exe or (os.path.isabs(str(reviewer_exe)) and not os.path.exists(str(reviewer_exe))):
            err = "找不到 " + reviewer_label + "：" + str(reviewer_exe)
            store.update_task(meta["id"], status=store.STATUS_FAILED, error=err)
            STATE.update(status="error", phase="review", error=err)
            return
        cwd = working_dir_for(meta)
        # G01：越界改动不进入审核，等待用户处理。
        scope = check_execution_scope(meta)
        if scope["violations"]:
            detail = "；".join(scope["violations"][:20])
            error = "发现任务声明外改动，已暂停审核：" + detail
            store.update_task(meta["id"], status=store.STATUS_SCOPE_BLOCKED,
                              error=error, scope_violations=scope["violations"])
            STATE.update(status="error", phase="review", error=error,
                         progress=["✗ " + error])
            push_notification("failed", meta, "越界改动，已暂停审核")
            return
        # 生成 SVN 改动材料供审核：基线 revision → 本次精确 diff + 变更文件列表
        base_rev = meta.get("svn_base_revision") or ""
        diff = svn_build_diff(cwd, base_rev)
        store.write_text(meta["diff_path"], diff[:200000])

        review_prompt = prompt_gen.make_review_prompt(meta, CONFIG)
        store.write_text(meta["review_prompt_path"], review_prompt)

        STATE.update(phase="review", status="running", progress=["▸ 准备调用 " + reviewer_label + " 审核"], error="")
        INTERRUPTED["review"] = False
        PROCS["review"] = None
        # 审核工作根是代码仓库，而任务文件夹/必读文档都在任务管理台目录，必须显式加入可访问目录。
        extra = ["--add-dir", store.ROOT]
        images = os.path.join(store.ROOT, "output", "images")
        if os.path.isdir(images):
            extra += ["--add-dir", images]
        # Claude 使用工具白名单和显式禁用写/执行；Codex 使用 read-only 沙箱，不能混用参数。
        hard = review_hardening_args(CONFIG) if reviewer == "claude" else []
        if hard:
            extra += hard
            allowed = CONFIG.get("claude_allowed_tools") or []
            log_progress("▸ 审核权限硬化：仅允许 " + "、".join(allowed) + "，写文件/执行命令已禁用")

        def worker():
            try:
                if reviewer == "codex":
                    # Codex CLI 的 exec 模式从 stdin 接收审核提示词；read-only 沙箱下额外目录仍禁止写入。
                    cmd = [reviewer_exe, "exec", "--sandbox", "read-only"] + extra + ["-"]
                else:
                    cmd = [reviewer_exe, "-p", review_prompt, "--output-format", "stream-json",
                           "--verbose"] + extra
                env = os.environ.copy()
                env["PYTHONIOENCODING"] = "utf-8"
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE if reviewer == "codex" else subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace", cwd=cwd, env=env,
                    creationflags=CREATE_NO_WINDOW,
                )
                PROCS["review"] = proc
                final = ["", 0.0]

                def drain_out():
                    for raw in proc.stdout:
                        line = raw.rstrip()
                        if not line:
                            continue
                        if reviewer == "codex":
                            final[0] += line + "\n"
                            log_progress("▸ " + line.strip()[:160])
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        etype = ev.get("type")
                        if etype == "system" and ev.get("subtype") == "init":
                            sid = ev.get("session_id") or ""
                            if sid:
                                store.update_task(meta["id"], review_session=sid)
                            log_progress("▸ 审核会话已建立")
                        elif etype == "assistant":
                            for block in (ev.get("message", {}).get("content", []) or []):
                                if not isinstance(block, dict):
                                    continue
                                if block.get("type") == "tool_use":
                                    log_progress("▸ 审核调用 " + str(block.get("name", "工具"))[:60])
                                elif block.get("type") == "text" and block.get("text", "").strip():
                                    log_progress("▸ " + block["text"].strip()[:120])
                        elif etype == "result":
                            final[0] = ev.get("result", "") or ""
                            final[1] = time.time()

                def drain_err():
                    for raw in proc.stderr:
                        if reviewer != "codex":
                            continue
                        message = format_codex_review_progress(raw)
                        if message:
                            log_progress(message)

                to = threading.Thread(target=drain_out, daemon=True)
                te = threading.Thread(target=drain_err, daemon=True)
                to.start(); te.start()
                if reviewer == "codex":
                    proc.stdin.write(review_prompt)
                    proc.stdin.close()
                # 等进程退出：复杂审核后 CLI 可能收尾缓慢甚至挂着不退。
                # result 已到就不再无限期等（宽限后杀树）；总超时也杀树，杜绝孤儿进程。
                grace = float(CONFIG.get("review_exit_grace_seconds", 30))
                overall = float(CONFIG.get("timeout_seconds", 1200))
                started = time.time()
                last_beat = started
                timed_out = [False]
                while True:
                    try:
                        rc = proc.wait(timeout=5)
                        break
                    except subprocess.TimeoutExpired:
                        now = time.time()
                        if now - last_beat >= 30:
                            elapsed = int(now - started)
                            log_progress("▸ " + reviewer_label + " 审核仍在进行（已用 "
                                         + str(elapsed // 60) + " 分 "
                                         + str(elapsed % 60) + " 秒）")
                            last_beat = now
                        if final[1] and now - final[1] > grace:
                            log_progress("▸ 审核结果已收到，结束收尾缓慢的审核进程")
                            kill_proc_tree(proc.pid)
                            try:
                                rc = proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                rc = -1
                            break
                        if now - started > overall:
                            timed_out[0] = True
                            log_progress("▸ 审核超时（" + str(int(overall)) + " 秒），强制结束进程树")
                            kill_proc_tree(proc.pid)
                            try:
                                rc = proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                rc = -1
                            break
                to.join(timeout=3); te.join(timeout=3)
                PROCS["review"] = None

                if INTERRUPTED.get("review"):
                    store.update_task(meta["id"], status=store.STATUS_REJECTED, error="审核已中断")
                    STATE.update(status="error", error="审核已中断")
                    push_notification("failed", meta, "审核已中断")
                    return
                if timed_out[0]:
                    store.update_task(meta["id"], status=store.STATUS_FAILED,
                                      error="审核超时（" + str(int(overall)) + " 秒），已强制结束进程")
                    STATE.update(status="error", phase="review", error="审核超时已强制结束")
                    push_notification("failed", meta, "审核超时，已强制结束进程")
                    return
                report = final[0].strip() or "(" + reviewer_label + " 未返回内容)"
                store.write_text(meta["review_path"], report)
                score = extract_score(report)
                passed = CONFIG.get("pass_score", 80)
                if score is None:
                    # 没解析到分数：多为权限/交互问题导致审核没正常出分，判为异常而非打回
                    store.update_task(meta["id"], status=store.STATUS_FAILED,
                                      error="审核未返回有效分数（TOTAL_SCORE 缺失），请检查审核输出")
                    STATE.update(status="error", phase="review", error="审核未返回有效分数")
                    push_notification("failed", meta, "审核未返回有效分数，请检查输出")
                    return
                ok = score >= passed
                used = int(meta.get("rework_count") or 0)
                # 任务级返工模式：manual=生成提示词自己复制 / notify=只通知 / auto=CLI 自动返工
                # 老任务没有 rework_mode 时，按原 auto_rework 布尔兼容
                mode = self._safe_rework_mode(
                    meta.get("rework_mode", ""),
                    bool(meta.get("auto_rework", CONFIG.get("auto_rework", False))),
                    fallback="manual")
                auto = (mode == "auto")
                max_reworks = int(CONFIG.get("max_reworks", 2))
                # 每轮审核结果都推给前端弹结果窗（第一轮也能看到），token 防重复弹
                STATE["review_result"] = {
                    "token": str(meta["id"]) + "-r" + str(used + 1) + "-" + str(int(__import__("time").time() * 1000)),
                    "task_id": meta["id"], "title": meta.get("title", ""),
                    "score": score, "passed": ok, "pass_score": passed,
                    "round": used + 1, "auto_rework": auto, "rework_mode": mode,
                    "max_reworks": max_reworks,
                    "review_text": report[:12000],
                }
                # 自动多轮审核开关：开 → 打回自动派 Codex 返工；关 → 停住，交由用户判断
                if not ok and auto:
                    if used < max_reworks:
                        log_progress("▸ 审核未通过（" + str(score) + "分），自动多轮已开，启动第 " + str(used+1) + " 轮返工")
                        store.update_task(meta["id"], score=score, review_passed=False)
                        self._start_rework(meta, report, used + 1)
                        return
                    else:
                        log_progress("▸ 已达返工上限（" + str(max_reworks) + "轮），停止自动返工，交由用户决定")
                elif not ok and mode == "manual":
                    log_progress("▸ 审核未通过（" + str(score) + "分），手动返工模式：请点结果弹窗的「生成返工提示词」自己复制去客户端")
                elif not ok and mode == "notify":
                    log_progress("▸ 审核未通过（" + str(score) + "分），只通知模式：已暂停，请查看结果自行决定")
                store.update_task(
                    meta["id"],
                    status=store.STATUS_PASSED if ok else store.STATUS_REJECTED,
                    score=score,
                    review_passed=ok,
                )
                audit_event(meta["id"], "review_finished", {
                    "score": score, "passed": ok, "round": used + 1,
                    "reviewer": reviewer_label
                })
                STATE.update(status="done", phase="review",
                             progress=STATE["progress"] + ["▸ 审核完成，得分 " + str(score)])
                # A7：终态通知——通过/打回都发；自动返工中间轮已提前 return，不会重复打扰
                if ok:
                    push_notification("passed", meta, "审核通过 " + str(score) + " 分")
                else:
                    push_notification("rejected", meta, "审核打回 " + str(score) + " 分，请查看结果")
            except Exception as e:
                # 异常路径同样清掉子进程树，否则审核进程会变孤儿继续挂在后台
                p = PROCS.get("review")
                if p is not None and p.poll() is None:
                    kill_proc_tree(p.pid)
                store.update_task(meta["id"], status=store.STATUS_FAILED, error="审核失败：" + str(e))
                STATE.update(status="error", error="审核失败：" + str(e))
                push_notification("failed", meta, "审核失败：" + str(e))

        def worker_bound():
            with task_context(meta["id"]):
                worker()

        threading.Thread(target=worker_bound, daemon=True).start()

    # ---------- 进度 / 中断 ----------
    def poll(self):
        handoff = self.consume_handoff()
        if handoff:
            bring_self_front()
        self._reap_finished()
        with RUNS_LOCK:
            runs = [{
                "task_id": slot["state"].get("task_id", ""),
                "phase": slot["state"]["phase"], "status": slot["state"]["status"],
                "progress": slot["state"]["progress"][:], "error": slot["state"]["error"],
                "cwd": slot["state"].get("cwd", ""),
                "review_result": slot["state"].get("review_result"),
            } for tid, slot in RUNS.items() if tid != "__main__"]
        # 兼容旧界面：主运行槽代表“最近一个运行任务”，无运行时为空闲。
        primary = next((r for r in runs if r["status"] == "running"), None)
        with QUEUE_LOCK:
            queue = [{"task_id": tid, "action": QUEUE_ACTIONS.get(tid, "dispatch"),
                      "pos": i + 1} for i, tid in enumerate(QUEUE)]
        return {
            "task_id": primary["task_id"] if primary else "",
            "phase": primary["phase"] if primary else "idle",
            "status": primary["status"] if primary else "idle",
            "progress": primary["progress"] if primary else [],
            "error": primary["error"] if primary else "",
            "review_result": primary.get("review_result") if primary else None,
            "runs": runs, "queue": queue, "max_concurrency": max_concurrency(),
            "handoff": handoff,
            "notify_unread": NOTIFY["unread"],
        }

    def stop(self, task_id=None):
        """中断运行中的任务；不传 task_id 则中断全部（兼容原界面按钮）。"""
        stopped = []
        with RUNS_LOCK:
            targets = [(task_id, RUNS[task_id])] if task_id in RUNS else list(RUNS.items())
        for tid, slot in targets:
            if tid == "__main__":
                continue
            for key in ("codex", "review"):
                p = slot["procs"].get(key)
                if p is not None and p.poll() is None:
                    slot["interrupted"][key] = True
                    try:
                        p.terminate()
                    except Exception:
                        pass
                    # terminate 只杀主进程，claude/codex 的子进程要用杀树清理，
                    # 否则中断后它们会变孤儿继续在后台跑
                    kill_proc_tree(p.pid)
                    stopped.append(tid + ":" + key)
                    store.update_task(tid, status=store.STATUS_FAILED, error="已中断")
                    with task_context(tid):
                        STATE.update(status="error", error="已中断")
                        log_progress("▸ 已中断")
        return {"ok": bool(stopped), "stopped": stopped}


REAL_EXIT = {"flag": False}
TRAY = {"icon": None}


def make_tray_image():
    """用 Pillow 画托盘图标（蓝底白字 T），免找素材。"""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (64, 64), "#4F6BFF")
    d = ImageDraw.Draw(img)
    d.rectangle([8, 8, 56, 56], outline="white", width=3)
    d.text((22, 16), "T", fill="white")
    return img


def setup_tray(window):
    """托盘：点 X 隐藏到托盘，右键菜单含「显示窗口」「关闭」，点关闭才真退出。"""
    try:
        import pystray
        from pystray import MenuItem as Item
    except ImportError:
        print("提示：未安装 pystray，托盘功能不可用（关闭窗口将正常退出）")
        return lambda: False

    def on_show(icon=None, item=None):
        try:
            window.show()
            window.restore() if hasattr(window, "restore") else None
        except Exception:
            pass

    def on_quit(icon=None, item=None):
        REAL_EXIT["flag"] = True
        # 真退出前清掉全部任务的执行子进程，否则 claude/codex 会变孤儿继续在后台跑
        with RUNS_LOCK:
            all_slots = list(RUNS.values())
        for slot in all_slots:
            for key in ("codex", "review"):
                p = slot["procs"].get(key)
                if p is not None and p.poll() is None:
                    kill_proc_tree(p.pid)
        try:
            icon.stop() if icon is not None else TRAY["icon"].stop()
        except Exception:
            pass
        try:
            window.destroy()
        except Exception:
            pass

    menu = pystray.Menu(
        Item("显示窗口", on_show, default=True),
        Item("关闭", on_quit),
    )
    icon = pystray.Icon("task-hub", make_tray_image(), "开发任务管理台", menu)
    TRAY["icon"] = icon
    threading.Thread(target=icon.run, daemon=True).start()

    def on_closing():
        if REAL_EXIT["flag"]:
            return True
        try:
            window.hide()
        except Exception:
            pass
        return False  # 阻止真关闭

    return on_closing


def acquire_single_instance():
    """第一个实例拿到互斥锁；后续实例写唤起请求后直接退出。"""
    global INSTANCE_MUTEX
    try:
        k32 = ctypes.windll.kernel32
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.GetLastError.argtypes = []
        k32.GetLastError.restype = ctypes.c_uint32
        k32.SetLastError.argtypes = [ctypes.c_uint32]
        k32.SetLastError(0)
        handle = k32.CreateMutexW(None, True, MUTEX_NAME)
        if handle and k32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
            INSTANCE_MUTEX = handle
            return True
        if handle:
            k32.CloseHandle(handle)
        with open(SHOW_REQUEST, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
        return False
    except Exception:
        # 互斥锁不可用时退化为允许启动，避免完全打不开
        return True


def watch_show_request(window):
    """已运行实例轮询唤起请求：重复双击时把窗口从托盘唤出来。"""
    while True:
        try:
            if os.path.exists(SHOW_REQUEST):
                try:
                    os.remove(SHOW_REQUEST)
                except OSError:
                    pass
                try:
                    window.show()
                    if hasattr(window, "restore"):
                        window.restore()
                except Exception:
                    pass
        except Exception:
            pass
        time.sleep(0.6)


def main():
    global WINDOW
    if not acquire_single_instance():
        return
    if not os.path.exists(HTML):
        print("错误：找不到界面文件 " + HTML)
        return
    # 崩溃恢复：进程上次异常退出时卡在执行中/审核中的任务，重置为待派发
    recovered = store.recover_interrupted_tasks()
    for r in recovered:
        print("已恢复中断任务：" + r["title"] + "（原状态：" + r["from"] + "）")
    api = Api()
    WINDOW = webview.create_window(
        "开发任务管理台", "file:///" + HTML.replace("\\", "/"),
        js_api=api, width=1200, height=860, min_size=(900, 600),
        background_color="#F4F6FB",
    )
    on_closing = setup_tray(WINDOW)
    WINDOW.events.closing += on_closing
    threading.Thread(target=watch_show_request, args=(WINDOW,), daemon=True).start()
    webview.start(gui="edgechromium", debug=False)


if __name__ == "__main__":
    main()
