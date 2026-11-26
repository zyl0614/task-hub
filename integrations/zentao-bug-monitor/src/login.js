/**
 * 登录模块：打开禅道登录页，填账号密码，成功后保存登录态。
 * 用法：npm run login
 */
import { config, checkConfig } from './config.js';
import { launchBrowser, saveState, isLoggedIn } from './browser.js';

async function main() {
  const missing = checkConfig();
  if (missing.length) {
    console.error('配置不完整，请先在 .env 里填好：\n  - ' + missing.join('\n  - '));
    process.exit(1);
  }

  console.log('正在启动 Edge...');
  const { browser, context, page } = await launchBrowser();

  try {
    const loginUrl = config.baseUrl + '/index.php?m=user&f=login';
    console.log('打开登录页：' + loginUrl);
    await page.goto(loginUrl, { waitUntil: 'domcontentloaded' });

    // 禅道登录表单：用户名 #account，密码 input[name=password]，提交按钮 #submit
    await page.locator('#account').fill(config.account);
    await page.locator('input[name="password"]').fill(config.password);

    await Promise.all([
      page.waitForLoadState('networkidle').catch(() => {}),
      page.locator('#submit').click(),
    ]);

    // 验证是否登录成功
    const ok = await isLoggedIn(page);
    if (!ok) {
      console.error('登录失败：仍然停留在登录页，请检查账号密码是否正确。');
      process.exit(1);
    }

    await saveState(context);
    console.log('✅ 登录成功，登录态已保存到 state/auth.json');
    console.log('   当前页面：' + page.url());
  } finally {
    await browser.close();
  }
}

main().catch((err) => {
  console.error('登录过程出错：', err.message);
  process.exit(1);
});
