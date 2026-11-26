"""
任务书生成模块：把选中的 bug 生成一份可以喂给 agent 的 MD 文档。
这份文档是中间产物，既能喂给 Codex，也能喂给 Claude 或任何 agent。
用法：由 desktop.py 调用，也可命令行 python task_md.py <bugId...>
"""
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
OUTPUT = os.path.join(ROOT, "output")
CLASSIFIED = os.path.join(OUTPUT, "classified-bugs.json")
REPO = os.environ.get("TASK_HUB_REPO", "")
ZENTAO = os.environ.get("ZENTAO_BASE_URL", "")

LEVEL_DESC = {"易": "低", "中": "中", "难": "高"}


def read_bugs():
    if not os.path.exists(CLASSIFIED):
        return []
    with open(CLASSIFIED, "r", encoding="utf-8") as f:
        return json.load(f)


def fmt_steps(steps):
    """重现步骤：空模板要明确标出来，不能让 agent 以为有真实步骤。"""
    if not steps:
        return "_（禅道里没有填写重现步骤）_"
    cleaned = steps.replace("[步骤]", "").replace("[结果]", "").replace("[期望]", "")
    cleaned = "".join(cleaned.split())
    if not cleaned:
        return "_（禅道里只有空的步骤模板 [步骤]/[结果]/[期望]，没有实际内容）_"
    return steps.strip()


def build_md(bug, repo=None):
    """为单个 bug 生成任务书 MD 文本。repo 为本次限定的代码目录。"""
    c = bug.get("classification", {})
    p = bug.get("priority", {})
    link = f"{ZENTAO}{bug.get('link', '')}"
    reasons = "\n".join(f"- {r}" for r in c.get("reasons", [])) or "- （无）"
    code_root = repo or REPO or "."

    images = bug.get("images") or []
    if images:
        image_lines = "\n".join(
            f"- 截图{i}（禅道原图）：`{img.get('path', '')}`\n"
            f"  请用 Read 工具打开这张图，结合图中报错、红框、界面状态一起分析。"
            for i, img in enumerate(images, 1)
        )
        image_section = f"""## 五、禅道截图（请先看图）

{image_lines}

- 这些截图来自禅道详情页，可能包含重现步骤里没写出来的关键信息。
- 这些路径已经授权给 Claude 访问，可以直接用 Read 工具打开。
- 请先逐张查看；如果看不清，明确说看不清，不要臆断。
"""
    else:
        image_section = """## 五、禅道截图

- （禅道详情页没有附图）
"""

    return f"""# Bug 分析与修复任务书

> 本文档由禅道 Bug 自动生成，供 AI agent 读取。目标是：**先定位、分析并给出修复方案，暂不改代码**。

## 一、Bug 基本信息

| 项目 | 内容 |
| --- | --- |
| 禅道编号 | #{bug.get('id', '')} |
| 标题 | {bug.get('title', '')} |
| 禅道链接 | {link} |
| 问题性质 | {c.get('category', '未知')} |
| 难度 | {p.get('level', '未知')}（预计修复风险：{LEVEL_DESC.get(p.get('level'), '未知')}） |
| 类型 | {bug.get('bugType') or bug.get('type', '未知')} |
| 严重程度 | {bug.get('severity', '未知')} |
| 模块 | {bug.get('module') or '（未填写）'} |
| 当前指派 | {bug.get('assignedTo', '未知')} |

## 二、重现步骤

{fmt_steps(bug.get('steps'))}

## 三、分类系统的判断

{reasons}

- 处理建议：{c.get('suggestion', '无')}

## 四、重要提示：信息缺失

- 该 bug **没有代码路径 / 行号**信息。
- 该 bug **重现步骤不完整**（见上），需要你在代码库里自行探索、根据标题语义定位。
- 因此下面的分析任务以"探索定位 + 给出候选方案"为主，**不要臆断**，找不到可靠位置就如实说明。

{image_section}
## 六、代码库（搜索范围已限定）

- **本次只在这个目录里查找：`{code_root}`**
- 请**严格限制在这个目录内**搜索和读取，不要跑到上级或其它目录去遍历（除非这里确实找不到，那就明确说明并给出你建议的下一步目录）。
- 定位建议：先用标题里的术语、模块名、函数名或报错文本在该目录内搜索，再结合目录结构缩小范围。
- **如果定位某个类/函数耗时过长，明确列出候选位置并说明卡在哪，交给用户确认**（用户有代码定位协作习惯）。

## 七、你的任务（只读分析，不要改代码）

1. 在代码库里探索，找出与这个 bug 最相关的 1~3 处代码位置（文件 + 大致函数/行号）。
2. 分析可能的根因，按可能性排序，每处说明推断依据。
3. 给出具体的修复方案：改哪个文件、哪个函数、大概怎么改。
4. 列出修复的风险点和需要注意的地方（尤其是编码、兼容性）。
5. 如信息不足以下结论，明确列出"需要用户补充的信息"。

## 八、约束（务必遵守）

- **本阶段只做只读分析和方案输出，绝对不要修改任何代码文件**。
- 不要编译工程。
- 不要改变任何文件的原有编码格式（尤其含中文的文件，避免乱码）。
- 遵守最小化改动原则。
- 输出用中文，说人话，条理清晰。

## 九、输出格式

请按以下结构输出分析结论：

```
## 定位结果
（最相关的代码位置，文件+函数+行号）

## 根因分析
（按可能性排序，每点带推断依据）

## 修复方案
（改哪里、怎么改，具体到函数级）

## 风险与注意
（编码、兼容性、回归风险）

## 需要你补充的信息
（信息不足时列出；充分则写"无"）
```
"""


def generate(ids, repo=None):
    """按 bug 编号列表生成 MD 文件，repo 为限定的代码目录。"""
    bugs = read_bugs()
    wanted = set(ids)
    chosen = [b for b in bugs if b.get("id") in wanted]
    if not chosen:
        return []

    os.makedirs(OUTPUT, exist_ok=True)
    paths = []
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for b in chosen:
        md = build_md(b, repo)
        path = os.path.join(OUTPUT, f"task_{b['id']}_{stamp}.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(md)
        paths.append(path)
    return paths


if __name__ == "__main__":
    ids = sys.argv[1:]
    if not ids:
        # 没传编号就取 selected.json
        sel = os.path.join(OUTPUT, "selected.json")
        if os.path.exists(sel):
            with open(sel, "r", encoding="utf-8") as f:
                ids = [b["id"] for b in json.load(f)]
    if not ids:
        print("用法：python task_md.py <bugId...>  或先勾选生成 selected.json")
        sys.exit(1)
    for p in generate(ids):
        print("已生成：" + p)
