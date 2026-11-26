/**
 * 本地 Web 服务：托管 H5 选择界面 + 读写数据。
 * 只用 Node 内置模块，不装任何依赖。
 * 用法：npm run web
 */
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { config } from './config.js';

const PORT = Number(process.env.PORT || 5173);
const PUBLIC = path.join(config.root, 'public');
const CLASSIFIED = () => path.join(config.outputDir, 'classified-bugs.json');
const SELECTED = () => path.join(config.outputDir, 'selected.json');

// 读取 JSON 文件，不存在返回 null
function readJson(file) {
  if (!fs.existsSync(file)) return null;
  return JSON.parse(fs.readFileSync(file, 'utf8'));
}

// 返回 JSON 响应
function sendJson(res, code, data) {
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify(data));
}

// 读取 POST 的请求体
function readBody(req) {
  return new Promise((resolve, reject) => {
    let data = '';
    req.on('data', (chunk) => { data += chunk; });
    req.on('end', () => {
      try { resolve(data ? JSON.parse(data) : {}); }
      catch (e) { reject(e); }
    });
  });
}

// 静态文件 MIME
const MIME = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.svg': 'image/svg+xml' };

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://localhost:' + PORT);
  const pathname = url.pathname;

  try {
    // 接口：读取分类后的 bug 列表
    if (pathname === '/api/bugs' && req.method === 'GET') {
      const bugs = readJson(CLASSIFIED());
      if (!bugs) return sendJson(res, 404, { error: '没有数据，请先运行 npm run run' });
      return sendJson(res, 200, bugs);
    }

    // 接口：保存用户勾选的 bug 编号
    if (pathname === '/api/select' && req.method === 'POST') {
      const { ids } = await readBody(req);
      if (!Array.isArray(ids)) return sendJson(res, 400, { error: 'ids 必须是数组' });
      const all = readJson(CLASSIFIED()) || [];
      const chosen = all.filter((b) => ids.includes(b.id));
      fs.mkdirSync(config.outputDir, { recursive: true });
      fs.writeFileSync(SELECTED(), JSON.stringify(chosen, null, 2), 'utf8');
      return sendJson(res, 200, { ok: true, count: chosen.length });
    }

    // 接口：读取已保存的选择（刷新页面时回填）
    if (pathname === '/api/selected' && req.method === 'GET') {
      const chosen = readJson(SELECTED()) || [];
      return sendJson(res, 200, chosen.map((b) => b.id));
    }

    // 静态页面：默认 index.html，其余从 public 目录取
    let file = pathname === '/' ? '/index.html' : pathname;
    const safePath = path.normalize(file).replace(/^(\.\.[/\\])+/, '');
    const full = path.join(PUBLIC, safePath);
    if (!full.startsWith(PUBLIC) || !fs.existsSync(full)) {
      res.writeHead(404); return res.end('Not found');
    }
    const ext = path.extname(full);
    res.writeHead(200, { 'Content-Type': (MIME[ext] || 'application/octet-stream') + '; charset=utf-8' });
    res.end(fs.readFileSync(full));
  } catch (err) {
    sendJson(res, 500, { error: err.message });
  }
});

server.listen(PORT, () => {
  console.log(`✅ Bug 选择界面已启动：http://localhost:${PORT}`);
  console.log('   按 Ctrl+C 停止服务');
});
