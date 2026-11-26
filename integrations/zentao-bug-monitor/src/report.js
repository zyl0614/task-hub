/**
 * 报告模块：把分类结果输出成 JSON 和 Markdown 清单。
 * 只负责格式化，不做业务判断。
 */
import fs from 'node:fs';
import path from 'node:path';
import { config } from './config.js';
import { analyze } from './estimate.js';

const VERDICT_LABEL = {
  likely: '✅ 可自动改候选',
  unlikely: '⛔ 不建议自动改',
  need_loc: '🔍 需先定位代码',
  unknown: '❓ 信息不足待判断',
};

// 生成 Markdown 清单文本
function toMarkdown(results) {
  const lines = [
    '# 禅道 Bug 分类清单',
    '',
    `生成时间：${new Date().toLocaleString('zh-CN')}`,
    `数据来源：${config.bugUrl}`,
    `共 ${results.length} 条`,
    '',
    '## 难度分析（建议从前往后改）',
    '',
    ...analyze(results).split('\n').map((l) => '> ' + l),
    '',
    '## 明细（按难度从易到难）',
    '',
    '| 建议顺序 | 难度 | 编号 | 标题 | 问题性质 | 自动可行性 | 理由 / 建议 |',
    '| --- | --- | --- | --- | --- | --- | --- |',
  ];

  for (const b of results) {
    const c = b.classification;
    const p = b.priority;
    const title = (b.title || '').replace(/\|/g, '\\|');
    const detail = (c.reasons.concat(c.suggestion ? ['建议：' + c.suggestion] : [])).join('；').replace(/\|/g, '\\|');
    lines.push(
      `| ${p.rank} | ${p.level} | ${b.id} | ${title} | ${c.category} | ${VERDICT_LABEL[c.verdict]} | ${detail} |`
    );
  }
  return lines.join('\n');
}

// 写出 JSON 和 Markdown 两个文件
function writeReport(results) {
  fs.mkdirSync(config.outputDir, { recursive: true });
  const jsonPath = path.join(config.outputDir, 'classified-bugs.json');
  const mdPath = path.join(config.outputDir, 'bug-report.md');

  fs.writeFileSync(jsonPath, JSON.stringify(results, null, 2), 'utf8');
  fs.writeFileSync(mdPath, toMarkdown(results), 'utf8');

  return { jsonPath, mdPath };
}

export { writeReport, toMarkdown };
