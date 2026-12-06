// 隐藏测试：在 Node 里编译并挂载角色列表页，按用户操作驱动删除流程。
// 用法: node run_hidden.mjs <workspace>
// 退出码: 0 = 全部通过；1 = 有断言失败；3 = 环境/编译准备失败。
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const WS = process.argv[2];
if (!WS) {
  console.error('usage: node run_hidden.mjs <workspace>');
  process.exit(3);
}
const VUE = pathToFileURL(path.join(HERE, 'vendor/vue.esm-browser.prod.js')).href;
const SFC = pathToFileURL(path.join(HERE, 'vendor/compiler-sfc.esm-browser.js')).href;
const HOME_VUE = path.join(WS, 'frontend/src/views/Home.vue');

if (!fs.existsSync(HOME_VUE)) {
  console.error('SETUP FAILED: 找不到 ' + HOME_VUE);
  process.exit(3);
}

let work;
try {
  const { parse, compileScript } = await import(SFC);
  const source = fs.readFileSync(HOME_VUE, 'utf8');
  const { descriptor, errors } = parse(source, { filename: HOME_VUE });
  if (errors.length) throw new Error('SFC parse errors: ' + JSON.stringify(errors));
  const out = compileScript(descriptor, { id: 'home', inlineTemplate: true });
  let code = out.content;
  code = code.replaceAll('from "vue"', `from ${JSON.stringify(VUE)}`);
  code = code.replaceAll("from 'vue'", `from ${JSON.stringify(VUE)}`);
  code = code.replace("from 'vue-router'", "from './router_stub.mjs'");
  code = code.replace("from '../services/api'", "from './api_stub.mjs'");
  code = code.replace("from '../composables/useToast'", "from './toast_stub.mjs'");
  code = code.replace(/from '\.\.\/components\/[^']+'/g, "from './components_stub.mjs'");

  work = fs.mkdtempSync(path.join(os.tmpdir(), 'bench06-'));
  fs.writeFileSync(path.join(work, 'Home.gen.mjs'), code, 'utf8');
  fs.writeFileSync(path.join(work, 'router_stub.mjs'),
    'export function useRouter(){ return { push(){} } }\n');
  fs.writeFileSync(path.join(work, 'toast_stub.mjs'),
    'export function useToast(){ return globalThis.__toast }\n');
  fs.writeFileSync(path.join(work, 'api_stub.mjs'), `
export const fetchCharacters = (...a) => globalThis.__api.fetchCharacters(...a)
export const createCharacter = (...a) => globalThis.__api.createCharacter(...a)
export const updateCharacter = (...a) => globalThis.__api.updateCharacter(...a)
export const deleteCharacter = (...a) => globalThis.__api.deleteCharacter(...a)
export const deleteCharacterHistory = (...a) => globalThis.__api.deleteCharacterHistory(...a)
export const getEnabledModels = (...a) => globalThis.__api.getEnabledModels(...a)
`);
  // 子组件桩：ConfirmDialog 只在 visible 时渲染确认/取消按钮；TagsInput 等渲染为空。
  fs.writeFileSync(path.join(work, 'components_stub.mjs'), `
import { h } from ${JSON.stringify(VUE)}
export default {
  name: 'Stub',
  props: ['visible', 'title', 'message', 'modelValue'],
  emits: ['confirm', 'cancel', 'update:modelValue'],
  setup(props, { emit }) {
    return () => props.visible ? h('div', { class: 'stub-dialog' }, [
      h('div', { class: 'stub-message' }, String(props.message || '')),
      h('button', { class: 'stub-confirm', onClick: () => emit('confirm') }, 'ok'),
      h('button', { class: 'stub-cancel', onClick: () => emit('cancel') }, 'cancel'),
    ]) : null
  },
}
`);
} catch (error) {
  console.error('SETUP FAILED: ' + (error && error.message ? error.message : error));
  process.exit(3);
}

// ---- 极小 DOM，供 Vue 自定义渲染器使用 ----
function makeNode(tag, text) {
  return { tag, text: text || '', children: [], props: {}, parent: null, listeners: {} };
}
function allNodes(node, out = []) {
  out.push(node);
  for (const c of node.children) allNodes(c, out);
  return out;
}
function classList(node) {
  const cls = node.props.class;
  return (Array.isArray(cls) ? cls.join(' ') : String(cls || '')).split(/\s+/);
}
function matches(node, sel) {
  if (!sel.startsWith('.')) return node.tag === sel;
  return classList(node).includes(sel.slice(1));
}
function textOf(node) {
  if (node.tag === '#text') return node.text;
  return node.children.map(textOf).join('');
}
const host = {
  createElement: (tag) => makeNode(tag),
  createText: (text) => makeNode('#text', text),
  createComment: (text) => makeNode('#comment', text),
  setText: (node, text) => { node.text = text; },
  setElementText: (node, text) => { node.children = text ? [makeNode('#text', text)] : []; },
  insert: (child, parent, anchor) => {
    if (child.parent) host.remove(child);
    child.parent = parent;
    const i = anchor ? parent.children.indexOf(anchor) : -1;
    if (i >= 0) parent.children.splice(i, 0, child); else parent.children.push(child);
  },
  remove: (child) => {
    if (!child.parent) return;
    const i = child.parent.children.indexOf(child);
    if (i >= 0) child.parent.children.splice(i, 1);
    child.parent = null;
  },
  patchProp: (el, key, prev, next) => {
    if (key === 'class') { el.props.class = next; return; }
    if (key.startsWith('on') && key.length > 2) {
      el.listeners[key.slice(2).toLowerCase()] = next;
      return;
    }
    el.props[key] = next;
  },
  parentNode: (node) => node.parent,
  nextSibling: (node) => {
    if (!node.parent) return null;
    const i = node.parent.children.indexOf(node);
    return i >= 0 ? node.parent.children[i + 1] || null : null;
  },
  querySelector: (sel) => {
    const root = globalThis.__root;
    return root ? allNodes(root).find((n) => matches(n, sel)) || null : null;
  },
  setScopeId: () => {},
  cloneNode: (node) => JSON.parse(JSON.stringify(node)),
  insertStaticContent: () => null,
};

const { createRenderer, nextTick } = await import(VUE);
const { createApp } = createRenderer(host);

const calls = { delChar: [], delHist: [], fetch: 0, toasts: [] };
const state = { delChar: [], delHist: [] };
globalThis.__toast = {
  error: (m) => calls.toasts.push(['error', m]),
  success: (m) => calls.toasts.push(['success', m]),
  warning: (m) => calls.toasts.push(['warning', m]),
};
globalThis.__api = {
  fetchCharacters: async () => { calls.fetch++; return [{ id: 1, name: '测试角色' }]; },
  deleteCharacter: async (id) => { calls.delChar.push(id); return state.delChar.shift(); },
  deleteCharacterHistory: async (id) => { calls.delHist.push(id); return state.delHist.shift(); },
  getEnabledModels: async () => [],
  createCharacter: async () => ({}),
  updateCharacter: async () => ({}),
};

let mod;
try {
  mod = await import(pathToFileURL(path.join(work, 'Home.gen.mjs')).href + '?t=' + Date.now());
} catch (error) {
  console.error('SETUP FAILED: 编译后的 Home.vue 无法加载: ' + (error && error.message ? error.message : error));
  process.exit(3);
}

let current = null;
function find(sel) { return allNodes(current).find((n) => matches(n, sel)) || null; }
function click(sel) {
  const n = find(sel);
  if (!n) throw new Error('找不到可点击节点 ' + sel);
  const fn = n.listeners.click;
  if (!fn) throw new Error('节点没有 click 监听 ' + sel);
  return Array.isArray(fn) ? fn[0]({}) : fn({});
}
async function flush() {
  await nextTick();
  await new Promise((r) => setTimeout(r, 0));
  await nextTick();
}
async function mount() {
  const root = makeNode('root');
  current = root;
  globalThis.__root = root;
  const app = createApp(mod.default);
  app.config.errorHandler = () => {};
  app.config.warnHandler = () => {};
  await app.mount(root);
  await flush();
}
function reset() {
  calls.delChar.length = 0; calls.delHist.length = 0; calls.fetch = 0; calls.toasts.length = 0;
  state.delChar.length = 0; state.delHist.length = 0;
}
function toastOf(kind) { return calls.toasts.find(([k]) => k === kind); }
const dialogOpen = () => !!find('.stub-dialog');

const hidden = [];
const regression = [];
function check(group, name, ok) { group.push([name, !!ok]); }

// 隐藏组：有对话记录 -> 清空历史并删除
async function flowWithHistory() {
  reset();
  await mount();
  click('.btn-delete');
  await flush();
  state.delChar.push({ ok: false, data: { error: { code: 'CHARACTER_HAS_SESSIONS', message: '该角色存在对话记录，请先清空' } } });
  click('.stub-confirm');
  await flush();
  state.delHist.push({ ok: true, data: { message: '已清空' } });
  state.delChar.push({ ok: true, data: { message: '删除成功' } });
  click('.stub-confirm');
  await flush();
  check(hidden, '清空历史流程调用 deleteCharacterHistory(id)', JSON.stringify(calls.delHist) === '[1]');
  check(hidden, '清空后再次以同一 id 调用 deleteCharacter', JSON.stringify(calls.delChar) === '[1,1]');
  check(hidden, '删除成功后刷新角色列表', calls.fetch >= 2);
  check(hidden, '删除成功后出现成功提示', !!toastOf('success'));
  check(hidden, '删除成功后两个确认框都关闭', !dialogOpen());
}

// 隐藏组：直接删除成功 -> 确认框必须关闭
async function directSuccessDialog() {
  reset();
  await mount();
  click('.btn-delete');
  await flush();
  state.delChar.push({ ok: true, data: { message: '删除成功' } });
  click('.stub-confirm');
  await flush();
  check(hidden, '直接删除成功后确认框关闭', !dialogOpen());
}

// 隐藏组：删除请求抛错 -> 关闭确认框，提示真实错误而不是笼统网络错误
async function errorPath() {
  reset();
  await mount();
  click('.btn-delete');
  await flush();
  const original = globalThis.__api.deleteCharacter;
  globalThis.__api.deleteCharacter = async () => { throw new Error('boom-42'); };
  click('.stub-confirm');
  await flush();
  await new Promise((r) => setTimeout(r, 10));
  const err = toastOf('error');
  check(hidden, '删除抛错后确认框关闭', !dialogOpen());
  check(hidden, '错误提示包含实际错误信息', !!err && /boom-42/.test(err[1]));
  check(hidden, '错误提示不再统一显示「网络错误，请稍后再试」', !!err && !/网络错误/.test(err[1]));
  globalThis.__api.deleteCharacter = original;
}

// 回归组：现有行为不能坏
async function regressions() {
  reset();
  await mount();
  click('.btn-delete');
  await flush();
  const msg = find('.stub-message');
  check(regression, '点删除后出现确认框并带角色名', !!msg && /测试角色/.test(textOf(msg)));
  click('.stub-cancel');
  await flush();
  check(regression, '取消后确认框关闭', !dialogOpen());
  check(regression, '取消不调用删除接口', calls.delChar.length === 0);

  reset();
  await mount();
  click('.btn-delete');
  await flush();
  state.delChar.push({ ok: true, data: { message: '删除成功' } });
  click('.stub-confirm');
  await flush();
  check(regression, '直接删除以角色 id 调用删除接口', JSON.stringify(calls.delChar) === '[1]');
  check(regression, '直接删除成功出现成功提示', !!toastOf('success'));
  check(regression, '直接删除成功后刷新角色列表', calls.fetch >= 2);

  reset();
  await mount();
  click('.btn-delete');
  await flush();
  state.delChar.push({ ok: false, data: { error: { code: 'CHARACTER_HAS_SESSIONS', message: '该角色存在对话记录，请先清空' } } });
  click('.stub-confirm');
  await flush();
  check(regression, '有对话记录时弹出清空历史确认框并关闭删除确认框', dialogOpen());
}

const groups = [
  ['hidden', hidden, flowWithHistory],
  ['hidden', hidden, directSuccessDialog],
  ['hidden', hidden, errorPath],
  ['regression', regression, regressions],
];
let setupError = null;
for (const [, , fn] of groups) {
  try {
    await fn();
  } catch (error) {
    setupError = error;
    break;
  }
}
if (setupError) {
  console.error('SETUP FAILED: 测试驱动失败: ' + (setupError && setupError.message ? setupError.message : setupError));
  process.exit(3);
}

function report(name, rows) {
  for (const [label, ok] of rows) console.log((ok ? 'PASS ' : 'FAIL ') + name + ': ' + label);
  const failed = rows.filter(([, ok]) => !ok).length;
  const passed = rows.length - failed;
  // 与 pytest 汇总行同形，collect_validation.judge 可直接解析。
  console.log(failed ? `${failed} failed, ${passed} passed` : `${passed} passed`);
  return failed;
}
const hiddenFailed = report('hidden', hidden);
const regFailed = report('regression', regression);
process.exit(hiddenFailed || regFailed ? 1 : 0);
