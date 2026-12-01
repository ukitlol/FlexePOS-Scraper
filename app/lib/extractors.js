/*
 * extractors.js
 * ---------------------------------------------------------------------------
 * Runs INSIDE the Flexepos report page (via Playwright page.evaluate).
 * All extraction is header-anchored so it survives the deeply nested JSF
 * layout tables. Public helpers are exposed on window.__flx.
 * ---------------------------------------------------------------------------
 */
(function () {
  function txt(el) {
    return (el.textContent || '').replace(/\s+/g, ' ').trim();
  }
  function directCells(tr) {
    return Array.from(tr.children)
      .filter(function (c) { return c.tagName === 'TD' || c.tagName === 'TH'; })
      .map(txt);
  }
  // A header cell's own label, without the pop-up help Flexepos puts inside
  // some headings (span.rich-tool-tip, added ~10/25/2026 to "3rd Party
  // Surcharge" and the Tax columns).
  function label(cell) {
    var k = cell.cloneNode(true);
    Array.from(k.querySelectorAll('.rich-tool-tip, script, style'))
      .forEach(function (e) { e.parentNode.removeChild(e); });
    return txt(k).replace(/\s*\*$/, '');   // "3rd Party Surcharge *" marks a pop-up
  }
  function headerLabels(tr) {
    return Array.from(tr.children)
      .filter(function (c) { return c.tagName === 'TD' || c.tagName === 'TH'; })
      .map(label);
  }
  // Old name -> the names Flexepos has since used for the same column.
  var ALIASES = { 'Surcharge Sales': ['3rd Party Surcharge'] };
  function spellings(h) { return [h].concat(ALIASES[h] || []); }
  // Find the header <tr> for `headers` (after `anchorEl`, if given). Columns
  // are matched BY LABEL, so Flexepos adding, moving or renaming (see
  // ALIASES) a column no longer hides the whole section - it used to need an
  // exact match, and from 10/26/2026 the Total and Tax sections came back
  // empty because of one renamed/added column. A header starting with '?' is
  // optional. Returns {tr, idx, width} - idx[j] = the page column of
  // headers[j] (-1 when an optional one is absent).
  function findHeaderTr(headers, anchorEl) {
    var trs = Array.from(document.querySelectorAll('tr'));
    for (var i = 0; i < trs.length; i++) {
      var tr = trs[i];
      if (anchorEl) {
        var rel = anchorEl.compareDocumentPosition(tr);
        if (!(rel & Node.DOCUMENT_POSITION_FOLLOWING)) continue;
      }
      var labels = headerLabels(tr);
      if (!labels.length || labels[0] !== headers[0].replace(/^\?/, '')) continue;
      var idx = [], ok = true;
      for (var j = 0; j < headers.length; j++) {
        var opt = headers[j].charAt(0) === '?';
        var h = opt ? headers[j].slice(1) : headers[j];
        var at = -1;
        spellings(h).forEach(function (n) { if (at < 0) at = labels.indexOf(n); });
        if (at < 0 && !opt) { ok = false; break; }
        idx.push(at);
      }
      if (ok) return { tr: tr, idx: idx, width: labels.length };
    }
    return null;
  }
  function findSectionHeader(keyword) {
    var heads = Array.from(document.querySelectorAll('.section-header, .rich-stglpanel-header'));
    for (var i = 0; i < heads.length; i++) {
      if (txt(heads[i]).indexOf(keyword) !== -1) return heads[i];
    }
    return null;
  }
  // Data rows under a found header, re-ordered into the SPEC's column order
  // (an absent optional column comes back as '').
  function rowsForHeader(found) {
    var table = found.tr.closest('table');
    var trs = Array.from(table.querySelectorAll(':scope > tbody > tr, :scope > tr'));
    var first = headerLabels(found.tr).join('|');
    var out = [];
    for (var i = 0; i < trs.length; i++) {
      if (trs[i] === found.tr) continue;
      var cells = directCells(trs[i]);
      if (cells.length !== found.width) continue;
      if (headerLabels(trs[i]).join('|') === first) continue;   // repeated header
      out.push(found.idx.map(function (k) { return k < 0 ? '' : cells[k]; }));
    }
    return out;
  }
  function extractSection(anchor, headers) {
    var anchorEl = anchor ? findSectionHeader(anchor) : null;
    if (anchor && !anchorEl) return null;
    var found = findHeaderTr(headers, anchorEl);
    if (!found) return null;
    return rowsForHeader(found);
  }
  function scalar(anchor) {
    var el = findSectionHeader(anchor);
    if (!el) return null;
    var m = txt(el).match(/:\s*\$?([\-\d,\.]+)\s*$/);
    return m ? m[1] : null;
  }
  function extractReport(spec) {
    var result = {};
    (spec.sections || []).forEach(function (s) {
      result[s.key] = extractSection(s.anchor || null, s.headers);
    });
    (spec.scalars || []).forEach(function (s) {
      result[s.key] = scalar(s.anchor);
    });
    return result;
  }
  function fire(el, type) { el.dispatchEvent(new Event(type, { bubbles: true })); }
  function storeInput() {
    var labels = Array.from(document.querySelectorAll('td, label, span'));
    for (var i = 0; i < labels.length; i++) {
      if (/Store Number/i.test(labels[i].textContent || '')) {
        var walker = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT, null);
        walker.currentNode = labels[i];
        var n;
        while ((n = walker.nextNode())) {
          if (n.tagName === 'INPUT' && (n.type || 'text') === 'text') return n;
        }
      }
    }
    return Array.from(document.querySelectorAll('input[type=text]'))[0] || null;
  }
  function fillForm(store, from, to) {
    var s = storeInput();
    if (!s) return 'no store input';
    var texts = Array.from(document.querySelectorAll('input[type=text]'));
    var idx = texts.indexOf(s);
    var d1 = texts[idx + 1];
    var d2 = texts[idx + 2];
    s.value = String(store); fire(s, 'input'); fire(s, 'change');
    if (d1) { d1.value = from; fire(d1, 'input'); fire(d1, 'change'); }
    if (d2) { d2.value = to; fire(d2, 'input'); fire(d2, 'change'); }
    return 'ok';
  }
  function clickButton(label) {
    var btns = Array.from(document.querySelectorAll('input[type=submit], input[type=button], button'));
    for (var i = 0; i < btns.length; i++) {
      var v = (btns[i].value || btns[i].innerText || '').trim();
      if (v === label) { btns[i].click(); return 'clicked ' + label; }
    }
    return 'no button ' + label;
  }
  function setCheckboxes(checked) {
    var boxes = Array.from(document.querySelectorAll('input[type=checkbox]'));
    boxes.forEach(function (b) { if (b.checked !== checked) b.click(); });
    return boxes.length;
  }
  // NOTE: the multi-week Time Card grid parser deliberately does NOT live here.
  // It is inlined as Flexepos._GRID_JS in lib/scraper.py so the timecard pull
  // cannot break from this file drifting out of sync (it did once). One parser,
  // one place.
  function setGroupBy(text) {
    var sels = Array.from(document.querySelectorAll('select'));
    for (var i = 0; i < sels.length; i++) {
      var opt = Array.from(sels[i].options).find(function (o) {
        return (o.textContent || '').trim() === text;
      });
      if (opt) {
        sels[i].value = opt.value;
        sels[i].dispatchEvent(new Event('change', { bubbles: true }));
        return 'set ' + text;
      }
    }
    return 'no option ' + text;
  }
  // ---- Employee Maintenance -------------------------------------------
  // The roster list. Each row's Name cell is a link carrying employeeId and
  // storeId, which is the only way to reach that person's detail page (and so
  // their termination date), hence returning the href alongside the cells.
  function employeeList() {
    var trs = Array.from(document.querySelectorAll('tr'));
    var out = [], started = false;
    for (var i = 0; i < trs.length; i++) {
      var cells = directCells(trs[i]);
      if (!started) {
        if (cells.length >= 8 && cells[0] === 'Store' &&
            cells.indexOf('Employee ID') !== -1) { started = true; }
        continue;
      }
      if (cells.length < 8) continue;
      var a = trs[i].querySelector('a[href*="view_emp_detail"]');
      out.push({ cells: cells, href: a ? a.getAttribute('href') : null });
    }
    return out;
  }

  // The "Employee Job Information" table on one person's detail page: one row
  // per store they have ever been assigned to. An ENDED assignment shows
  // "(Ended: mm/dd/yyyy)"; an active one leaves End Date blank and puts a
  // TERMINATE button in the Action column.
  function employeeJobs() {
    var trs = Array.from(document.querySelectorAll('tr'));
    var out = [], started = false;
    for (var i = 0; i < trs.length; i++) {
      var cells = directCells(trs[i]);
      if (!started) {
        if (cells.length >= 6 && cells[0] === 'Store Number' &&
            cells.indexOf('Start Date') !== -1) { started = true; }
        continue;
      }
      if (cells.length < 6) continue;
      if (!/^\d+$/.test((cells[0] || '').trim())) continue;
      out.push(cells);
    }
    return out;
  }

  window.__flx = {
    extractReport: extractReport,
    employeeList: employeeList,
    employeeJobs: employeeJobs,
    fillForm: fillForm,
    clickButton: clickButton,
    scalar: scalar,
    setCheckboxes: setCheckboxes,
    setGroupBy: setGroupBy,
  };
})();
