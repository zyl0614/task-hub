/**
 * 交互选择框：列出分类后的 bug，让用户用空格勾选要处理的，回车确认。
 * 只把选中的写到 selected.json，不改任何代码。
 * 用法：npm run select
 */
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import { config } from './config.js';

const CLASSIFIED = () => path.join(config.outputDir, 'classified-bugs.json');
const SELECTED = () => path.join(config.outputDir, 'selected.json');

const MARK = { on: '◉', off: '○' };

// 显示列表，返回当前光标位置
function render(bugs, selected, cursor) {
  const lines = [];
  lines.push('════════════════════════════════════════════════════════════════');
  lines.push('  选择要处理的 Bug  （↑↓ 移动 · 空格 勾选 · 回车 确认 · q 退出）');
  lines.push('  已按难度从易到难排序：排在前面的建议优先处理');
  lines.push('════════════════════════════════════════════════════════════════');
  bugs.forEach((b, i) => {
    const mark = selected.has(b.id) ? MARK.on : MARK.off;
    const pointer = i === cursor ? '➜' : ' ';
    const rank = b.priority ? b.priority.rank : i + 1;
    const level = b.priority ? b.priority.level : '?';
    const cat = b.classification.category;
    const title = (b.title || '').slice(0, 34);
    lines.push(`${pointer} ${mark} 建议${String(rank).padStart(2)} [${level}] #${b.id} [${cat}] ${title}`);
  });
  lines.push('────────────────────────────────────────────────────────');
  lines.push(`  已勾选 ${selected.size} 条`);
  // 清屏后重画
  process.stdout.write('\x1B[2J\x1B[0f' + lines.join('\n') + '\n');
}

function main() {
  const file = CLASSIFIED();
  if (!fs.existsSync(file)) {
    console.error('没有分类结果，请先运行：npm run run');
    process.exit(1);
  }
  const bugs = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (!bugs.length) {
    console.error('没有 bug 可选');
    process.exit(1);
  }

  // 命令行模式：npm run select -- 146842,146826 （适合非交互环境）
  const argIds = process.argv.slice(2).join('');
  if (argIds) {
    const wanted = new Set(argIds.split(',').map((s) => s.trim()).filter(Boolean));
    const chosen = bugs.filter((b) => wanted.has(b.id));
    if (!chosen.length) {
      console.error('没有匹配到编号：' + argIds);
      process.exit(1);
    }
    fs.writeFileSync(SELECTED(), JSON.stringify(chosen, null, 2), 'utf8');
    console.log(`✅ 已按编号保存 ${chosen.length} 条到 ${SELECTED()}`);
    chosen.forEach((b) => console.log(`   #${b.id} ${b.title.slice(0, 40)}`));
    return;
  }

  const selected = new Set();
  let cursor = 0;

  readline.emitKeypressEvents(process.stdin);
  if (process.stdin.isTTY) process.stdin.setRawMode(true);
  process.stdin.resume();

  render(bugs, selected, cursor);

  process.stdin.on('keypress', (str, key) => {
    if (!key) return;
    if (key.name === 'q' || (key.ctrl && key.name === 'c')) {
      process.stdin.setRawMode && process.stdin.setRawMode(false);
      process.stdin.pause();
      console.log('\n已取消，未保存。');
      process.exit(0);
    }
    if (key.name === 'up') cursor = (cursor - 1 + bugs.length) % bugs.length;
    else if (key.name === 'down') cursor = (cursor + 1) % bugs.length;
    else if (key.name === 'space') {
      const id = bugs[cursor].id;
      selected.has(id) ? selected.delete(id) : selected.add(id);
    } else if (key.name === 'return') {
      process.stdin.setRawMode && process.stdin.setRawMode(false);
      process.stdin.pause();
      const chosen = bugs.filter((b) => selected.has(b.id));
      fs.writeFileSync(SELECTED(), JSON.stringify(chosen, null, 2), 'utf8');
      console.log(`\n✅ 已保存 ${chosen.length} 条到 ${SELECTED()}`);
      chosen.forEach((b) => console.log(`   #${b.id} ${b.title.slice(0, 40)}`));
      process.exit(0);
    }
    render(bugs, selected, cursor);
  });
}

main();
