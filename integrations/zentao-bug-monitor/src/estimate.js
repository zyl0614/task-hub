/**
 * 难度评估模块：给每条 bug 打“易/中/难”分，按从易到难排名，给出建议处理顺序。
 * 输入是已分类的 bug（带 classification），输出排序后的数组。
 * 纯启发式：分数只用于排序参考，不是定论。
 */

// 各类问题的基础难度分（分越大越难）
const BASE_SCORE = {
  '显示/文字': 2,
  '数据/库': 3,
  '交互/操作': 3,
  '造型/建模': 4,
  '计算/公式': 4,
  '功能新增': 5,
  '其他': 3,
};

// 单个 bug 的难度评估 → {score, level, reason}
function estimateOne(bug) {
  const c = bug.classification || {};
  let score = BASE_SCORE[c.category] ?? 3;
  const reason = [];

  reason.push(c.category + '类问题');

  // 有代码路径和行号 → 好定位，降低难度
  if (bug.entry && bug.lines) {
    score -= 1;
    reason.push('有代码路径和行号，好定位');
  }
  // 有真实重现步骤 → 降低难度
  const steps = (bug.steps || '').replace(/\[步骤\]|\[结果\]|\[期望\]|\s/g, '');
  if (steps) {
    score -= 0.5;
    reason.push('有重现步骤，易验证');
  }
  // 偶现/性能类 → 很难
  if (c.verdict === 'unlikely') {
    score += 2;
    reason.push('偶现或性能类，验证困难');
  }

  score = Math.max(1, Math.min(5, score));
  const level = score <= 2 ? '易' : score <= 3.5 ? '中' : '难';
  return { score, level, reason: reason.join('；') };
}

// 批量：评估 + 按分数从易到难排序 + 写回优先级
function estimateAll(bugs) {
  const withScore = bugs.map((b) => ({ ...b, priority: estimateOne(b) }));
  withScore.sort((a, b) =>
    a.priority.score - b.priority.score || String(a.id).localeCompare(String(b.id))
  );
  withScore.forEach((b, i) => { b.priority.rank = i + 1; });
  return withScore;
}

// 生成整体分析摘要文本
function analyze(bugs) {
  const count = (lv) => bugs.filter((b) => b.priority.level === lv).length;
  const easy = bugs.filter((b) => b.priority.level === '易');
  const lines = [
    `共 ${bugs.length} 条：易 ${count('易')} · 中 ${count('中')} · 难 ${count('难')}`,
  ];
  if (easy.length) {
    const first = easy.slice(0, 3).map((b) => '#' + b.id).join('、');
    lines.push(`建议先改${first}（难度最低、最容易验证）`);
  }
  lines.push('排名按“难度从低到高”，排在前面的建议优先处理');
  return lines.join('\n');
}

export { estimateOne, estimateAll, analyze };
