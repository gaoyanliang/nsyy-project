/* 康复系统统一自定义弹框：替代浏览器 confirm / alert / prompt。
   随 <head> 注入，供所有康复页面使用；不依赖业务页面的 $ 或 CSS 变量（均带兜底）。
   提供：
     window.uiConfirm(msg, opts) -> Promise<boolean>   自定义确认（取消 / 确定）
     window.uiAlert(msg, opts)   -> Promise<void>      自定义提示（仅“知道了”）
     window.uiPrompt(msg, opts)  -> Promise<string|null> 自定义输入（取消返回 null）
   opts: { title, okText, cancelText, danger, inputType, placeholder, value }
   —— 永远不用浏览器原生弹框。
*/
(function () {
  'use strict';
  var CSS_ID = 'rd-dialog-css';

  function ensureCss() {
    if (document.getElementById(CSS_ID)) return;
    var s = document.createElement('style');
    s.id = CSS_ID;
    s.textContent = [
      '.rd-mask{position:fixed;inset:0;z-index:10000;background:rgba(15,23,42,.42);display:flex;align-items:center;justify-content:center;padding:16px;animation:rd-fade .14s ease-out}',
      '@keyframes rd-fade{from{opacity:0}to{opacity:1}}',
      '.rd-box{width:min(420px,94vw);max-height:86vh;overflow:auto;background:var(--card-bg,#fff);color:var(--text,var(--ink,#1f2937));border-radius:10px;box-shadow:0 12px 40px rgba(0,0,0,.22);padding:20px 22px 16px;box-sizing:border-box}',
      '.rd-title{font-size:15px;font-weight:600;margin-bottom:10px}',
      '.rd-body{font-size:13px;line-height:1.6;color:var(--muted,#6b7280);white-space:pre-wrap;word-break:break-word}',
      '.rd-input{width:100%;margin-top:12px;padding:8px 10px;border:1px solid #dcdfe6;border-radius:6px;font-size:13px;background:var(--card-bg,#fff);color:inherit;box-sizing:border-box;outline:none}',
      '.rd-input:focus{border-color:#1890ff}',
      '.rd-foot{display:flex;gap:8px;justify-content:flex-end;margin-top:18px}',
      '.rd-btn{min-width:64px;height:32px;padding:0 14px;border:1px solid #dcdfe6;border-radius:6px;background:var(--card-bg,#fff);color:inherit;font-size:13px;cursor:pointer}',
      '.rd-btn:hover{border-color:#1890ff;color:#1890ff}',
      '.rd-btn.rd-primary{background:#1890ff;border-color:#1890ff;color:#fff}',
      '.rd-btn.rd-primary:hover{background:#0d84e8;color:#fff}',
      '.rd-btn.rd-danger{background:#e5463f;border-color:#e5463f;color:#fff}',
      '.rd-btn.rd-danger:hover{background:#cf3a34;color:#fff}',
      '@media(prefers-reduced-motion:reduce){.rd-mask{animation:none}}',
      '@media(max-width:640px){.rd-box{padding:16px}}'
    ].join('');
    document.head.appendChild(s);
  }

  var stack = [];  // 后进先出，ESC / Enter 只作用于最上层

  function open(cfg) {
    ensureCss();
    return new Promise(function (resolve) {
      var mask = document.createElement('div');
      mask.className = 'rd-mask';
      var box = document.createElement('div');
      box.className = 'rd-box';
      box.setAttribute('role', 'dialog');
      box.setAttribute('aria-modal', 'true');

      var title = document.createElement('div');
      title.className = 'rd-title';
      title.textContent = cfg.title || '提示';
      var body = document.createElement('div');
      body.className = 'rd-body';
      body.textContent = cfg.message || '';
      box.appendChild(title);
      box.appendChild(body);

      var input = null;
      if (cfg.input) {
        input = document.createElement('input');
        input.className = 'rd-input';
        input.type = cfg.inputType || 'text';
        input.placeholder = cfg.placeholder || '';
        input.value = cfg.value || '';
        box.appendChild(input);
      }

      var foot = document.createElement('div');
      foot.className = 'rd-foot';
      var cancel = null;
      if (!cfg.alertOnly) {
        cancel = document.createElement('button');
        cancel.className = 'rd-btn';
        cancel.type = 'button';
        cancel.textContent = cfg.cancelText || '取消';
        foot.appendChild(cancel);
      }
      var ok = document.createElement('button');
      ok.className = 'rd-btn ' + (cfg.danger ? 'rd-danger' : 'rd-primary');
      ok.type = 'button';
      ok.textContent = cfg.okText || '确定';
      foot.appendChild(ok);
      box.appendChild(foot);
      mask.appendChild(box);
      document.body.appendChild(mask);

      var settled = false;
      var prevFocus = document.activeElement;
      var entry = {};

      function close(val) {
        if (settled) return;
        settled = true;
        var i = stack.indexOf(entry);
        if (i >= 0) stack.splice(i, 1);
        mask.remove();
        document.removeEventListener('keydown', onKey);
        if (prevFocus && prevFocus.focus) { try { prevFocus.focus(); } catch (e) { /* noop */ } }
        resolve(val);
      }

      entry.close = close;
      stack.push(entry);

      ok.addEventListener('click', function () {
        close(input ? input.value : true);
      });
      if (cancel) {
        cancel.addEventListener('click', function () {
          close(input ? null : false);
        });
      }
      mask.addEventListener('mousedown', function (e) {
        if (e.target === mask) {
          close(input ? null : (cfg.alertOnly ? undefined : false));
        }
      });

      function onKey(e) {
        if (stack[stack.length - 1] !== entry) return;
        if (e.key === 'Escape') {
          e.preventDefault();
          close(input ? null : (cfg.alertOnly ? undefined : false));
        } else if (e.key === 'Enter' && !e.shiftKey) {
          e.preventDefault();
          close(input ? input.value : true);
        }
      }
      document.addEventListener('keydown', onKey);

      setTimeout(function () {
        if (input) { input.focus(); if (input.select) input.select(); }
        else ok.focus();
      }, 0);
    });
  }

  window.uiConfirm = function (msg, opts) {
    opts = opts || {};
    return open({
      message: String(msg == null ? '' : msg),
      title: opts.title || '请确认',
      okText: opts.okText || '确定',
      cancelText: opts.cancelText || '取消',
      danger: !!opts.danger,
      alertOnly: false
    });
  };

  window.uiAlert = function (msg, opts) {
    opts = opts || {};
    return open({
      message: String(msg == null ? '' : msg),
      title: opts.title || '提示',
      okText: opts.okText || '知道了',
      alertOnly: true
    });
  };

  window.uiPrompt = function (msg, opts) {
    opts = opts || {};
    return open({
      message: String(msg == null ? '' : msg),
      title: opts.title || '请输入',
      okText: opts.okText || '确定',
      cancelText: opts.cancelText || '取消',
      input: true,
      inputType: opts.inputType || 'text',
      placeholder: opts.placeholder || '',
      value: opts.value || '',
      alertOnly: false
    });
  };
})();
