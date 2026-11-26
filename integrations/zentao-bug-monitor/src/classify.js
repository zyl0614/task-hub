/**
 * 分类模块：给 bug 打两类标签
 *   1. category   —— 问题性质（计算错误/显示异常/造型问题…），基于标题关键词
 *   2. verdict    —— 自动可行性（是否有足够信息定位到代码）
 *   3. suggestion —— 建议怎么做
 *
 * 设计：规则链 + 关键词映射，都是小函数，加规则只需往表里加一行。
 * 换大模型时只改 classifyBug 实现，对外接口不变。
 * 注意：这是启发式辅助判断，不是定论，最终由人确认。
 */

// 关键词命中：返回命中的词数组
function hits(text, keywords) {
  return keywords.filter((k) => (text || '').includes(k));
}

// 问题性质分类表：按优先级从上到下，命中即归类
// 顺序有讲究：特征明确的放前面，避免被泛化词抢走（如“荷载乱码”应归显示而非计算）
const CATEGORY_RULES = [
  ['功能新增', ['增加', '新增', '连续标注', '新功能']],
  ['显示/文字', ['乱码', '错位', '不显示', '未显示', '标高', '小数显示', '名称出现']],
  ['计算/公式', ['计算', '公式', '验算', '面积', '承载力', '截面特性']],
  ['造型/建模', ['造型', '生成', '建模', '三维', '视图', '节点板', '导出', '打包']],
  ['交互/操作', ['关闭', '点击', '按钮', '消失', '不能', '无法', '卡顿', '打开']],
  ['数据/库', ['数据库', '数据表', 'SQL', 'json', '文件']],
];

// 判断问题性质
function categorize(title) {
  for (const [name, words] of CATEGORY_RULES) {
    if (hits(title, words).length) return name;
  }
  return '其他';
}

// 重现步骤是否为有效内容（排除 [步骤][结果][期望] 空模板）
function hasRealSteps(steps) {
  if (!steps) return false;
  const cleaned = steps.replace(/\[步骤\]|\[结果\]|\[期望\]|\s/g, '');
  return cleaned.length > 0;
}

// 一票否决：命中即不建议自动改
const VETO_WORDS = ['偶现', '随机', '概率', '偶尔', '不稳定', '复现不了', '性能', '卡顿', '内存泄漏', '死锁', '并发', '超时'];

// 对单个 bug 分类
function classifyBug(bug) {
  const category = categorize(bug.title);
  const categoryHits = hits(bug.title, CATEGORY_RULES.flatMap((r) => r[1]));
  const vetoHits = hits(bug.title, VETO_WORDS);
  const hasCodeLoc = Boolean(bug.entry && bug.lines);
  const stepsOk = hasRealSteps(bug.steps);

  let verdict;
  let suggestion;
  const reasons = [];

  if (vetoHits.length) {
    verdict = 'unlikely';
    reasons.push('命中不稳定/性能类关键词：' + vetoHits.join('、'));
    suggestion = '需人工分析，不建议自动改';
  } else if (hasCodeLoc) {
    verdict = 'likely';
    reasons.push('有明确代码路径和行号，可定位');
    suggestion = '可作为自动改候选，改前仍需你确认';
  } else if (categoryHits.length) {
    // 有明确的业务性质，但缺代码定位
    verdict = 'need_loc';
    reasons.push('标题描述明确（' + categoryHits.slice(0, 3).join('、') + '），但无代码路径/行号');
    if (!stepsOk) reasons.push('重现步骤为空模板，无法确认复现');
    suggestion = '需人工先定位代码；可先把这条交给 AI 辅助分析';
  } else {
    verdict = 'unknown';
    reasons.push('标题信息太少，且无步骤、无代码路径');
    suggestion = '建议补充重现步骤和预期结果后再评估';
  }

  return { category, verdict, confidence: hasCodeLoc ? 'high' : 'low', reasons, suggestion };
}

// 批量分类
function classifyAll(bugs) {
  return bugs.map((bug) => ({ ...bug, classification: classifyBug(bug) }));
}

export { classifyBug, classifyAll };
