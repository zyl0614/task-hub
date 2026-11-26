/**
 * 主流程：抓取 → 分类 → 出报告。
 * 注意：这里只“读”和“分类”，不改任何代码、不回写禅道。
 * 真正改代码前会提示你，由你确认后才进行（后续阶段）。
 */
import fs from 'node:fs';
import path from 'node:path';
import { config } from './config.js';
import { classifyAll } from './classify.js';
import { estimateAll, analyze } from './estimate.js';
import { writeReport } from './report.js';

function main() {
  const rawFile = path.join(config.outputDir, 'bugs-raw.json');
  if (!fs.existsSync(rawFile)) {
    console.error('没找到抓取结果，请先运行：npm run fetch');
    process.exit(1);
  }

  const bugs = JSON.parse(fs.readFileSync(rawFile, 'utf8'));
  const classified = classifyAll(bugs);
  const results = estimateAll(classified); // 评估难度并排名
  const { jsonPath, mdPath } = writeReport(results);

  // 终端简单统计
  const count = (v) => results.filter((b) => b.classification.verdict === v).length;
  console.log(`分类完成，共 ${results.length} 条：`);
  console.log(`  ✅ 可自动改候选：${count('likely')}`);
  console.log(`  🔍 需先定位代码：${count('need_loc')}`);
  console.log(`  ⛔ 不建议自动改：${count('unlikely')}`);
  console.log(`  ❓ 信息不足：${count('unknown')}`);
  console.log('\n【难度排名分析】\n' + analyze(results));
  console.log('\n前 5 条建议优先处理：');
  results.slice(0, 5).forEach((b) => {
    console.log(`  ${b.priority.rank}. [${b.priority.level}] #${b.id} ${b.title.slice(0, 36)}`);
  });
  console.log('\n报告已生成：');
  console.log('  ' + mdPath);
  console.log('  ' + jsonPath);
}

main();
