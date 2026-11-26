/**
 * 分类逻辑测试：10 条 case，验证符合预期。
 * 用法：node src/test-classify.js
 */
import { classifyBug } from './classify.js';

// [名称, 输入bug, 期望verdict, 期望category(可选)]
const cases = [
  ['带代码路径和行号的代码错误', { title: '按钮点击报空指针', type: 'codeerror', entry: 'src/a.cpp', lines: '120' }, 'likely', null],
  ['标题模糊默认参数错误', { title: '默认参数错误', type: 'config' }, 'unknown', '其他'],
  ['计算类问题无代码路径', { title: '圆管梁节点板面积计算错误' }, 'need_loc', '计算/公式'],
  ['偶现崩溃一票否决', { title: '偶现程序崩溃，概率很低', entry: 'src/b.cpp', lines: '88' }, 'unlikely', null],
  ['性能卡顿一票否决', { title: '打开大图纸时严重卡顿' }, 'unlikely', '交互/操作'],
  ['显示类乱码', { title: '导线荷载名称出现乱码' }, 'need_loc', '显示/文字'],
  ['造型类问题', { title: '图示梁柱未生成造型' }, 'need_loc', '造型/建模'],
  ['仅标题信息太少', { title: '有点问题' }, 'unknown', '其他'],
  ['功能新增', { title: '增加连续标注功能' }, 'need_loc', '功能新增'],
  ['有效重现步骤+代码路径', { title: '计算结果错误', entry: 'src/calc.cpp', lines: '55', steps: '输入1+1得到3' }, 'likely', null],
];

let passed = 0;
console.log('分类逻辑测试：\n');
for (const [name, bug, expVerdict, expCat] of cases) {
  const r = classifyBug(bug);
  let ok = r.verdict === expVerdict;
  if (expCat) ok = ok && r.category === expCat;
  if (ok) passed++;
  const catInfo = expCat ? `  分类期望=${expCat} 实际=${r.category}` : '';
  console.log(`${ok ? '✅' : '❌'} ${name}`);
  console.log(`     可行性期望=${expVerdict} 实际=${r.verdict}${catInfo}`);
}

console.log(`\n结果：${passed}/${cases.length} 通过`);
process.exit(passed === cases.length ? 0 : 1);
