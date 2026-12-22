/* 康复系统统一分页工具（自包含，无依赖）。
 * 网页每页 15 条，手机（<=640px）每页 10 条；支持上一页/下一页/页码/跳页。
 *
 * 用法：
 *   const pager = RehabPager.create({
 *     mount: 'rows-body',          // <tbody> 或容器 id / 元素
 *     pager: 'rows-pager',         // 翻页控件容器 id / 元素
 *     rows: [...],                 // 数据数组
 *     render: (row, idx) => '<tr>...</tr>',  // 单行 HTML
 *     empty: '<tr><td colspan="6">无数据</td></tr>',
 *     size: 15,                    // 可选：默认响应式（手机10/网页15）
 *     compact: false               // 可选：紧凑模式（只显示上一页/下一页+页码）
 *   });
 *   pager.setRows(newRows);        // 数据变化后重设，回到第 1 页
 *   pager.go(n);                   // 跳到第 n 页
 *
 * 纯前端分页：不请求接口、不改数据；多 worker/嵌入 iframe 安全（无模块级可变状态）。
 */
(function (global) {
  'use strict';

  function defaultSize() {
    var w = global.innerWidth || document.documentElement.clientWidth || 1024;
    return w <= 640 ? 10 : 15;
  }

  function el(target) {
    if (!target) return null;
    return typeof target === 'string' ? document.getElementById(target) : target;
  }

  function clamp(n, lo, hi) {
    n = Number(n);
    if (!isFinite(n)) return lo;
    return Math.min(hi, Math.max(lo, Math.floor(n)));
  }

  function create(opts) {
    opts = opts || {};
    var mount = el(opts.mount);
    var pagerBox = el(opts.pager);
    var render = typeof opts.render === 'function' ? opts.render : function () { return ''; };
    var rows = Array.isArray(opts.rows) ? opts.rows : [];
    var size = Math.max(1, Number(opts.size) || defaultSize());
    var compact = !!opts.compact;
    var emptyHtml = opts.empty || '';
    var page = 1;

    function totalPages() {
      return Math.max(1, Math.ceil(rows.length / size));
    }

    function drawRows() {
      if (!mount) return;
      var pages = totalPages();
      if (page > pages) page = pages;
      var start = (page - 1) * size;
      var sliced = rows.slice(start, start + size);
      mount.innerHTML = sliced.length
        ? sliced.map(function (r, i) { return render(r, start + i); }).join('')
        : emptyHtml;
    }

    function pageButton(label, target, disabled, current) {
      var cls = 'rp-btn' + (current ? ' rp-cur' : '');
      return '<button type="button" class="' + cls + '" data-rp-page="' + target + '"' +
        (disabled ? ' disabled' : '') + '>' + label + '</button>';
    }

    function pageNumbers(pages) {
      // 最多显示 7 个页码，前后各 2 + 首页 + 末页 + 当前，省略用 …
      if (pages <= 7) {
        var out = [];
        for (var i = 1; i <= pages; i++) out.push(i);
        return out;
      }
      var set = {};
      [1, pages, page - 2, page - 1, page, page + 1, page + 2].forEach(function (n) {
        if (n >= 1 && n <= pages) set[n] = true;
      });
      var nums = Object.keys(set).map(Number).sort(function (a, b) { return a - b; });
      var result = [];
      nums.forEach(function (n, i) {
        if (i > 0 && n - nums[i - 1] > 1) result.push('…');
        result.push(n);
      });
      return result;
    }

    function drawPager() {
      if (!pagerBox) return;
      var pages = totalPages();
      if (pages <= 1) { pagerBox.innerHTML = ''; return; }
      var html = pageButton('上一页', page - 1, page <= 1, false);
      pageNumbers(pages).forEach(function (n) {
        if (n === '…') { html += '<span class="rp-gap">…</span>'; return; }
        html += pageButton(String(n), n, false, n === page);
      });
      html += pageButton('下一页', page + 1, page >= pages, false);
      html += '<span class="rp-info">第 ' + page + ' / ' + pages + ' 页 · 共 ' + rows.length + ' 条</span>';
      if (!compact) {
        html += '<span class="rp-jump">跳至 <input type="number" class="rp-input" min="1" max="' +
          pages + '" value="' + page + '"> 页 <button type="button" class="rp-btn rp-go">确定</button></span>';
      }
      pagerBox.innerHTML = html;
    }

    function draw() { drawRows(); drawPager(); }

    function bind() {
      if (!pagerBox || pagerBox._rpBound) return;
      pagerBox._rpBound = true;
      pagerBox.addEventListener('click', function (e) {
        var t = e.target;
        var btn = t.closest ? t.closest('[data-rp-page]') : null;
        if (btn && !btn.disabled) { go(Number(btn.getAttribute('data-rp-page'))); return; }
        if (t.classList && t.classList.contains('rp-go')) {
          var input = pagerBox.querySelector('.rp-input');
          if (input) go(input.value);
        }
      });
      pagerBox.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' && e.target.classList && e.target.classList.contains('rp-input')) {
          go(e.target.value);
        }
      });
    }

    function go(n) {
      var pages = totalPages();
      page = clamp(n, 1, pages);
      draw();
    }

    function setRows(newRows) {
      rows = Array.isArray(newRows) ? newRows : [];
      page = 1;
      draw();
    }

    function setSize(newSize) {
      size = Math.max(1, Number(newSize) || defaultSize());
      page = 1;
      draw();
    }

    bind();
    draw();
    return { go: go, setRows: setRows, setSize: setSize, getPage: function () { return page; },
      getPages: totalPages, getSize: function () { return size; } };
  }

  // 服务端分页控件：数据靠接口按页返回（不能前端切页）时使用。
  // 与 create() 共用 rp-* 样式，提供每页数量选择、上一页/下一页、页码、跳页、总数。
  // opts: { mount, page, pages, total, size, onPage(n), onSize(n) }
  function serverPager(opts) {
    opts = opts || {};
    var mount = el(opts.mount);
    if (!mount) return null;
    function pageButton(label, target, disabled, current) {
      var cls = 'rp-btn' + (current ? ' rp-cur' : '');
      return '<button type="button" class="' + cls + '" data-rp-page="' + target + '"' +
        (disabled ? ' disabled' : '') + '>' + label + '</button>';
    }
    function pageNumbers(pages) {
      if (pages <= 7) { var out = []; for (var i = 1; i <= pages; i++) out.push(i); return out; }
      var set = {};
      [1, pages, page - 2, page - 1, page, page + 1, page + 2].forEach(function (n) {
        if (n >= 1 && n <= pages) set[n] = true;
      });
      var nums = Object.keys(set).map(Number).sort(function (a, b) { return a - b; });
      var list = [];
      nums.forEach(function (n, i) {
        if (i > 0 && n - nums[i - 1] > 1) list.push('…');
        list.push(n);
      });
      return list;
    }
    var page = Math.max(1, Number(opts.page) || 1);
    var pages = Math.max(1, Number(opts.pages) || 1);
    var total = Math.max(0, Number(opts.total) || 0);
    var size = Math.max(1, Number(opts.size) || defaultSize());
    var sizes = [10, 15, 20, 30, 50];
    if (sizes.indexOf(size) < 0) sizes.push(size), sizes.sort(function (a, b) { return a - b; });

    function drawPager() {
      var optsHtml = sizes.map(function (n) {
        return '<option value="' + n + '"' + (n === size ? ' selected' : '') + '>' + n + ' 条/页</option>';
      }).join('');
      var nums = pageNumbers(pages);
      var mid = nums.map(function (n) {
        if (n === '…') return '<span class="rp-gap">…</span>';
        return pageButton(String(n), n, false, n === page);
      }).join('');
      mount.innerHTML =
        '<span class="rp-info">共 ' + total + ' 条</span>' +
        '<select class="rp-size" data-rps-size>' + optsHtml + '</select>' +
        pageButton('‹', page - 1, page <= 1, false) + mid +
        pageButton('›', page + 1, page >= pages, false) +
        '<span class="rp-jump">跳至 <input class="rp-input" type="number" min="1" max="' + pages +
        '" data-rps-jump value="' + page + '"> 页</span>';
    }

    mount.addEventListener('change', function (e) {
      if (e.target && e.target.matches('[data-rps-size]')) {
        size = Math.max(1, Number(e.target.value) || defaultSize());
        if (typeof opts.onSize === 'function') opts.onSize(size);
      }
    });
    mount.addEventListener('click', function (e) {
      var b = e.target && e.target.closest('[data-rp-page]');
      if (!b || b.disabled) return;
      var n = clamp(b.getAttribute('data-rp-page'), 1, pages);
      if (typeof opts.onPage === 'function') opts.onPage(n);
    });
    mount.addEventListener('keydown', function (e) {
      if (e.key !== 'Enter' || !e.target.matches('[data-rps-jump]')) return;
      e.preventDefault();
      var n = clamp(e.target.value, 1, pages);
      if (typeof opts.onPage === 'function') opts.onPage(n);
    });

    drawPager();
    return {
      update: function (o) {
        o = o || {};
        if (o.page != null) page = Math.max(1, Number(o.page) || 1);
        if (o.pages != null) pages = Math.max(1, Number(o.pages) || 1);
        if (o.total != null) total = Math.max(0, Number(o.total) || 0);
        if (o.size != null) size = Math.max(1, Number(o.size) || defaultSize());
        drawPager();
      }
    };
  }

  global.RehabPager = { create: create, defaultSize: defaultSize, serverPager: serverPager };
})(window);
