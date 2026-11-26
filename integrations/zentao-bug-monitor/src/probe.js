/**
 * 只读探测：用 Edge 打开登录页，确认关键选择器是否存在。
 * 不填账号、不点登录、不做任何写操作。
 */
import { config } from './config.js';
import { launchBrowser } from './browser.js';

async function main() {
  console.log('Edge 路径：' + (config.edgePath || '未找到'));
  const { browser, page } = await launchBrowser();
  try {
    const loginUrl = config.baseUrl + '/index.php?m=user&f=login';
    await page.goto(loginUrl, { waitUntil: 'domcontentloaded' });
    console.log('页面标题：' + (await page.title()));
    const checks = {
      '用户名 #account': await page.locator('#account').count(),
      '密码 input[name=password]': await page.locator('input[name="password"]').count(),
      '登录按钮 #submit': await page.locator('#submit').count(),
    };
    console.log('选择器探测：');
    for (const [name, n] of Object.entries(checks)) {
      console.log(`  ${n > 0 ? '✅' : '❌'} ${name} (找到 ${n} 个)`);
    }
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  console.error('探测出错：', err.message);
  process.exit(1);
});
