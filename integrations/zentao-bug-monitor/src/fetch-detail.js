/**
 * 详情补全：读取 bugs-raw.json，逐条打开详情页，补充重现步骤、模块、解决方案等字段。
 * 禅道列表页信息太少，必须进详情才能评估“能不能自动改”。
 */
import fs from 'node:fs';
import path from 'node:path';
import { config } from './config.js';
import { launchBrowser, isLoggedIn } from './browser.js';

const RAW = () => path.join(config.outputDir, 'bugs-raw.json');

// 从详情页提取字段
async function extractDetail(page) {
  return page.evaluate(() => {
    // 基本信息：th -> td
    const info = {};
    document.querySelectorAll('table tr').forEach((tr) => {
      const th = tr.querySelector('th');
      const td = tr.querySelector('td');
      if (th && td) info[th.innerText.trim()] = td.innerText.trim();
    });

    // 重现步骤：第一个 detail-content.article-content
    const stepsEl = document.querySelector('.detail-content.article-content');
    const steps = stepsEl ? stepsEl.innerText.trim() : '';

    return {
      steps,
      module: info['所属模块'] || '',
      bugType: info['Bug类型'] || '',
      severity: info['严重程度'] || '',
      pri: info['优先级'] || '',
      status: info['Bug状态'] || '',
      resolution: info['解决方案'] || '',
      keywords: info['关键词'] || '',
      images: Array.from(document.querySelectorAll('.detail-content.article-content img'))
        .map(img => img.getAttribute('src'))
        .filter(Boolean),
    };
  });
}

const IMAGE_EXT = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/gif': 'gif',
  'image/webp': 'webp',
  'image/bmp': 'bmp',
};

async function downloadImages(page, bugId, sources) {
  if (!Array.isArray(sources) || !sources.length) return [];
  const dir = path.join(config.outputDir, 'images', String(bugId));
  fs.mkdirSync(dir, { recursive: true });
  const saved = [];

  for (let i = 0; i < sources.length; i++) {
    try {
      const url = new URL(sources[i], config.baseUrl).href;
      const resp = await page.request.get(url);
      if (!resp.ok()) {
        console.log(`  #${bugId} 截图 ${i + 1} 下载失败：HTTP ${resp.status()}`);
        continue;
      }
      const contentType = (resp.headers()['content-type'] || '').split(';')[0].toLowerCase();
      const ext = IMAGE_EXT[contentType] || 'png';
      const fileMatch = url.match(/fileID=(\d+)/);
      const name = fileMatch ? `${bugId}_${fileMatch[1]}.${ext}` : `${bugId}_${i + 1}.${ext}`;
      const full = path.join(dir, name);
      fs.writeFileSync(full, await resp.body());
      saved.push({ path: full, url, name });
    } catch (e) {
      console.log(`  #${bugId} 截图 ${i + 1} 下载失败：${e.message}`);
    }
  }
  return saved;
}

async function main() {
  const bugs = JSON.parse(fs.readFileSync(RAW(), 'utf8'));
  const { browser, page } = await launchBrowser({ withState: true });

  try {
    // 先确认登录态
    await page.goto(config.bugUrl, { waitUntil: 'domcontentloaded' });
    if (!(await isLoggedIn(page))) {
      console.error('登录态无效，请先运行：npm run login');
      process.exit(1);
    }

    // 逐条补详情：加个小延时，别把禅道刷太狠
    for (let i = 0; i < bugs.length; i++) {
      const b = bugs[i];
      const url = config.baseUrl + '/index.php?m=bug&f=view&bugID=' + b.id;
      await page.goto(url, { waitUntil: 'domcontentloaded' });
      const detail = await extractDetail(page);
      const images = await downloadImages(page, b.id, detail.images);
      Object.assign(bugs[i], detail, { images });
      console.log(
        `  [${i + 1}/${bugs.length}] #${b.id} 详情已补，步骤 ${detail.steps.length} 字，截图 ${images.length} 张`
      );
      await page.waitForTimeout(200);
    }

    fs.writeFileSync(RAW(), JSON.stringify(bugs, null, 2), 'utf8');
    console.log('详情已写回：' + RAW());
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  console.error('详情抓取出错：', err.message);
  process.exit(1);
});
