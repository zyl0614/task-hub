/**
 * 难度评估测试：10 条 case，验证难度分与排名符合预期。
 * 用法：node src/test-estimate.js
 */
import { estimateOne, estimateAll } from './estimate.js';

const cls = (category, verdict = 'need_loc') => ({ category, verdict });

// [名称, bug, 期望难度level]
const cases = [
  ['显示类无定位', { title: '名称乱码', classification: cls('显示/文字') }, '易'],
  ['显示类有步骤', { title: '标高不显示', classification: cls('显示/文字'), steps: '打开图纸标高消失' }, '易'],
  ['数据类无定位', { title: 'json打包', classification: cls('数据/库') }, '中'],
  ['交互类无定位', { title: '按钮无法关闭', classification: cls('交互/操作') }, '中'],
  ['造型类无定位', { title: '未生成造型', classification: cls('造型/建模') }, '难'],
  ['计算类无定位', { title: '面积计算错误', classification: cls('计算/公式') }, '难'],
  ['计算类有代码定位应降级', { title: '公式错误', classification: cls('计算/公式'), entry: 'a.cpp', lines: '10' }, '中'],
  ['功能新增最难', { title: '增加功能', classification: cls('功能新增') }, '难'],
  ['偶现问题升到最难', { title: '偶现崩溃', classification: cls('计算/公式', 'unlikely') }, '难'],
  ['其他类', { title: '有点问题', classification: cls('其他') }, '中'],
];

let passed = 0;
console.log('难度评估测试：\n');
for (const [name, bug, expLevel] of cases) {
  const r = estimateOne(bug);
  const ok = r.level === expLevel;
  if (ok) passed++;
  console.log(`${ok ? '✅' : '❌'} ${name}  期望=${expLevel} 实际=${r.level}(分${r.score})`);
}

// 排名测试：易的必须排在难的前面
const batch = [
  { id: '1', title: '面积计算错', classification: cls('计算/公式') },
  { id: '2', title: '名称乱码', classification: cls('显示/文字') },
  { id: '3', title: '未生成造型', classification: cls('造型/建模') },
];
const ranked = estimateAll(batch);
// 只要求：易的(2)排第一，两个难的(4分)排后面即可（同为难时按编号，不强制内部顺序）
const rankOk = ranked[0].id === '2' && ranked[0].priority.level === '易'
  && ranked.slice(1).every((b) => b.priority.level === '难');
if (rankOk) passed++;
console.log(`${rankOk ? '✅' : '❌'} 排名：易(2)在前、难的在后 → ${ranked.map((b) => b.id + '(' + b.priority.level + ')').join(' < ')}`);

const total = cases.length + 1;
console.log(`\n结果：${passed}/${total} 通过`);
process.exit(passed === total ? 0 : 1);
