"""
G07 知识沉淀：从已完成任务的总结里，为新任务找相似的历史参考。
纯文本匹配，不依赖第三方库；本模块只做算法，文件读写由调用方负责。
"""
import os
import re

# 无信息量的词，匹配时忽略，避免"修改任务"这类通用词制造假匹配
STOP_TOKENS = {
    # 通用虚词
    "任务", "修改", "进行", "完成", "问题", "一个", "这个", "那个", "以及", "并且",
    "然后", "因此", "所以", "可以", "需要", "已经", "没有", "不是", "就是", "我们",
    "用户", "系统", "文件", "代码", "时候", "情况", "内容", "相关", "使用", "通过",
    "结果", "状态", "检查", "确认", "目前", "其他", "另外", "以下", "以上",
    "md", "cpp", "hpp", "txt", "json", "http", "https", "www",
    # 禅道任务描述的模板套话：多任务里重复出现，会制造假匹配
    "重现", "现步", "步骤", "期望", "原始", "编号", "模块", "优先", "先级", "禅道",
    "链接", "分析", "结论", "分类", "判断", "依据", "建议", "人工", "定位", "路径",
    "行号", "等级", "分数", "理由", "目标", "范围", "涉及", "验收", "方式", "必读",
    "文档", "执行", "要求", "生成", "时间", "开发",
}

_CJK = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"[a-z][a-z0-9_]*|\d+")
# 禅道描述里的固定模板段落，整段剔除，避免套话淹没真正的标题信号
_TPL_SECTION = re.compile(
    r"## (原始 Bug|重现步骤 / 结果 / 期望|AI 分析结论|优先级评估)[\s\S]*?(?=## |$)"
)


def tokenize(text):
    """中文按相邻两字切块，英文数字按完整词；返回去重后的 token 列表。"""
    raw = str(text or "").lower()
    tokens = []
    for block in _CJK.findall(raw):
        for i in range(len(block) - 1):
            token = block[i:i + 2]
            if token not in STOP_TOKENS:
                tokens.append(token)
    for word in _WORD.findall(raw):
        if len(word) >= 2 and word not in STOP_TOKENS:
            tokens.append(word)
        # 下划线命名再拆一层，便于按类名/模块名命中
        if "_" in word:
            for part in word.split("_"):
                if len(part) >= 3 and part not in STOP_TOKENS:
                    tokens.append(part)
    return list(dict.fromkeys(tokens))


def strip_template(text):
    """剔除禅道任务描述里的模板套话段落，只保留有区分度的正文。"""
    return _TPL_SECTION.sub(" ", str(text or ""))


def _token_set(text):
    return set(tokenize(text))


def excerpt(summary, limit=400):
    """从总结里摘「做了什么 / 为什么这么做 / 遗留问题或风险」的正文。"""
    text = str(summary or "")
    sections = re.split(r"^##\s+", text, flags=re.M)[1:]
    picked = []
    for section in sections:
        name, _, body = section.partition("\n")
        if name.strip() in ("做了什么", "为什么这么做", "遗留问题或风险"):
            picked.append(body.strip())
    out = "\n".join(picked).strip()
    if not out:
        out = re.sub(r"^#.*$", "", text, flags=re.M).strip()
    return out[:limit]


def match_tasks(current, candidates, top_k=3, min_shared=2, excerpt_limit=400):
    """返回最相似的 top_k 条历史参考。

    以「标题命中标题」为主信号：标题至少命中 min_shared 个词才纳入候选，
    禅道描述里的模板套话先整段剔除，避免套话制造假匹配。
    打分：标题命中 ×6 + 描述命中 ×1 + 总结命中 ×2。

    current:    {id, title, description, code_dirs}
    candidates: [{id, title, description, summary}]
    result:     [{id, title, score, shared, excerpt}]，按分数降序
    """
    cur_title = _token_set(current.get("title"))
    cur_desc = _token_set(strip_template(current.get("description")))
    for path in current.get("code_dirs") or []:
        cur_desc |= _token_set(os.path.basename(str(path).strip().replace("\\", "/")))
    cur_all = cur_title | cur_desc
    if not cur_all:
        return []

    results = []
    for item in candidates or []:
        if str(item.get("id") or "") == str(current.get("id") or ""):
            continue
        # 标题只对标题，防止"描述里碰巧有词"造成误匹配
        title_hit = cur_title & _token_set(item.get("title"))
        if len(title_hit) < min_shared:
            continue
        desc_hit = cur_all & _token_set(strip_template(item.get("description")))
        summ_hit = cur_all & _token_set(item.get("summary"))
        results.append({
            "id": str(item.get("id") or ""),
            "title": str(item.get("title") or ""),
            "score": len(title_hit) * 6 + len(desc_hit) + len(summ_hit) * 2,
            "shared": len(title_hit) + len(desc_hit) + len(summ_hit),
            "excerpt": excerpt(item.get("summary"), excerpt_limit),
        })
    results.sort(key=lambda row: (-row["score"], -row["shared"], row["title"]))
    return results[:top_k]
