/**
 * 配置模块：读取 .env，自动探测 Edge 路径。
 * 不依赖第三方库，自己解析 KEY=VALUE 这种最简单的格式。
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');

// 极简 .env 解析：忽略空行和 # 注释，按第一个 = 切分
function loadEnv(file) {
  const result = {};
  if (!fs.existsSync(file)) return result;
  const text = fs.readFileSync(file, 'utf8');
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const eq = line.indexOf('=');
    if (eq === -1) continue;
    const key = line.slice(0, eq).trim();
    let value = line.slice(eq + 1).trim();
    // 去掉包裹的引号
    if ((value.startsWith('"') && value.endsWith('"')) ||
        (value.startsWith("'") && value.endsWith("'"))) {
      value = value.slice(1, -1);
    }
    result[key] = value;
  }
  return result;
}

const env = loadEnv(path.join(ROOT, '.env'));

// 自动探测 Edge 的常见安装位置
function detectEdge() {
  const candidates = [
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  ];
  return candidates.find((p) => fs.existsSync(p)) || '';
}

export const config = {
  root: ROOT,
  baseUrl: env.ZENTAO_BASE_URL || '',
  bugUrl: env.ZENTAO_BUG_URL || (env.ZENTAO_BASE_URL ? env.ZENTAO_BASE_URL.replace(/\/$/, '') + '/index.php?m=my&f=bug&type=assignedTo' : ''),
  account: env.ZENTAO_ACCOUNT || '',
  password: env.ZENTAO_PASSWORD || '',
  edgePath: env.EDGE_PATH || detectEdge(),
  headless: (env.HEADLESS || 'false').toLowerCase() === 'true',
  stateFile: path.join(ROOT, 'state', 'auth.json'),
  outputDir: path.join(ROOT, 'output'),
};

// 启动前的关键项检查
export function checkConfig() {
  const missing = [];
  if (!config.edgePath) missing.push('EDGE_PATH（找不到 Edge，请手动配置）');
  if (!config.account) missing.push('ZENTAO_ACCOUNT');
  if (!config.password) missing.push('ZENTAO_PASSWORD');
  return missing;
}
