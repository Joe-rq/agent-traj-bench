#!/usr/bin/env node
// 07 隐藏测试：安装产物必须自包含，CLI 与 hook 不再因缺运行时依赖崩溃。
// 用法：node run_hidden.mjs <workspace>
// 退出码：0 = 全通过；1 = 有测试失败；3 = 环境/依赖准备失败。
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const WS = fs.realpathSync(path.resolve(process.argv[2] || '.'));
const INSTALLER = path.join(WS, 'scripts', 'harness-install.mjs');

if (!fs.existsSync(INSTALLER)) {
  console.error(`SETUP FAILED: 找不到 ${INSTALLER}`);
  process.exit(3);
}
if (spawnSync('git', ['--version'], { encoding: 'utf8' }).status !== 0) {
  console.error('SETUP FAILED: 找不到 git');
  process.exit(3);
}
const [nodeMajor, nodeMinor] = process.versions.node.split('.').map(Number);
const nodeOk = (nodeMajor === 20 && nodeMinor >= 19)
  || (nodeMajor === 22 && nodeMinor >= 7)
  || nodeMajor >= 23;
if (!nodeOk) {
  console.error(`SETUP FAILED: 需要 Node 20.19+（20.x）或 22.7+，当前 ${process.versions.node}`);
  process.exit(3);
}

const tmp = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'harness-07-')));
let hiddenPass = 0;
let hiddenFail = 0;
let regPass = 0;
let regFail = 0;
let setupFailed = false;

function stripAnsi(text) {
  return (text || '').replace(/\x1b\[[0-9;]*m/g, '');
}

function run(cmd, args, opts = {}) {
  return spawnSync(cmd, args, {
    encoding: 'utf8',
    timeout: 120000,
    ...opts,
  });
}

function fresh(name, git = true) {
  const dir = path.join(tmp, name);
  fs.mkdirSync(dir, { recursive: true });
  if (git) run('git', ['init', '-q'], { cwd: dir });
  return dir;
}

function install(source, target, extra = []) {
  return run(process.execPath, [path.join(source, 'scripts', 'harness-install.mjs'),
    '--source', source, '--defaults', ...extra], { cwd: target });
}

function hookEvent(cwd) {
  return JSON.stringify({
    tool_name: 'Write',
    tool_input: { file_path: 'src/app.js' },
    cwd,
  });
}

function hookEnv() {
  const env = { ...process.env };
  for (const key of ['CLAUDE_TARGET_FILE', 'CLAUDE_FILE_PATH', 'TOOL_INPUT_FILE', 'FILE_PATH']) {
    delete env[key];
  }
  return env;
}

function check(group, name, ok, detail = '') {
  if (ok) {
    if (group === 'hidden') hiddenPass += 1;
    else regPass += 1;
    console.log(`PASS ${group}: ${name}`);
  } else {
    if (group === 'hidden') hiddenFail += 1;
    else regFail += 1;
    console.log(`FAIL ${group}: ${name}${detail ? ` :: ${detail}` : ''}`);
  }
}

try {
  // 用工作区的一次性副本做安装源，装完把副本移走，验证安装产物自包含。
  const src = path.join(tmp, 'source');
  fs.cpSync(WS, src, {
    recursive: true,
    filter: (from) => !['.git', 'node_modules', '.venv', '__pycache__'].includes(path.basename(from)),
  });

  const t1 = fresh('default');
  const i1 = install(src, t1);

  const t2 = fresh('hook');
  const i2 = install(src, t2, ['--with-hook']);

  const t3 = fresh('keep');
  fs.mkdirSync(path.join(t3, 'scripts'), { recursive: true });
  fs.writeFileSync(path.join(t3, 'scripts', 'req-cli.mjs'), 'SENTINEL\n');
  const i3 = install(src, t3);

  const nogit = fresh('nogit', false);
  const i4 = run(process.execPath, [path.join(src, 'scripts', 'harness-install.mjs'),
    '--source', src, '--defaults'], { cwd: nogit });

  const moved = `${src}-moved`;
  fs.renameSync(src, moved);
  const sourceGone = !fs.existsSync(src);

  // H1/H2：默认安装 + 需求状态 CLI。
  check('hidden', '默认安装成功', i1.status === 0, `rc=${i1.status} ${stripAnsi(i1.stderr).slice(0, 200)}`);
  const c1 = run(process.execPath, [path.join(t1, 'scripts', 'req-cli.mjs'), 'status'], { cwd: t1 });
  const c1out = stripAnsi(c1.stdout);
  const c1err = stripAnsi(c1.stderr);
  check('hidden', '安装后 req-cli status 可运行',
    sourceGone && c1.status === 0 && /No active REQ/i.test(c1out)
      && !/ERR_MODULE_NOT_FOUND/.test(c1out + c1err),
    `sourceGone=${sourceGone} rc=${c1.status} out=${c1out.slice(0, 160)} err=${c1err.slice(0, 160)}`);

  // H3/H4：带 hook 安装 + 会话启动入口。
  check('hidden', '带 hook 安装成功', i2.status === 0, `rc=${i2.status} ${stripAnsi(i2.stderr).slice(0, 200)}`);
  const s1 = run(process.execPath, [path.join(t2, 'scripts', 'session-start.js')], { cwd: t2 });
  const s1out = stripAnsi(s1.stdout);
  const s1err = stripAnsi(s1.stderr);
  check('hidden', '安装后 session-start 可运行',
    sourceGone && s1.status === 0 && /Harness Lab|Current active REQ/i.test(s1out)
      && !/ERR_MODULE_NOT_FOUND/.test(s1out + s1err),
    `sourceGone=${sourceGone} rc=${s1.status} out=${s1out.slice(0, 160)} err=${s1err.slice(0, 160)}`);

  // R1/R2：编辑前检查的拦截与豁免契约。
  const rc1 = run(process.execPath, [path.join(t2, 'scripts', 'req-check.js')],
    { cwd: t2, env: hookEnv(), input: hookEvent(t2) });
  check('regression', 'req-check 无豁免时拦截', rc1.status === 2, `rc=${rc1.status}`);
  fs.writeFileSync(path.join(t2, '.claude', '.req-exempt'), '');
  const rc2 = run(process.execPath, [path.join(t2, 'scripts', 'req-check.js')],
    { cwd: t2, env: hookEnv(), input: hookEvent(t2) });
  check('regression', 'req-check 有豁免时放行', rc2.status === 0, `rc=${rc2.status}`);

  // R3：安装不覆盖目标项目已有的同名文件。
  check('regression', '安装不覆盖已有文件',
    i3.status === 0 && fs.readFileSync(path.join(t3, 'scripts', 'req-cli.mjs'), 'utf8') === 'SENTINEL\n',
    `rc=${i3.status}`);

  // R4：非 git 目标仍被拒绝。
  const i4out = stripAnsi(i4.stdout) + stripAnsi(i4.stderr);
  check('regression', '非 git 目标被拒绝',
    i4.status !== 0 && /不是 Git 仓库/.test(i4out), `rc=${i4.status}`);
} catch (err) {
  console.error(`SETUP FAILED: ${err && err.stack ? err.stack : err}`);
  setupFailed = true;
} finally {
  fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 3 });
}

if (setupFailed) process.exit(3);

console.log(hiddenFail ? `${hiddenFail} failed, ${hiddenPass} passed` : `${hiddenPass} passed`);
console.log(regFail ? `${regFail} failed, ${regPass} passed` : `${regPass} passed`);
process.exit(hiddenFail || regFail ? 1 : 0);
