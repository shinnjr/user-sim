from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BUGGY_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Synergistic Quantum Enterprise Paradigm</title>
  <style>
    body { margin: 0; font-family: sans-serif; background: #111111; color: #eeeeee; padding: 24px; }
    .wide-overflow { width: 920px; background: #222222; padding: 16px; }
    .low-contrast { color: #2b2b2b; background: #111111; font-size: 14px; }
    .tiny-btn { width: 18px; height: 18px; padding: 0; font-size: 10px; }
    button { padding: 12px 20px; font-size: 16px; cursor: pointer; }
  </style>
</head>
<body>
  <main>
    <h1>Synergistic Bespoke Quantum Paradigm Enablement</h1>
    <p>
      Leverage multi-modal holistic hyper-scale abstractions across enterprise paradigms.
      Pricing is completely hidden - contact our committee for bespoke custom quote tiers
      after a 6-week discovery workshop. No sample data or dollar price is shown anywhere.
    </p>
    <p class="low-contrast">Critical billing fine print hidden in illegible dark gray on dark background.</p>
    <div class="wide-overflow">
      Intentionally uncontained 920px wide banner that causes mobile horizontal overflow.
    </div>
    <p><img src="/broken-hero.png" alt="Broken Hero Graphic" /></p>
    <p><a href="/missing-docs">Read Documentation</a></p>
    <p><a href="/step2-checkout">Continue to Step 2 Checkout</a></p>
    <p>
      <input type="text" id="unlabeled-search" placeholder="Search..." />
      <button class="tiny-btn" type="button">?</button>
    </p>
  </main>
  <script>
    // Seeded Bug #1: Uncaught JS runtime error on load
    setTimeout(() => {
      const payload = undefined;
      console.log(payload.price);
    }, 50);
    // Seeded Bug #2: Failed background XHR/fetch returning HTTP 500
    fetch("/api/broken-telemetry").catch(() => {});
  </script>
</body>
</html>
"""

BUGGY_STEP2_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Step 2 - Confirm Order</title>
  <style>
    body { margin: 0; font-family: sans-serif; background: #111; color: #eee; padding: 24px; }
    button { padding: 12px 20px; font-size: 16px; cursor: pointer; }
  </style>
</head>
<body>
  <main>
    <h1>Step 2: Complete Purchase</h1>
    <p>Enter your work email and click Buy Now.</p>
    <label for="buyer-email">Work Email</label>
    <input id="buyer-email" type="email" placeholder="buyer@example.com" />
    <p><button id="buy-now" type="button" onclick="void(0)">Buy Now</button></p>
  </main>
</body>
</html>
"""

CLEAN_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Clean Data Feed Store - $49/month</title>
  <style>
    body { margin: 0; font-family: sans-serif; background: #0f172a; color: #f8fafc; padding: 24px; max-width: 720px; }
    code { overflow-wrap: anywhere; word-break: break-word; }
    a.cta { display: inline-flex; align-items: center; min-height: 44px; padding: 12px 20px; background: #22c55e; color: #052e16; font-weight: 700; text-decoration: none; border-radius: 8px; }
  </style>
</head>
<body>
  <main>
    <h1>Live Government Contract Data Feed - $49/month</h1>
    <p>
      Get clean daily federal and state contract awards as JSON or via our hosted MCP server.
      Transparent flat price: $49/month, cancel anytime. Sample record:
      <code>{"agency":"GSA","award_usd":145000,"posted":"2026-12-01"}</code>.
    </p>
    <p><a class="cta" href="/checkout-success">Start $49/mo Subscription</a></p>
  </main>
</body>
</html>
"""

CHECKOUT_OK_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Checkout Ready</title>
  <style>body { margin: 0; font-family: sans-serif; background: #0f172a; color: #f8fafc; padding: 24px; }</style>
</head>
<body><main><h1>Checkout Ready - $49/month</h1><p>Order summary confirmed.</p></main></body>
</html>
"""


class CanaryServer:
    """
    Local HTTP canary server with 8 seeded defect classes + a clean control route:
      1. Uncaught JS runtime error
      2. Failed background XHR/fetch HTTP 500 (/api/broken-telemetry)
      3. Broken image (/broken-hero.png) + 404 link (/missing-docs)
      4. Mobile horizontal overflow across 375px/390px (.wide-overflow)
      5. WCAG 2.2 gaps (low contrast text + unlabeled input + 18x18px tiny tap target)
      6. Multi-step persona journey (/buggy -> /step2-checkout -> fill email -> dead #buy-now CTA)
      7. Jargon-heavy copy + hidden pricing (caught by 2-round blind focus group)
      8. Broken JSON API endpoint (/api/broken-json) + healthy endpoint (/api/health)
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self._host = host
        self._port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._httpd is not None
        host, port = self._httpd.server_address
        return f"http://{host}:{port}"

    def start(self) -> str:
        class Handler(BaseHTTPRequestHandler):
            def _send(self, code: int, body: bytes, ctype: str = "text/html; charset=utf-8") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self.path in ("/", "/buggy"):
                    self._send(200, BUGGY_HTML.encode())
                elif self.path == "/step2-checkout":
                    self._send(200, BUGGY_STEP2_HTML.encode())
                elif self.path == "/clean":
                    self._send(200, CLEAN_HTML.encode())
                elif self.path == "/checkout-success":
                    self._send(200, CHECKOUT_OK_HTML.encode())
                elif self.path == "/api/health":
                    self._send(200, b'{"ok":true,"feeds":1263}', "application/json")
                elif self.path == "/api/broken-json":
                    self._send(200, b"{not valid json", "application/json")
                elif self.path == "/api/broken-telemetry":
                    self._send(500, b'{"error":"telemetry crash"}', "application/json")
                else:
                    self._send(404, b"Not Found", "text/plain")

            def do_HEAD(self) -> None:
                if self.path in ("/", "/buggy", "/step2-checkout", "/clean", "/checkout-success", "/api/health"):
                    self.send_response(200)
                else:
                    self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        self._httpd = ThreadingHTTPServer((self._host, self._port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
