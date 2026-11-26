# 开发任务管理台

一个本地桌面任务台：把开发需求整理成标准任务档案（提示词 + 图片 + 必读文档），交给 Codex / Claude 执行，再由独立审核流程按百分制检查，最后把总结、审核报告、改动材料和审计记录都留在任务目录里。

> 当前版本：2026-11-26  
> 许可证：MIT  
> 详细使用说明：[功能说明与使用指南.md](功能说明与使用指南.md)  
> 执行方 / 审核方规则：[docs/任务管理系统注意事项.md](docs/任务管理系统注意事项.md)

## 主要功能

- 新建任务：标题、描述、代码目录、可写目录、截图粘贴、必读文档、模板、复杂度评估。
- 三种执行方式：自动派发、复制提示词、打开客户端。
- 客户端三阶段约定：先出方案 → 用户确认后实施 → 提交成果后手动审核。
- 方案关卡：自动派发可先只读出方案，用户批准或批注修改后再实施。
- 审核闭环：百分制评分、通过 / 打回 / 执行失败、通知中心。
- 返工闭环：手动返工、只通知、自动返工；客户端原会话续改指令。
- 继续对话：在原有 CLI 会话里追加需求，不改写原提示词。
- 多任务队列：默认并发 3，同目录互斥，超限自动排队。
- 历史参考与经验卡：从已完成任务和客户端会话里沉淀约定，自动拼进提示词。
- SVN 相关：执行前基线、提交信息生成、回滚预览、越界检查。
- 审计轨迹：`audit.jsonl` 哈希链记录关键事件。
- 禅道 Bug 导入：可选模块，见 [`integrations/zentao-bug-monitor`](integrations/zentao-bug-monitor)。

## 适用环境

当前是 **Windows 优先** 的桌面程序：

- Windows 10 / 11；
- Python 3.10+，并加入 PATH；
- 至少安装 Codex CLI 或 Claude CLI 之一；
- 需要 SVN 基线 / 提交信息 / 回滚预览时，本机需有 `svn`；
- 仅禅道 Bug 导入模块需要 Node.js 20+ 与 Microsoft Edge。

Linux / macOS 需要自行适配 `.bat` 启动脚本、窗口置前和 Windows 路径逻辑。

## 安装与启动

```bat
git clone <你的仓库地址> task-hub
cd task-hub

python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

copy config.example.json config.json
```

然后编辑 `config.json`，至少设置：

- `repo`：你的代码仓库根目录；
- `codex_exe` / `claude_exe`：本机可执行文件或命令；
- `review_cli`：审核工具，`codex` 或 `claude`；
- `dispatch_cli`：自动派发工具；
- `quick_dirs`：可选，新建任务里的快捷目录。

配置好后，双击根目录的 `启动.bat`。

> `config.json` 已被 `.gitignore` 忽略，不会提交到仓库。请不要把账号、密码、内网地址或真实任务数据写进会被提交的文件。

## 快速上手

1. 双击 `启动.bat`。
2. 点右上角「设置」，确认客户端 / 审核工具 / 自动派发工具。
3. 点「+ 新建任务」，填标题、描述、代码目录，选模板，点「生成任务」。
4. 小任务可直接「自动派发」；复杂任务建议「复制提示词」或「客户端」，按三阶段约定推进。
5. 执行完成后点「审核」或等待自动审核。
6. 在任务详情里查看提示词、总结、审核报告、返工历史、审计轨迹等。

完整流程、按钮说明、场景选择、FAQ 见 [功能说明与使用指南.md](功能说明与使用指南.md)。

## 关于禅道模块

`integrations/zentao-bug-monitor/` 是可选的 Bug 导入器，通过浏览器自动化读取“指派给我的 Bug”，分类后写入交接文件，任务台可据此预填新建任务表单。

它与核心任务台解耦：不用禅道完全可以忽略这个目录。需要时再按 [禅道模块说明](integrations/zentao-bug-monitor/README.md) 配置。

账号密码只存在本地 `.env`，`.env`、`state/`、`output/` 均不会入库。禅道企业版或定制页面可能需要调整选择器。

## 目录结构

```text
task-hub/
├─ hub.py                 后端主逻辑与 pywebview API
├─ cards.py               经验卡抽取与挂载
├─ knowledge.py           历史参考匹配
├─ prompt_gen.py          提示词生成
├─ task_store.py          任务档案读写
├─ codex_run.py           Codex CLI 封装
├─ launcher.py            启动器
├─ public/index.html      桌面端 H5 界面
├─ templates/             提示词模板
├─ docs/                  必读规则与设计稿
├─ schema/                结构化总结 schema
├─ integrations/
│  └─ zentao-bug-monitor/ 可选禅道 Bug 导入器
├─ config.example.json    配置模板
├─ requirements.txt       Python 依赖
├─ 启动.bat               Windows 启动入口
└─ 功能说明与使用指南.md  详细使用文档
```

运行时会生成 `tasks/`、`tasks-index.json`、`audit-archive/`、`handoff/` 等本地数据，这些都不应提交。

## 常见问题

**Q：客户端写完总结后没有自动审核？**  
当前设计是手动审核：回任务台点「审核」。

**Q：为什么显示“越界待处理”？**  
通常是没有填写代码目录。新逻辑对未声明目录的任务不再做越界扫描；确认改动无误后可直接审核。

**Q：「继续对话」按钮不显示？**  
任务必须保留 CLI 会话号，且状态为已完成 / 已打回 / 执行失败 / 越界待处理。

**Q：Kimi 第三方复核能用吗？**  
`docs/第三方复核设计.md` 只是设计稿，尚未实现。

## 安全与隐私

- 不要把 `config.json`、`.env`、`tasks/`、`output/`、`state/` 提交到仓库。
- 任务截图、总结、审计记录可能包含内部信息，分享前请自行脱敏。
- 使用浏览器自动化访问禅道前，请确认所在单位的使用政策。

## 许可证

MIT License。详见 [LICENSE](LICENSE)。
