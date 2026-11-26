/**
 * 浏览器公共模块：负责启动 Edge、加载已保存的登录态。
 * 登录和抓取都复用这里，避免重复代码。
 */
import fs from 'node:fs';
import path from 'node:path';
import { chromium } from 'playwright-core';
import { config } from './config.js';

// 启动浏览器。withState=true 时带上已保存的登录态
export async function launchBrowser({ withState = false } = {}) {
  const contextOptions = {
    headless: config.headless,
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
  };

  // 有登录态文件且要求复用时，加载它
  if (withState && fs.existsSync(config.stateFile)) {
    contextOptions.storageState = config.stateFile;
  }

  const browser = await chromium.launch({
    executablePath: config.edgePath,
    headless: config.headless,
  });
  const context = await browser.newContext(contextOptions);
  const page = await context.newPage();
  return { browser, context, page };
}

// 保存登录态到文件（cookie 等），下次免登录
export async function saveState(context) {
  fs.mkdirSync(path.dirname(config.stateFile), { recursive: true });
  await context.storageState({ path: config.stateFile });
}

// 确认是否处于登录态：访问 bug 页看是否被重定向到登录页
export async function isLoggedIn(page) {
  await page.goto(config.bugUrl, { waitUntil: 'domcontentloaded' });
  const url = page.url();
  // 禅道未登录会跳到 user-login
  return !/m=user&f=login|f=login/i.test(url);
}
