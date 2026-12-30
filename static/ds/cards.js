/* cards.js — 表格移动端卡片化（配 antd-lite.css 9.6 节，<=768px 生效）
 * 通用机制，各站点在 base 模板尾部内联引入（{{ ds_cards|safe }} 形式）。
 * - 自动给滚动容器（.tw/.ant-table-wrap/.sheet/.store-table-wrapper/.freeze-wrap）里的表格
 *   加 .ant-table-cards，容器加 .ant-table-wrap-cards；
 * - 从 thead 逻辑列（支持 rowspan/colspan）给 td 补 data-label（已有不覆盖）；
 *   th 内的 <small> 副标题会并进标签（如「首保完成率 已保/应保」）；
 * - 卡片标题：th[data-card-title] 所在列的 td 标 data-card-title；
 *   未显式指定时回退为第一个「非 #/名次/排名/编号 且非空」的列；
 * - 仅真正的输入控件单元格与无表头复选框列标 data-cards-full，CSS 里整行宽；
 *   有表头复选框列与按钮/链接组不再整行，卡片统一「标签左、值右」同行；
 * - 模板已显式写 data-cards-full 的单元格保持整行（cards.js 不覆盖已有属性）；
 * - colspan 行（空表）、无 thead 的表格原样跳过；table[data-cards="off"] 可退出；
 * - MutationObserver 兜底：JS 后插入的行/表头（NSS、企业微信管理等）会补标。
 * 桌面端只添加无害属性，不改任何布局与行为。 */
(function () {
  'use strict';
  var WRAP = '.tw,.ant-table-wrap,.sheet,.store-table-wrapper,.freeze-wrap,.table-scroll';
  var SKIP_TITLES = { '#': 1, '名次': 1, '排名': 1, '编号': 1, '序号': 1 };
  var sigs = new WeakMap();
  var cellSigs = new WeakMap();

  function headCells(t) {
    if (!t.tHead || !t.tHead.rows.length) return [];
    var grid = [];
    [].forEach.call(t.tHead.rows, function (row, y) {
      grid[y] = grid[y] || [];
      var x = 0;
      [].forEach.call(row.cells, function (th) {
        while (grid[y][x]) x++;
        for (var dy = 0; dy < th.rowSpan; dy++) {
          grid[y + dy] = grid[y + dy] || [];
          for (var dx = 0; dx < th.colSpan; dx++) grid[y + dy][x + dx] = th;
        }
        x += th.colSpan;
      });
    });
    return grid[grid.length - 1];
  }

  /* ---- 共享断行辅助：门店/群名后缀不孤立 ----
     先 HTML 转义，再只把末尾后缀包进 .ds-nowrap；模板内联脚本与各站 JS 共用。
     用法：window.DS.noBreakTail(name) 返回可直接插入 innerHTML 的安全字符串。 */
  function dsEscapeHtml(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
    });
  }
  var DS_TAIL_RE = /(零售中心|交付服务中心|用户中心|体验中心|服务中心|专属服务群|服务群|售后区域|区域|战区)$/;
  function dsNoBreakTail(value) {
    var html = dsEscapeHtml(value);
    return DS_TAIL_RE.test(html) ? html.replace(DS_TAIL_RE, '<span class="ds-nowrap">$1</span>') : html;
  }
  window.DS = window.DS || {};
  window.DS.escapeHtml = window.DS.escapeHtml || dsEscapeHtml;
  window.DS.noBreakTail = window.DS.noBreakTail || dsNoBreakTail;

  function cleanText(value) {
    return String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  }

  /* 卡片标签：data-card-label 优先；否则按 DOM 顺序收集 th 文本，
     遇到 <br> 停止、跳过 <small>；<small> 单独作为第二行小字副标题。 */
  function textBeforeBreak(th) {
    var parts = [], stop = false;
    function walk(node) {
      for (var child = node.firstChild; child && !stop; child = child.nextSibling) {
        if (child.nodeType === 3) {
          parts.push(child.nodeValue || '');
        } else if (child.nodeType === 1) {
          if (child.tagName === 'BR') { stop = true; return; }
          if (child.tagName === 'SMALL') continue;
          walk(child);
        }
      }
    }
    walk(th);
    return cleanText(parts.join(''));
  }

  function labelInfo(th) {
    var label = cleanText(th.getAttribute('data-card-label'));
    var sub = cleanText(th.getAttribute('data-card-sub'));
    var subs = [];
    [].forEach.call(th.querySelectorAll('small'), function (small) {
      var text = cleanText(small.textContent);
      if (text) subs.push(text);
    });
    if (!label) label = textBeforeBreak(th);
    if (!sub) sub = subs.join(' · ');
    return { label: label, sub: sub };
  }

  function labelInfos(t) {
    return headCells(t).map(labelInfo);
  }

  function labelsOf(t) {
    return labelInfos(t).map(function (info) { return info.label; });
  }

  function tableSig(t) {
    return labelInfos(t).map(function (info) {
      return info.label + '\u0001' + info.sub;
    }).join('|');
  }

  /* 短表头：去空白后 ≤6 字且不含 <br>，才允许 nowrap；长表头保持换行。 */
  function markShortHeaders(t) {
    if (!t.tHead) return;
    [].forEach.call(t.tHead.rows, function (row) {
      [].forEach.call(row.cells, function (th) {
        var text = (th.textContent || '').replace(/\s+/g, '');
        var hit = text.length > 0 && text.length <= 6 && !th.querySelector('br');
        th.classList.toggle('ds-th-short', hit);
      });
    });
  }

  function valueWrap(td) {
    for (var n = td.firstChild; n; n = n.nextSibling) {
      if (n.nodeType === 1 && n.className === 'ds-card-value') return n;
    }
    return null;
  }

  /* 把值内容收进一个容器，td 才能用 grid 让标签参与行高，同时不把匿名文本/
     多个子元素拆成独立网格项。幂等：已有容器不重复包。 */
  function wrapValue(td) {
    var box = valueWrap(td);
    if (box) return box;
    box = document.createElement('span');
    box.className = 'ds-card-value';
    while (td.firstChild) box.appendChild(td.firstChild);
    td.appendChild(box);
    return box;
  }

  function markRows(t, force) {
    var infos = labelInfos(t);
    var labels = infos.map(function (info) { return info.label; });
    if (!labels.length) return;
    var ths = headCells(t), titleIdx = -1, fallback = -1;
    for (var i = 0; i < ths.length; i++) {
      if (ths[i].hasAttribute('data-card-title')) { titleIdx = i; break; }
      if (fallback < 0 && labels[i] && !SKIP_TITLES[labels[i]]) fallback = i;
    }
    if (titleIdx < 0) titleIdx = fallback;
    [].forEach.call(t.tBodies, function (tb) {
      [].forEach.call(tb.rows, function (tr) {
        var column = 0;
        [].forEach.call(tr.cells, function (td) {
          var i = column; column += td.colSpan;
          if (tr.cells.length === 1 && td.colSpan > 1) return;
          var label = labels.slice(i, i + td.colSpan).join(' / ');
          var sub = infos.slice(i, i + td.colSpan).map(function (info) { return info.sub; })
            .filter(Boolean).join(' · ');
          var cellSig = label + '|' + sub + '|' + titleIdx;
          var same = !force && cellSigs.get(td) === cellSig;
          /* 标题 / 显式整行 / 无标签 / colspan 本就不包装：同签名直接返回。 */
          var wrapCandidate = i !== titleIdx && td.colSpan === 1 &&
            !td.hasAttribute('data-cards-full') &&
            td.hasAttribute('data-label') && td.getAttribute('data-label') !== '';
          if (same && !wrapCandidate) return;
          /* 候选单元格已有值容器：无变化不重复处理；容器被业务重绘掉时重包。 */
          if (same && wrapCandidate && valueWrap(td)) return;
          if (i < labels.length) {
            if (label) {
              if (force || !td.hasAttribute('data-label')) td.setAttribute('data-label', label);
            } else if (force) {
              td.removeAttribute('data-label');
            }
          }
          if (i === titleIdx) {
            td.setAttribute('data-card-title', '');
            td.removeAttribute('data-card-sub');
          } else if (sub) {
            td.setAttribute('data-card-sub', sub);
          } else {
            /* 副标题被清空或表头重绘：无论 force 都移除旧值，避免残留。 */
            td.removeAttribute('data-card-sub');
          }
          /* 分类用 td 上已有的 data-label（模板可覆盖表头推导值）。 */
          var tdLabel = td.hasAttribute('data-label') ? td.getAttribute('data-label') : label;
          /* 整行只留给真正的输入控件；有表头的复选框列走标签左、复选框右。
             无表头的复选框列（选择列）保持整行。模板显式 data-cards-full 不覆盖。 */
          if (!td.hasAttribute('data-cards-full') && i !== titleIdx) {
            var ctl = td.querySelector(
              'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="button"]):not([type="submit"]):not([type="reset"]):not([type="image"]),select,textarea'
            );
            var check = td.querySelector('input[type="checkbox"],input[type="radio"],.ant-check-hit');
            if (ctl || (check && !tdLabel)) td.setAttribute('data-cards-full', '');
          }
          if (i !== titleIdx && td.colSpan === 1 && tdLabel && !td.hasAttribute('data-cards-full')) {
            wrapValue(td);
          }
          cellSigs.set(td, cellSig);
        });
      });
    });
  }

  function upgrade(t) {
    if (t.getAttribute('data-cards') === 'off') return;
    if (t.classList.contains('ant-table-cards')) { markRows(t, false); sigs.set(t, tableSig(t)); return; }
    if (!t.tHead || !t.tHead.rows.length || !t.tBodies.length) return;
    var labels = labelsOf(t);
    if (!labels.length || !labels.some(Boolean)) return;
    t.classList.add('ant-table-cards');
    var w = t.closest ? t.closest(WRAP) : null;
    if (w) w.classList.add('ant-table-wrap-cards');
    markRows(t, false);
    sigs.set(t, tableSig(t));
  }

  function scan() {
    [].forEach.call(document.querySelectorAll('table'), function (t) {
      markShortHeaders(t);
      if (t.classList.contains('ant-table-cards')) {
        var sig = tableSig(t);
        markRows(t, sigs.get(t) !== sig);   /* 动态表头/副标题/动态行都补标签 */
        sigs.set(t, sig);
        return;
      }
      upgrade(t);
    });
  }

  var pending = null;
  function schedule() {
    if (pending) return;
    pending = setTimeout(function () { pending = null; scan(); }, 50);
  }

  /* 只有增删节点涉及 table / tr / td / tbody / thead 时才重扫；
     页面倒计时等纯文本更新不再触发全表扫描。 */
  function touchesTable(node) {
    if (!node) return false;
    if (node.nodeType === 3) node = node.parentElement;
    if (!node || node.nodeType !== 1) return false;
    if (node.closest && node.closest('table')) return true;
    var tag = node.tagName;
    if (tag === 'TABLE' || tag === 'TR' || tag === 'TD' || tag === 'TBODY' || tag === 'THEAD' || tag === 'TFOOT') return true;
    return !!(node.querySelector && node.querySelector('table,tr,td,tbody,thead,tfoot'));
  }

  function inTableHead(node) {
    if (!node) return false;
    if (node.nodeType !== 1) node = node.parentElement;
    return !!(node && node.closest && node.closest('thead th'));
  }

  function touchesCards(mutations) {
    for (var i = 0; i < mutations.length; i++) {
      var m = mutations[i];
      /* 表头属性/文本原位变化：只认 thead/th 内的目标。
         cards.js 自己写在 td 上的 data-card-sub 不触发重扫，避免死循环。 */
      if (m.type === 'attributes' || m.type === 'characterData') {
        if (inTableHead(m.target)) return true;
        continue;
      }
      if (touchesTable(m.target)) return true;
      var lists = [m.addedNodes, m.removedNodes];
      for (var k = 0; k < lists.length; k++) {
        for (var j = 0; j < lists[k].length; j++) {
          if (touchesTable(lists[k][j])) return true;
        }
      }
    }
    return false;
  }

  scan();
  if (document.body) {
    new MutationObserver(function (mutations) {
      if (touchesCards(mutations)) schedule();
    }).observe(document.body, {
      childList: true,
      subtree: true,
      characterData: true,
      attributes: true,
      attributeFilter: ['data-card-label', 'data-card-sub']
    });
  } else {
    document.addEventListener('DOMContentLoaded', scan);
  }
})();

/* 统一交互增强。模板指定边界/父路由；长表兜底只包表格，不隐藏统计与操作。 */
(function () {
  'use strict';
  if (window.MheroInteraction) return;
  var serial = 0, timer, mobile = matchMedia('(max-width: 860px)');
  var states = new WeakMap();
  function icon(name, cls) {
    var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'ai ' + (cls || ''));
    svg.setAttribute('aria-hidden', 'true');
    var use = document.createElementNS(svg.namespaceURI, 'use');
    use.setAttribute('href', '#i-' + name); svg.appendChild(use); return svg;
  }
  function setText(el, text) { if (el.textContent !== text) el.textContent = text; }
  function rows(root) {
    return [].filter.call(root.querySelectorAll('tbody > tr'), function (r) {
      return !(r.cells.length === 1 && r.cells[0].colSpan > 1) && !r.classList.contains('tot');
    }).length;
  }
  function collapse(box, filter) {
    var state = states.get(box);
    if (!state) {
      var panel = document.createElement('div'); panel.className = 'ds-collapse-panel';
      panel.id = 'ds-panel-' + (++serial);
      while (box.firstChild) panel.appendChild(box.firstChild);
      var btn = document.createElement('button'); btn.type = 'button'; btn.className = 'ds-collapse-toggle';
      var label = document.createElement('span'); label.textContent = box.dataset.dsTitle || (filter ? '筛选条件' : '明细列表');
      var count = document.createElement('span'); count.className = filter ? 'ds-filter-summary' : 'ds-collapse-count';
      btn.appendChild(label); btn.appendChild(count); btn.appendChild(icon('down', 'ds-collapse-arrow'));
      btn.setAttribute('aria-controls', panel.id); box.appendChild(btn); box.appendChild(panel);
      state = { panel: panel, btn: btn, count: count, open: false, filter: filter, ready: false, visualOpen: false, animating: false };
      states.set(box, state);
      box.classList.add('ds-collapse-ready');
      btn.addEventListener('click', function () { state.open = !state.open; refresh(box); });
    }
    refresh(box);
  }
  function summary(panel) {
    var parts = [];
    [].forEach.call(panel.querySelectorAll('input:not([type="hidden"]):not([type="submit"]),select'), function (el) {
      if (el.type === 'file' || el.type === 'password' || el.disabled) return;
      if ((el.type === 'checkbox' || el.type === 'radio') && !el.checked) return;
      var value = el.tagName === 'SELECT' ? [].filter.call(el.options, function (o) { return o.selected && o.value; }).map(function (o) { return o.textContent; }).join('、') : el.value;
      if (!value) return;
      var group = el.closest('.selector-group,.ant-filter-item,.filter-item,fieldset,.ant-radio-group');
      /* radio 用「组标签 + 选中项文字」，不能拿选中项自己的 label 再拼 value（月：month）。 */
      if (el.type === 'radio') {
        var itemLabel = el.labels && el.labels[0] ? el.labels[0].textContent.trim() : '';
        var groupLabelText = '';
        if (group) {
          if (group.hasAttribute('data-group-label')) {
            groupLabelText = (group.getAttribute('data-group-label') || '').trim();
          } else {
            var groupLabelEl = group.querySelector('[data-group-label]');
            if (groupLabelEl) {
              groupLabelText = (groupLabelEl.getAttribute('data-group-label') || groupLabelEl.textContent || '').trim();
            }
          }
          if (!groupLabelText) {
            var legend = group.querySelector('legend');
            if (legend) groupLabelText = legend.textContent.trim();
          }
          if (!groupLabelText) {
            var titleEl = group.querySelector('.filter-title,.ant-radio-group-label');
            if (titleEl) groupLabelText = titleEl.textContent.trim();
          }
          if (!groupLabelText) {
            var groupLabels = group.querySelectorAll('label');
            for (var gi = 0; gi < groupLabels.length; gi++) {
              var lab = groupLabels[gi], skip = lab.contains(el);
              if (!skip && lab.querySelector('input[type="radio"],input[type="checkbox"]')) skip = true;
              var forId = lab.getAttribute('for');
              if (!skip && forId) {
                var target = document.getElementById(forId);
                if (target && (target.type === 'radio' || target.type === 'checkbox')) skip = true;
              }
              if (!skip) { groupLabelText = lab.textContent.trim(); break; }
            }
          }
        }
        parts.push((groupLabelText || el.getAttribute('aria-label') || el.name || '选项') + '：' + (itemLabel || el.value));
        return;
      }
      var label = (el.labels && el.labels[0]) || (group && group.querySelector('label'));
      parts.push((label ? label.textContent.trim() : el.getAttribute('aria-label') || el.name || '搜索') + '：' + ((el.type === 'checkbox') ? '已启用' : value));
    });
    [].forEach.call(panel.querySelectorAll('.select-trigger'), function (el) { parts.push(el.textContent.trim()); });
    return parts.length ? parts.join(' · ') : '未筛选';
  }
  function reduced() {
    return window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  }
  function nowMobile() {
    return window.innerWidth <= 860;
  }
  /* 顶部固定区总高：顶栏实测高度（--ds-header-h，含 safe-area 与 1px 分割线）
     + 可见子标题栏高度（--ds-subbar-h）。折叠复位、锚点、吸顶筛选共用同一变量链。 */
  function fixedTopOffset() {
    var rootStyle = getComputedStyle(document.documentElement);
    var h = parseFloat(rootStyle.getPropertyValue('--ds-header-h'));
    if (!isFinite(h) || h <= 0) {
      var header = headerEl();
      h = header ? header.getBoundingClientRect().height : 0;
    }
    var bar = document.querySelector('.ds-subbar');
    var sub = 0;
    if (bar && getComputedStyle(bar).display !== 'none') {
      sub = parseFloat(rootStyle.getPropertyValue('--ds-subbar-h'));
      if (!isFinite(sub) || sub <= 0) sub = bar.getBoundingClientRect().height;
    }
    return Math.round(h + sub);
  }
  /* 收起长面板后，若折叠头已被顶栏/子标题栏遮住或滚出视口上方，就把它滚回固定区下方 8px。 */
  function keepCollapseHeadVisible(head) {
    if (!head || !head.getBoundingClientRect) return;
    var rect = head.getBoundingClientRect();
    var top = fixedTopOffset();
    if (rect.top >= top + 8) return;   /* 头部完整可见：不打扰用户 */
    var y = window.scrollY + rect.top - top - 8;
    if (y < 0) y = 0;
    window.scrollTo({
      top: Math.round(y),
      behavior: reduced() ? 'auto' : 'smooth'
    });
  }
  function clearPanelInline(panel) {
    panel.style.height = ''; panel.style.opacity = ''; panel.style.overflow = '';
  }
  function cancelPanelAnims(panel) {
    if (panel.getAnimations) panel.getAnimations().forEach(function (a) { a.cancel(); });
  }
  function setPanelOpen(s, open, instant) {
    if (s.visualOpen === open && s.ready && !instant) return;
    var panel = s.panel;
    /* 收起（动画 / reduced-motion / 直接 hidden 三条路径都经过这里）时复位视线。 */
    if (!open && s.visualOpen) {
      requestAnimationFrame(function () { keepCollapseHeadVisible(s.btn); });
    }
    s.gen = (s.gen || 0) + 1;
    var gen = s.gen;
    if (s.animating || instant) { cancelPanelAnims(panel); s.animating = false; }
    if (!s.ready || instant || reduced()) {
      clearPanelInline(panel);
      panel.hidden = !open; panel.inert = false;
      s.visualOpen = open; s.ready = true; s.animating = false;
      return;
    }
    if (open) {
      panel.hidden = false; panel.inert = false;
      clearPanelInline(panel);
      var height = panel.scrollHeight;
      if (!height) { s.visualOpen = true; return; }
      panel.style.overflow = 'hidden';
      panel.style.height = '0px'; panel.style.opacity = '0';
      var anim = panel.animate(
        [{ height: '0px', opacity: 0 }, { height: height + 'px', opacity: 1 }],
        { duration: 250, easing: 'cubic-bezier(.23,1,.32,1)' }
      );
      s.animating = true;
      anim.onfinish = function () {
        if (gen !== s.gen) return;
        clearPanelInline(panel); s.animating = false;
      };
      anim.oncancel = function () {
        if (gen !== s.gen) return;
        if (s.visualOpen) clearPanelInline(panel);
        s.animating = false;
      };
    } else {
      clearPanelInline(panel);
      var from = panel.scrollHeight;
      panel.style.overflow = 'hidden';
      panel.inert = true;
      var closeAnim = panel.animate(
        [{ height: from + 'px', opacity: 1 }, { height: '0px', opacity: 0 }],
        { duration: 200, easing: 'cubic-bezier(.23,1,.32,1)', fill: 'forwards' }
      );
      s.animating = true;
      closeAnim.onfinish = function () {
        if (gen !== s.gen) return;
        panel.hidden = true; panel.inert = false;
        clearPanelInline(panel);
        closeAnim.cancel(); s.animating = false;
      };
      closeAnim.oncancel = function () {
        if (gen !== s.gen) return;
        s.animating = false;
      };
    }
    s.visualOpen = open;
  }
  function refresh(box, instant) {
    var s = states.get(box); if (!s) return;
    var open = s.filter && !nowMobile() ? true : s.open;
    setPanelOpen(s, open, !!instant);
    s.btn.setAttribute('aria-expanded', String(open));
    if (s.filter) {
      if (!s.dirty || s.href !== location.href || s.panel.querySelector('[data-ds-filter-live]')) {
        s.applied = summary(s.panel); s.href = location.href; s.dirty = false;
      }
      setText(s.count, s.applied + (s.dirty ? ' · 有未应用修改' : ''));
    } else setText(s.count, '(' + (box.dataset.dsCount || rows(s.panel)) + ')');
  }
  function longTables() {
    [].forEach.call(document.querySelectorAll('table'), function (t) {
      // 列表页的主体表格（模板标 data-ds-primary）和编辑表单里的表格不自动折叠。
      if (t.closest('details,.ds-collapse,[data-ds-summary],[data-ds-primary]') || t.closest('form[method="post" i]') || rows(t) <= 8) return;
      var wrap = t.closest('.tw,.ant-table-wrap,.sheet,.store-table-wrapper,.freeze-wrap,.table-scroll') || t;
      var card = wrap.closest('.card,.ant-card,.stat-block,section');
      var heading = card && card.querySelector('h2,h3');
      var box = document.createElement('div'); box.className = 'ds-collapse';
      box.dataset.dsTitle = t.dataset.dsTitle || (heading && heading.textContent.replace(/\s+/g, ' ').trim()) || '明细列表';
      wrap.parentNode.insertBefore(box, wrap); box.appendChild(wrap); collapse(box, false);
    });
  }
  function filters() {
    [].forEach.call(document.querySelectorAll('form.ant-filter-bar, .timeout-filters, [data-ds-filter]'), function (el) {
      if (el.closest('details,.ds-collapse') || (el.closest('form') && el.closest('form').method.toLowerCase() !== 'get') || (el.tagName === 'FORM' && el.method.toLowerCase() !== 'get')) {
        el.classList.add('ds-filter-ready');
        return;
      }
      var box = document.createElement('div'); box.className = 'ds-collapse ds-filter';
      el.parentNode.insertBefore(box, el); box.appendChild(el);
      el.classList.add('ds-filter-ready');
      collapse(box, true);
    });
  }
  function nativeDetails(d) {
    var head = d.querySelector(':scope > summary'); if (!head) return;
    head.classList.add('ds-native-summary');
    head.setAttribute('aria-expanded', String(d.open));
    if (!d.dataset.dsToggleReady) {
      d.addEventListener('toggle', function () {
        head.setAttribute('aria-expanded', String(d.open));
        /* 原生 details 收起（含 reduced-motion 直接切换与动画结束后的 d.open=false）。 */
        if (!d.open) requestAnimationFrame(function () { keepCollapseHeadVisible(head); });
      });
      d.dataset.dsToggleReady = '1';
    }
    if (!head.querySelector(':scope > .ds-collapse-arrow')) head.appendChild(icon('down', 'ds-collapse-arrow'));
    if (!d.dataset.dsNativeMotion) {
      d.dataset.dsNativeMotion = '1';
      head.addEventListener('click', function (e) {
        if (reduced()) {
          if (d.open) keepCollapseHeadVisible(head);
          return;
        }
        if (d.open) {
          keepCollapseHeadVisible(head);
          e.preventDefault();
          var from = d.getBoundingClientRect().height;
          var to = head.getBoundingClientRect().height;
          d.style.overflow = 'hidden'; d.inert = true;
          var anim = d.animate(
            [{ height: from + 'px', opacity: 1 }, { height: to + 'px', opacity: 0 }],
            { duration: 200, easing: 'cubic-bezier(.23,1,.32,1)', fill: 'forwards' }
          );
          anim.onfinish = function () {
            d.open = false; d.inert = false;
            d.style.overflow = ''; anim.cancel();
            head.setAttribute('aria-expanded', 'false');
          };
        } else {
          requestAnimationFrame(function () {
            var start = head.getBoundingClientRect().height;
            var end = d.scrollHeight;
            d.style.overflow = 'hidden';
            var openAnim = d.animate(
              [{ height: start + 'px', opacity: 0 }, { height: end + 'px', opacity: 1 }],
              { duration: 250, easing: 'cubic-bezier(.23,1,.32,1)' }
            );
            openAnim.onfinish = function () {
              d.style.overflow = ''; openAnim.cancel();
            };
          });
        }
      });
    }
    // 已有计数沿用；自动计数只用于有表格且标题没有计数的明细。
    if (d.querySelector('table') && !head.querySelector('.store-count,.ds-collapse-count') && !/\d/.test(head.textContent)) {
      var count = document.createElement('span'); count.className = 'ds-collapse-count';
      head.insertBefore(count, head.lastChild);
    }
    var c = head.querySelector('.ds-collapse-count'); if (c) setText(c, '(' + rows(d) + ')');
    if (d.hasAttribute('data-mobile-collapsed') && !d.dataset.dsMobileReady) {
      d.open = !mobile.matches; d.dataset.dsMobileReady = '1';
    }
  }
  function links() {
    [].forEach.call(document.querySelectorAll('a[href]'), function (a) {
      var raw = a.getAttribute('href'), u;
      if (!raw || raw[0] === '#' || a.closest('nav,header,.topbar,.ant-header,.ant-menu,.menu,.nav-links,.ant-dropdown-menu,.hub-user,.ant-breadcrumb') || a.closest('.brand') || a.classList.contains('brand') || a.classList.contains('ds-back') || a.hasAttribute('download') || a.dataset.dsLink === 'off') return;
      try { u = new URL(a.href); } catch (e) { return; }
      if (!/^https?:$/.test(u.protocol) || /logout|\/_auth\/|\/auth\//.test(u.pathname)) return;
      if (/\.(xlsx?|csv|zip|pdf|png)$/.test(u.pathname) || /\/export|\/download|\/api\/report\/latest/.test(u.pathname)) return;
      var external = u.origin !== location.origin || a.target === '_blank';
      if (!external && u.pathname === location.pathname && !a.closest('.ant-pagination')) return;
      var name = external ? 'export' : 'right';
      if (external) { a.target = '_blank'; a.rel = (a.rel + ' noopener').trim().split(/\s+/).filter(function (v,i,x) { return x.indexOf(v) === i; }).join(' '); }
      var isDangerBtn = a.classList.contains('btn-danger') || a.classList.contains('ant-btn-danger') || a.classList.contains('ant-btn-danger-filled');
      var isBtnWithIcon = (a.classList.contains('ant-btn') || a.classList.contains('btn')) && a.querySelector('svg.ai');
      if (!isBtnWithIcon && !(isDangerBtn && !external) && !a.querySelector('use[href="#i-' + name + '"]') && !a.querySelector('use[href="#i-arrow-left"]')) a.appendChild(icon(name, 'ds-link-icon'));
      a.classList.add('ds-page-link');
    });
  }
  function closes() {
    [].forEach.call(document.querySelectorAll('button,a[role="button"],.ant-notification-notice-close'), function (b) {
      var text = b.textContent.trim();
      if (!b.matches('.ds-close,.sd-x,.rule-x,.nav-drawer-close,.ant-modal-close,.ant-drawer-close,.ant-message-notice-close,.ant-notification-notice-close,.ant-alert-close-icon,.dual-slot-rm') && !/^(关闭|×|✕)$/.test(text)) return;
      b.classList.add('ds-close');
      if (!b.classList.contains('dual-slot-rm')) b.setAttribute('aria-label', '关闭');
      if (!b.querySelector('svg')) { b.textContent = ''; b.appendChild(icon('close')); }
    });
  }
  function cells() {
    [].forEach.call(document.querySelectorAll('th[onclick],table.sortable th:not(.nosort)'), function (th) {
      if (th.querySelector('a,button') || th.dataset.dsKeyboard) return;
      th.classList.add('ds-cell-action'); th.tabIndex = 0; th.setAttribute('role', 'button');
      th.title = th.title || '点击或按 Enter 排序'; th.dataset.dsKeyboard = '1';
      th.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); th.click(); }
      });
    });
  }
  function headerEl() { return document.querySelector('.topbar, .ant-header, .nav'); }
  function titleText(heading) {
    var copy = heading.cloneNode(true);
    [].forEach.call(copy.querySelectorAll('.ant-card-head-sub,.ant-tag,small,svg,.ant-spin'), function (n) { n.remove(); });
    return (copy.textContent || '').replace(/\s+/g, ' ').trim() || document.title.split('·')[0].trim();
  }
  function sameOriginReferrer() {
    try { return !!document.referrer && new URL(document.referrer).origin === location.origin; }
    catch (e) { return false; }
  }
  function goBack(e, config) {
    if (!e || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button > 0) return;
    if (sameOriginReferrer() && history.length > 1) {
      e.preventDefault();
      history.back();
      return;
    }
    var target = config.dataset.dsBack || '/';
    if (e.currentTarget && e.currentTarget.tagName !== 'A') {
      e.preventDefault();
      location.href = target;
    }
  }
  function syncHeaderHeight() {
    var header = headerEl(); if (!header) return;
    var h = Math.round(header.getBoundingClientRect().height);
    if (h > 0) document.documentElement.style.setProperty('--ds-header-h', h + 'px');
  }
  function ensureSubbar(config, heading) {
    var header = headerEl(); if (!header) return;
    var bar = document.querySelector('.ds-subbar');
    if (!bar) {
      bar = document.createElement('div');
      bar.className = 'ds-subbar';
      header.parentNode.insertBefore(bar, header.nextSibling);
    }
    var label = config.dataset.dsBackLabel || '返回';
    var title = titleText(heading);
    var btn = bar.querySelector('.ds-subbar-back');
    if (!btn) {
      btn = document.createElement('button');
      btn.type = 'button'; btn.className = 'ds-subbar-back';
      btn.appendChild(icon('left'));
      btn.addEventListener('click', function (e) { goBack(e, config); });
      bar.appendChild(btn);
    }
    btn.setAttribute('aria-label', '返回上级：' + label);
    btn.title = '返回上级：' + label;
    var text = bar.querySelector('.ds-subbar-title');
    if (!text) { text = document.createElement('h1'); text.className = 'ds-subbar-title'; bar.appendChild(text); }
    setText(text, title);
    var page = config.closest('.container') || config.parentNode;
    if (page && page.classList) page.classList.add('ds-subbar-page');
    syncHeaderHeight();
  }
  function ensureBreadcrumb(config, heading) {
    var host = heading.parentNode;
    var scope = config.closest('.container') || config;
    if (scope && scope.querySelector('.ant-breadcrumb:not([data-ds-auto])')) return;
    var crumb = config.querySelector('.ant-breadcrumb[data-ds-auto]');
    var label = config.dataset.dsBackLabel || '返回';
    var current = titleText(heading);
    if (!crumb) {
      crumb = document.createElement('nav');
      crumb.className = 'ant-breadcrumb'; crumb.setAttribute('aria-label', '面包屑'); crumb.setAttribute('data-ds-auto', '1');
      var a = document.createElement('a');
      a.href = config.dataset.dsBack || '/';
      a.addEventListener('click', function (e) { goBack(e, config); });
      var sep = document.createElement('span'); sep.className = 'ant-breadcrumb-separator'; sep.setAttribute('aria-hidden', 'true'); sep.textContent = '/';
      var cur = document.createElement('span'); cur.className = 'ant-breadcrumb-current'; cur.setAttribute('aria-current', 'page');
      crumb.appendChild(a); crumb.appendChild(sep); crumb.appendChild(cur);
    }
    var link = crumb.querySelector('a');
    if (link) { link.href = config.dataset.dsBack || '/'; setText(link, label); }
    var now = crumb.querySelector('.ant-breadcrumb-current');
    if (now) setText(now, current);
    if (crumb.parentNode !== host) host.insertBefore(crumb, heading);
  }
  function back() {
    var config = document.querySelector('[data-ds-back]');
    if (!config) return;
    var heading = config.querySelector('.ant-page-header-heading > h1, :scope > h1, :scope > h2');
    if (!heading) return;
    ensureSubbar(config, heading);
    if (!mobile.matches) ensureBreadcrumb(config, heading);
  }
  function motion() {
    if (reduced() || document.startViewTransition) return;
    var main = document.querySelector('.ant-layout-content, main, .container');
    if (!main || main.dataset.dsEntered) return;
    main.dataset.dsEntered = '1';
    main.classList.add('ds-page-enter');
    main.addEventListener('animationend', function () { main.classList.remove('ds-page-enter'); }, { once: true });
  }
  function skeleton() {
    [].forEach.call(document.querySelectorAll('[data-ds-skeleton]'), function (el) {
      var text = (el.textContent || '').replace(/\s+/g, ' ').trim();
      var busy = /加载中|正在加载|请稍候/.test(text) || (el.tagName === 'TBODY' && !el.querySelector('tr:not([data-ds-placeholder])') && el.closest('.ant-spin-nested-loading'));
      el.classList.toggle('ds-skeleton', !!busy);
      el.setAttribute('aria-busy', busy ? 'true' : 'false');
    });
  }
  function stagger() {
    if (reduced()) return;
    var lists = document.querySelectorAll('tbody, .grid, .summary-cards, .stats-grid');
    [].forEach.call(lists, function (box) {
      if (box.dataset.dsStaggered) return;
      var items = [].filter.call(box.children, function (el, i) {
        if (i >= 20) return false;
        if (el.tagName === 'TR' && el.cells.length === 1 && el.cells[0].colSpan > 1) return false;
        return el.tagName === 'TR' || !/^(THEAD|TBODY|TFOOT)$/.test(el.tagName);
      });
      if (!items.length) return;
      if (items.length < 2 && box.tagName === 'TBODY') { box.dataset.dsStaggered = '1'; return; }
      items.forEach(function (el, i) {
        el.style.setProperty('--ds-stagger-delay', (i * 20) + 'ms');
        el.style.animationDelay = 'var(--ds-stagger-delay)';
        el.classList.add('ds-stagger-item');
        el.addEventListener('animationend', function () {
          el.classList.remove('ds-stagger-item');
          el.style.animationDelay = '';
          el.style.removeProperty('--ds-stagger-delay');
        }, { once: true });
      });
      box.dataset.dsStaggered = '1';
    });
  }
  function refreshAll(instant) {
    [].forEach.call(document.querySelectorAll('.ds-collapse'), function (box) {
      if (states.get(box)) refresh(box, instant);
    });
    if (instant) {
      [].forEach.call(document.querySelectorAll('details'), function (d) {
        if (d.getAnimations && d.getAnimations().length) return;
        d.style.overflow = '';
        d.style.height = '';
        if (d.open) d.inert = false;
      });
    }
    syncHeaderHeight();
  }
  var resizeRaf = 0;
  function onResize() {
    syncHeaderHeight();
    if (resizeRaf) cancelAnimationFrame(resizeRaf);
    resizeRaf = requestAnimationFrame(function () {
      resizeRaf = 0;
      refreshAll(true);
    });
  }
  function scrollShadow() {
    var header = headerEl(); if (!header || header.dataset.dsShadow) return;
    header.dataset.dsShadow = '1';
    var ticking = false;
    function apply() {
      ticking = false;
      header.classList.toggle('ds-scrolled', window.scrollY > 4);
    }
    window.addEventListener('scroll', function () {
      if (ticking) return; ticking = true; requestAnimationFrame(apply);
    }, { passive: true });
    window.addEventListener('resize', function () { syncHeaderHeight(); apply(); }, { passive: true });
    apply();
  }
  var selfMutating = false;
  function scan() {
    selfMutating = true;
    back();
    filters();
    [].forEach.call(document.querySelectorAll('.ds-collapse'), function (b) { collapse(b, b.classList.contains('ds-filter')); });
    longTables();
    [].forEach.call(document.querySelectorAll('details'), nativeDetails);
    links(); closes(); cells(); skeleton(); stagger();
    requestAnimationFrame(function () { selfMutating = false; });
  }
  function schedule() { if (!timer) timer = setTimeout(function () { timer = null; scan(); }, 80); }
  window.MheroInteraction = { scan: scan, icon: icon, skeleton: skeleton, goBack: goBack };
  function boot() {
    scan(); syncHeaderHeight(); motion(); scrollShadow();
    var header = headerEl();
    if (header && window.ResizeObserver) {
      var headerRaf = 0;
      new ResizeObserver(function () {
        if (headerRaf) return;
        headerRaf = requestAnimationFrame(function () { headerRaf = 0; syncHeaderHeight(); });
      }).observe(header);
    }
    /* 字体加载/图片解码后顶栏高度可能变化：补一次实测，避免子标题栏仍用旧偏移。 */
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(syncHeaderHeight);
    window.addEventListener('load', syncHeaderHeight, { once: true, passive: true });
    new MutationObserver(function () { if (!selfMutating) schedule(); }).observe(document.body, { childList: true, subtree: true, characterData: true });
    if (mobile.addEventListener) mobile.addEventListener('change', function () { refreshAll(true); schedule(); });
    window.addEventListener('resize', onResize, { passive: true });
    function filterInput(e) {
      var box = e.target.closest && e.target.closest('.ds-filter');
      var s = box && states.get(box);
      if (s) s.dirty = summary(s.panel) !== s.applied;
      schedule();
    }
    document.addEventListener('input', filterInput); document.addEventListener('change', filterInput);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();
})();

/* 移动端导航（<=860px，与 antd-lite.css 4.5–4.7 同一断点）。
 * 统一抽屉契约（配套 antd-lite.css 4.6）：
 * - 断点唯一：max-width 860px；桌面端不改顶栏。
 * - 自动汉堡：仅当顶栏（.topbar/.ant-header）里没有 .burger、没有 [data-burger]、
 *   没有任何 #burger / [id$="-burger"] / [class$="-burger"]（页面自带汉堡的常见命名），
 *   且顶栏及其祖先都没有 data-no-auto-burger 时，才插入一只按钮（data-mhero-burger
 *   标记）并把顶栏里的 .menu/.ant-menu/裸 nav 收成右侧抽屉。
 * - 页面自带按钮（class="burger" 或 data-burger 属性）：不插第二只、不接管开合
 *   （开合仍由页面 JS 切 .topbar.open / .ant-header.open / body.nav-open 驱动），
 *   这里只补四种关闭行为：遮罩点击、Escape、点击菜单链接、断点切回桌面。
 * - 幂等：脚本被引入两次时 window.__mheroMobileNav 保证只初始化一次
 *   （按钮只插一只、document 级事件只绑一次）。
 * - 黄页 .hub-user 仍用页面自己的点击切换，这里补姓名行、aria 与遮罩关闭。 */
(function () {
  'use strict';
  if (window.__mheroMobileNav) return;
  window.__mheroMobileNav = true;

  var mq = window.matchMedia('(max-width: 860px)');
  var OWN = '.burger, [data-burger], .nav-toggle';

  function setBurger(btn, open) {
    if (!btn) return;
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
    var label = btn.getAttribute('aria-label') || '';
    if (btn.getAttribute('data-mhero-burger') === '1' || label === '打开菜单' || label === '关闭菜单') {
      btn.setAttribute('aria-label', open ? '关闭菜单' : '打开菜单');
    }
  }

  function closeBar(bar) {
    bar.classList.remove('open');
    setBurger(bar.querySelector(OWN), false);
  }

  function navCandidate(header) {
    var box = header.querySelector(':scope > .in') || header;
    return box.querySelector(':scope > .menu, :scope > .ant-menu') || box.querySelector(':scope > nav');
  }

  function ensureAutoBurger(header) {
    if (header.querySelector(OWN)) return;                          /* 已有 .burger / [data-burger] */
    if (header.querySelector('#burger, [id$="-burger"], [class$="-burger"]')) return; /* 自带命名的汉堡 */
    if (header.closest('[data-no-auto-burger]')) return;            /* 顶栏或祖先显式退出 */
    if (header.querySelector('.burger[data-mhero-burger]')) return; /* 幂等：这只顶栏已插过 */
    var nav = navCandidate(header);
    if (!nav) return;
    if (!nav.id) nav.id = 'mainmenu';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'burger';
    btn.setAttribute('data-mhero-burger', '1');
    btn.setAttribute('aria-controls', nav.id);
    btn.setAttribute('aria-expanded', 'false');
    btn.setAttribute('aria-label', '打开菜单');
    /* 插到 .in 末尾，配合 CSS order:999 / margin-left:auto，视觉与 DOM 都在最右 */
    nav.parentNode.appendChild(btn);
    if (!nav.classList.contains('menu') && !nav.classList.contains('ant-menu')) {
      /* 无 ds 菜单 class 的裸 nav：加 .has-burger 才有抽屉样式；
         .nav-ready 两帧后再上，首次加载才不会从水平菜单位置滑出 */
      header.classList.add('has-burger');
      requestAnimationFrame(function () {
        requestAnimationFrame(function () { header.classList.add('nav-ready'); });
      });
    }
  }

  function ensureHubWho(u) {
    var dd = u.querySelector('.dd');
    if (!dd || dd.querySelector('.hub-drawer-who')) return;
    var who = document.createElement('div');
    who.className = 'hub-drawer-who';
    var name = u.querySelector('.n');
    var tag = u.querySelector('.ant-tag');
    who.textContent = name ? name.textContent.trim() : '';
    if (tag && tag.textContent.trim()) {
      who.appendChild(document.createTextNode(' '));
      var pill = document.createElement('span');
      pill.className = tag.className;
      pill.textContent = tag.textContent.trim();
      who.appendChild(pill);
    }
    dd.insertBefore(who, dd.firstChild);
  }

  function syncHubLabel() {
    var u = document.querySelector('.hub-user');
    if (!u) return;
    var btn = u.querySelector(':scope > button');
    if (!btn) return;
    if (!mq.matches) {
      if (btn.hasAttribute('data-hub-aria')) {
        btn.removeAttribute('aria-label');
        btn.removeAttribute('data-hub-aria');
      }
      return;
    }
    ensureHubWho(u);
    if (!u.classList.contains('open')) btn.setAttribute('aria-label', '打开菜单');
    btn.setAttribute('data-hub-aria', '1');
  }

  function boot() {
    [].forEach.call(document.querySelectorAll('.topbar, .ant-header'), ensureAutoBurger);
    syncHubLabel();
  }

  document.addEventListener('click', function (e) {
    var t = e.target;
    if (!t || !t.closest) return;

    /* 黄页 .hub-user 打开时点自身（遮罩区域）关闭 */
    if (t.classList && t.classList.contains('hub-user') && t.classList.contains('open')) {
      t.classList.remove('open');
      var hb = t.querySelector(':scope > button');
      if (hb) {
        hb.setAttribute('aria-expanded', 'false');
        hb.setAttribute('aria-label', '打开菜单');
      }
      return;
    }

    /* 本脚本插入的汉堡：开合在这里驱动（页面自带按钮的开合由页面自己驱动） */
    var own = t.closest('.burger[data-mhero-burger], [data-burger][data-mhero-burger]');
    if (own) {
      e.stopPropagation();
      var hdr = own.closest('.topbar, .ant-header');
      if (hdr) {
        var open = !hdr.classList.contains('open');
        hdr.classList.toggle('open', open);
        setBurger(own, open);
      }
      return;
    }

    /* 无页面脚本的顶栏：抽屉里的下拉分组按钮也能展开/收起
       （reportdb 这类自带处理的页面在自己的 handler 里 stopPropagation，不会走到这） */
    var tog = t.closest('.mi > button, .ant-menu-item > button');
    if (tog) {
      var mi = tog.closest('.mi, .ant-menu-item');
      if (mi) {
        var was = mi.classList.contains('open');
        [].forEach.call(mi.parentNode ? mi.parentNode.children : [], function (sib) {
          if (sib !== mi) sib.classList.remove('open');
        });
        mi.classList.toggle('open', !was);
        tog.setAttribute('aria-expanded', !was ? 'true' : 'false');
      }
      return;
    }

    if (!mq.matches) return;
    var bar = t.closest('.topbar.open, .ant-header.open');
    if (!bar) return;
    /* 点抽屉里的链接（含下拉项 / 表单提交按钮）即导航：收起抽屉 */
    if (t.closest('a, button.lnk')) { closeBar(bar); return; }
    /* 点到遮罩（伪元素遮罩的点击落在顶栏本体）或顶栏空白处：关闭 */
    if (t.closest('.menu, .ant-menu, nav, .burger, [data-burger], button')) return;
    closeBar(bar);
  });

  /* 黄页按钮自己的脚本会 stopPropagation，捕获阶段才能在切换之后读到 .open */
  document.addEventListener('click', function (e) {
    var btn = e.target && e.target.closest && e.target.closest('.hub-user > button');
    if (!btn || !mq.matches) return;
    var u = btn.parentNode;
    setTimeout(function () {
      var open = u.classList.contains('open');
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      btn.setAttribute('aria-label', open ? '关闭菜单' : '打开菜单');
    }, 0);
  }, true);

  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    [].forEach.call(document.querySelectorAll('.topbar.open, .ant-header.open'), closeBar);
    var u = document.querySelector('.hub-user.open');
    if (!u) return;
    u.classList.remove('open');
    var hb = u.querySelector(':scope > button');
    if (hb) {
      hb.setAttribute('aria-expanded', 'false');
      hb.setAttribute('aria-label', '打开菜单');
    }
  });

  if (mq.addEventListener) {
    mq.addEventListener('change', function () {
      if (mq.matches) return;
      [].forEach.call(document.querySelectorAll('.topbar.open, .ant-header.open'), closeBar);
      var u = document.querySelector('.hub-user.open');
      if (u) u.classList.remove('open');
      syncHubLabel();
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();

/* 26.8 触控反馈：iOS Safari 需要至少一个 touchstart 监听才会在点按时应用 :active。
   只注册一次；空回调不拦截滚动，passive 保持默认滚动性能。 */
if (!window.__dsTapFeedbackBound) {
  window.__dsTapFeedbackBound = true;
  document.addEventListener('touchstart', function(){}, {passive:true});
}

/* 26.9 禁止缩放守卫（与 viewport meta 的 maximum-scale=1 / user-scalable=no 配套）：
   · iOS Safari 的 gesturestart / gesturechange（双指缩放）直接拦截；
   · 300ms 内的第二次 touchend 视为双击，阻止默认缩放；
   · 输入框 / select / textarea / contenteditable / 横向表格滚动容器不拦截，
     保证输入、选择、单击、滚动与表格横滑不受影响。 */
(function () {
  'use strict';
  if (window.__dsZoomGuard) return;
  window.__dsZoomGuard = true;

  function stop(e) { if (e.cancelable) e.preventDefault(); }
  document.addEventListener('gesturestart', stop, { passive: false });
  document.addEventListener('gesturechange', stop, { passive: false });
  document.addEventListener('gestureend', stop, { passive: false });

  var lastTap = 0;
  function protectedTarget(t) {
    if (!t || !t.closest) return true;
    if (t.closest('input, select, textarea, label, [contenteditable="true"], [contenteditable=""]')) return true;
    return !!t.closest('.tw, .ant-table-wrap, .sheet, .table-scroll, .store-table-wrapper, .freeze-wrap');
  }
  document.addEventListener('touchend', function (e) {
    if (!e.changedTouches || e.changedTouches.length !== 1) return;
    if (protectedTarget(e.target)) { lastTap = 0; return; }
    var now = Date.now();
    if (lastTap && now - lastTap < 300) {
      if (e.cancelable) e.preventDefault();
      lastTap = 0;
      return;
    }
    lastTap = now;
  }, { passive: false });
  document.addEventListener('touchstart', function (e) {
    if (e.touches && e.touches.length > 1) lastTap = 0;
  }, { passive: true });
})();

/* 26.10 全系统模态弹窗背景物理锁与防滚轮/触控穿透守卫：
   · MutationObserver 自动监听任意打开中的弹窗/抽屉，打开时记录 window.scrollY 并以
     body position:fixed + top:-savedY 物理锁死背景文档，关闭时无闪烁恢复原位；
   · document 级 passive:false wheel / touchmove 拦截器阻止弹窗边界处滚轮/触控向背景穿透。 */
(function () {
  'use strict';
  if (window.__mheroModalScrollLock) return;
  window.__mheroModalScrollLock = true;

  var MODAL_SEL = [
    '.hc-modal-mask.is-open',
    '.hc-modal-backdrop.is-open',
    '.ant-modal.is-open',
    '.drawer-root.is-open',
    '.modal-root.is-open',
    '.mg-modal-backdrop.is-open',
    '.nr-modal-backdrop.is-open',
    '.mc-modal-backdrop:not([hidden])',
    '.nm-modal.is-open',
    '.nm-drawer.is-open',
    '.stc-detail-drawer.is-open'
  ].join(', ');

  var locked = false;
  var savedY = 0;
  var prevBody = null;
  var lastTouchY = 0;
  var lastTouchX = 0;

  function getOpenModals() {
    var nodes = document.querySelectorAll(MODAL_SEL);
    var open = [];
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      if (!el || el.hidden || el.getAttribute('aria-hidden') === 'true') continue;
      if (getComputedStyle(el).display === 'none') continue;
      open.push(el);
    }
    return open;
  }

  function syncLock() {
    var body = document.body;
    if (!body) return;
    var hasOpen = getOpenModals().length > 0;
    if (hasOpen && !locked) {
      savedY = window.scrollY || window.pageYOffset || document.documentElement.scrollTop || 0;
      prevBody = {
        position: body.style.position,
        top: body.style.top,
        left: body.style.left,
        right: body.style.right,
        width: body.style.width,
        overflow: body.style.overflow,
        paddingRight: body.style.paddingRight
      };
      var sbw = Math.max(0, window.innerWidth - document.documentElement.clientWidth);
      document.documentElement.classList.add('ds-modal-open');
      body.classList.add('ds-modal-open');
      body.style.position = 'fixed';
      body.style.top = (-savedY) + 'px';
      body.style.left = '0';
      body.style.right = '0';
      body.style.width = '100%';
      body.style.overflow = 'hidden';
      if (sbw > 0) body.style.paddingRight = sbw + 'px';
      locked = true;
    } else if (!hasOpen && locked) {
      document.documentElement.classList.remove('ds-modal-open');
      body.classList.remove('ds-modal-open');
      if (prevBody) {
        body.style.position = prevBody.position;
        body.style.top = prevBody.top;
        body.style.left = prevBody.left;
        body.style.right = prevBody.right;
        body.style.width = prevBody.width;
        body.style.overflow = prevBody.overflow;
        body.style.paddingRight = prevBody.paddingRight;
        prevBody = null;
      } else {
        body.style.position = '';
        body.style.top = '';
        body.style.left = '';
        body.style.right = '';
        body.style.width = '';
        body.style.overflow = '';
        body.style.paddingRight = '';
      }
      locked = false;
      try {
        window.scrollTo({ top: savedY, left: 0, behavior: 'instant' });
      } catch (_e) {
        window.scrollTo(0, savedY);
      }
    }
  }

  function findContainingModal(target, modals) {
    for (var i = modals.length - 1; i >= 0; i--) {
      if (modals[i].contains(target)) return modals[i];
    }
    return null;
  }

  function canScrollElement(el, deltaY, deltaX) {
    var st = getComputedStyle(el);
    if (deltaY !== 0) {
      var oy = st.overflowY;
      if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay') && el.scrollHeight > el.clientHeight + 1) {
        if (deltaY < 0 && el.scrollTop > 0) return true;
        if (deltaY > 0 && el.scrollTop + el.clientHeight < el.scrollHeight - 1) return true;
      }
    }
    if (deltaY === 0 && deltaX !== 0) {
      var ox = st.overflowX;
      if ((ox === 'auto' || ox === 'scroll' || ox === 'overlay') && el.scrollWidth > el.clientWidth + 1) {
        if (deltaX < 0 && el.scrollLeft > 0) return true;
        if (deltaX > 0 && el.scrollLeft + el.clientWidth < el.scrollWidth - 1) return true;
      }
    }
    return false;
  }

  function shouldAllowModalScroll(target, modal, deltaY, deltaX) {
    var cur = (target && target.nodeType === 1) ? target : (target && target.parentElement);
    while (cur && cur !== modal && cur !== document.body && cur !== document.documentElement) {
      if (canScrollElement(cur, deltaY, deltaX)) return true;
      cur = cur.parentElement;
    }
    return false;
  }

  document.addEventListener('wheel', function (e) {
    var modals = getOpenModals();
    if (!modals.length) return;
    if (!locked) syncLock();
    var modal = findContainingModal(e.target, modals);
    if (!modal || !shouldAllowModalScroll(e.target, modal, e.deltaY, e.deltaX)) {
      if (e.cancelable) e.preventDefault();
    }
  }, { passive: false });

  document.addEventListener('touchstart', function (e) {
    if (e.touches && e.touches.length === 1) {
      lastTouchY = e.touches[0].clientY;
      lastTouchX = e.touches[0].clientX;
    }
  }, { passive: true });

  document.addEventListener('touchmove', function (e) {
    var modals = getOpenModals();
    if (!modals.length) return;
    if (!locked) syncLock();
    if (!e.touches || e.touches.length !== 1) return;
    var dy = lastTouchY - e.touches[0].clientY;
    var dx = lastTouchX - e.touches[0].clientX;
    lastTouchY = e.touches[0].clientY;
    lastTouchX = e.touches[0].clientX;
    var modal = findContainingModal(e.target, modals);
    if (!modal || !shouldAllowModalScroll(e.target, modal, dy, dx)) {
      if (e.cancelable) e.preventDefault();
    }
  }, { passive: false });

  function startObserver() {
    syncLock();
    if (!window.MutationObserver) return;
    new MutationObserver(function () {
      syncLock();
    }).observe(document.documentElement, {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: ['class', 'hidden', 'style', 'aria-hidden']
    });
  }

  window.MheroModalLock = { sync: syncLock };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', startObserver);
  else startObserver();
})();
