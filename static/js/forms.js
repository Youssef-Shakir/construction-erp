/*
 * Small form helpers, no libraries:
 *  - input[data-money]       thousand separators while typing (1,500,000);
 *                            the server strips them (core.forms.MoneyField)
 *  - select[data-searchable] a search box above the select that filters its
 *                            options (keeps <optgroup>s, e.g. "most used")
 *  - select[data-paid-from]  shows the advance picker only for "employee advance"
 */
(function () {
  'use strict';

  var ARABIC = '٠١٢٣٤٥٦٧٨٩';

  function toLatin(text) {
    return text.replace(/[٠-٩]/g, function (d) { return String(ARABIC.indexOf(d)); })
               .replace(/[٫]/g, '.').replace(/[٬،]/g, ',');
  }

  // "1234567.5" -> "1,234,567.5" (keeps what the user typed after the point)
  function group(raw) {
    var clean = toLatin(raw).replace(/[^\d.]/g, '');
    var firstDot = clean.indexOf('.');
    if (firstDot !== -1) {
      clean = clean.slice(0, firstDot + 1) + clean.slice(firstDot + 1).replace(/\./g, '');
    }
    var parts = clean.split('.');
    var intPart = parts[0].replace(/^0+(?=\d)/, '');
    var grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
    return parts.length > 1 ? grouped + '.' + parts[1].slice(0, 2) : grouped;
  }

  function formatMoneyInput(input) {
    var before = input.value;
    var caret = input.selectionStart == null ? before.length : input.selectionStart;
    // digits/points left of the caret stay left of it after regrouping
    var significant = toLatin(before.slice(0, caret)).replace(/[^\d.]/g, '').length;
    var after = group(before);
    if (after === before) return;
    input.value = after;
    var pos = 0, seen = 0;
    while (pos < after.length && seen < significant) {
      if (/[\d.]/.test(after.charAt(pos))) seen++;
      pos++;
    }
    try { input.setSelectionRange(pos, pos); } catch (e) { /* not focused */ }
  }

  function initMoney(root) {
    root.querySelectorAll('input[data-money]').forEach(function (input) {
      if (input.dataset.moneyReady) return;
      input.dataset.moneyReady = '1';
      if (input.value) input.value = group(input.value);
      input.addEventListener('input', function () { formatMoneyInput(input); });
    });
  }

  // ---------------------------------------------------------------- search
  function snapshot(select) {
    function opt(o) { return { value: o.value, text: o.textContent }; }
    var items = [];
    Array.prototype.forEach.call(select.children, function (node) {
      if (node.tagName === 'OPTGROUP') {
        items.push({ group: node.label, options: Array.prototype.map.call(node.children, opt) });
      } else {
        items.push(opt(node));
      }
    });
    return items;
  }

  function normalize(text) {
    return toLatin(text || '').toLowerCase()
      .replace(/[أإآ]/g, 'ا').replace(/ة/g, 'ه').replace(/ى/g, 'ي').replace(/\s+/g, ' ').trim();
  }

  function rebuild(select, items, query) {
    var current = select.value;
    var q = normalize(query);
    var matches = [];
    select.innerHTML = '';
    function add(parent, o) {
      var el = document.createElement('option');
      el.value = o.value;
      el.textContent = o.text;
      if (o.value === current) el.selected = true;
      parent.appendChild(el);
    }
    items.forEach(function (item) {
      if (item.group !== undefined) {
        var hits = item.options.filter(function (o) { return !q || normalize(o.text).indexOf(q) !== -1; });
        if (!hits.length) return;
        var g = document.createElement('optgroup');
        g.label = item.group;
        hits.forEach(function (o) {
          add(g, o);
          if (matches.indexOf(o.value) === -1) matches.push(o.value);
        });
        select.appendChild(g);
      } else if (!item.value || !q || normalize(item.text).indexOf(q) !== -1) {
        add(select, item);
        if (item.value) matches.push(item.value);
      }
    });
    // exactly one match for what was typed: pick it
    if (q && matches.length === 1 && select.value !== matches[0]) {
      select.value = matches[0];
      select.dispatchEvent(new Event('change', { bubbles: true }));
    }
    return matches.length;
  }

  function initSearchable(root) {
    root.querySelectorAll('select[data-searchable]').forEach(function (select) {
      if (select.dataset.searchReady) return;
      select.dataset.searchReady = '1';
      var items = snapshot(select);
      var box = document.createElement('input');
      box.type = 'search';
      box.className = 'form-input select-search';
      box.placeholder = 'ابحث بالاسم أو الرمز...';
      box.setAttribute('aria-label', 'بحث');
      box.autocomplete = 'off';
      select.parentNode.insertBefore(box, select);
      var hint = document.createElement('p');
      hint.className = 'select-search-hint';
      hint.hidden = true;
      select.parentNode.insertBefore(hint, select.nextSibling);
      box.addEventListener('focus', function () { items = snapshot(select); }, { once: true });
      box.addEventListener('input', function () {
        var n = rebuild(select, items, box.value);
        hint.hidden = !box.value;
        hint.textContent = n ? (n + ' نتيجة') : 'لا توجد نتائج';
      });
      box.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') {       // don't submit the form from the search box
          e.preventDefault();
          select.focus();
        }
      });
    });
  }

  // ---------------------------------------------------------- paid from
  function initPaidFrom(root) {
    root.querySelectorAll('select[data-paid-from]').forEach(function (select) {
      if (select.dataset.paidReady) return;
      select.dataset.paidReady = '1';
      var form = select.closest('form');
      var advance = form && form.querySelector('[data-advance-group]');
      if (!advance) return;
      function sync() { advance.hidden = select.value !== 'advance'; }
      select.addEventListener('change', sync);
      sync();
    });
  }

  function init(root) {
    initMoney(root);
    initSearchable(root);
    initPaidFrom(root);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { init(document); });
  } else {
    init(document);
  }
  document.addEventListener('htmx:afterSwap', function (e) { init(e.target); });
  // Error responses that carry a message for the user (X-Swap-Error: 1),
  // e.g. a failed attachment upload: show them instead of dropping them.
  document.addEventListener('htmx:beforeSwap', function (e) {
    var xhr = e.detail.xhr;
    if (xhr && xhr.status >= 400 && xhr.getResponseHeader('X-Swap-Error')) {
      e.detail.shouldSwap = true;
      e.detail.isError = false;
    }
  });
  // The mouse wheel must never change a number: scrolling the page over a
  // focused <input type=number> used to step its value (amounts, percents).
  document.addEventListener('wheel', function (e) {
    var el = document.activeElement;
    if (el && el.type === 'number' && el === e.target) el.blur();
  }, { passive: true });
  // Arrow keys likewise step number inputs; amounts are typed, not nudged.
  document.addEventListener('keydown', function (e) {
    var el = e.target;
    if (el && el.type === 'number' && (e.key === 'ArrowUp' || e.key === 'ArrowDown')) e.preventDefault();
  });

  window.ERPForms = { init: init, group: group };
})();
