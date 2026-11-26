/**
 * 抓取模块：读取“指派给我的 bug”列表。
 * 已按禅道 pro9.0.3 真实页面结构校准。
 * 表格 #bugList，列顺序：ID / 严重程度 / 优先级 / 类型 / 标题 / 创建 / 指派给 / 解决 / 方案 / 操作
 */
import fs from 'node:fs';
import path from 'node:path';
import { config } from './config.js';
import { launchBrowser, isLoggedIn } from './browser.js';

// 把页面 HTML 存下来，便于结构变化时再次校准
async function dumpPage(page) {
  fs.mkdirSync(config.outputDir, { recursive: true });
  const file = path.join(config.outputDir, 'debug-bug-page.html');
  fs.writeFileSync(file, await page.content(), 'utf8');
}

// 从 #bugList 表格行提取字段
async function extractBugs(page) {
  return page.evaluate(() => {
    const rows = [];
    document.querySelectorAll('#bugList tbody tr').forEach((tr) => {
      const viewLink = tr.querySelector('a[href*="f=view"][href*="bugID"]');
      if (!viewLink) return;

      const href = viewLink.getAttribute('href');
      const idMatch = href.match(/bugID=(\d+)/);
      const cells = Array.from(tr.querySelectorAll('td'));
      const cellText = (i) => (cells[i] ? cells[i].innerText.trim() : '');

      const sevEl = tr.querySelector('.label-severity');
      const severity = sevEl ? sevEl.getAttribute('data-severity') : '';
      const type = cellText(3);
      // 标题用单元格文本：链接的 title 属性在禅道里被引号截断，不可靠
      const title = cellText(4) || viewLink.getAttribute('title') || '';
      const assignedTo = cellText(6);

      rows.push({
        id: idMatch ? idMatch[1] : '',
        title,
        severity,
        type,
        assignedTo,
        link: href,
      });
    });
    return rows;
  });
}

async function main() {
  const { browser, page } = await launchBrowser({ withState: true });
  try {
    await page.goto(config.bugUrl, { waitUntil: 'domcontentloaded' });
    if (!(await isLoggedIn(page))) {
      console.error('登录态无效，请先运行：npm run login');
      process.exit(1);
    }
    await page.waitForLoadState('networkidle').catch(() => {});

    await dumpPage(page);
    const bugs = await extractBugs(page);
    console.log(`抓到 ${bugs.length} 条 bug：`);
    bugs.slice(0, 20).forEach((b) => {
      console.log(`  #${b.id} [严重${b.severity}/${b.type}] ${b.title.slice(0, 40)}`);
    });

    fs.mkdirSync(config.outputDir, { recursive: true });
    const out = path.join(config.outputDir, 'bugs-raw.json');
    fs.writeFileSync(out, JSON.stringify(bugs, null, 2), 'utf8');
    console.log('原始数据已存到：' + out);
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  console.error('抓取过程出错：', err.message);
  process.exit(1);
});
