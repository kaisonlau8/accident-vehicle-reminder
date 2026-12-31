/* feedback.js — BoardUI 统一交互反馈底座（固定浮层 Toast / Modal / Confirm / Button loading / Spin）。
 * 不占文档流、绝不挤压正文或引起滚动跳动，无第三方动效库。页面约定：
 * - <button data-loading-text="正在保存"> 所在表单提交后进入 loading，并弹出浮层 loading 提示
 * - <a data-nav data-loading-text="正在打开账号设置"> 同页跳转
 * - <a data-nav="blank" data-success-text="已在新标签页打开「…」" data-error-text="…"> 新标签
 * - 点击被禁用控件的包裹元素 [data-blocked-text] 时弹出错误提示
 * - .ant-alert-toast-auto / [data-ds-toast-auto] / #flash-ok / #flash-err 在加载后自动转为固定浮层提示（不占文档流）
 * - URL 参数 ?msg= / ?err= 自动弹出浮层提示，并用 history.replaceState 清理参数以免刷新重复弹出
 * 暴露：
 *   window.MheroFeedback = {
 *     toast(msg, type, opts)          // 同时向后兼容 toast(type, msg)
 *     modal({ title, content, type, okText, closable, onOk })
 *     confirm(optsOrMsg)              // 返回 Promise<boolean>
 *     notification(type, opts)
 *     flash(type, text)
 *     loading(el) / clear(el) / pageReady()
 *   }
 */
(function () {
  var ICONS = {
    success: "check-circle",
    error: "close-circle",
    warning: "exclamation-circle",
    info: "info-circle"
  };
  var TYPE_ALIASES = {
    success: "success",
    ok: "success",
    error: "error",
    err: "error",
    danger: "error",
    warning: "warning",
    warn: "warning",
    info: "info",
    loading: "loading"
  };

  function normalizeType(raw, fallback) {
    var k = String(raw || "").trim().toLowerCase();
    return TYPE_ALIASES[k] || fallback || "info";
  }

  function svgIcon(id, cls) {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", cls || "ai");
    svg.setAttribute("aria-hidden", "true");
    if (id === "loading") svg.setAttribute("viewBox", "0 0 1024 1024");
    var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#i-" + id);
    svg.appendChild(use);
    return svg;
  }

  function loadingSvg() {
    return svgIcon("loading", "ai anticon-spin");
  }

  function root() {
    var el = document.querySelector(".ant-message");
    if (!el) {
      el = document.createElement("div");
      el.className = "ant-message";
      el.setAttribute("aria-live", "polite");
      (document.body || document.documentElement).appendChild(el);
    }
    return el;
  }

  function showToast(type, text, opts) {
    text = String(text == null ? "" : text).trim();
    if (!text) return null;
    opts = opts || {};
    var normType = normalizeType(type, "info");
    var notice = document.createElement("div");
    notice.className = "ant-message-notice";
    notice.setAttribute("role", normType === "error" ? "alert" : "status");
    var content = document.createElement("div");
    content.className = "ant-message-notice-content";
    var row = document.createElement("div");
    row.className = "ant-message-custom-content ant-message-" + normType;
    if (normType === "loading") {
      var icon = document.createElement("span");
      icon.className = "ant-message-icon";
      icon.appendChild(loadingSvg());
      row.appendChild(icon);
    } else if (ICONS[normType]) {
      row.appendChild(svgIcon(ICONS[normType], "ai"));
    }
    var label = document.createElement("span");
    label.className = "ant-message-text";
    label.textContent = text;
    row.appendChild(label);
    content.appendChild(row);

    var timer = null;
    function close() {
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
      if (!notice.isConnected || notice.classList.contains("ant-message-notice-leave")) return;
      notice.classList.add("ant-message-notice-leave");
      setTimeout(function () { notice.remove(); }, 200);
    }

    if (normType !== "loading" && opts.closable !== false) {
      var closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "ant-message-close";
      closeBtn.setAttribute("aria-label", "关闭提示");
      closeBtn.appendChild(svgIcon("close", "ai"));
      closeBtn.addEventListener("click", close);
      content.appendChild(closeBtn);
    }

    notice.appendChild(content);
    root().appendChild(notice);

    var dur = typeof opts.duration === "number"
      ? opts.duration
      : (normType === "loading" ? 0 : (normType === "error" ? 5000 : 3500));
    if (dur > 0) timer = setTimeout(close, dur);
    return { close: close };
  }

  /* 同时支持 toast(msg, type, opts) 与旧签名 toast(type, msg, opts) */
  function toast(a, b, c) {
    if (typeof a === "object" && a !== null) {
      return showToast(a.type || "info", a.content || a.text || a.msg || "", a);
    }
    var aKey = String(a || "").trim().toLowerCase();
    if (TYPE_ALIASES[aKey] && typeof b === "string") {
      return showToast(aKey, b, typeof c === "object" ? c : undefined);
    }
    if (typeof b === "object" && b !== null) {
      return showToast(b.type || "info", a, b);
    }
    return showToast(b || "info", a, typeof c === "object" ? c : undefined);
  }

  function _openDialog(opts, isConfirm) {
    opts = typeof opts === "string" ? { content: opts } : (opts || {});
    var type = normalizeType(opts.type, isConfirm ? "warning" : "info");
    var defaultTitle = isConfirm
      ? "请确认操作"
      : (type === "success" ? "操作成功" : type === "error" ? "操作失败" : type === "warning" ? "提示" : "系统提示");
    var title = String(opts.title || defaultTitle);
    var bodyText = String(opts.content == null ? (opts.text || opts.message || "") : opts.content);
    var okText = String(opts.okText || (isConfirm ? "确认" : "知道了"));
    var cancelText = String(opts.cancelText || "取消");
    var closable = opts.closable !== false;
    var isDanger = Boolean(opts.danger || (isConfirm && type === "error"));

    var closeHandle = null;
    var promise = new Promise(function (resolve) {
      var backdrop = document.createElement("div");
      backdrop.className = "ds-fb-modal-backdrop";
      backdrop.style.zIndex = "1950";
      backdrop.setAttribute("role", "dialog");
      backdrop.setAttribute("aria-modal", "true");
      var titleId = "ds-fb-modal-t-" + Math.random().toString(36).slice(2, 8);
      backdrop.setAttribute("aria-labelledby", titleId);

      var box = document.createElement("div");
      box.className = "ds-fb-modal";

      var hd = document.createElement("div");
      hd.className = "ds-fb-modal-hd";
      var tw = document.createElement("div");
      tw.className = "ds-fb-modal-title-wrap";
      if (ICONS[type]) {
        var ico = document.createElement("span");
        ico.className = "ds-fb-modal-ico is-" + type;
        ico.appendChild(svgIcon(ICONS[type], "ai"));
        tw.appendChild(ico);
      }
      var h3 = document.createElement("h3");
      h3.id = titleId;
      h3.className = "ds-fb-modal-title";
      h3.textContent = title;
      tw.appendChild(h3);
      hd.appendChild(tw);

      var settled = false;
      function finish(val) {
        if (settled) return;
        settled = true;
        document.removeEventListener("keydown", onKey);
        backdrop.classList.remove("is-open");
        setTimeout(function () { backdrop.remove(); }, 180);
        if (val && typeof opts.onOk === "function") {
          try { opts.onOk(); } catch (_) { /* 回调异常不阻塞关闭 */ }
        }
        if (!val && typeof opts.onCancel === "function") {
          try { opts.onCancel(); } catch (_) { /* 回调异常不阻塞关闭 */ }
        }
        resolve(val);
      }
      closeHandle = function () { finish(false); };

      if (closable) {
        var xBtn = document.createElement("button");
        xBtn.type = "button";
        xBtn.className = "ds-close";
        xBtn.setAttribute("aria-label", "关闭");
        xBtn.appendChild(svgIcon("close", "ai"));
        xBtn.addEventListener("click", function () { finish(false); });
        hd.appendChild(xBtn);
      }

      var bd = document.createElement("div");
      bd.className = "ds-fb-modal-bd";
      bd.textContent = bodyText;

      var ft = document.createElement("div");
      ft.className = "ds-fb-modal-ft";
      if (isConfirm) {
        var cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "ant-btn";
        cancelBtn.textContent = cancelText;
        cancelBtn.addEventListener("click", function () { finish(false); });
        ft.appendChild(cancelBtn);
      }
      var okBtn = document.createElement("button");
      okBtn.type = "button";
      okBtn.className = "ant-btn " + (isDanger ? "ant-btn-primary ant-btn-dangerous" : "ant-btn-primary");
      okBtn.textContent = okText;
      okBtn.addEventListener("click", function () { finish(true); });
      ft.appendChild(okBtn);

      box.appendChild(hd);
      box.appendChild(bd);
      box.appendChild(ft);
      backdrop.appendChild(box);
      (document.body || document.documentElement).appendChild(backdrop);

      function onKey(e) {
        if (e.key === "Escape" && closable) finish(false);
      }
      document.addEventListener("keydown", onKey);
      if (closable) {
        backdrop.addEventListener("click", function (e) {
          if (e.target === backdrop) finish(false);
        });
      }
      requestAnimationFrame(function () {
        backdrop.classList.add("is-open");
        try { okBtn.focus({ preventScroll: true }); } catch (_) {}
      });
    });
    promise.close = function () { if (closeHandle) closeHandle(); };
    return promise;
  }

  function modal(opts) {
    return _openDialog(opts, false);
  }

  function confirm(opts) {
    return _openDialog(opts, true);
  }

  function setLoading(el) {
    if (!el || el.getAttribute("data-loading") === "1") return;
    el.setAttribute("data-loading", "1");
    el.setAttribute("aria-busy", "true");
    el.classList.add("ant-btn-loading");
    Array.prototype.forEach.call(el.children, function (ch) {
      if (ch.classList && ch.classList.contains("ai")) ch.setAttribute("data-fb-hidden", "1");
    });
    var icon = document.createElement("span");
    icon.className = "ant-btn-loading-icon";
    icon.setAttribute("aria-hidden", "true");
    icon.appendChild(loadingSvg());
    el.insertBefore(icon, el.firstChild);
    setTimeout(function () {
      if (el.getAttribute("data-loading") !== "1") return;
      el.classList.add("is-locked");
      if (el.tagName === "BUTTON" && !el.disabled) {
        el.disabled = true;
        el.setAttribute("data-fb-dis", "1");
      }
    }, 0);
  }

  function clearLoading(el) {
    if (!el) return;
    el.classList.remove("ant-btn-loading", "is-locked");
    el.removeAttribute("data-loading");
    el.removeAttribute("aria-busy");
    var icon = el.querySelector(":scope > .ant-btn-loading-icon");
    if (icon) icon.remove();
    Array.prototype.forEach.call(el.querySelectorAll("[data-fb-hidden]"), function (n) {
      n.removeAttribute("data-fb-hidden");
    });
    if (el.getAttribute("data-fb-dis") === "1") {
      el.disabled = false;
      el.removeAttribute("data-fb-dis");
    }
  }

  function blocked(el) {
    return el.hasAttribute("disabled") || el.getAttribute("aria-disabled") === "true";
  }

  // 兼容控制台的显式反馈接口，避免同步资源后打断页面初始化。
  function createSpin(size) {
    var spin = document.createElement('span');
    spin.className = 'ant-spin ant-spin-spinning' + (size ? ' ant-spin-' + size : '');
    spin.setAttribute('role', 'status');
    spin.setAttribute('aria-label', '加载中');
    var dot = document.createElement('span');
    dot.className = 'ant-spin-dot ant-spin-dot-spin';
    for (var i = 0; i < 4; i++) {
      var item = document.createElement('i');
      item.className = 'ant-spin-dot-item';
      dot.appendChild(item);
    }
    spin.appendChild(dot);
    return spin;
  }

  function setNestedSpin(host, on) {
    if (!host) return;
    host.classList.toggle('is-spinning', !!on);
    host.setAttribute('aria-busy', on ? 'true' : 'false');
    var spin = host.querySelector(':scope > .ant-spin');
    if (on && !spin) host.insertBefore(createSpin(), host.firstChild);
    if (!on && spin) spin.remove();
  }

  function mount(scope) {
    (scope || document).querySelectorAll('[data-af-placeholder-spin]').forEach(function (el) {
      if (el.getAttribute('data-af-spin-done') !== '1' && !el.querySelector('.ant-spin')) {
        el.insertBefore(createSpin(el.getAttribute('data-af-placeholder-spin') || 'sm'), el.firstChild);
      }
    });
    (scope || document).querySelectorAll('.ant-spin-nested-loading.is-spinning').forEach(function (el) {
      setNestedSpin(el, true);
    });
  }

  function notification(type, opts) {
    opts = opts || {};
    var normType = normalizeType(type, "info");
    var holder = document.querySelector('.ant-notification');
    if (!holder) {
      holder = document.createElement('div');
      holder.className = 'ant-notification';
      (document.body || document.documentElement).appendChild(holder);
    }
    var notice = document.createElement('div');
    notice.className = 'ant-notification-notice ant-notification-notice-' + normType;
    notice.setAttribute('role', normType === 'error' ? 'alert' : 'status');
    ['message', 'description'].forEach(function (part) {
      var text = document.createElement('div');
      text.className = 'ant-notification-notice-' + part;
      text.textContent = (part === 'message' ? opts.title : opts.description) || '';
      notice.appendChild(text);
    });
    var close = document.createElement('button');
    close.type = 'button';
    close.className = 'ant-notification-notice-close ds-close';
    close.setAttribute('aria-label', '关闭');
    close.appendChild(svgIcon('close', 'ai'));
    function removeNotice() {
      if (!notice.isConnected || notice.classList.contains('ant-notification-notice-leave')) return;
      notice.classList.add('ant-notification-notice-leave');
      setTimeout(function () { notice.remove(); }, 200);
    }
    close.addEventListener('click', removeNotice);
    notice.appendChild(close);
    holder.appendChild(notice);
    if (opts.duration !== 0) setTimeout(removeNotice, opts.duration || 4500);
    return { close: removeNotice };
  }

  function flash(type, text) {
    try { sessionStorage.setItem('ant-feedback-flash', JSON.stringify({ type: type, text: text })); }
    catch (_) { /* 隐私模式不影响后续操作 */ }
  }

  function inferAlertType(el) {
    var explicit = el.getAttribute("data-type") || el.getAttribute("data-ds-toast-type");
    if (explicit) return normalizeType(explicit, "info");
    var cls = String(el.className || "");
    var id = String(el.id || "");
    if (id === "flash-err" || /error|err|danger/.test(cls)) return "error";
    if (/warning|warn/.test(cls)) return "warning";
    if (/info/.test(cls)) return "info";
    return "success";
  }

  function consumeAutoAlerts() {
    var shown = Object.create(null);
    var nodes = document.querySelectorAll(
      ".ant-alert-toast-auto, [data-ds-toast-auto], #flash-ok:not([data-keep-inline]), #flash-err:not([data-keep-inline])"
    );
    nodes.forEach(function (el) {
      if (el.getAttribute("data-ds-toast-consumed") === "1") return;
      el.setAttribute("data-ds-toast-consumed", "1");
      el.style.display = "none";
      var body = el.querySelector(".ant-alert-content") || el;
      var text = String(body.textContent || "").trim();
      if (!text) return;
      var type = inferAlertType(el);
      shown[text] = 1;
      if (el.getAttribute("data-ds-feedback") === "modal") {
        modal({
          title: el.getAttribute("data-ds-title") || undefined,
          content: text,
          type: type
        });
      } else {
        showToast(type, text);
      }
    });

    try {
      var params = new URLSearchParams(window.location.search || "");
      var hasMsg = params.has("msg");
      var hasErr = params.has("err");
      if (hasMsg || hasErr) {
        var msgText = hasMsg ? String(params.get("msg") || "").trim() : "";
        var errText = hasErr ? String(params.get("err") || "").trim() : "";
        if (msgText && !shown[msgText]) {
          showToast("success", msgText);
          shown[msgText] = 1;
        }
        if (errText && !shown[errText]) {
          showToast("error", errText);
          shown[errText] = 1;
        }
        params.delete("msg");
        params.delete("err");
        var qs = params.toString();
        var cleanUrl = window.location.pathname + (qs ? "?" + qs : "") + (window.location.hash || "");
        if (window.history && typeof window.history.replaceState === "function") {
          window.history.replaceState(window.history.state, "", cleanUrl);
        }
      }
    } catch (_) { /* 兼容非标准 URL 环境 */ }
  }

  document.addEventListener("submit", function (e) {
    if (e.defaultPrevented) return;
    var form = e.target;
    if (!form || form.nodeName !== "FORM" || form.hasAttribute("data-feedback-off")) return;
    var btn = e.submitter && e.submitter.tagName === "BUTTON" ? e.submitter : form.querySelector('button[type="submit"], button:not([type])');
    if (!btn) return;
    if (btn.getAttribute("data-loading") === "1") {
      e.preventDefault();
      return;
    }
    setLoading(btn);
    showToast("loading", btn.getAttribute("data-loading-text") || "正在提交");
  }, false);

  document.addEventListener("click", function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var wrap = e.target.closest && e.target.closest("[data-blocked-text]");
    var nav = e.target.closest && e.target.closest("[data-nav]");
    if (wrap && (!nav || !wrap.contains(nav) || (nav && blocked(nav) && !nav.contains(e.target)))) {
      var ctrl = wrap.querySelector("[data-nav]");
      if (ctrl && blocked(ctrl)) {
        e.preventDefault();
        showToast("error", wrap.getAttribute("data-blocked-text") || ctrl.getAttribute("data-error-text") || "暂时无法打开");
        return;
      }
    }
    if (!nav) return;
    if (nav.getAttribute("data-loading") === "1") {
      e.preventDefault();
      return;
    }
    if (blocked(nav)) {
      e.preventDefault();
      showToast("error", nav.getAttribute("data-error-text") || "暂时无法打开");
      return;
    }
    setLoading(nav);
    if (nav.getAttribute("data-nav") === "blank") {
      var ok = nav.getAttribute("data-success-text");
      if (ok) showToast("success", ok);
      setTimeout(function () { clearLoading(nav); }, 700);
    } else {
      var pending = nav.getAttribute("data-loading-text");
      if (pending) showToast("loading", pending);
    }
  });

  function pageReady() {
    document.documentElement.classList.remove("ant-booting");
    var spin = document.getElementById("ant-page-spin");
    if (spin) {
      spin.setAttribute("aria-busy", "false");
      spin.setAttribute("aria-hidden", "true");
    }
  }
  function bootPage() {
    pageReady();
    mount(document);
    consumeAutoAlerts();
    try {
      var pending = sessionStorage.getItem('ant-feedback-flash');
      sessionStorage.removeItem('ant-feedback-flash');
      if (pending) {
        pending = JSON.parse(pending);
        showToast(pending.type || 'success', pending.text);
      }
    } catch (_) { /* 忽略损坏的跨页提示 */ }
    document.querySelectorAll('[data-af-toast]').forEach(function (el) {
      var type = el.getAttribute('data-af-toast') || 'info';
      var text = el.getAttribute('data-af-toast-text');
      if (el.getAttribute('data-af-toast-mode') === 'notification') {
        notification(type, { title: el.getAttribute('data-af-toast-title'), description: text });
      } else if (text) showToast(type, text);
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bootPage);
  else bootPage();

  window.AntFeedback = window.AntFeedback || {
    mount: mount,
    createSpin: createSpin,
    setNestedSpin: setNestedSpin,
    setButtonLoading: function (el, on) { if (on) setLoading(el); else clearLoading(el); },
    flash: flash,
    notification: {
      success: function (opts) { return notification('success', opts); },
      error: function (opts) { return notification('error', opts); },
      info: function (opts) { return notification('info', opts); },
      warning: function (opts) { return notification('warning', opts); }
    },
    message: {
      success: function (t, _ms, _k) { return showToast("success", t); },
      error: function (t, _ms, _k) { return showToast("error", t); },
      info: function (t, _ms, _k) { return showToast("info", t); },
      warning: function (t, _ms, _k) { return showToast("warning", t); },
      loading: function (t) { return showToast("loading", t); },
      close: function () {}
    },
    button: { loading: function (el, on) { if (on) setLoading(el); else clearLoading(el); } },
    pageReady: pageReady
  };
  window.MheroFeedback = {
    toast: toast,
    modal: modal,
    confirm: confirm,
    notification: notification,
    flash: flash,
    loading: setLoading,
    clear: clearLoading,
    pageReady: pageReady
  };
})();
