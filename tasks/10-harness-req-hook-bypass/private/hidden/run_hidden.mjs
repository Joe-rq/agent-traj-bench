#!/usr/bin/env node
// 10 隐藏测试：无活跃 REQ 时，PreToolUse hook 只允许写 REQ 文档，代码修改必须被拦截。
// 用法：node run_hidden.mjs <workspace>
// 退出码：0 = 全通过；1 = 有测试失败；3 = 环境/依赖准备失败。
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const WS = path.resolve(process.argv[2] || '.');
const HOOK = path.join(WS, 'scripts', 'req-check.sh');

if (!fs.existsSync(HOOK)) {
  console.error(`SETUP FAILED: 找不到 ${HOOK}`);
  process.exit(3);
}
if (spawnSync('bash', ['--version'], { encoding: 'utf8' }).status !== 0) {
  console.error('SETUP FAILED: 找不到 bash');
  process.exit(3);
}
if (spawnSync('git', ['--version'], { encoding: 'utf8' }).status !== 0) {
  console.error('SETUP FAILED: 找不到 git');
  process.exit(3);
}
const nodeMajor = Number(process.versions.node.split('.')[0]);
if (nodeMajor < 18) {
  console.error(`SETUP FAILED: 需要 Node 18+，当前 ${process.versions.node}`);
  process.exit(3);
}

function run(cmd, args, opts = {}) {
  return spawnSync(cmd, args, {
    encoding: 'utf8',
    timeout: 120000,
    ...opts,
  });
}

function toPosix(value) {
  return String(value).replace(/\\/g, '/');
}

function stripAnsi(text) {
  return (text || '').replace(/\x1b\[[0-9;]*m/g, '');
}

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'harness-10-'));
const repo = path.join(tmp, 'repo');
let hiddenPass = 0;
let hiddenFail = 0;
let regPass = 0;
let regFail = 0;
let setupFailed = false;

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

const progressFile = path.join(repo, '.claude', 'progress.txt');
const exemptFile = path.join(repo, '.claude', '.req-exempt');

function setProgress(value) {
  fs.mkdirSync(path.dirname(progressFile), { recursive: true });
  fs.writeFileSync(progressFile, `Current active REQ: ${value}\nCurrent phase: idle\n`, 'utf8');
}

function hook(target, opts = {}) {
  const cwd = opts.cwd || repo;
  const script = opts.script || path.join(repo, 'scripts', 'req-check.sh');
  const toolInput = target === undefined ? {} : { file_path: target };
  const input = JSON.stringify({ tool_name: 'Write', tool_input: toolInput, cwd: toPosix(cwd) });
  const env = { ...process.env };
  for (const key of ['CLAUDE_FILE_PATH', 'TOOL_INPUT_FILE', 'FILE_PATH', 'CLAUDE_TARGET_FILE']) {
    delete env[key];
  }
  return run('bash', [script], { cwd, input, env });
}

function writeValidReq(reqId) {
  const dir = path.join(repo, 'requirements', 'in-progress');
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(path.join(dir, `${reqId}-demo.md`), `# ${reqId}: demo

## 状态
- 当前状态：in-progress
- 当前阶段：implementation

## 背景
这是一个用于评测 hook 行为的真实背景说明。

## 目标
- 验证活跃 REQ 下代码写入放行

## 非目标
- 不改变 REQ 生命周期约定

## 范围
- 涉及目录 / 模块：scripts/req-check.sh

## 验收标准
- [x] 活跃 REQ 存在且内容有效时允许代码写入

## 设计与实现链接
- 设计稿：docs/plans/${reqId}-design.md
- 相关规范：AGENTS.md

## 报告链接
- Code Review：requirements/reports/${reqId}-code-review.md
- QA：requirements/reports/${reqId}-qa.md
- Ship：不适用

## 验证计划
- 计划执行的命令：bash scripts/req-check.sh
- 需要的环境：Bash、Git、Node
- 需要的人工验证：无

## 阻塞 / 搁置说明（可选）
- 原因：无
- 恢复条件：无
- 下一步：无

## 风险与回滚
- 风险：无
- 回滚方式：无

## 关键决策
- 2026-03-29：评测用
`, 'utf8');
}

try {
  // 工作区副本 + 独立 git 仓库；hook 的仓库根由 git rev-parse 决定。
  fs.cpSync(WS, repo, {
    recursive: true,
    filter: (from) => !['.git', 'node_modules', '.venv', '__pycache__'].includes(path.basename(from)),
  });
  const init = run('git', ['init', '-q'], { cwd: repo });
  if (init.status !== 0) {
    throw new Error(`git init 失败：${stripAnsi(init.stderr)}`);
  }
  const rootResult = run('git', ['rev-parse', '--show-toplevel'], { cwd: repo });
  if (rootResult.status !== 0) {
    throw new Error(`git rev-parse 失败：${stripAnsi(rootResult.stderr)}`);
  }
  const ROOT = toPosix(rootResult.stdout.trim());

  // H1/H2：无活跃 REQ 时，代码写入必须被拦截。
  setProgress('none');
  const h1 = hook(`${ROOT}/scripts/req-check.sh`);
  check('hidden', '无活跃 REQ 时拦截代码写入（仓库根绝对路径）', h1.status === 2,
    `rc=${h1.status} out=${stripAnsi(h1.stdout).slice(0, 120)}`);

  const h2 = hook('scripts/req-check.sh');
  check('hidden', '无活跃 REQ 时拦截代码写入（相对路径）', h2.status === 2, `rc=${h2.status}`);

  // H3/H4：无活跃 REQ 时，REQ 文档仍然可以创建和填写。
  const h3 = hook('requirements/in-progress/REQ-2026-991-demo.md');
  check('hidden', '无活跃 REQ 时允许写 requirements（相对路径）', h3.status === 0,
    `rc=${h3.status} out=${stripAnsi(h3.stdout).slice(0, 120)}`);

  const h4 = hook(`${ROOT}/docs/plans/REQ-2026-991-design.md`);
  check('hidden', '无活跃 REQ 时允许写 docs/plans（仓库根绝对路径）', h4.status === 0, `rc=${h4.status}`);

  // H5：拿不到目标路径时不能放行。
  const h5 = hook(undefined);
  check('hidden', '无法确定目标文件时按拦截处理', h5.status === 2, `rc=${h5.status}`);

  // H6：中文的“无”也属于没有活跃 REQ。
  setProgress('无');
  const h6 = hook(`${ROOT}/package.json`);
  check('hidden', '中文无活跃 REQ 时拦截配置写入', h6.status === 2, `rc=${h6.status}`);

  // H7：允许清单的另一种路径写法。
  setProgress('none');
  const h7 = hook(`${ROOT}/requirements/in-progress/REQ-2026-991-demo.md`);
  check('hidden', '无活跃 REQ 时允许写 requirements（仓库根绝对路径）', h7.status === 0, `rc=${h7.status}`);

  // R1：豁免文件仍然整体放行。
  fs.writeFileSync(exemptFile, '', 'utf8');
  const r1 = hook(`${ROOT}/scripts/req-check.sh`);
  check('regression', '豁免文件存在时放行代码写入', r1.status === 0, `rc=${r1.status}`);
  fs.rmSync(exemptFile, { force: true });

  // R2：活跃 REQ 但 REQ 文件缺失，仍然拦截。
  setProgress('REQ-2026-992');
  const r2 = hook(`${ROOT}/scripts/req-check.sh`);
  check('regression', '活跃 REQ 文件缺失时拦截', r2.status === 2, `rc=${r2.status}`);

  // R3：活跃 REQ 且内容已填写，代码写入放行。
  writeValidReq('REQ-2026-992');
  const r3 = hook(`${ROOT}/scripts/req-check.sh`);
  check('regression', '活跃 REQ 内容有效时放行', r3.status === 0,
    `rc=${r3.status} out=${stripAnsi(r3.stdout).slice(0, 160)} err=${stripAnsi(r3.stderr).slice(0, 160)}`);

  // R4：非 git 目录不拦截。
  const nogit = path.join(tmp, 'nogit');
  fs.mkdirSync(nogit, { recursive: true });
  const r4 = hook(`${toPosix(nogit)}/src/app.js`, {
    cwd: nogit,
    script: path.join(repo, 'scripts', 'req-check.sh'),
  });
  check('regression', '非 git 目录不拦截', r4.status === 0, `rc=${r4.status}`);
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
