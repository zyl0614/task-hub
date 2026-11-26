"""
第 3 步 经验卡：从 Codex 客户端会话里找出用户的纠正语句，人工勾选后写进代码目录的经验卡；
生成提示词时按代码目录自动带上。本模块只做会话解析、过滤和卡片读写，Claude 调用由 hub 负责。
"""
import hashlib
import html
import json
import os
import re
from datetime import datetime

TASK_NO = re.compile(r"任务编号[:：]\s*(\S+)")
CARD_TYPES = ("禁忌", "约定", "参考", "事实", "易错", "任务特有")
BLOCK_START = "<!-- G08-cards-start -->"
BLOCK_END = "<!-- G08-cards-end -->"
G07_START = "<!-- G07-knowledge-start -->"
# 条目太多时提示词只列卡片路径，避免挤占任务正文
INLINE_MAX_ITEMS = 30
INLINE_MAX_CHARS = 4000

_SHORT_REPLIES = {"继续", "好的", "好", "可以", "开始", "是的", "是", "对", "ok", "okay", "嗯", "行",
                  "继续吧", "开始吧", "好的继续", "没问题", "确认"}
_COMPILE_ERR = re.compile(r"error\s+C\d{4}|\bC\d{4}\s*[:：]|LNK\d{4}|严重性\s+代码\s+说明|错误\s+C\d{4}", re.I)
_CARD_NAME = re.compile(r"^[\w\-.\u4e00-\u9fff]{1,60}$")
_LINE = re.compile(r"^- \[([^\]]+)\]\s*(.*?)(?:（来源：([^，）]*)，(\d{4}-\d{2}-\d{2})）)?\s*$")


# ---------- 会话定位 ----------
def default_sessions_dir():
    return os.path.join(os.path.expanduser("~"), ".codex", "sessions")


def _content_text(content):
    """UserMessage 的 content 是 text，AgentMessage 的是 Text；图片等其它类型忽略。"""
    parts = []
    for c in content or []:
        if isinstance(c, dict) and str(c.get("type") or "").lower() == "text":
            parts.append(str(c.get("text") or ""))
    return "\n".join(parts)


def _iter_items(path, limit_lines=None):
    """逐行读会话，只产出 session_meta 和已完成的用户/助手消息，避免把 10MB 的文件整体载入。"""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f):
            if limit_lines and n >= limit_lines:
                return
            if '"session_meta"' not in line and '"item_completed"' not in line:
                continue
            if '"session_meta"' not in line and '"UserMessage"' not in line and '"AgentMessage"' not in line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            payload = obj.get("payload") or {}
            if obj.get("type") == "session_meta":
                yield "meta", payload, obj.get("timestamp")
                continue
            item = payload.get("item") or {}
            kind = item.get("type")
            if kind == "UserMessage":
                yield "user", item, obj.get("timestamp")
            elif kind == "AgentMessage":
                yield "agent", item, obj.get("timestamp")


def task_no_of(text):
    """从首条消息里取任务编号；客户端把 Markdown 换行存成行尾反斜杠，要去掉。"""
    m = TASK_NO.search(str(text or ""))
    return m.group(1).rstrip("\\").strip("`*") if m else ""


def _date_of_task(task_id):
    m = re.match(r"(\d{4})(\d{2})(\d{2})-", str(task_id or ""))
    return (m.group(1) + m.group(2) + m.group(3)) if m else ""


def _date_of_session(root, path):
    """sessions/YYYY/MM/DD/xxx.jsonl → YYYYMMDD；目录结构不符时返回空，不参与日期过滤。"""
    rel = os.path.relpath(path, root).replace("\\", "/").split("/")
    if len(rel) >= 4 and all(p.isdigit() for p in rel[:3]):
        return rel[0] + rel[1].zfill(2) + rel[2].zfill(2)
    return ""


def find_sessions(root, task_id):
    """找出首条消息带本任务编号的客户端会话。CLI 自动派发（codex_exec）的会话只有一轮，排除。"""
    found = []
    if not root or not os.path.isdir(root):
        return found
    since = _date_of_task(task_id)
    for base, _dirs, files in os.walk(root):
        for name in files:
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(base, name)
            day = _date_of_session(root, path)
            if since and day and day < since:
                continue
            meta, first = {}, None
            try:
                for kind, data, _ts in _iter_items(path, limit_lines=600):
                    if kind == "meta":
                        meta = data
                    elif kind == "user":
                        first = _content_text(data.get("content"))
                        break
            except OSError:
                continue
            if first is None or task_no_of(first) != task_id:
                continue
            origin = str(meta.get("originator") or "")
            if origin == "codex_exec" or str(meta.get("source") or "") == "exec":
                continue
            found.append({"id": str(meta.get("id") or meta.get("session_id") or name),
                          "path": path, "started_at": str(meta.get("timestamp") or ""),
                          "originator": origin})
    found.sort(key=lambda s: s["started_at"])
    return found


# ---------- 用户消息清洗与过滤 ----------
def clean_text(text):
    """去掉客户端存档里的 Markdown 转义和附件说明，只留用户真正打的字。"""
    t = str(text or "")
    if "## My request:" in t:
        t = t.split("## My request:", 1)[1]
    t = html.unescape(t).replace("\u00a0", " ")
    t = re.sub(r"\\\n", "\n", t)
    t = re.sub(r"\\([<>_*\[\]()#`|~\-!.{}+])", r"\1", t)
    t = re.sub(r"[ \t]+\n", "\n", t)
    return t.strip()


def _question_reply(text):
    """客户端的「回答提问」存成 JSON；转成「问：…答：…」，由归纳环节判断有没有价值。"""
    m = re.search(r"<send_user_message_question_reply>\s*([\s\S]*?)\s*</send_user_message_question_reply>", text)
    if not m:
        return None
    try:
        rows = json.loads(m.group(1))
    except ValueError:
        return ""
    parts = []
    for r in rows if isinstance(rows, list) else []:
        q = str((r or {}).get("question") or "").strip()
        a = str((r or {}).get("answer") or "").strip()
        if a:
            parts.append("（回答 AI 的提问：" + q[:120] + "）" + a)
    return "\n".join(parts)


def noise_reason(text):
    """返回过滤原因；空串表示保留。"""
    t = str(text or "").strip()
    compact = re.sub(r"\s", "", t)
    if not compact:
        return "空消息或只有图片"
    if compact.lower().rstrip("。！!.~") in _SHORT_REPLIES or len(compact) < 6:
        return "短句"
    if _COMPILE_ERR.search(t):
        return "编译报错"
    fenced = sum(len(x) for x in re.findall(r"```[\s\S]*?```", t))
    if fenced and fenced >= 0.7 * len(t):
        return "纯代码"
    return ""


def read_dialogue(path, skip_first=True):
    """返回会话里的用户消息（首条是任务提示词，跳过），每条附上 AI 上一句回复开头作为上下文。"""
    out, last_agent, seen_first = [], "", False
    for kind, item, ts in _iter_items(path):
        if kind == "agent":
            text = _content_text(item.get("content")).strip()
            if text:
                last_agent = text
            continue
        if kind != "user":
            continue
        if skip_first and not seen_first:
            seen_first = True
            continue
        raw = _content_text(item.get("content"))
        reply = _question_reply(raw)
        text = clean_text(reply if reply is not None else raw)
        out.append({"text": text, "context": last_agent[:300], "ts": str(ts or ""),
                    "noise": noise_reason(text)})
    return out


def collect_messages(root, task_id):
    """汇总本任务所有客户端会话里的用户消息，给每条有效消息编号。"""
    sessions = find_sessions(root, task_id)
    messages, dropped = [], 0
    for s in sessions:
        rows = read_dialogue(s["path"])
        s["turns"] = len(rows) + 1
        for r in rows:
            if r["noise"]:
                dropped += 1
                continue
            r["no"] = len(messages) + 1
            r["session"] = s["id"]
            messages.append(r)
    return {"sessions": sessions, "messages": messages, "dropped": dropped}


# ---------- 归纳提示词与结果整理 ----------
CARD_PROMPT = """你是「开发经验整理器」。下面是用户在 AI 编码客户端里和 AI 多轮对话时说的话（首条任务提示词已去掉），每条前面附 AI 上一句回复的开头作为上下文。
请从中找出对「以后同一代码目录的其它任务」仍然有用的经验：用户对 AI 的纠正、明确的约定和禁忌、参考代码位置、代码库和业务事实、AI 犯过的错误。

要求：
1. 每条经验改写成一句不看上下文也能读懂的话；原文里的路径、类名、函数名、文件名一个字都不要改。
2. type 从以下选一个：禁忌（不要做什么）、约定（应该怎么做）、参考（参考哪段代码或文件）、事实（代码库或业务事实）、易错（AI 在这里犯过的错）、任务特有（只对本任务成立，以后大概率用不上）。
3. 不要编造原文没有的信息。催促、闲聊、贴报错、提供测试数据、单纯提问都不算经验，直接跳过。
4. dir 从「候选目录名」里选最贴切的一个；判断不了就选第一个。
5. src 填来源消息编号（整数数组）。
6. 最多 15 条，按价值从高到低排列。

任务标题：{{标题}}

候选目录名：
{{目录}}

对话：
{{对话}}

只输出一个 JSON 对象，不要代码块标记，不要任何解释：
{"items": [{"type": "禁忌", "text": "……", "dir": "目录名", "src": [1]}]}
"""


def build_prompt(title, messages, dir_names, max_chars=24000):
    blocks, used = [], 0
    for m in messages:
        ctx = re.sub(r"\s+", " ", m.get("context") or "")[:200]
        block = "[" + str(m["no"]) + "] AI 上一句：" + (ctx or "（无）") + "\n用户：" + m["text"][:800]
        if used + len(block) > max_chars:
            break
        blocks.append(block)
        used += len(block)
    return (CARD_PROMPT.replace("{{标题}}", str(title or ""))
            .replace("{{目录}}", "\n".join("- " + d for d in dir_names) or "- （无）")
            .replace("{{对话}}", "\n\n".join(blocks)))


def entry_id(text):
    key = re.sub(r"[\s，。,.；;：:、\"'“”‘’`]", "", str(text or "")).lower()
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]


def candidates_from_llm(data, messages, dir_names):
    """整理 Claude 返回的条目：类型、目录不合法时纠正，附上原话，任务特有默认不勾。"""
    by_no = {m["no"]: m for m in messages}
    default_dir = dir_names[0] if dir_names else ""
    out, seen = [], set()
    for row in (data or {}).get("items") or []:
        if not isinstance(row, dict):
            continue
        text = re.sub(r"\s+", " ", str(row.get("text") or "")).strip()
        if not text or entry_id(text) in seen:
            continue
        seen.add(entry_id(text))
        kind = str(row.get("type") or "").strip()
        if kind not in CARD_TYPES:
            kind = "约定"
        card = str(row.get("dir") or "").strip()
        if card not in dir_names:
            card = default_dir
        src = []
        for n in row.get("src") or []:
            try:
                src.append(int(n))
            except (TypeError, ValueError):
                pass
        quote = "\n---\n".join(by_no[n]["text"][:400] for n in src if n in by_no)
        out.append({"id": entry_id(text), "type": kind, "text": text, "card": card,
                    "quote": quote, "checked": kind != "任务特有"})
    return out


def candidates_from_rules(messages, dir_names):
    """Claude 不可用时的退路：把过滤后的原句直接列出来，默认都不勾，由用户自己改写。"""
    default_dir = dir_names[0] if dir_names else ""
    out = []
    for m in messages:
        text = re.sub(r"\s+", " ", m["text"]).strip()[:300]
        out.append({"id": entry_id(text), "type": "约定", "text": text, "card": default_dir,
                    "quote": m["text"][:400], "checked": False})
    return out


# ---------- 目录与卡片 ----------
def _segments(path):
    parts = [p for p in re.split(r"[\\/]+", str(path or "").strip()) if p]
    return [p for p in parts if not re.fullmatch(r"[A-Za-z]:", p)]


def dir_options(code_dirs, extra_names=(), max_children=60):
    """候选归属目录：任务代码目录的最后一级 + 其下一级子目录 + 已有卡片名。"""
    names = []

    def add(n):
        n = str(n or "").strip()
        if n and valid_card_name(n) and n.lower() not in {x.lower() for x in names}:
            names.append(n)

    for d in code_dirs or []:
        segs = _segments(d)
        if segs:
            add(segs[-1])
    children = 0
    for d in code_dirs or []:
        if not os.path.isdir(str(d)):
            continue
        try:
            subs = sorted(os.listdir(str(d)))
        except OSError:
            continue
        for s in subs:
            if children >= max_children:
                break
            if s.startswith(".") or s.startswith("_") or not os.path.isdir(os.path.join(str(d), s)):
                continue
            add(s)
            children += 1
    for n in extra_names or []:
        add(n)
    return names


def valid_card_name(name):
    name = str(name or "").strip()
    return bool(_CARD_NAME.match(name)) and not name.startswith(".") and name not in (".", "..")


def card_path(cards_dir, name):
    return os.path.join(cards_dir, name + ".md")


def _card_header(name):
    return ("# 经验卡：" + name + "\n\n"
            "> 由任务台从客户端对话中整理，经人工勾选入库。可以直接编辑：每条一行，以「- [类型]」开头。\n"
            "> 代码目录路径中包含「" + name + "」这一级的任务，生成提示词时会自动带上本卡。\n\n")


def read_card(cards_dir, name):
    path = card_path(cards_dir, name)
    entries = []
    if not os.path.isfile(path):
        return entries
    with open(path, "r", encoding="utf-8") as f:
        for line in f.read().splitlines():
            m = _LINE.match(line.strip())
            if not m:
                continue
            text = m.group(2).strip()
            if text:
                entries.append({"id": entry_id(text), "type": m.group(1).strip(), "text": text,
                                "source": (m.group(3) or "").strip(), "date": m.group(4) or ""})
    return entries


def list_cards(cards_dir):
    out = []
    if not os.path.isdir(cards_dir):
        return out
    for fname in sorted(os.listdir(cards_dir)):
        if not fname.lower().endswith(".md"):
            continue
        name = fname[:-3]
        if valid_card_name(name):
            out.append({"name": name, "path": card_path(cards_dir, name),
                        "entries": read_card(cards_dir, name)})
    return out


def _write_lines(path, lines):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines).rstrip("\n") + "\n")
    os.replace(tmp, path)


def add_entries(cards_dir, name, items, source, day=None):
    """追加条目；同一张卡里文字相同（忽略标点空白）的跳过。返回 (新增数, 跳过数)。"""
    if not valid_card_name(name):
        raise ValueError("目录名不合法：" + str(name))
    os.makedirs(cards_dir, exist_ok=True)
    path = card_path(cards_dir, name)
    day = day or datetime.now().strftime("%Y-%m-%d")
    existing = {e["id"] for e in read_card(cards_dir, name)}
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    else:
        lines = _card_header(name).splitlines()
    added = skipped = 0
    for it in items:
        text = re.sub(r"\s+", " ", str(it.get("text") or "")).strip()
        kind = str(it.get("type") or "约定").strip()
        if kind not in CARD_TYPES:
            kind = "约定"
        if not text or entry_id(text) in existing:
            skipped += 1
            continue
        existing.add(entry_id(text))
        lines.append("- [" + kind + "] " + text + "（来源：" + str(source or "手动") + "，" + day + "）")
        added += 1
    if added:
        _write_lines(path, lines)
    return added, skipped


def delete_entry(cards_dir, name, eid):
    """按条目 id 删一行；不认识的行（用户手写的说明）原样保留。"""
    if not valid_card_name(name):
        return False
    path = card_path(cards_dir, name)
    if not os.path.isfile(path):
        return False
    with open(path, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    keep, removed = [], False
    for line in lines:
        m = _LINE.match(line.strip())
        if not removed and m and entry_id(m.group(2).strip()) == eid:
            removed = True
            continue
        keep.append(line)
    if removed:
        _write_lines(path, keep)
    return removed


def cards_for_dirs(cards_dir, code_dirs):
    """任务代码目录路径里出现的每一级目录名都去找同名卡片：上级目录的卡对下级任务也生效。
    按从深到浅排列，越具体的卡越靠前。"""
    cards = {c["name"].lower(): c for c in list_cards(cards_dir) if c["entries"]}
    hits, seen = [], set()
    for d in code_dirs or []:
        for seg in reversed(_segments(d)):
            key = seg.lower()
            if key in cards and key not in seen:
                seen.add(key)
                hits.append(cards[key])
    return hits


def prompt_block(hits):
    if not hits:
        return ""
    lines = [BLOCK_START, "## 附：代码目录经验卡（用户确认过的历史纠正与约定）", "",
             "> 以下条目来自同目录以往任务里用户对 AI 的纠正和约定，均经用户人工确认，请遵守；"
             "与本任务描述冲突时以本任务描述为准。", ""]
    total = sum(len(c["entries"]) for c in hits)
    chars = sum(len(e["text"]) for c in hits for e in c["entries"])
    if total > INLINE_MAX_ITEMS or chars > INLINE_MAX_CHARS:
        lines.append("条目较多，请开始前先完整读取以下经验卡文件：")
        for c in hits:
            lines.append("- `" + c["path"] + "`（" + str(len(c["entries"])) + " 条）")
    else:
        for c in hits:
            lines.append("### " + c["name"])
            for e in c["entries"]:
                lines.append("- [" + e["type"] + "] " + e["text"])
            lines.append("")
    lines.append(BLOCK_END)
    return "\n".join(lines)


def apply_block(text, block):
    """替换或去掉提示词里的经验卡段。放在 G07 历史参考段之前，G07 重插时不会把它截掉。"""
    text = str(text or "")
    s = text.find(BLOCK_START)
    if s >= 0:
        e = text.find(BLOCK_END, s)
        tail = text[e + len(BLOCK_END):] if e >= 0 else ""
        text = text[:s].rstrip() + ("\n\n" + tail.lstrip() if tail.strip() else "")
    text = text.rstrip()
    if not block:
        return text + "\n"
    g = text.find(G07_START)
    if g >= 0:
        return text[:g].rstrip() + "\n\n" + block + "\n\n" + text[g:].rstrip() + "\n"
    return text + "\n\n" + block + "\n"
