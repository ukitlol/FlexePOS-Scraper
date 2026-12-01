"""
lib/scraper.py
---------------------------------------------------------------------------
Playwright driver: logs into Flexepos and runs each report by filling the
store number + date range and reading the rendered tables straight from the
DOM (no PDF parsing). Extraction JS lives in extractors.js.

Navigation is retried and waits on the DOM (not full network idle, which the
JSF pages can stall on), so a single slow page no longer aborts a long run.
---------------------------------------------------------------------------
"""
import contextlib
import os
import subprocess
import threading
import time
import uuid

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
from playwright.sync_api import Error as PWError

from .reports import Report

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "extractors.js"), encoding="utf-8") as fh:
    EXTRACTORS_JS = fh.read()


class StoreUnavailable(RuntimeError):
    """The POS answered with its own error banner instead of a report - most
    often "Unable to connect to store", meaning that store's back-office
    system is unreachable. Nothing on this page will render, so retrying the
    same submit is wasted time; it is raised at once with the POS's message."""


# The POS shows failures as a banner reading "ERROR : <message>".
_POS_ERROR_JS = r"""() => {
  const t = (document.body && document.body.innerText) || '';
  const m = t.match(/ERROR\s*:\s*([^\n]+)/);
  return m ? m[1].trim().slice(0, 200) : null;
}"""


def spec_for(report: Report) -> dict:
    return {
        "sections": [
            {"key": s.key, "anchor": s.anchor, "headers": s.headers}
            for s in report.sections
        ],
        "scalars": [{"key": sc.key, "anchor": sc.anchor} for sc in report.scalars],
    }


class Flexepos:
    def __init__(self, base_url, username, password,
                 headless=True, timeout_ms=60000, nav_retries=3):
        self.base = base_url.rstrip("/") + "/"
        self.username = username
        self.password = password
        self.headless = headless
        self.timeout = timeout_ms
        self.nav_retries = nav_retries
        self._pw = None
        self.browser = None
        self.page = None
        self.relogins = 0           # how often the session had to be renewed
        self.restarts = 0           # how often a dead browser was replaced
        self._crashed = False

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        self._pw = sync_playwright().start()
        self._open_browser()

    def _open_browser(self):
        # a unique switch on the command line lets kill_browser() find THIS
        # run's Chromium (and nobody else's) when a page has frozen solid
        self._marker = uuid.uuid4().hex
        self.browser = self._pw.chromium.launch(
            headless=self.headless, args=[f"--flx-run={self._marker}"])
        self.page = self.browser.new_context().new_page()
        self.page.set_default_timeout(self.timeout)
        self._crashed = False
        # Chromium reports a dead tab through this event. Without noticing it,
        # every later job reuses the dead page and fails in under a second
        # ("Page crashed", then "browser has been closed") - including every
        # retry pass, so one crash used to wipe out the rest of the run.
        self.page.on("crash", lambda *_: setattr(self, "_crashed", True))

    def _dead(self):
        try:
            return (self._crashed or self.page is None or self.page.is_closed()
                    or not self.browser.is_connected())
        except Exception:                                             # noqa
            return True

    def kill_browser(self):
        """Hard-stop this run's Chromium. Safe to call from another thread.

        A frozen page cannot be timed out from inside Playwright - page.evaluate
        has no time limit - so the only way out is to end the browser process.
        The blocked call then fails, and the next _goto starts a fresh one."""
        tok = getattr(self, "_marker", None)
        if not tok:
            return
        try:
            if os.name == "nt":
                ps = ("Get-CimInstance Win32_Process -Filter \"CommandLine like "
                      f"'%{tok}%'\" | Where-Object {{ $_.ProcessId -ne $PID }} | "
                      "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
                      "-ErrorAction SilentlyContinue }")
                subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                                "-Command", ps], timeout=60, capture_output=True)
            else:
                subprocess.run(["pkill", "-9", "-f", tok], timeout=60,
                               capture_output=True)
        except Exception:                                             # noqa
            pass

    @contextlib.contextmanager
    def time_limit(self, seconds, what="page"):
        """Give up on one unit of work after `seconds`.

        Some pulls never finish - Flexepos sometimes freezes the tab on older
        weekly Store Sales reports - and without this the whole run waits on it
        forever. When the limit passes the browser is stopped, the work raises
        TimeoutError, and the next page gets a fresh browser."""
        fired = threading.Event()

        def _fire():
            fired.set()
            print(f"    ({what}: no answer after {seconds:g}s - stopping the "
                  f"browser and moving on)")
            self.kill_browser()

        timer = threading.Timer(seconds, _fire)
        timer.daemon = True
        timer.start()
        try:
            yield
        except Exception:
            if fired.is_set():
                self._crashed = True
                raise TimeoutError(f"gave up after {seconds:g}s - Flexepos did "
                                   f"not finish the page") from None
            raise
        finally:
            timer.cancel()
        if fired.is_set():
            self._crashed = True

    def restart(self, why=""):
        """Throw away a crashed/closed browser and start a fresh one, logged in.
        The database is untouched by a crash, so the job is simply retried."""
        self.restarts += 1
        print(f"    (browser {why or 'stopped'} - starting a fresh one, "
              f"#{self.restarts})")
        try:
            if self.browser:
                self.browser.close()
        except Exception:                                             # noqa
            pass
        self._open_browser()
        self.login()

    def close(self):
        try:
            if self.browser:
                self.browser.close()
        finally:
            if self._pw:
                self._pw.stop()

    # -- navigation helpers ------------------------------------------------
    def _logged_out(self):
        return "login.seam" in (self.page.url or "")

    def _goto(self, url):
        """Navigate with retries; wait for the DOM, not network idle.

        If the session has expired, Flexepos answers every page with the login
        form. Left alone that fails every remaining job in the run - and every
        retry pass, identically - with "no clickable control labelled
        'Submit'". So log back in once and try the page again."""
        last = None
        if self._dead() and "login.seam" not in url:
            self.restart("crashed or closed")
        for attempt in range(1, self.nav_retries + 1):
            try:
                self.page.goto(url, wait_until="domcontentloaded",
                               timeout=self.timeout)
                if self._logged_out() and "login.seam" not in url:
                    self.relogins += 1
                    print(f"    (session expired - logging back in, "
                          f"#{self.relogins})")
                    self.login()
                    self.page.goto(url, wait_until="domcontentloaded",
                                   timeout=self.timeout)
                    if self._logged_out():
                        raise RuntimeError("logged back in but the POS still "
                                           "shows the login page")
                return
            except PWTimeout as e:
                last = e
                if attempt < self.nav_retries:
                    time.sleep(2 * attempt)
            except PWError as e:
                # the tab or browser died under us - replace it once and retry
                msg = str(e)
                if (("crash" in msg or "has been closed" in msg)
                        and "login.seam" not in url and attempt < self.nav_retries):
                    last = e
                    self.restart("crashed")
                    continue
                raise
        raise last

    def pos_error(self):
        """The POS's own error banner text, or None."""
        try:
            return self.page.evaluate(_POS_ERROR_JS)
        except Exception:                                             # noqa
            return None

    def _raise_on_pos_error(self, store=None):
        msg = self.pos_error()
        if msg:
            raise StoreUnavailable(f"POS error{f' for {store}' if store else ''}"
                                   f": {msg}")

    def _settle(self):
        """Wait after a submit for the JSF postback to finish rendering.
        networkidle is what reliably waits for the results to appear; fall
        back to domcontentloaded only if it stalls."""
        try:
            self.page.wait_for_load_state("networkidle", timeout=self.timeout)
        except PWTimeout:
            try:
                self.page.wait_for_load_state("domcontentloaded", timeout=5000)
            except PWTimeout:
                pass

    def _finalize(self, report):
        """After submitting, extract the results. These JSF forms occasionally
        return only the parameter form on the first submit (until the field
        values commit), so if no section table rendered we re-submit and retry.

        Reliable 'did it render?' signal for EVERY report: a section extracts
        to a list (possibly empty) when its table header is on the page, and to
        None when only the form is showing. So 'any section is not None' means
        the report rendered - this works even for reports like Store
        Transactions that have no 'Date Range'/'Print Version' header text."""
        spec = spec_for(report)
        data = {}
        for attempt in range(1, 5):
            self._settle()
            self._raise_on_pos_error()
            self._inject()
            data = self.page.evaluate(
                "(spec) => window.__flx.extractReport(spec)", spec)
            if any(data.get(s.key) is not None for s in report.sections):
                self._warn_missing(report, data)
                return data
            self.page.wait_for_timeout(1000)
            self._click_submit("Submit")
        return data

    def _warn_missing(self, report, data):
        """The report rendered but some section came back empty-handed (its
        header row was not recognised). That is how Flexepos renaming one
        column silently dropped Net Sales and Tax from 10/26/2026 - so say so,
        loudly, once per report section per run."""
        seen = getattr(self, "_missing_warned", None)
        if seen is None:
            seen = self._missing_warned = set()
        for s in report.sections:
            if data.get(s.key) is None and (report.key, s.key) not in seen:
                seen.add((report.key, s.key))
                print(f"  WARNING: {report.key}: the '{s.key}' section was not "
                      f"found on the page - Flexepos may have changed its "
                      f"columns. That data is NOT being saved.", flush=True)

    # -- auth --------------------------------------------------------------
    def login(self):
        p = self.page
        self._goto(self.base + "login.seam")
        user = p.locator("input[type='text']").first
        pwd = p.locator("input[type='password']").first
        user.fill(self.username)
        pwd.fill(self.password)
        for sel in ["input[value='Login']", "input[value='Log In']",
                    "input[type='submit']", "button[type='submit']"]:
            btn = p.locator(sel)
            if btn.count() > 0:
                btn.first.click()
                break
        else:
            pwd.press("Enter")
        self._settle()
        if "login.seam" in p.url:
            raise RuntimeError("Login failed - check credentials in config.ini")

    # -- reports -----------------------------------------------------------
    def _inject(self):
        self.page.add_script_tag(content=EXTRACTORS_JS)

    def _click_submit(self, label: str):
        """Click a submit control by its visible label.

        Flexepos pads some button values with spaces - the Employee Maintenance
        search button is literally '   Search   ' - so an exact [value='X']
        match finds nothing, and Playwright then blocks for the whole timeout
        before failing. Try exact, then a contains match, then a real <button>,
        and raise immediately if none exists rather than hanging."""
        p = self.page
        for sel in (f"input[value='{label}']",
                    f"input[value*='{label}']",
                    f"button:has-text('{label}')"):
            loc = p.locator(sel)
            if loc.count() > 0:
                loc.first.click()
                return
        raise RuntimeError(
            f"no clickable control labelled '{label}' on {p.url} - the page "
            f"may not have loaded, or the button label changed")

    def run_report(self, report: Report, store: str,
                   date_from: str, date_to: str) -> dict:
        p = self.page
        self._goto(report.url)
        self._inject()
        p.evaluate("([s,f,t]) => window.__flx.fillForm(s,f,t)",
                   [store, date_from, date_to])
        if report.group_by:
            p.evaluate("(g) => window.__flx.setGroupBy(g)", report.group_by)

        if report.flow == "select_all":
            self._click_submit("Select All")
            self._settle()
            self._inject()
            p.evaluate("([s,f,t]) => window.__flx.fillForm(s,f,t)",
                       [store, date_from, date_to])
            self._click_submit("Submit")
        else:
            self._click_submit("Submit")

        return self._finalize(report)

    # ---- payroll over a whole range, with per-employee day detail ----------
    # The Payroll screen accepts an arbitrarily wide date range in ONE request
    # (verified over 10 weeks), and each employee name is a plain <a href> to
    # tools/payroll_detail.seam - a GET, not a JSF postback. That matters: the
    # details can be fetched with same-origin fetch() from inside the results
    # page, so the results page is never navigated away from and the stateful
    # form never has to be re-submitted.
    _PAYROLL_ROWS_JS = r"""
    () => {
      function txt(e){return (e.textContent||'').replace(/\s+/g,' ').trim();}
      const trs = Array.from(document.querySelectorAll('tr'));
      let hdr = null; const rows = [];
      for (const tr of trs) {
        const c = Array.from(tr.children).map(txt);
        if (!hdr && c.includes('Employee Name')) { hdr = c; continue; }
        if (hdr && c.length >= 4) rows.push(c);
      }
      if (!hdr) return null;
      // A person can have SEVERAL rows (one per employee number / job), each
      // with its own detail page. Give each row the n-th link of its name, in
      // page order - never the first link for all of them (10/13/2026: that
      // hid 61 of Tanner Dashner's days behind his other number's 2).
      const names = new Set(rows.map(r => r[0]));
      const queue = {};
      for (const a of document.querySelectorAll('a')) {
        const t = txt(a);
        if (names.has(t)) (queue[t] = queue[t] || []).push(a.href);
      }
      const num = s => {
        const v = parseFloat(String(s||'').replace(/[$,]/g,''));
        return isNaN(v) ? 0 : v;
      };
      return rows
        .filter(r => r[0] && r[0].toLowerCase() !== 'total')
        .map(r => ({name: r[0], number: (r[1]||'').trim(),
                    regular: num(r[2]), overtime: num(r[3]),
                    href: (queue[r[0]] || []).shift() || null}));
    }
    """

    _PAYROLL_DETAIL_JS = r"""
    async (hrefs) => {
      function txt(e){return (e.textContent||'').replace(/\s+/g,' ').trim();}
      const out = {};
      for (const [name, href] of hrefs) {
        if (!href) { out[name] = null; continue; }
        try {
          const r = await fetch(href, {credentials: 'same-origin'});
          if (!r.ok) { out[name] = null; continue; }
          const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
          const days = []; let total = false;
          for (const tr of doc.querySelectorAll('tr')) {
            const c = Array.from(tr.children).map(txt);
            if (c[0] === 'Total') total = true;
            if (c.length >= 2 && /^\d\d\/\d\d\/\d{4}$/.test(c[0])) {
              const v = parseFloat(String(c[1]||'').replace(/,/g,''));
              days.push([c[0], isNaN(v) ? 0 : v]);
            }
          }
          // every real detail page ends in a Total row; without one this is
          // a login page, an error page or a half-load - unreadable, not empty
          out[name] = total ? days : null;
        } catch (e) { out[name] = null; }
      }
      return out;
    }
    """

    def payroll_range(self, store: str, date_from: str, date_to: str):
        """Payroll summary for a whole date range, one request.

        Returns [{name, number, regular, overtime, href}, ...] with the Total
        row dropped. Leaves the results page on screen so payroll_days() can
        fetch employee details from it."""
        from .reports import report_by_key
        rpt = report_by_key("payroll")
        p = self.page
        self._goto(rpt.url)
        self._inject()
        p.evaluate("([s,f,t]) => window.__flx.fillForm(s,f,t)",
                   [store, date_from, date_to])
        p.evaluate("() => window.__flx.setCheckboxes(true)")   # overtime split
        self._click_submit("Submit")
        self._settle()
        self._raise_on_pos_error(store)
        return p.evaluate(self._PAYROLL_ROWS_JS)

    def payroll_days(self, name_href_pairs):
        """{key: [(mm/dd/yyyy, hours), ...]} for the given (key, href) pairs,
        read from the detail pages. None where a page could not be read. The
        key is the caller's - use one per ROW, since a name can have several.

        Must be called while the payroll results page from payroll_range() is
        still current - the detail links are scoped to that request."""
        if not name_href_pairs:
            return {}
        return self.page.evaluate(self._PAYROLL_DETAIL_JS,
                                  [list(x) for x in name_href_pairs])

    # Self-contained multi-week Time Card grid parser (does not depend on
    # extractors.js being in sync). Returns [[employee, mm/dd/yyyy, hours], ...].
    _GRID_JS = r"""
    () => {
      function txt(el){return (el.textContent||'').replace(/\s+/g,' ').trim();}
      function num(x){var v=parseFloat((x||'').replace(/[^0-9.\-]/g,''));return (x&&isFinite(v))?v:null;}
      var rows=Array.from(document.querySelectorAll('tr')).map(function(tr){
        return Array.from(tr.children).filter(function(c){return c.tagName==='TD'||c.tagName==='TH';}).map(txt);
      });
      var out=[], dates=null;
      for(var i=0;i<rows.length;i++){
        var r=rows[i];
        // a new week section starts at the "Employee Name ... Sunday" row -
        // reset dates so a section can never inherit the previous week's dates
        if(/Employee Name/.test(r[0]||'')){dates=null;continue;}
        if(/Total Daily Hour/.test(r[0]||''))continue;
        var d=r.filter(function(x){return /^\d{2}\/\d{2}\/\d{4}$/.test(x);});
        if(d.length===7){dates=d;continue;}   // the week's 7-date header
        if(!dates||!r[0])continue;
        if(r.length>=8){
          for(var c=0;c<7;c++){var h=num(r[c+1]);if(h!==null&&h>0)out.push([r[0],dates[c],h]);}
        }
      }
      return out;
    }
    """

    # -- Employee Maintenance ---------------------------------------------
    def employee_list(self, store, mode="All", attempts=3):
        """Roster for one store from Administration > Employee Maintenance.
        Returns [{"cells": [...9 columns...], "href": detail-page link}].
        `mode` is All / Active / Terminated."""
        p = self.page
        for _ in range(attempts):
            self._goto(self.base + "employees.seam")
            self._inject()
            p.evaluate("""(s) => {
                const t = Array.from(document.querySelectorAll('input[type=text]'));
                if (t[0]) { t[0].value = s;
                            t[0].dispatchEvent(new Event('input',{bubbles:true}));
                            t[0].dispatchEvent(new Event('change',{bubbles:true})); }
                if (t[1]) { t[1].value = ''; }
            }""", str(store))
            p.evaluate("(m) => { const s=document.querySelector('select');"
                       "if(s){s.value=m;s.dispatchEvent(new Event('change',{bubbles:true}));}}",
                       mode)
            self._click_submit("Search")
            self._settle()
            # Submitting this form reloads the page, which wipes the injected
            # helpers - so re-inject before reading the results. (_finalize does
            # the same thing after a report submit, for the same reason.)
            self._inject()
            rows = p.evaluate("() => window.__flx.employeeList()")
            if rows:
                return rows
            p.wait_for_timeout(1200)
        return []

    def employee_jobs(self, href):
        """Per-store job history for one employee, from their detail page.
        Returns rows of [store, pay_rate, payment_type, access_level,
        start_date, end_date, action]. The termination date lives in end_date
        as '(Ended: mm/dd/yyyy)' - blank means the assignment is still open."""
        url = href if href.startswith("http") else \
            self.base.rstrip("/").rsplit("/FlexeposWeb", 1)[0] + href
        self._goto(url)
        self._settle()
        self._inject()
        return self.page.evaluate("() => window.__flx.employeeJobs()")

    # Reads the Employee Job Information table of many detail pages with
    # same-origin fetch() from one Flexepos page - no navigation, a few at a
    # time. Same table logic as extractors.js employeeJobs (works on both page
    # layouts seen, checked 10/27/2026 on Myles Pope and Smahrley Joseph).
    _JOBS_MANY_JS = r"""
    async ([hrefs, width]) => {
      const txt = e => (e.textContent||'').replace(/\s+/g,' ').trim();
      const direct = tr => Array.from(tr.children)
          .filter(c => c.tagName==='TD' || c.tagName==='TH').map(txt);
      const jobs = doc => {
        const out = []; let started = false;
        for (const tr of doc.querySelectorAll('tr')) {
          const c = direct(tr);
          if (!started) {
            if (c.length >= 6 && c[0] === 'Store Number' && c.includes('Start Date'))
              started = true;
            continue;
          }
          if (c.length < 6 || !/^\d+$/.test(c[0])) continue;
          out.push(c.slice(0, 6));
        }
        return started ? out : null;
      };
      const out = {};
      let i = 0;
      const worker = async () => {
        while (i < hrefs.length) {
          const h = hrefs[i++];
          try {
            const r = await fetch(h, {credentials: 'same-origin'});
            out[h] = r.ok ? jobs(new DOMParser().parseFromString(
                                 await r.text(), 'text/html')) : null;
          } catch (e) { out[h] = null; }
        }
      };
      await Promise.all(Array.from({length: width}, worker));
      return out;
    }
    """

    def employee_jobs_many(self, hrefs, width=6, chunk=40, limit_s=120):
        """{href: [[store, pay_rate, payment_type, access_level, start, end],
        ...] or None} for many employee detail pages. A page that cannot be
        read comes back None - never as an empty job list."""
        import re
        clean = {h: re.sub(r"&cid=\d+", "", h) for h in hrefs if h}
        if not clean:
            return {}
        self._goto(self.base + "employees.seam")      # any same-origin page
        out = {}
        self.jobs_errors = []          # why a batch failed - shown by the caller
        urls = list(dict.fromkeys(clean.values()))
        for k in range(0, len(urls), chunk):
            part = urls[k:k + chunk]
            try:
                with self.time_limit(limit_s, f"detail pages {k + 1}-{k + len(part)}"):
                    got = self.page.evaluate(self._JOBS_MANY_JS, [part, width])
            except Exception as e:                                    # noqa
                got = {}
                self.jobs_errors.append(str(e).splitlines()[0][:200])
                self._goto(self.base + "employees.seam")
            out.update(got or {})
        return {h: out.get(u) for h, u in clean.items()}

    def timecard_range(self, store, date_from, date_to):
        """Pull the Time Card over a date range and parse the (multi-week) grid
        into [[employee, mm/dd/yyyy, hours], ...]. A >=2-week range is what makes
        Flexepos include transfer employees a single-week pull drops."""
        from .reports import report_by_key
        rpt = report_by_key("time_card")
        p = self.page
        self._goto(rpt.url)
        rows = []
        for _ in range(6):
            # re-fill before every submit: on these JSF forms the field values
            # can be lost after a postback, so a submit without re-filling runs
            # with an empty date range and never renders.
            self._inject()
            p.evaluate("([s,f,t]) => window.__flx.fillForm(s,f,t)",
                       [store, date_from, date_to])
            self._click_submit("Submit")
            self._settle()
            self._raise_on_pos_error(store)
            rows = p.evaluate(self._GRID_JS)
            if rows:
                return rows
            p.wait_for_timeout(1200)
        return rows
