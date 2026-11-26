# 禅道 Bug 导入模块（可选）

这是一个独立的 Bug 导入器：用 Playwright 驱动本机 Edge，读取禅道“指派给我的 Bug”，做启发式分类和难度评估，然后把选中的 Bug 写成交接文件，供任务台预填新建任务表单。

该模块是可选的；不使用禅道时可以完全忽略它。

## 前置条件

- Node.js 20+
- Microsoft Edge
- Python 3.10+（仅 `desktop.py` 窗口需要）
- 一个可访问的禅道实例（开源版 / 企业版均可，页面结构不同可能需要改选择器）

## 配置

```bat
cd integrations\zentao-bug-monitor
npm install
copy .env.example .env
```

编辑 `.env`：

```ini
ZENTAO_BASE_URL=http://your-zentao.example.com
ZENTAO_BUG_URL=http://your-zentao.example.com/index.php?m=my&f=bug&type=assignedTo
ZENTAO_ACCOUNT=你的账号
ZENTAO_PASSWORD=你的密码
EDGE_PATH=
HEADLESS=false
```

首次登录建议保持 `HEADLESS=false`，方便处理验证码或扫码。登录成功、确认能抓到 Bug 后，再改成 `HEADLESS=true`。

然后双击 `start-bug-monitor.bat`。

> `.env`、`state/`、`output/` 都已被忽略，不要提交。账号密码只存在本机。

## 分类与难度规则

规则是启发式的，只用于辅助排序，最终由人确认。

- `src/classify.js`：问题性质分类表 `CATEGORY_RULES`、一票否决词 `VETO_WORDS`。
- `src/estimate.js`：难度基础分 `BASE_SCORE`。

如果你们的禅道 Bug 术语不同，直接改这两个文件里的关键词表即可。

## 与任务台的关系

- `desktop.py` 会从项目根目录的 `config.json` 读取 `zentao` 段，不会写死本机路径。
- 选中 Bug 后写入 `handoff/from_chandao.json`；任务台读取后预填新建任务表单。
- `config.example.json` 里已给出相对路径示例。

## 安全说明

- 本模块通过浏览器自动化登录禅道，请自行确认所在单位是否允许。
- 不要把真实 Bug 数据、截图、登录态提交到仓库。
- 禅道企业版或定制页面可能改变 DOM 结构，需要自行调整 `src/` 里的选择器。
