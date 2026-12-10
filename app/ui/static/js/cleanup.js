/* =============================================================================
 * 🧹 系统工具 —— 系统清理
 *
 * 能力：分类扫描飞牛 NAS 上的各类垃圾（应用卸载残留 / AI 工具操作残留 /
 *       Docker 残留 / 系统垃圾），按类别勾选后执行清理。
 *
 * 设计约束（与后端 cleanup.py 一一对应）：
 *   - 扫描接口**只读**，执行接口才写；扫描结果不落地，前端不缓存业务状态。
 *   - **风险判定在服务端**：default_checked 由后端按 risk 置位。
 *     前端**不得**自行把 caution 项勾上，只能照搬服务端给的值。
 *   - 勾选键 = kind + "|" + path（同 kind 不同 path 独立）。
 *   - 每个请求都要有超时 + 兜底（AbortController）。
 * ========================================================================== */
(function () {
  'use strict';

  var loaded = false;
  var scanning = false;
  var executing = false;

  /* 当前扫描结果（内存态，刷新即丢） */
  var items = [];
  var groups = [];
  var activeGroup = '';
  var checked = {};          /* key -> true/false */
  var kindsMeta = {};        /* kind -> {group,label,risk} */

  function $(sel) { return document.querySelector(sel); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function notify(msg, kind) {
    try {
      if (typeof window.FnStyleToast === 'function') {
        window.FnStyleToast(msg, kind);
        return;
      }
    } catch (e) { /* ignore */ }
    if (kind === 'err') { window.alert(msg); }
  }

  function api(path, opts) {
    opts = opts || {};
    var url = path;
    var init = { method: opts.method || 'GET', headers: {} };
    if (opts.body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = typeof opts.body === 'string' ? opts.body : JSON.stringify(opts.body);
    }
    /* ⚠️ 服务重启期间 fetch 会 pending（既不 resolve 也不 reject）→
       必须 AbortController 主动超时，否则页面卡在骨架且无提示。 */
    var ctrl = null, timedOut = false;
    try {
      ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    } catch (e) { ctrl = null; }
    if (ctrl) {
      init.signal = ctrl.signal;
      setTimeout(function () {
        timedOut = true;
        try { ctrl.abort(); } catch (e) { /* ignore */ }
      }, opts.timeout || 20000);
    }
    return fetch(url, init).then(function (r) {
      return r.text().then(function (txt) {
        try { return JSON.parse(txt); }
        catch (e) { return { success: false, message: '响应解析失败: ' + txt.slice(0, 120) }; }
      });
    }).catch(function (e) {
      if (timedOut) return { success: false, message: '请求超时，请稍后重试' };
      return { success: false, message: '后端服务不可用：' + (e && e.message ? e.message : e) };
    });
  }

  function keyOf(it) { return it.kind + '|' + it.path; }

  function setStatus(txt) {
    var el = $('#cleanupStatusLine');
    if (el) el.textContent = txt;
  }

  function setButtons() {
    var n = selectedCount();
    var exec = $('#btnCleanupExec');
    if (exec) {
      exec.disabled = !(n > 0) || executing || scanning;
      exec.textContent = n > 0 ? ('清理选中项（' + n + '）') : '清理选中项';
    }
    var reset = $('#btnCleanupReset');
    if (reset) reset.hidden = !(items.length > 0);
    var scan = $('#btnCleanupScan');
    if (scan) {
      scan.disabled = scanning || executing;
      scan.textContent = scanning ? '扫描中…' : '开始扫描';
    }
  }

  function selectedCount() {
    var n = 0;
    items.forEach(function (it) {
      if (checked[keyOf(it)]) n++;
    });
    return n;
  }

  /* ---------------- 全选（v1.2.29 新增） ----------------
   *
   * ★★ 为什么全选**只勾 safe**、绝不碰 caution：
   *   服务端铁律是「caution 项必须人工确认，删除不可撤销」。
   *   实机上 937 项里 914 项是 caution（多为悬空数据卷，卷内可能有数据）
   *   ⇒ 若全选无脑全勾，用户点一次确认就永久删掉 880+ 个卷 ⇒
   *     **比没有全选更危险**。
   *   ⇒ 全选只加速「确定要删的那部分」（safe 项，量少、语义明确）。
   *
   * ⚠️ 勾选状态仍以服务端给的 default_checked 为准（铁律：风险判定在服务端），
   *    这里只是**照搬**同一个 risk 字段做筛选，不是前端自行判定风险。
   */

  /* 当前分类下的项（activeGroup 为空则全部） */
  function currentList() {
    return items.filter(function (it) {
      return !activeGroup || (kindsMeta[it.kind] || {}).group === activeGroup;
    });
  }

  /* 当前分类下的 safe 项 */
  function currentSafe() {
    return currentList().filter(function (it) { return it.risk !== 'caution'; });
  }

  /* 当前分类下 safe 项是否已全部勾上 */
  function isCurrentAllSafeChecked() {
    var safe = currentSafe();
    if (!safe.length) return false;
    return safe.every(function (it) { return !!checked[keyOf(it)]; });
  }

  /* 全局 safe 项总数 */
  function allSafeCount() {
    return items.filter(function (it) { return it.risk !== 'caution'; }).length;
  }

  /* 全局 safe 项是否已全部勾上 */
  function isAllSafeChecked() {
    var safe = items.filter(function (it) { return it.risk !== 'caution'; });
    if (!safe.length) return false;
    return safe.every(function (it) { return !!checked[keyOf(it)]; });
  }

  function selectAllSafe(scope) {
    /* scope: 'current' = 当前分类；'all' = 全部分类 */
    var target = scope === 'all'
      ? items.filter(function (it) { return it.risk !== 'caution'; })
      : currentSafe();
    target.forEach(function (it) { checked[keyOf(it)] = true; });
    render();
  }

  function unselectAll() {
    items.forEach(function (it) { checked[keyOf(it)] = false; });
    render();
  }

  /* 刷新工具条（计数 / 复选框状态 / 按钮文案） */
  function renderBulk() {
    var box = $('#cleanupBulk');
    if (!box) return;
    if (!items.length) { box.hidden = true; return; }
    box.hidden = false;

    var list = currentList();
    var picked = 0;
    list.forEach(function (it) { if (checked[keyOf(it)]) picked++; });

    var cnt = $('#clBulkCount');
    if (cnt) cnt.textContent = '已选 ' + picked + ' / ' + list.length + ' 项';

    var cb = $('#clBulkThis');
    if (cb) {
      var safe = currentSafe();
      cb.checked = !!(safe.length && isCurrentAllSafeChecked());
      cb.disabled = !safe.length;
      var lab = $('#clBulkThisLabel');
      if (lab) lab.textContent = safe.length
        ? ('全选本类安全项（' + safe.length + '）')
        : '本类无安全项';
    }

    var btnAll = $('#btnCleanupSelectAll');
    if (btnAll) {
      var n = allSafeCount();
      var cur = currentSafe().length;
      /* ⚠️ 当前分类已包含全部 safe 项时，全局按钮与「全选本类」重复 ⇒ 隐藏它
       *   （避免两个含义相同的按钮并排，用户不知道该点哪个）。 */
      var redundant = (!activeGroup) || (n === cur);
      btnAll.hidden = redundant;
      if (!redundant) {
        btnAll.textContent = isAllSafeChecked()
          ? '取消全选安全项'
          : ('全选全部安全项（' + n + '）');
        btnAll.disabled = !n;
      }
    }
  }

  function selectedBytes() {
    var total = 0;
    items.forEach(function (it) {
      if (checked[keyOf(it)]) total += (it.size || 0);
    });
    return total;
  }

  function humanSize(n) {
    n = Number(n) || 0;
    var units = ['B', 'KB', 'MB', 'GB', 'TB'];
    var i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return (i === 0 ? n.toFixed(0) : n.toFixed(1)) + ' ' + units[i];
  }

  /* ---------------- 渲染 ---------------- */
  function renderTabs() {
    var box = $('#cleanupTabs');
    if (!box) return;
    if (!groups.length) { box.hidden = true; return; }
    box.hidden = false;
    var html = '';
    groups.forEach(function (g) {
      var cnt = items.filter(function (it) {
        return (kindsMeta[it.kind] || {}).group === g.key;
      }).length;
      html += '<button type="button" class="cl-tab' +
        (activeGroup === g.key ? ' active' : '') +
        '" data-cl-group="' + esc(g.key) + '">' +
        esc(g.icon || '') + ' ' + esc(g.title) +
        '<span class="cl-tab-cnt">' + cnt + '</span></button>';
    });
    box.innerHTML = html;
  }

  function riskBadge(it) {
    if (it.risk === 'caution') {
      return '<span class="cl-risk caution">需确认</span>';
    }
    return '<span class="cl-risk safe">安全</span>';
  }

  function renderList() {
    var box = $('#cleanupList');
    if (!box) return;
    if (!items.length) {
      box.innerHTML = '<div class="cl-empty">' +
        (loaded ? '未发现可清理的垃圾。🎉' : '扫描结果会显示在这里。') + '</div>';
      return;
    }
    var list = currentList();
    if (!list.length) {
      box.innerHTML = '<div class="cl-empty">该分类下没有可清理项。</div>';
      return;
    }
    var html = '';
    list.forEach(function (it) {
      var k = keyOf(it);
      var on = !!checked[k];
      html += '<label class="cl-row' + (on ? ' checked' : '') + '" data-cl-key="' +
        esc(k) + '">' +
        '<input type="checkbox" class="cl-cb" data-cl-check="' + esc(k) + '"' +
        (on ? ' checked' : '') + '>' +
        '<span class="cl-main">' +
        '<span class="cl-title">' + esc(it.label || '') + riskBadge(it) + '</span>' +
        '<span class="cl-sub">' + esc(it.risk_note || '') + '</span>' +
        '<span class="cl-path">' + esc(it.path || '') + '</span>' +
        '</span>' +
        '<span class="cl-size">' + esc(it.size_text || humanSize(it.size)) + '</span>' +
        '</label>';
    });
    box.innerHTML = html;
  }

  function render() {
    renderTabs();
    renderList();
    renderBulk();
    setButtons();
  }

  /* ---------------- 动作 ---------------- */
  function loadKinds() {
    return api('api/cleanup/kinds', { timeout: 15000 }).then(function (r) {
      if (r && r.success && r.kinds) {
        kindsMeta = {};
        r.kinds.forEach(function (k) { kindsMeta[k.kind] = k; });
        groups = r.groups || [];
        if (!activeGroup && groups.length) activeGroup = groups[0].key;
      }
      return r;
    });
  }

  function doScan() {
    if (scanning) return;
    scanning = true;
    setButtons();
    setStatus('正在扫描各类垃圾，请稍候…');
    api('api/cleanup/scan', { timeout: 180000 }).then(function (r) {
      scanning = false;
      if (!r || !r.success) {
        setStatus('扫描失败：' + ((r && (r.error || r.message)) || '未知错误'));
        notify('扫描失败：' + ((r && (r.error || r.message)) || '未知错误'), 'err');
        render();
        return;
      }
      items = r.items || [];
      groups = r.groups || groups;
      /* ⚠️ default_checked 由服务端给出 —— 这里只照搬，不自行判断风险。 */
      checked = {};
      items.forEach(function (it) { checked[keyOf(it)] = !!it.default_checked; });
      loaded = true;
      if (!activeGroup && groups.length) activeGroup = groups[0].key;
      var errs = r.errors || [];
      var msg = '扫描完成：共 ' + (r.count || 0) + ' 项，可回收 ' +
        (r.total_size_text || humanSize(r.total_size)) + '。';
      if (errs.length) msg += '（' + errs.length + ' 类扫描失败，已跳过）';
      setStatus(msg);
      if (errs.length) {
        notify('部分类别扫描失败：' + errs.map(function (e) {
          return (e.kind || '') + ' ' + (e.error || '');
        }).join('；').slice(0, 200), 'err');
      }
      render();
    });
  }

  function doExecute() {
    if (executing) return;
    var picked = items.filter(function (it) { return checked[keyOf(it)]; });
    if (!picked.length) { notify('请先勾选要清理的项', 'err'); return; }

    var risky = picked.filter(function (it) { return it.risk === 'caution'; });
    var msg = '确认清理 ' + picked.length + ' 项？';
    if (risky.length) {
      msg += '\n\n其中 ' + risky.length + ' 项标记为「需确认」，删除后不可恢复。';
    }
    msg += '\n\n（删除操作不可撤销）';
    if (!window.confirm(msg)) return;

    executing = true;
    setButtons();
    setStatus('正在清理…');
    var payload = picked.map(function (it) {
      return { kind: it.kind, path: it.path, arg: it.arg || '' };
    });
    api('api/cleanup/execute', {
      method: 'POST', body: { items: payload }, timeout: 300000
    }).then(function (r) {
      executing = false;
      if (!r || !r.success) {
        setStatus('清理失败：' + ((r && (r.error || r.message)) || '未知错误'));
        notify('清理失败：' + ((r && (r.error || r.message)) || '未知错误'), 'err');
        render();
        return;
      }
      var done = r.done || 0, failed = r.failed || 0;
      setStatus('清理完成：成功 ' + done + ' 项' +
        (failed ? ('，失败 ' + failed + ' 项') : '') +
        '，回收 ' + (r.freed_text || humanSize(r.freed_bytes)) + '。正在重新扫描…');
      if (failed) {
        var bad = (r.results || []).filter(function (x) { return !x.ok; }).slice(0, 3);
        notify('有 ' + failed + ' 项未能清理：' + bad.map(function (x) {
          return (x.kind || '') + ' ' + (x.message || '');
        }).join('；'), 'err');
      }
      /* ★ 清理后**必须复查**（CowButler 的教训：报告成功、再扫还在） */
      doScan();
    });
  }

  function doReset() {
    items.forEach(function (it) { checked[keyOf(it)] = false; });
    render();
  }

  /* ---------------- 事件绑定 ---------------- */
  function bind() {
    var scanBtn = $('#btnCleanupScan');
    if (scanBtn) scanBtn.addEventListener('click', doScan);
    var execBtn = $('#btnCleanupExec');
    if (execBtn) execBtn.addEventListener('click', doExecute);
    var resetBtn = $('#btnCleanupReset');
    if (resetBtn) resetBtn.addEventListener('click', doReset);

    /* 分组切换（事件委托） */
    var tabs = $('#cleanupTabs');
    if (tabs) {
      tabs.addEventListener('click', function (ev) {
        var t = ev.target.closest ? ev.target.closest('[data-cl-group]') : null;
        if (!t) return;
        activeGroup = t.getAttribute('data-cl-group') || '';
        render();
      });
    }

    /* 勾选（事件委托） */
    var list = $('#cleanupList');
    if (list) {
      list.addEventListener('change', function (ev) {
        var cb = ev.target.closest ? ev.target.closest('[data-cl-check]') : null;
        if (!cb) return;
        var k = cb.getAttribute('data-cl-check') || '';
        checked[k] = !!cb.checked;
        var row = cb.closest ? cb.closest('.cl-row') : null;
        if (row) row.classList.toggle('checked', !!cb.checked);
        renderBulk();
        setButtons();
      });
    }

    /* 全选本类安全项（复选框） */
    var bulkCb = $('#clBulkThis');
    if (bulkCb) {
      bulkCb.addEventListener('change', function () {
        if (bulkCb.checked) {
          selectAllSafe('current');
        } else {
          /* 取消：只清掉当前分类的勾选，别的分类不动 */
          currentList().forEach(function (it) { checked[keyOf(it)] = false; });
          render();
        }
      });
    }

    /* 全选全部安全项 / 取消全选安全项 */
    var bulkAll = $('#btnCleanupSelectAll');
    if (bulkAll) {
      bulkAll.addEventListener('click', function () {
        if (isAllSafeChecked()) unselectAll();
        else selectAllSafe('all');
      });
    }
  }

  function init() {
    if (loaded) return;
    loaded = true;
    bind();
    loadKinds().then(render);
    setButtons();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  /* 切到「系统工具」标签页时补一次类别元信息（首次可能还没加载完） */
  function ensureReady() {
    if (!loaded) { init(); return; }
    if (!groups.length) { loadKinds().then(render); }
  }
  window.FnStyleCleanup = {
    init: ensureReady,
    scan: doScan,
    execute: doExecute,
    /* ★ v1.2.29：把全选相关能力挂出来，供探针做**行为级**断言。
     *   只有这些是纯函数/无副作用的读接口；写接口靠 DOM 事件驱动。 */
    _test: {
      setItems: function (list, meta) {
        items = list || [];
        kindsMeta = meta || {};
        groups = [];
        var seen = {};
        items.forEach(function (it) {
          var g = (kindsMeta[it.kind] || {}).group;
          if (g && !seen[g]) { seen[g] = 1; groups.push({ key: g, title: g, icon: '' }); }
        });
        activeGroup = groups.length ? groups[0].key : '';
        checked = {};
        items.forEach(function (it) { checked[keyOf(it)] = !!it.default_checked; });
      },
      setGroup: function (g) { activeGroup = g; },
      isChecked: function (it) { return !!checked[keyOf(it)]; },
      checkedKeys: function () {
        return items.filter(function (it) { return checked[keyOf(it)]; })
          .map(function (it) { return keyOf(it); });
      },
      selectAllSafe: selectAllSafe,
      unselectAll: unselectAll,
      currentList: currentList,
      currentSafe: currentSafe,
      isCurrentAllSafeChecked: isCurrentAllSafeChecked,
      isAllSafeChecked: isAllSafeChecked,
      allSafeCount: allSafeCount,
      selectedCount: selectedCount
    }
  };
})();
