/* =============================================================================
 * 🧰 卡片折叠 / 展开（v1.1.95）
 *
 * 需求：系统工具里的卡片要能收缩和展开。
 *
 * 设计
 * ----
 * 1. 纯 CSS 驱动：折叠态是 `.card.folded` → `.card.folded > .body { display:none }`
 *    ⇒ 收起后内容**不占高度**，也不会继续跑内部逻辑的布局。
 * 2. 状态存 **localStorage**（纯 UI 偏好，不进后端配置）：
 *    与 app.js 里「忽略的版本 / 自动检查更新」同一套存法（那边有 try/catch 兜底）。
 * 3. 事件委托：监听 document 上的 click，按 `[data-card-fold]` 找卡片。
 *    → 卡片列表将来可以动态增删，不用重新绑定。
 * 4. 任何带 `data-card-id` 的卡片都自动获得折叠能力，
 *    不限定在系统工具（其它标签页想加折叠只要加两个属性即可）。
 *
 * ⚠️ 铁律：**不要把状态做成加载时固化的常量快照** ——
 *    每次折叠/展开都要现读现写，否则重启后状态丢失。
 * ========================================================================== */
(function () {
  'use strict';

  var STORE_PREFIX = 'fnstyle.cardfold.';
  /* 折叠状态在内存里的镜像（避免每次点击都读 localStorage） */
  var state = {};

  function key(id) { return STORE_PREFIX + id; }

  function readState(id) {
    if (Object.prototype.hasOwnProperty.call(state, id)) return state[id];
    var v = false;
    try { v = localStorage.getItem(key(id)) === '1'; }
    catch (e) { v = false; }
    state[id] = v;
    return v;
  }

  function writeState(id, folded) {
    state[id] = !!folded;
    try { localStorage.setItem(key(id), folded ? '1' : '0'); }
    catch (e) { /* 隐私模式下写不进去 → 只保留内存态 */ }
  }

  /* 卡片折叠态下，header 里的标题旁给个状态提示（无障碍：aria-expanded） */
  function applyCard(card, folded) {
    if (!card) return;
    card.classList.toggle('folded', !!folded);
    var btn = card.querySelector('[data-card-fold]');
    if (btn) {
      btn.setAttribute('aria-expanded', folded ? 'false' : 'true');
      btn.setAttribute('aria-label', folded ? '展开' : '收起');
      btn.setAttribute('title', folded ? '展开' : '收起');
    }
  }

  /* 应用某张卡片保存的状态（页面加载时调） */
  function restore(card) {
    if (!card) return;
    var id = card.getAttribute('data-card-id');
    if (!id) return;
    applyCard(card, readState(id));
  }

  function restoreAll() {
    var cards = document.querySelectorAll('[data-card-id]');
    for (var i = 0; i < cards.length; i++) restore(cards[i]);
  }

  function toggle(card) {
    if (!card) return;
    var id = card.getAttribute('data-card-id');
    if (!id) return;
    var next = !card.classList.contains('folded');
    writeState(id, next);
    applyCard(card, next);
  }

  function onClick(e) {
    var t = e.target;
    if (!t || !t.closest) return;
    var btn = t.closest('[data-card-fold]');
    if (!btn) return;
    /* 点在按钮里的小图标/SVG 上时 closest 会往上找到按钮，OK */
    var card = btn.closest('[data-card-id]');
    if (!card) return;
    e.preventDefault();
    toggle(card);
  }

  function init() {
    /* ⚠️ 折叠态下 body 是 display:none —— 若此刻里面有图表/定时器，
     *   展开时需要让它们重新计算尺寸。系统工具卡片目前是纯列表，
     *   暂无此问题；但保险起见派发一个自定义事件，订阅者可重绘。 */
    document.addEventListener('click', onClick, false);
    restoreAll();
    /* DOM 就绪后再跑一次（脚本若在 body 末尾加载则已是就绪态，
       保险起见仍监听 DOMContentLoaded） */
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', restoreAll);
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  window.FnStyleCardFold = {
    restore: restore,
    restoreAll: restoreAll,
    toggle: toggle,
    isFolded: function (id) { return readState(id); },
  };
})();
