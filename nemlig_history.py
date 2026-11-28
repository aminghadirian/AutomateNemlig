"""
nemlig_history.py

Page your ENTIRE nemlig.com order history and build a cached "usual buys" map:
for every product you have ever bought, how often and how recently you bought it.
That file feeds the shopping skill, which uses it to pick the products you
actually buy instead of guessing by price alone.

Run it once (it can take a few minutes for years of orders); re-run with
--resume later to pick up only new orders.

Usage (bash):
    export NEMLIG_EMAIL="you@example.com"
    export NEMLIG_PASSWORD="your-password"
    python nemlig_history.py                      # full scan -> usual_buys.json
    python nemlig_history.py --resume             # only fetch orders not seen before
    python nemlig_history.py --max-orders 5       # stop after 5 orders (quick test)
    python nemlig_history.py --out mybuys.json    # custom output path

Credentials are read from NEMLIG_EMAIL / NEMLIG_PASSWORD and are never written
to the output file. The output contains only product ids, names and your own
purchase counts. Everything runs locally on your machine.

Login follows the flow the nemlig website uses today (the same one handle-mcp
uses): GET /webapi/Token (short Bearer token, ~5 min) -> GET /webapi/AntiForgery
(XSRF token) -> POST /webapi/login (sets the .ASPXAUTH session cookie) -> fetch
fresh tokens. The Bearer token is renewed automatically when it expires mid-scan.

Dependencies:
    pip install requests

NOTE: nemlig has no public API. This uses the same private website endpoints the
site itself calls, so it can break if nemlig changes them. It only ever READS
your history; it never orders, pays, or changes anything.
"""

import argparse
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone

import requests

# ── Credentials ────────────────────────────────────────────────────────────────
NEMLIG_EMAIL    = os.environ.get("NEMLIG_EMAIL", "")
NEMLIG_PASSWORD = os.environ.get("NEMLIG_PASSWORD", "")

# ── Endpoints ──────────────────────────────────────────────────────────────────
BASE             = "https://www.nemlig.com"
TOKEN_URL        = f"{BASE}/webapi/Token"
XSRF_URL         = f"{BASE}/webapi/AntiForgery"
LOGIN_URL        = f"{BASE}/webapi/login"
ORDER_LIST_URL   = f"{BASE}/webapi/order/GetBasicOrderHistory"   # ?skip=&take=
ORDER_DETAIL_URL = f"{BASE}/webapi/v2/order/GetOrderHistory"     # /{order_id}

# The site sends its app version on every call; override if nemlig starts
# rejecting this one.
APP_VERSION = os.environ.get("NEMLIG_APP_VERSION", "11.201.0")
LOGIN_FLAGS = {
    "CheckForExistingProducts": True, "DoMerge": True,
    "AppInstalled": False, "SaveExistingBasket": False,
}

PAGE_SIZE = 48          # orders requested per page in the list endpoint
POLITE_DELAY = 0.25     # seconds between detail requests (be gentle on a private API)
CHECKPOINT_EVERY = 10   # save progress every N newly-fetched orders


# ── Client ─────────────────────────────────────────────────────────────────────
class Unauthorized(Exception):
    pass


class Nemlig:
    """Minimal logged-in nemlig.com client."""

    def __init__(self, email: str, password: str):
        self.email, self.password = email, password
        self.http = requests.Session()        # holds the .ASPXAUTH cookie
        self.bearer = None
        self.xsrf = None

    def _headers(self) -> dict:
        h = {
            "Accept": "application/json, text/plain, */*",
            "Device-Size": "desktop",
            "Platform": "web",
            "Version": APP_VERSION,
            "X-Correlation-Id": str(uuid.uuid4()),
            "Referer": BASE + "/",
            "User-Agent": "Mozilla/5.0 (nemlig_history)",
        }
        if self.bearer:
            h["Authorization"] = f"Bearer {self.bearer}"
        if self.xsrf:
            h["X-XSRF-TOKEN"] = self.xsrf
        return h

    def _send(self, method: str, url: str, **kwargs):
        r = self.http.request(
            method, url, headers=self._headers(), allow_redirects=False, timeout=20, **kwargs
        )
        if r.status_code == 401:
            raise Unauthorized
        if 300 <= r.status_code < 400:
            where = r.headers.get("Location", "?")
            raise RuntimeError(
                f"nemlig redirected to {where} (queue or maintenance?) — try again later."
            )
        r.raise_for_status()
        return r.json() if r.content else None

    def renew_token(self):
        self.bearer = None
        self.bearer = (self._send("GET", TOKEN_URL) or {})["access_token"]
        self.xsrf = (self._send("GET", XSRF_URL) or {})["Value"]

    def login(self):
        self.bearer = self.xsrf = None
        try:
            self.renew_token()
            result = self._send(
                "POST", LOGIN_URL,
                json={"Username": self.email, "Password": self.password, **LOGIN_FLAGS},
            )
        except Unauthorized:
            sys.exit("nemlig rejected the login — check NEMLIG_EMAIL / NEMLIG_PASSWORD.")
        if not isinstance(result, dict) or "RedirectUrl" not in result:
            sys.exit("nemlig login failed — check NEMLIG_EMAIL / NEMLIG_PASSWORD.")
        self.renew_token()   # tokens change after login

    def api(self, method: str, url: str, **kwargs):
        """A logged-in call. The Bearer token lives ~5 min: on 401 renew it,
        and if that is not enough, log in again."""
        for renew in (self.renew_token, self.login, None):
            try:
                return self._send(method, url, **kwargs)
            except Unauthorized:
                if renew is None:
                    sys.exit("nemlig keeps rejecting the session — try again later.")
                try:
                    renew()
                except Unauthorized:
                    continue


# ── Helpers to read nemlig's (sometimes nested) JSON ───────────────────────────
def _as_list(data):
    """Return the first list of order-like dicts found in the response."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("Orders", "orders", "Results", "results", "Items", "items", "Data", "data"):
            v = data.get(key)
            if isinstance(v, list):
                return v
        for v in data.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v
    return []


def _first(d: dict, *keys, default=None):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def order_id_of(o: dict):
    return _first(o, "Id", "id", "OrderId", "OrderNumber", "Number", "number")


def normalize_date(value) -> str:
    """Turn nemlig's dates into sortable ISO 'YYYY-MM-DD'.

    nemlig sends display text like '03/11-2026 kl. 09-12' (day/month-year);
    ISO strings like '2026-11-03T09:00:00' are handled too. Anything else is
    returned unchanged."""
    s = str(value or "").strip()
    m = re.match(r"(\d{1,2})/(\d{1,2})-(\d{4})", s)
    if m:
        day, month, year = m.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}"
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return m.group(0)
    return s


def order_date_of(o: dict):
    return normalize_date(
        _first(o, "OrderDate", "orderDate", "Date", "date", "DeliveryDate", default="")
    )


# ── Fetch ──────────────────────────────────────────────────────────────────────
def iter_order_summaries(client: Nemlig, max_orders=None):
    """Yield order-summary dicts, paging with skip/take until exhausted.

    Advances skip by however many orders actually came back (the server may cap
    page size), and stops if a page brings no new orders (the server may ignore
    skip) — so it can never loop forever."""
    skip, seen_ids, yielded = 0, set(), 0
    while True:
        data = client.api("GET", ORDER_LIST_URL, params={"skip": skip, "take": PAGE_SIZE})
        page = _as_list(data)
        if not page:
            return
        new = [o for o in page if str(order_id_of(o)) not in seen_ids]
        if not new:
            return
        for o in new:
            seen_ids.add(str(order_id_of(o)))
            yield o
            yielded += 1
            if max_orders and yielded >= max_orders:
                return
        skip += len(page)


def fetch_order_lines(client: Nemlig, order_id):
    """Return the product line items of one order, defensively."""
    data = client.api("GET", f"{ORDER_DETAIL_URL}/{order_id}") or {}
    lines = data.get("Lines") or data.get("lines") or data.get("OrderLines") or []
    out = []
    for ln in lines:
        pid = _first(ln, "ProductNumber", "ProductId", "Id", "productNumber", "productId")
        if pid is None:
            continue
        out.append({
            "id": str(pid),
            "name": _first(ln, "ProductName", "Name", "Title", "productName", default=""),
            "quantity": _first(ln, "Quantity", "quantity", default=0),
            "amount": _first(ln, "Amount", "Price", "LineTotal", "amount", default=None),
        })
    return out, data


# ── Aggregate ──────────────────────────────────────────────────────────────────
def new_store():
    return {
        "generated_at": None,
        "orders_scanned": 0,
        "lines_scanned": 0,
        "scanned_order_ids": [],
        # id -> {name, order_count, total_quantity, first_bought, last_bought, last_amount}
        # last_amount is nemlig's "Amount" for the line (may be the line total).
        "products": {},
    }


def add_order(store, order_id, order_date, lines):
    store["scanned_order_ids"].append(str(order_id))
    store["orders_scanned"] += 1
    for ln in lines:
        store["lines_scanned"] += 1
        p = store["products"].get(ln["id"])
        try:
            qty = float(str(ln["quantity"]).replace(",", ".") or 0)
        except ValueError:
            qty = 0.0
        if p is None:
            store["products"][ln["id"]] = {
                "name": ln["name"],
                "order_count": 1,
                "total_quantity": qty,
                "first_bought": order_date,
                "last_bought": order_date,
                "last_amount": ln["amount"],
            }
        else:
            p["order_count"] += 1
            p["total_quantity"] = round(p["total_quantity"] + qty, 3)
            if ln["name"]:
                p["name"] = ln["name"]           # keep the most recent name
            if order_date and order_date > (p["last_bought"] or ""):
                p["last_bought"] = order_date
                p["last_amount"] = ln["amount"]
            if order_date and (not p["first_bought"] or order_date < p["first_bought"]):
                p["first_bought"] = order_date


def save(store, path):
    store["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # Write products sorted by how often you buy them (most-bought first)
    store["products"] = dict(
        sorted(store["products"].items(), key=lambda kv: kv[1]["order_count"], reverse=True)
    )
    with open(path, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ── Main ───────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="Build a 'usual buys' map from your nemlig order history.")
    ap.add_argument("--out", default="usual_buys.json", help="output file (default usual_buys.json)")
    ap.add_argument("--resume", action="store_true", help="skip orders already in the output file")
    ap.add_argument("--max-orders", type=int, default=None, help="stop after N orders (for a quick test)")
    args = ap.parse_args()

    if not NEMLIG_EMAIL or not NEMLIG_PASSWORD:
        sys.exit("Set NEMLIG_EMAIL and NEMLIG_PASSWORD environment variables first.")

    store = new_store()
    already = set()
    if args.resume and os.path.exists(args.out):
        store = load(args.out)
        store.setdefault("scanned_order_ids", [])
        already = set(store["scanned_order_ids"])
        print(f"Resuming — {len(already)} orders already scanned.")

    print("Logging in to nemlig…")
    client = Nemlig(NEMLIG_EMAIL, NEMLIG_PASSWORD)
    try:
        client.login()
    except (requests.RequestException, RuntimeError, KeyError) as e:
        sys.exit(f"Login failed: {e}")
    print("Logged in. Reading order list…")

    fetched = 0
    try:
        for summary in iter_order_summaries(client, max_orders=args.max_orders):
            oid = order_id_of(summary)
            if oid is None or not str(oid).isdigit():
                continue
            if str(oid) in already:
                continue
            odate = order_date_of(summary)
            try:
                lines, raw = fetch_order_lines(client, oid)
            except (requests.RequestException, RuntimeError) as e:
                print(f"  ! order {oid}: {e} — skipped")
                continue
            if not lines:
                print(f"  ! order {oid}: 0 line items extracted. Detail keys: {list(raw)[:12]}")
            add_order(store, oid, odate, lines)
            already.add(str(oid))
            fetched += 1
            print(f"  [{store['orders_scanned']}] order {oid} ({odate}) — {len(lines)} items")
            if fetched % CHECKPOINT_EVERY == 0:
                save(store, args.out)
            time.sleep(POLITE_DELAY)
    except KeyboardInterrupt:
        print("\nInterrupted — saving what we have…")
    except (requests.RequestException, RuntimeError) as e:
        print(f"\nStopped early: {e} — saving what we have…")
    finally:
        save(store, args.out)

    print(
        f"\nDone. {store['orders_scanned']} orders, {store['lines_scanned']} line items, "
        f"{len(store['products'])} distinct products -> {args.out}"
    )
    top = list(store["products"].items())[:10]
    if top:
        print("\nYour 10 most-bought products:")
        for pid, p in top:
            print(f"  {p['order_count']:>3}x  {p['name']}  (id {pid})")


if __name__ == "__main__":
    main()
