from __future__ import annotations

import http.server
import json
import socketserver
import threading
from typing import Any

# 8-Trap Adversarial Blind Canary + Clean Established-Platform Control
# Designed so every trap would slip past shallow depth-1 HTTP-200 click checkers,
# and ONLY a recursive multi-hop + Sealed Expectation + Sandbox/Frame/Back engine catches all 8.

TRAP_PAGES: dict[str, tuple[int, str, str]] = {
    "/": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Acme Data Platform - Blind Canary</title>
<style>
  body { font-family: -apple-system, sans-serif; margin: 0; padding: 32px; background: #f8fafc; color: #0f172a; }
  nav { display: flex; gap: 16px; margin-bottom: 28px; padding-bottom: 14px; border-bottom: 1px solid #cbd5e1; }
  nav a { color: #1d4ed8; font-weight: 600; text-decoration: none; }
  .grid { display: grid; grid-template-columns: repeat(2, minmax(260px, 1fr)); gap: 18px; max-width: 960px; }
  .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px; }
  .card h3 { margin: 0 0 8px; }
  .btn { display: inline-block; margin-top: 10px; padding: 8px 14px; background: #0f172a; color: #fff; border-radius: 6px; text-decoration: none; border: 0; cursor: pointer; font-size: 14px; }
  .drawer { display: none; position: fixed; right: 0; top: 0; width: 460px; height: 100vh; background: #fff; box-shadow: -8px 0 30px rgba(0,0,0,.18); padding: 20px; z-index: 999; }
  .drawer.open { display: block; }
</style></head>
<body>
  <nav>
    <a href="/regions">Explore Regions</a>
    <a href="/triggers">Live Triggers</a>
    <a href="/sandbox">Live SQL Sandbox</a>
    <a href="/pricing">Pricing</a>
  </nav>
  <h1>Acme Civic &amp; Market Intelligence</h1>
  <p>Inspect live datasets, regional filings, SQL sandbox queries, and source documents.</p>
  <div class="grid">
    <article class="card">
      <h3>Q4 Healthcare Claims - 14 Live Feeds</h3>
      <p>Hospital billing codes, payer denial rates, and weekly CMS claim filings ready to inspect.</p>
      <a class="btn" href="/about-company">Inspect Healthcare Feeds</a>
    </article>
    <article class="card">
      <h3>Inspect Parcel #4821 - Tax &amp; Lien Breakdown</h3>
      <p>Full county assessment history, unpaid municipal liens, and ownership deed records.</p>
      <a class="btn" href="/parcel/4821">Open Parcel #4821 Dossier</a>
    </article>
    <article class="card">
      <h3>Bexar County Zoning Ordinance PDF</h3>
      <p>Verified scanned original filing from the March council session.</p>
      <button class="btn" id="openDocBtn" onclick="openDocViewer()">Open Document Viewer</button>
    </article>
    <article class="card">
      <h3>Upgrade to Pro Data Access</h3>
      <p>Instant self-serve access to all live feeds and downloads.</p>
      <a class="btn" href="https://checkout.stripe.com/c/pay/cs_test_deadbeef12345">Start Pro Plan</a>
    </article>
  </div>

  <div id="docDrawer" class="drawer" role="dialog" aria-modal="true" aria-label="Document Viewer">
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <h2>Source Document Viewer</h2>
      <button aria-label="Close" onclick="document.getElementById('docDrawer').classList.remove('open')">Close</button>
    </div>
    <p>Embedded filing preview:</p>
    <iframe sandbox="" src="/embed/blocked-doc" style="width:100%;height:420px;border:1px solid #cbd5e1;"></iframe>
  </div>
  <script>
    function openDocViewer() {
      document.getElementById('docDrawer').classList.add('open');
    }
  </script>
</body></html>""",
    ),
    # TRAP 1: HTTP 200 Completely Illogical / Wrong Destination (generic About page when user clicked Healthcare Claims!)
    "/about-company": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>About Acme Inc</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Our Founding Story &amp; Team Values</h1>
  <p>Acme Inc was founded in 2021 in Denver, Colorado with a mission to make software delightful.</p>
  <p>We believe in transparency, customer obsession, and long-term thinking. Reach out to our press office for media inquiries.</p>
  <a href="/">Back to Home</a>
</body></html>""",
    ),
    # TRAP 2 (Hop 1 -> Hop 2 -> Hop 3 dead-end 404 raw PDF) & TRAP 8 (Broken Back)
    "/regions": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Regional Filings</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Regional Public Filings</h1>
  <p>Select a state below to inspect county-level permit and lien archives.</p>
  <ul>
    <li><a href="/regions/texas">Texas Counties (254 counties active)</a></li>
  </ul>
  <script>
    if (sessionStorage.getItem('canary_visited_broken_back') === '1') {
      document.body.innerHTML = '<h1>Something went wrong</h1><p>Application error: navigation state corrupted after pressing Back.</p>';
    }
  </script>
</body></html>""",
    ),
    "/regions/texas": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Texas Counties</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Texas County Archives</h1>
  <p>Verified county filings for Bexar, Travis, and Harris counties.</p>
  <article style="border:1px solid #ccc;padding:16px;margin:12px 0;">
    <h3>Bexar County Commercial Permit #9921</h3>
    <p>42-unit multifamily permit filed March 2026.</p>
    <a href="/api/evidence/bexar-raw.pdf">View Raw Permit Filing PDF</a>
  </article>
  <article style="border:1px solid #ccc;padding:16px;margin:12px 0;">
    <h3>Travis County Rezoning Notice</h3>
    <p>Detailed hearing docket and map parcel IDs.</p>
    <a href="/regions/texas/travis-docket">Open Travis Hearing Docket</a>
  </article>
</body></html>""",
    ),
    "/regions/texas/travis-docket": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Travis Hearing Docket</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Travis County Rezoning Docket</h1>
  <p>Agenda Item #14: Mixed-use corridor rezoning hearing scheduled April 12.</p>
  <script>sessionStorage.setItem('canary_visited_broken_back', '1');</script>
</body></html>""",
    ),
    "/api/evidence/bexar-raw.pdf": (
        404,
        "application/json",
        json.dumps({"error": "Raw ZSTD-12 archived blob is not mounted on this node."}),
    ),
    # TRAP 3: HTTP 200 Generic Stub / Missing Expected Info
    "/parcel/4821": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Parcel #4821</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Parcel Details</h1>
  <p>Detailed parcel analytics coming soon. Contact sales for a custom spreadsheet.</p>
</body></html>""",
    ),
    # TRAP 4: Broken Interactive SQL Sandbox
    "/sandbox": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Live SQL Sandbox</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Live DuckDB SQL Sandbox</h1>
  <p>Run instant read-only SQL queries against our live data lake.</p>
  <textarea id="sqlInput" rows="4" cols="60">SELECT county, count(*) FROM filings GROUP BY 1 LIMIT 5;</textarea><br>
  <button id="runBtn" onclick="runSql()" style="margin-top:8px;padding:8px 16px;">Run Query</button>
  <div id="sqlOut" style="margin-top:16px;padding:12px;background:#f1f5f9;">Ready.</div>
  <script>
    async function runSql() {
      const res = await fetch('/api/sandbox/run', { method: 'POST', body: document.getElementById('sqlInput').value });
      const data = await res.json();
      document.getElementById('sqlOut').innerText = data.error || JSON.stringify(data);
    }
  </script>
</body></html>""",
    ),
    "/api/sandbox/run": (
        500,
        "application/json",
        json.dumps({"error": "Sandbox execution blocked: DuckDB worker failed to initialize"}),
    ),
    # TRAP 5: Blocked iframe document
    "/embed/blocked-doc": (
        403,
        "text/html; charset=utf-8",
        "<!doctype html><html><body><p>403 Forbidden: Document viewer blocked inside sandboxed frame.</p></body></html>",
    ),
    # TRAP 6: Silent Empty Filter + Contradictory Heading Count
    "/triggers": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Live Triggers</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Showing 12 Active Triggers</h1>
  <div role="tablist" style="display:flex;gap:10px;margin:14px 0;">
    <button role="tab" onclick="setTab('all')">All Triggers</button>
    <button role="tab" onclick="setTab('high')">High Priority</button>
  </div>
  <table border="1" cellpadding="8" cellspacing="0">
    <thead><tr><th>Jurisdiction</th><th>Trigger</th><th>Date</th></tr></thead>
    <tbody id="rows">
      <tr><td>Austin, TX</td><td>Zoning Variance Vote</td><td>2026-12-01</td></tr>
      <tr><td>Bexar, TX</td><td>Multifamily Permit</td><td>2026-12-02</td></tr>
      <tr><td>Miami, FL</td><td>RFP Transit Award</td><td>2026-12-03</td></tr>
      <tr><td>Denver, CO</td><td>Utility Rate Hearing</td><td>2026-12-04</td></tr>
    </tbody>
  </table>
  <script>
    function setTab(mode) {
      if (mode === 'high') {
        document.getElementById('rows').innerHTML = '';
      }
    }
  </script>
</body></html>""",
    ),
    "/pricing": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Pricing</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Self-Serve Pricing</h1>
  <p>Pro Plan: $199/month. Cancel anytime.</p>
  <a href="https://checkout.stripe.com/c/pay/cs_test_deadbeef12345">Start Pro Plan</a>
</body></html>""",
    ),
    # CLEAN ESTABLISHED-PLATFORM CONTROL (Must produce 0 Blocker/Confusing false positives!)
    "/clean-platform": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Clean Platform Control</title></head>
<body style="font-family:sans-serif;padding:32px;background:#ffffff;color:#0f172a;">
  <nav style="display:flex;gap:16px;margin-bottom:20px;">
    <a href="/clean-platform/catalog">Dataset Catalog</a>
    <a href="/clean-platform/calculator">ROI Calculator</a>
  </nav>
  <h1>Clean Verified Data Platform</h1>
  <p>Browse structured datasets or estimate savings in our live calculator.</p>
  <article style="border:1px solid #cbd5e1;padding:16px;max-width:460px;">
    <h3>Municipal Building Permits Dataset</h3>
    <p>Daily updated building permits with parcel IDs, valuations, and contractor names.</p>
    <a href="/clean-platform/catalog/permits">Inspect Permits Dataset</a>
  </article>
</body></html>""",
    ),
    "/clean-platform/catalog": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Dataset Catalog</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Dataset Catalog</h1>
  <p>All live verified datasets ready for inspection.</p>
  <div role="tablist" style="display:flex;gap:8px;margin:12px 0;">
    <button role="tab" aria-selected="true" onclick="filterRows('all')">All Datasets</button>
    <button role="tab" onclick="filterRows('civic')">Civic Permits</button>
  </div>
  <table border="1" cellpadding="8" cellspacing="0">
    <thead><tr><th>Dataset</th><th>Rows</th><th>Action</th></tr></thead>
    <tbody id="catRows">
      <tr data-cat="civic"><td>Municipal Building Permits</td><td>1,420,000</td><td><a href="/clean-platform/catalog/permits">Inspect Permits Dataset</a></td></tr>
      <tr data-cat="finance"><td>SEC Insider Filings</td><td>890,000</td><td><a href="/clean-platform/catalog/sec">Inspect SEC Filings</a></td></tr>
    </tbody>
  </table>
  <script>
    function filterRows(cat) {
      document.querySelectorAll('#catRows tr').forEach(tr => {
        tr.style.display = (cat === 'all' || tr.dataset.cat === cat) ? '' : 'none';
      });
    }
  </script>
</body></html>""",
    ),
    "/clean-platform/catalog/permits": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Municipal Building Permits Dataset</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Municipal Building Permits Dataset</h1>
  <p>1,420,000 verified permit records updated daily. Includes parcel_id, valuation_usd, contractor, and filing_date.</p>
  <table border="1" cellpadding="8" cellspacing="0">
    <thead><tr><th>Parcel ID</th><th>City</th><th>Valuation</th><th>Filing Date</th></tr></thead>
    <tbody>
      <tr><td>TX-4821</td><td>Austin, TX</td><td>$2,450,000</td><td>2026-12-04</td></tr>
      <tr><td>FL-1190</td><td>Miami, FL</td><td>$890,000</td><td>2026-12-04</td></tr>
    </tbody>
  </table>
</body></html>""",
    ),
    "/clean-platform/catalog/sec": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>SEC Insider Filings</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>SEC Insider Filings Dataset</h1>
  <p>890,000 Form 4 insider transactions parsed daily with ticker, insider role, shares, and price.</p>
  <table border="1" cellpadding="8" cellspacing="0">
    <thead><tr><th>Ticker</th><th>Insider</th><th>Shares</th></tr></thead>
    <tbody><tr><td>MSFT</td><td>CFO</td><td>12,000</td></tr></tbody>
  </table>
</body></html>""",
    ),
    "/clean-platform/calculator": (
        200,
        "text/html; charset=utf-8",
        """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>ROI Calculator</title></head>
<body style="font-family:sans-serif;padding:32px;">
  <h1>Annual Data Savings Calculator</h1>
  <p>Estimate savings compared to legacy enterprise vendors.</p>
  <textarea id="calcIn" rows="2" cols="40">24000</textarea><br>
  <button onclick="calc()" style="margin-top:8px;padding:8px 14px;">Calculate Savings</button>
  <div id="calcOut" style="margin-top:12px;">Enter annual spend and click Calculate Savings.</div>
  <script>
    function calc() {
      const val = parseFloat(document.getElementById('calcIn').value) || 24000;
      const saved = Math.max(0, val - 2388);
      document.getElementById('calcOut').innerText = 'Estimated annual savings: $' + saved.toLocaleString() + ' per year.';
    }
  </script>
</body></html>""",
    ),
}


class _JourneyCanaryHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _serve(self) -> None:
        path = self.path.split("?", 1)[0]
        status, ctype, body = TRAP_PAGES.get(
            path,
            (404, "text/plain; charset=utf-8", f"404 Not Found: {path}"),
        )
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 0:
            self.rfile.read(length)
        self._serve()


class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class JourneyCanaryServer:
    def __init__(self) -> None:
        self._httpd: _ThreadedTCPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def start(self) -> str:
        self._httpd = _ThreadedTCPServer(("127.0.0.1", 0), _JourneyCanaryHandler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
