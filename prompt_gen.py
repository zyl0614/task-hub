"""
提示词生成模块：把界面填的参数填进固定模板，生成给 Codex / 审核 Agent 的提示词。
设计原则：函数小而单一，模板与数据分离，改模板=改所有任务的规矩。
"""
import os
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
TEMPLATES = os.path.join(ROOT, "templates")
DOCS = os.path.join(ROOT, "docs")


def read_text(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def must_read_block(doc_names):
    """把必读文档名拼成模板里的「必读文档」片段，带绝对路径。"""
    lines = []
    for name in doc_names or []:
        path = os.path.join(DOCS, name)
        lines.append(f"- `{path}`（请先完整读取并遵守其中约定）")
    return "\n".join(lines) if lines else "- （无必读文档）"


def dirs_block(dirs):
    """把目录列表拼成模板片段。"""
    cleaned = [str(d).strip() for d in (dirs or []) if str(d).strip()]
    if not cleaned:
        return "- （未指定，先用任务描述里的线索定位，找不到请询问用户）"
    return "\n".join(f"- `{d}`" for d in cleaned)


def write_dirs_block(task):
    """生成任务级可写路径声明；任务档案目录由系统自动加入。"""
    dirs = list(task.get("write_dirs") or task.get("code_dirs") or [])
    task_folder = os.path.dirname(task.get("summary_path") or "")
    if task_folder:
        dirs.append(task_folder)
    cleaned = []
    seen = set()
    for value in dirs:
        path = os.path.abspath(os.path.normpath(str(value).strip())) if str(value).strip() else ""
        key = os.path.normcase(path)
        if path and key not in seen:
            seen.add(key)
            cleaned.append(path)
    if not cleaned:
        return "- （未声明；执行前必须先请求用户确认可写目录）"
    return "\n".join(f"- `{d}`" for d in cleaned)


def image_block(task):
    """任务图片段落：目录固定，派发/审核前会实时扫描，后放进去的图也有效。"""
    folder = str(task.get("image_dir") or "").strip()
    if not folder:
        base = os.path.dirname(task.get("summary_path") or "")
        folder = os.path.join(base, "images") if base else "images"
    folder = os.path.abspath(folder)
    names = [n for n in (task.get("images") or []) if n]
    lines = [
        "任务图片目录：`" + folder + "`",
        "开始前先检查该目录；如目录内有图片（png/jpg/jpeg/gif/webp/bmp），必须逐张查看，"
        "图片是需求、界面或错误现象的重要参考依据。",
        "图片仅供阅读参考，不要修改、重命名或删除图片文件。",
    ]
    if names:
        lines.append("已知附图（也可能还有之后手动放入的其它图片）：")
        for n in names:
            lines.append("- `" + os.path.join(folder, n) + "`")
    else:
        lines.append("当前任务未预置附图；如果后来有人把图片放进该目录，同样要先查看再动手。")
    return "\n".join(lines)


def fill(template_name, values):
    """用 values 替换模板里的 {{变量}}，返回填充后的文本。"""
    text = read_text(os.path.join(TEMPLATES, template_name))
    for key, val in values.items():
        text = text.replace("{{" + key + "}}", str(val))
    return text


def model_hint_block(task):
    """G3：把复杂度/建议模型写进提示词开头（仅作记录，不自动切换模型）。
    未做润色评估的任务返回空串，老任务生成的提示词保持原样。"""
    level = str(task.get("complexity") or "").strip()
    if not level:
        return ""
    labels = {"simple": "简单", "medium": "中等", "complex": "复杂"}
    label = labels.get(level, level)
    model = str(task.get("recommended_model") or "").strip()
    model_text = "`" + model + "`" if model else "（尚未配置，请在 config.json 的 complexity_models 中填本机可用模型名）"
    reason = str(task.get("complexity_reason") or "").strip()
    lines = [
        "> **复杂度评估**：" + label,
        "> **建议模型**：" + model_text,
    ]
    if reason:
        lines.append("> **判断理由**：" + reason)
    lines.append("> 说明：以上仅为系统给出的评估记录，实际使用哪个模型由派发方（Codex 客户端或派发参数）在启动前决定；"
                 "本节不构成对任务内容的修改，也不要求你切换模型。")
    return "\n" + "\n".join(lines) + "\n"


def validate(values, required):
    """校验必填字段，返回缺失字段名列表。"""
    return [k for k in required if not str(values.get(k, "")).strip()]


def structured_path(task):
    """结构化数据文件路径；兼容老任务 meta 里没有此字段的情况。"""
    p = task.get("structured_path")
    if p:
        return p
    base = os.path.dirname(task.get("summary_path") or "")
    return os.path.join(base, "structured.json") if base else "structured.json"


STRUCTURED_FIELDS = """- `completed`: 布尔值，任务是否完成
- `changed_files`: 字符串数组，本次改动的**源码文件**路径（不要列 summary.md / structured.json 这类系统生成的文件）
- `risk_level`: "low" / "medium" / "high" 三选一
- `summary`: 简要说明做了什么
- `verification`: 验证了什么、结果如何
- `remaining_issues`: 遗留问题或风险，没有写"无"
"""

# 结构化数据只落文件，对话回复保持自然语言（用户反馈：不想看到 Codex 回一段 JSON）
STRUCTURED_TAIL = """

## 附：结构化数据输出（只写文件，不影响对话回复）

除写入上面的 `summary.md` 外，请额外把下面这个 JSON **写入文件**（不是回复给我）：

`{{结构化数据路径}}`

文件内容必须是一个 JSON 对象（不要带 Markdown 代码块标记），包含以下字段：

""" + STRUCTURED_FIELDS + """
这个 JSON 供系统自动判定与统计，请严格按上述字段名输出。

**写入时机**：与 `summary.md` 完全一致——系统单轮派发时，任务完成后立即写；
用户手动粘提示词、需要多轮对话时，**只有用户明确说"任务完成，写总结"才写**（两个文件一起写、覆盖式重写），
中间轮次两个文件都不要碰。

**关于你的对话回复（重要）**：请用正常的中文自然语言，简要说明做了什么、验证了什么、有什么遗留问题，
说人话即可。不要在对话里输出 JSON、不要输出代码块、也不要复述本节要求；
机器可读的内容只放在上面那个文件里。"""


def structured_tail(task):
    return STRUCTURED_TAIL.replace("{{结构化数据路径}}", structured_path(task))


def make_task_prompt(task, config=None, template_name=None):
    """生成执行任务的提示词。task 为任务 dict；config 可选；template_name 可指定禅道模板。"""
    values = {
        "任务标题": task["title"],
        "任务描述": task["description"],
        "代码目录": dirs_block(task.get("code_dirs")),
        "可写路径声明": write_dirs_block(task),
        "必读文档": must_read_block(task.get("must_read_docs")),
        "任务图片": image_block(task),
        "总结路径": task["summary_path"],
        "任务编号": task["id"],
        "生成时间": task["created_at"],
        "模型建议": model_hint_block(task),
        "禅道编号": task.get("bug_id") or "（非禅道来源）",
        "禅道标题": task.get("bug_title") or "（无）",
        "禅道链接": task.get("bug_link") or "（无）",
        "禅道优先级": task.get("bug_priority") or "（未记录）",
        "禅道状态": task.get("zentao_status") or "（未记录）",
    }
    text = fill(template_name or "通用开发任务.md", values)
    if config and config.get("structured_summary", True):
        text += structured_tail(task)
    return text


def make_review_prompt(task, config):
    """生成审核任务的提示词。task 为任务 dict，config 为全局配置。"""
    values = {
        "任务编号": task["id"],
        "任务标题": task["title"],
        "任务描述": task["description"],
        "代码目录": dirs_block(task.get("code_dirs")),
        "可写路径声明": write_dirs_block(task),
        "必读文档": must_read_block(task.get("must_read_docs")),
        "任务图片": image_block(task),
        "提示词路径": task["prompt_path"],
        "总结路径": task["summary_path"],
        "改动路径": task["diff_path"],
        "SVN基线": task.get("svn_base_revision") or "（未记录基线，展示的是工作副本当前改动）",
        "通过分数": config.get("pass_score", 80),
        "审核报告路径": task["review_path"],
        "审核工具": "Codex CLI" if str(config.get("review_cli") or "claude").lower() == "codex" else "Claude CLI",
    }
    return fill("审核任务.md", values)


def make_rework_prompt(task, review_text, summary_text, round_no, config=None):
    """生成返工修复提示词：原始需求 + 上次总结 + 审核问题清单。"""
    values = {
        "返工轮次": str(round_no),
        "任务编号": task["id"],
        "任务标题": task["title"],
        "任务描述": task["description"],
        "代码目录": dirs_block(task.get("code_dirs")),
        "可写路径声明": write_dirs_block(task),
        "必读文档": must_read_block(task.get("must_read_docs")),
        "任务图片": image_block(task),
        "上一轮总结": (summary_text or "（上一轮未写总结）")[:12000],
        "审核报告": (review_text or "（无审核报告）")[:12000],
        "总结路径": task["summary_path"],
    }
    text = fill("返工修复.md", values)
    if config and config.get("structured_summary", True):
        text += structured_tail(task)
    return text


# ---------- 自动派发：方案阶段 ----------
PLAN_TEMPLATE = "自动派发方案阶段.md"


def plan_stage_block():
    """方案阶段说明（模板文件），拼在原提示词末尾；原提示词文件本身不改。"""
    return read_text(os.path.join(TEMPLATES, PLAN_TEMPLATE)).strip()


def make_plan_prompt(base_prompt, prev_plan="", notes="", round_no=1):
    """新开会话出方案。修订轮但没有可续接的会话时，把上一版方案和批注一起带上。"""
    text = str(base_prompt or "").rstrip() + "\n\n" + plan_stage_block() + "\n"
    if prev_plan:
        text += ("\n## 附：上一版方案（第 " + str(round_no - 1) + " 版）\n\n" +
                 str(prev_plan).strip() + "\n")
    if notes:
        text += ("\n## 附：用户对上一版方案的批注\n\n" + str(notes).strip() + "\n\n"
                 "请根据批注输出完整的第 " + str(round_no) + " 版方案。\n")
    return text


def make_plan_revise_message(notes, round_no):
    """续接会话时的修订指令：上下文已在会话里，只发批注。"""
    return (
        "用户审阅了你的第 " + str(round_no - 1) + " 版方案，批注如下：\n\n" +
        str(notes or "").strip() + "\n\n"
        "请根据批注修订方案。现在仍然是方案阶段：只读，不改任何文件，"
        "不写 summary.md 和 structured.json。\n"
        "最终回复输出完整的第 " + str(round_no) + " 版方案（同样的 6 段格式），"
        "不要只回答批注里的问题。"
    )


def make_plan_approved_message(task, notes="", base_prompt="", plan_text=""):
    """批准实施。续接会话时只发这一段；没有会话时 base_prompt/plan_text 非空，整段新开会话。"""
    notes = str(notes or "").strip()
    lines = []
    if base_prompt:
        lines += [str(base_prompt).rstrip(), "", "## 附：用户已批准的方案", "",
                  str(plan_text or "（方案文件为空）").strip(), ""]
        lines.append("用户已批准上面的方案" + ("，附加批注如下：" if notes else "。"))
    else:
        lines.append("用户已批准你的方案" + ("，附加批注如下：" if notes else "。"))
    if notes:
        lines += ["", notes]
    lines += [
        "",
        "现在进入实施阶段，你已有写权限：",
        "1. 按已批准的方案修改代码；批注与方案冲突时以批注为准。实施中需要偏离方案时，"
        "在总结的「为什么这么做」里说明原因。",
        "2. 遵守原任务提示词里的可写路径、必读文档和输出要求。",
        "3. 这是系统自动派发，用户无法回复你。完成后立即写 `" + str(task.get("summary_path") or "summary.md") +
        "` 和 `" + structured_path(task) + "`。",
    ]
    return "\n".join(lines) + "\n"


def now_stamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
