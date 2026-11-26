"""
任务档案模块：每个任务一个文件夹（meta.json / prompt.md / summary.md / review.md），
外加一个 tasks-index.json 做快速检索。全部用 JSON + 文件夹，不引入数据库。
"""
import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
TASKS_DIR = os.path.join(ROOT, "tasks")
AUDIT_ARCHIVE_DIR = os.path.join(ROOT, "audit-archive")
INDEX = os.path.join(ROOT, "tasks-index.json")
CONFIG_PATH = os.path.join(ROOT, "config.json")
_AUDIT_LOCK = threading.RLock()
AUDIT_GENESIS = "0" * 64

STATUS_DRAFT = "待派发"
STATUS_QUEUED = "排队中"
STATUS_RUNNING = "执行中"
STATUS_PLANNING = "方案中"
STATUS_PLAN_REVIEW = "方案待审"
STATUS_REVIEWING = "审核中"
STATUS_PASSED = "已完成"
STATUS_REJECTED = "已打回"
STATUS_FAILED = "执行失败"
STATUS_SCOPE_BLOCKED = "越界待处理"


def load_config():
    if not os.path.exists(CONFIG_PATH):
        return {}
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def read_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def read_text(path):
    if not os.path.exists(path):
        return ""
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _slug(text):
    """把标题转成文件夹名可用的短标识，保留中文，去掉非法字符。"""
    s = re.sub(r'[\\/:*?"<>|]', "", str(text)).strip()
    return (s[:20] or "task")


def new_task_id(title):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return stamp + "-" + _slug(title)


def task_folder(task_id):
    return os.path.join(TASKS_DIR, task_id)


def audit_path(task_id):
    """每个任务独立的追加式审计文件。"""
    return os.path.join(task_folder(task_id), "audit.jsonl")


def audit_head_path(task_id):
    """审计链尾部锚点，用于发现文件末尾被截断。"""
    return os.path.join(task_folder(task_id), "audit-head.json")


def _audit_canonical(event):
    body = dict(event)
    body.pop("event_hash", None)
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _audit_hash(event):
    return hashlib.sha256(_audit_canonical(event).encode("utf-8")).hexdigest()


def append_audit_event(task_id, action, payload=None, actor="system"):
    """追加一条带前置哈希的审计事件；审计文件只追加，不通过任务编辑接口覆盖。"""
    path = audit_path(task_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _AUDIT_LOCK:
        if os.path.isfile(path):
            existing = verify_audit_chain(task_id)
            if existing.get("enabled") and not existing.get("valid"):
                raise RuntimeError("审计链已损坏，拒绝继续追加")
        seq = 1
        previous_hash = AUDIT_GENESIS
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                for raw in f:
                    if not raw.strip():
                        continue
                    try:
                        previous = json.loads(raw)
                        seq = int(previous.get("seq") or seq) + 1
                        previous_hash = str(previous.get("event_hash") or previous_hash)
                    except (ValueError, TypeError, json.JSONDecodeError):
                        previous_hash = "invalid"
            
        event = {
            "seq": seq,
            "occurred_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "task_id": str(task_id),
            "actor": str(actor or "system"),
            "action": str(action),
            "payload": payload if isinstance(payload, dict) else {},
            "previous_hash": previous_hash,
        }
        event["event_hash"] = _audit_hash(event)
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        write_json(audit_head_path(task_id), {
            "task_id": str(task_id), "seq": seq, "event_hash": event["event_hash"]
        })
        return event


def verify_audit_chain(task_id):
    """校验审计文件的序号、前置哈希和每条事件摘要。"""
    path = audit_path(task_id)
    if not os.path.isfile(path):
        return {"enabled": False, "valid": None, "count": 0,
                "last_hash": AUDIT_GENESIS, "error": "未启用审计链"}
    expected_seq = 1
    previous_hash = AUDIT_GENESIS
    count = 0
    try:
        with _AUDIT_LOCK:
            with open(path, "r", encoding="utf-8") as f:
                for line_no, raw in enumerate(f, 1):
                    if not raw.strip():
                        continue
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        return {"enabled": True, "valid": False, "count": count,
                                "last_hash": previous_hash,
                                "error": "第 " + str(line_no) + " 行不是有效 JSON"}
                    if event.get("seq") != expected_seq:
                        return {"enabled": True, "valid": False, "count": count,
                                "last_hash": previous_hash,
                                "error": "第 " + str(line_no) + " 行序号断裂"}
                    if event.get("previous_hash") != previous_hash:
                        return {"enabled": True, "valid": False, "count": count,
                                "last_hash": previous_hash,
                                "error": "第 " + str(line_no) + " 行前置摘要不一致"}
                    actual = str(event.get("event_hash") or "")
                    if not actual or actual != _audit_hash(event):
                        return {"enabled": True, "valid": False, "count": count,
                                "last_hash": previous_hash,
                                "error": "第 " + str(line_no) + " 行事件摘要不一致"}
                    previous_hash = actual
                    expected_seq += 1
                    count += 1
        head = read_json(audit_head_path(task_id), None)
        if not isinstance(head, dict) or head.get("seq") != count or head.get("event_hash") != previous_hash:
            return {"enabled": True, "valid": False, "count": count,
                    "last_hash": previous_hash, "error": "审计头锚点不一致，文件可能被截断"}
        return {"enabled": True, "valid": True, "count": count,
                "last_hash": previous_hash, "error": ""}
    except OSError as e:
        return {"enabled": True, "valid": False, "count": count,
                "last_hash": previous_hash, "error": "读取审计文件失败：" + str(e)}


def create_task(title, description, code_dirs, must_read_docs, summary_path_hint, auto_rework=False, write_dirs=None):
    """新建任务：建文件夹、写各文件路径占位、写索引。返回 meta dict。"""
    task_id = new_task_id(title)
    folder = task_folder(task_id)
    os.makedirs(folder, exist_ok=True)
    meta = {
        "id": task_id,
        "title": title,
        "description": description,
        "code_dirs": list(code_dirs or []),
        "write_dirs": list(write_dirs if write_dirs is not None else (code_dirs or [])),
        "must_read_docs": must_read_docs,
        "status": STATUS_DRAFT,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "updated_at": "",
        "score": None,
        "summary_path": os.path.join(folder, "summary.md"),
        "prompt_path": os.path.join(folder, "prompt.md"),
        "review_path": os.path.join(folder, "review.md"),
        "diff_path": os.path.join(folder, "diff.patch"),
        "agent_reply_path": os.path.join(folder, "agent_reply.md"),
        "structured_path": os.path.join(folder, "structured.json"),
        "image_dir": os.path.join(folder, "images"),
        "images": [],
        "image_original_paths": [],
        "source": "manual",
        "bug_id": "",
        "bug_title": "",
        "bug_link": "",
        "bug_priority": "",
        "zentao_status": "",
        "review_prompt_path": os.path.join(folder, "review-prompt.md"),
        "meta_path": os.path.join(folder, "meta.json"),
        "session_id": "",
        "session_dispatcher": "",
        "plan_path": os.path.join(folder, "plan.md"),
        "plan_gate": None,
        "plan_round": 0,
        "plan_approved": False,
        "plan_impl_pending": False,
        "plan_notes": "",
        "error": "",
        "archived": False,
        "archived_at": "",
        "svn_base_revision": "",
        "rework_count": 0,
        "auto_rework": bool(auto_rework),
        "scope_baseline": [],
        "scope_baseline_captured": False,
        "scope_violations": [],
        "rollback_count": 0,
        "last_rollback_at": "",
        "rollback_backup_dir": "",
        "structured_summary": None,
        "knowledge_refs": [],
        "knowledge_inserted": False,
        "audit_path": audit_path(task_id),
        "audit_head_path": audit_head_path(task_id),
        "original_description": "",
        "polished_description": "",
        "complexity": "",
        "complexity_reason": "",
        "recommended_model": "",
        "chosen_model": "",
    }
    write_json(meta["meta_path"], meta)
    upsert_index(meta)
    try:
        append_audit_event(task_id, "task_created", {
            "title": str(title), "status": STATUS_DRAFT,
            "code_dirs_count": len(meta.get("code_dirs") or [])
        })
    except Exception:
        pass
    return meta


def get_task(task_id):
    return read_json(os.path.join(task_folder(task_id), "meta.json"), None)


def update_task(task_id, **fields):
    """局部更新 meta.json 并同步索引；关键字段变化同步追加审计事件。"""
    meta = get_task(task_id)
    if meta is None:
        return None
    before = dict(meta)
    meta.update(fields)
    meta["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    write_json(meta["meta_path"], meta)
    upsert_index(meta)
    changed = [key for key in fields if before.get(key) != fields.get(key)]
    if changed:
        action = "status_changed" if "status" in changed else "task_updated"
        payload = {"changed_fields": changed}
        tracked = {"title", "code_dirs", "write_dirs", "rework_mode", "archived"}
        values = {key: meta.get(key) for key in changed if key in tracked}
        if values:
            payload["values"] = values
        if "status" in changed:
            payload.update({"from": before.get("status", ""), "to": meta.get("status", "")})
        try:
            append_audit_event(task_id, action, payload)
        except Exception:
            pass
    return meta


def list_tasks(archived=False):
    """返回任务列表，按创建时间倒序。archived=False 只返回未归档任务。"""
    rows = read_json(INDEX, [])
    rows = [r for r in rows if bool(r.get("archived", False)) == archived]
    return sorted(rows, key=lambda r: r.get("created_at", ""), reverse=True)


def set_archived(task_id, archived=True):
    """归档或退回任务，并记录归档日期（只改标记，不动任务状态与文件）。"""
    fields = {
        "archived": bool(archived),
        "archived_at": datetime.now().strftime("%Y-%m-%d") if archived else "",
    }
    return update_task(task_id, **fields)


def upsert_index(meta):
    rows = read_json(INDEX, [])
    out = [r for r in rows if r.get("id") != meta["id"]]
    out.append({k: meta.get(k) for k in (
        "id", "title", "description", "status", "score",
        "created_at", "updated_at", "folder", "archived", "archived_at", "auto_rework"
    )})
    out[-1]["archived"] = bool(meta.get("archived", False))
    # folder 单独补，避免 meta 里没有该字段
    out[-1]["folder"] = task_folder(meta["id"])
    write_json(INDEX, out)


def delete_task(task_id):
    """删除任务：移除索引记录 + 删除整个任务文件夹。返回是否成功。"""
    import shutil
    folder = task_folder(task_id)
    if not os.path.isdir(folder):
        return False
    try:
        append_audit_event(task_id, "task_deleted", {"reason": "user_request"})
    except Exception:
        pass
    try:
        archive = os.path.join(AUDIT_ARCHIVE_DIR, str(task_id) + ".jsonl")
        source = audit_path(task_id)
        if os.path.isfile(source):
            os.makedirs(AUDIT_ARCHIVE_DIR, exist_ok=True)
            with open(source, "rb") as src, open(archive, "wb") as dst:
                dst.write(src.read())
                dst.flush()
                os.fsync(dst.fileno())
    except Exception:
        pass
    shutil.rmtree(folder, ignore_errors=True)
    rows = [r for r in read_json(INDEX, []) if r.get("id") != task_id]
    write_json(INDEX, rows)
    return True


def search_tasks(keyword="", status=""):
    """全文检索：标题/描述 + prompt/summary/review 三份报告正文。
    实时读文件而非存进索引——保证永远是最新的，且索引不膨胀。"""
    rows = list_tasks()
    kw = (keyword or "").strip().lower()
    out = []
    for r in rows:
        if status and r.get("status") != status:
            continue
        if kw:
            # 先匹配索引里的标题/描述（快路径）
            hay = (str(r.get("title", "")) + " " + str(r.get("description", ""))).lower()
            hit = kw in hay
            # 再匹配三份报告正文
            if not hit:
                for name in ("prompt.md", "summary.md", "review.md"):
                    body = read_text(os.path.join(task_folder(r["id"]), name))
                    if kw in body.lower():
                        hit = True
                        break
            if not hit:
                continue
        out.append(r)
    return out


def recover_interrupted_tasks():
    """崩溃恢复：把上次异常退出时卡在中间态的任务重置为待派发，返回被恢复的任务列表。
    只处理 执行中/审核中 —— 这些状态必然是因为进程退出而遗留的（正常结束会流转到已完成/打回/失败）。"""
    recovered = []
    for r in list_tasks():  # 已排除归档任务
        meta = get_task(r["id"])
        if not meta or meta.get("status") not in (STATUS_QUEUED, STATUS_PLANNING,
                                                  STATUS_RUNNING, STATUS_REVIEWING):
            continue
        prev = meta["status"]
        update_task(r["id"], status=STATUS_DRAFT,
                    error="上次程序异常退出，已从「" + prev + "」状态恢复，可重新派发")
        recovered.append({"id": r["id"], "title": r.get("title", ""), "from": prev})
    return recovered


def get_task_detail(task_id):
    """详情：meta + 三份报告文本 + 文件是否存在。"""
    meta = get_task(task_id)
    if meta is None:
        return None
    detail = dict(meta)
    detail["prompt_text"] = read_text(meta["prompt_path"])
    detail["summary_text"] = read_text(meta["summary_path"])
    detail["review_text"] = read_text(meta["review_path"])
    detail["audit_text"] = read_text(meta.get("audit_path") or audit_path(task_id))
    detail["audit_status"] = verify_audit_chain(task_id)
    # 返工历史与 prompt.md 同目录，老任务没有 meta 字段也能定位
    detail["rework_history_text"] = read_text(
        os.path.join(os.path.dirname(meta["prompt_path"]), "rework-history.md"))
    folder = os.path.dirname(meta["prompt_path"])
    detail["plan_text"] = read_text(meta.get("plan_path") or os.path.join(folder, "plan.md"))
    detail["plan_history_text"] = read_text(os.path.join(folder, "plan-history.md"))
    detail["summary_exists"] = os.path.exists(meta["summary_path"])
    detail["review_exists"] = os.path.exists(meta["review_path"])
    return detail


def stats():
    rows = list_tasks()
    return {
        "total": len(rows),
        "running": sum(1 for r in rows if r.get("status") in (STATUS_PLANNING, STATUS_RUNNING, STATUS_REVIEWING)),
        "passed": sum(1 for r in rows if r.get("status") == STATUS_PASSED),
        "failed": sum(1 for r in rows if r.get("status") in (STATUS_REJECTED, STATUS_FAILED, STATUS_SCOPE_BLOCKED)),
    }
