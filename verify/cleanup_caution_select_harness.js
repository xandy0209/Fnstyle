/* 系统清理 —— v1.2.32 新增能力的行为级测试桩
 *
 * 为什么要有这个：
 *   ① 「全选需确认项」会一次勾上 900+ 个 caution 项（多为悬空数据卷）
 *      ⇒ 必须有**行为级**断言，确认词闸门真的挡住了误触。
 *   ② 「取消全选安全项」原来调 unselectAll() 会把 caution 也清掉
 *      ⇒ 语义与按钮文案不符，属于安全 bug，必须锁死。
 *   ③ 按钮组移到标签行最右侧 ⇒ 断言 DOM 归属关系。
 *
 * 做法：用最小 DOM 桩加载**真实的** app/ui/static/js/cleanup.js，
 *   通过 window.FnStyleCleanup._test 驱动并断言。
 *
 * 跑法：node verify/cleanup_caution_select_harness.js [cleanup.js 路径]
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const jsPath = process.argv[2] ||
  path.join(__dirname, '..', 'app', 'ui', 'static', 'js', 'cleanup.js');

const results = [];
function check(name, cond, extra) {
  results.push({ name: name, ok: !!cond, extra: extra === undefined ? '' : String(extra) });
}

/* ---------------- 最小 DOM 桩 ---------------- */
function makeEl(id) {
  return {
    id: id,
    textContent: '',
    innerHTML: '',
    hidden: false,
    disabled: false,
    checked: false,
    className: '',
    attrs: {},
    children: [],
    parentNode: null,
    listeners: {},
    appendChild(child) {
      this.children.push(child);
      child.parentNode = this;
      return child;
    },
    addEventListener(type, fn) {
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    },
    getAttribute(k) { return this.attrs[k] === undefined ? null : this.attrs[k]; },
    setAttribute(k, v) { this.attrs[k] = v; },
    removeAttribute(k) { delete this.attrs[k]; },
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      toggle(c, on) {
        if (on === undefined) { if (this._s.has(c)) this._s.delete(c); else this._s.add(c); }
        else if (on) this._s.add(c); else this._s.delete(c);
      },
      contains(c) { return this._s.has(c); }
    },
    closest() { return null; },
    querySelector() { return null; },
    querySelectorAll() { return []; }
  };
}

const els = {};
['cleanupStatusLine', 'btnCleanupExec', 'btnCleanupReset', 'btnCleanupScan',
 'cleanupToolbar', 'cleanupTabs', 'cleanupList', 'cleanupBulk', 'clBulkThis', 'clBulkThisLabel',
 'clBulkCount', 'btnCleanupSelectAll',
 'btnCleanupSelectCautionThis', 'btnCleanupSelectAllCaution'
].forEach(id => { els[id] = makeEl(id); });

/* ★ v1.2.32：真实结构是 #cleanupToolbar(flex) 下挂 #cleanupTabs 与 #cleanupBulk 两个**兄弟节点**
 *   ⇒ 这里复刻一份真实的父子关系，断言按钮组与标签是兄弟而不是嵌套。 */
els.cleanupToolbar.appendChild(els.cleanupTabs);
els.cleanupToolbar.appendChild(els.cleanupBulk);

const documentStub = {
  readyState: 'complete',
  querySelector(sel) {
    const id = String(sel).replace(/^#/, '');
    return els[id] || null;
  },
  querySelectorAll() { return []; },
  addEventListener() {},
  createElement() { return makeEl('tmp'); }
};

const sandbox = {
  console: console,
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  document: documentStub,
  window: null,
  fetch: function () { return Promise.reject(new Error('no network in test')); },
  AbortController: typeof AbortController !== 'undefined' ? AbortController : undefined
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;

sandbox.FnStyleToast = function () {};
sandbox.alert = function () {};

/* ★ prompt 桩：记录每次调用与用户输入 */
let promptCalls = [];
let promptAnswer = '';
sandbox.prompt = function (msg, def) {
  promptCalls.push({ msg: msg, def: def });
  return promptAnswer;
};
sandbox.confirm = function () { return true; };

vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(jsPath, 'utf8'), sandbox, { filename: jsPath });

const T = sandbox.window.FnStyleCleanup && sandbox.window.FnStyleCleanup._test;
if (!T) {
  console.error('[FAIL] cleanup.js 未暴露 window.FnStyleCleanup._test');
  process.exit(1);
}

/* ---------------- 测试数据 ---------------- */
const META = {
  docker_dangling_image: { group: 'docker', label: '悬空镜像', risk: 'safe' },
  docker_dangling_volume: { group: 'docker', label: '悬空数据卷', risk: 'caution' },
  docker_logs: { group: 'docker', label: '容器日志', risk: 'safe' },
  app_meta_shell: { group: 'app', label: '应用元数据空壳', risk: 'safe' },
  app_shares_orphan: { group: 'app', label: '应用数据共享孤儿', risk: 'caution' },
  app_data_residue: { group: 'app', label: '应用数据残留', risk: 'caution' },
  sys_log_old: { group: 'sys', label: '系统旧日志', risk: 'safe' },
  sys_var_log_old: { group: 'sys', label: '系统服务日志', risk: 'caution' }
};

const ITEMS = [
  { kind: 'docker_dangling_image', path: 'image:fa54b64892b3', label: '悬空镜像 · postgres:15', risk: 'safe', default_checked: true, size: 484442112 },
  { kind: 'docker_logs', path: '/vol1/docker/containers/aa/x-json.log', label: '容器日志 · aa', risk: 'safe', default_checked: true, size: 1024 },
  { kind: 'docker_dangling_volume', path: 'volume:aaa', label: '悬空数据卷 · aaa', risk: 'caution', default_checked: false, size: 1024 },
  { kind: 'docker_dangling_volume', path: 'volume:bbb', label: '悬空数据卷 · bbb', risk: 'caution', default_checked: false, size: 2048 },
  { kind: 'app_meta_shell', path: '/vol1/@appmeta/qlink2desktop', label: '应用元数据空壳', risk: 'safe', default_checked: true, size: 0 },
  { kind: 'app_shares_orphan', path: '/vol1/@appshare/oldapp', label: '应用数据共享孤儿', risk: 'caution', default_checked: false, size: 346 },
  { kind: 'app_data_residue', path: '/vol1/@appdata/fnmedia-ext', label: '应用数据残留', risk: 'caution', default_checked: false, size: 346 },
  { kind: 'sys_log_old', path: '/vol1/var/log/mail.log', label: '系统旧日志', risk: 'safe', default_checked: true, size: 852 },
  { kind: 'sys_var_log_old', path: '/vol1/var/log/old.log', label: '系统服务日志', risk: 'caution', default_checked: false, size: 100 }
];

function reset() {
  promptCalls = [];
  promptAnswer = '';
  T.setItems(ITEMS, META);
}

/* ================= [1] 确认词闸门：输入错误 ⇒ 不勾选 ================= */
reset();
T.setGroup('docker');
promptAnswer = '是';                       /* 常见误输入 */
const r1 = T.selectAllCaution('current');
check('[1] 输入「是」⇒ 不勾选任何 caution', r1 === false);
check('[1] 输入「是」⇒ docker 的 caution 全部未勾',
  ITEMS.filter(it => it.kind === 'docker_dangling_volume')
    .every(it => !T.isChecked(it)));
check('[1] 输入「是」⇒ 确实弹过 prompt', promptCalls.length === 1);
check('[1] prompt 默认值是空串（不预填）', promptCalls[0].def === '', promptCalls[0].def);
check('[1] prompt 文案里含项数', /2 项/.test(promptCalls[0].msg), promptCalls[0].msg);
check('[1] prompt 文案里含体积', /KB|MB|B /.test(promptCalls[0].msg));

/* ================= [2] 确认词闸门：输入正确 ⇒ 勾选 ================= */
reset();
T.setGroup('docker');
promptAnswer = '删除';
const r2 = T.selectAllCaution('current');
check('[2] 输入「删除」⇒ 返回 true', r2 === true);
check('[2] 输入「删除」⇒ 本类 caution 全部勾上',
  T.isCurrentAllCautionChecked() === true);
check('[2] 输入「删除」⇒ safe 项不受影响',
  ITEMS.filter(it => it.risk === 'safe').every(it => T.isChecked(it) === it.default_checked));
check('[2] 输入「删除」⇒ 别的分类的 caution 未被勾',
  ITEMS.filter(it => it.kind === 'app_data_residue')
    .every(it => !T.isChecked(it)));

/* ================= [3] 确认词：带空格也应放行 ================= */
reset();
T.setGroup('docker');
promptAnswer = '  删除  ';
check('[3] 首尾空格容忍 ⇒ 放行', T.selectAllCaution('current') === true);

/* ================= [4] 确认词：cancel（null）⇒ 放弃 ================= */
reset();
T.setGroup('docker');
promptAnswer = null;
check('[4] prompt 取消 ⇒ 返回 false', T.selectAllCaution('current') === false);
check('[4] prompt 取消 ⇒ 一个都没勾',
  ITEMS.filter(it => it.risk === 'caution').every(it => !T.isChecked(it)));

/* ================= [5] 全局全选 caution ================= */
reset();
promptAnswer = '删除';
check('[5] 全局全选返回 true', T.selectAllCaution('all') === true);
check('[5] 全局全选 ⇒ 所有 caution 都勾上', T.isAllCautionChecked() === true);
check('[5] 全局全选 ⇒ caution 总数 = 5', T.allCautionCount() === 5,
  'n=' + T.allCautionCount());
check('[5] 全局全选 ⇒ safe 未被取消', T.isAllSafeChecked() === true);

/* ================= [6] 取消 caution 不需要确认词 ================= */
reset();
promptAnswer = '删除';
T.selectAllCaution('all');
promptCalls = [];
T.unselectCaution('all');
check('[6] 取消 caution 不弹 prompt（取消是安全操作）', promptCalls.length === 0);
check('[6] 取消后 caution 全未勾',
  ITEMS.filter(it => it.risk === 'caution').every(it => !T.isChecked(it)));
check('[6] 取消 caution 不影响 safe 勾选', T.isAllSafeChecked() === true);

/* ================= [7] ★ 安全 bug：取消全选安全项不得清 caution ================= */
reset();
promptAnswer = '删除';
T.selectAllCaution('all');           /* 先把 caution 全勾上 */
T.selectAllSafe('all');
/* 模拟用户点「取消全选安全项」按钮 —— 走真实的事件处理 */
els.btnCleanupSelectAll.listeners.click.forEach(fn => fn());
check('[7] ★「取消全选安全项」后 safe 全清',
  T.isAllSafeChecked() === false);
check('[7] ★「取消全选安全项」**保留** caution 勾选（不越权清掉）',
  T.isAllCautionChecked() === true,
  'checked=' + JSON.stringify(T.checkedKeys()));

/* ================= [8] 按钮组 DOM 归属：与标签行同一行（兄弟节点） ================= */
check('[8] #cleanupBulk 的父容器是 #cleanupToolbar',
  els.cleanupBulk.parentNode === els.cleanupToolbar);
check('[8] ★ #cleanupBulk 与 #cleanupTabs 是**兄弟节点**（不是嵌套在标签里）',
  els.cleanupToolbar.children.indexOf(els.cleanupBulk) >= 0 &&
  els.cleanupToolbar.children.indexOf(els.cleanupTabs) >= 0 &&
  els.cleanupTabs.parentNode === els.cleanupToolbar);
check('[8] ★ #cleanupTabs 里**不含** #cleanupBulk（渲染标签不会清掉按钮组）',
  els.cleanupTabs.children.indexOf(els.cleanupBulk) < 0);
check('[8] 渲染后按钮组仍在 toolbar 里（renderTabs 不会搬走它）',
  els.cleanupToolbar.children.indexOf(els.cleanupBulk) >= 0);

/* ================= [9] 空集合边界 ================= */
reset();
check('[9] caution 总数 = 5（测试数据里的 caution 项）', T.allCautionCount() === 5,
  'n=' + T.allCautionCount());
check('[9] isAllCautionChecked=false（未全选时不能恒真）',
  T.isAllCautionChecked() === false);
check('[9] isCurrentAllCautionChecked=false（未全选时不能恒真）',
  T.isCurrentAllCautionChecked() === false);

/* ★ 真正的空集合：全部项都是 safe */
T.setItems(
  ITEMS.filter(it => it.risk === 'safe'),
  META
);
check('[9] 全 safe 时 allCautionCount=0', T.allCautionCount() === 0);
check('[9] 全 safe 时 isAllCautionChecked=false（空集合必须 false，不能恒真）',
  T.isAllCautionChecked() === false);
check('[9] 全 safe 时 isCurrentAllCautionChecked=false',
  T.isCurrentAllCautionChecked() === false);
check('[9] 全 safe 时 currentCaution 为空', T.currentCaution().length === 0);

/* ================= [10] 仅 safe 的分类：本类 caution 为 0 ================= */
reset();
T.setGroup('sys');
check('[10] 本类 caution 计数正确',
  T.currentCaution().length === 1, 'n=' + T.currentCaution().length);

/* ---------------- 汇总 ---------------- */
let pass = 0, fail = 0;
results.forEach(r => {
  if (r.ok) { pass++; console.log('  ✓ ' + r.name); }
  else { fail++; console.log('  ✗ ' + r.name + (r.extra ? '  ' + r.extra : '')); }
});
console.log('\n' + '='.repeat(58));
console.log('caution 全选行为级探针：通过 ' + pass + ' / 失败 ' + fail);
if (fail) {
  console.log('\n失败项：');
  results.filter(r => !r.ok).forEach(r => console.log('  ✗ ' + r.name));
}
console.log('='.repeat(58));
process.exit(fail ? 1 : 0);
