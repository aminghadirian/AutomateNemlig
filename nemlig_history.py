"""
nemlig_history.py

Page your ENTIRE nemlig.com order history and build a cached "usual buys" map:
for every product you have ever bought, how often and how recently you bought it.
That file feeds the shopping skill, which uses it to pick the products you
actually buy instead of guessing by price alone.

Run it once (it can take a few minutes for years of orders); re-run with
--resume later to pick up only new orders.

Usage:
    export NEMLIG_EMAIL="you@example.com"
    export NEMLIG_PASSWORD="your-password"
    python nemlig_history.py                      # full scan -> usual_buys.json
    python nemlig_history.py --resume             # only fetch orders not seen before
    python nemlig_history.py --max-orders 50      # stop after 50 orders (quick test)
    python nemlig_history.py --out mybuys.json    # custom output path

Credentials are read from NEMLIG_EMAIL / NEMLIG_PASSWORD and are never written
to the output file. The output contains only product ids, names and your own
purchase counts. Everything runs locally on your machine.

Dependencies:
    pip install requests

NOTE: nemlig has no public API. This uses the same private website endpoints the
site itself calls, so it can break if nemlig changes them. It only ever READS
your history; it never orders, pays, or changes anything.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

import requests

# ── Credentials ────────────────────────────────────────────────────────────────
NEMLIG_EMAIL    = os.environ.get("NEMLIG_EMAIL", "")
NEMLIG_PASSWORD = os.environ.get("NEMLIG_PASSWORD", "")

# ── Endpoints ──────────────────────────────────────────────────────────────────
BASE            = "https://www.nemlig.com"
ANTIFORGERY_URL = f"{BASE}/webapi/user/antiforgerytoken"
TOKEN_URL       = f"{BASE}/webapi/user/token"
LOGIN_URL       = f"{BASE}/webapi/user/login"
ORDER_LIST_URL  = f"{BASE}/webapi/order/GetBasicOrderHistory"      # ?skip=&take=
ORDER_DETAIL_URL = f"{BASE}/webapi/v2/order/GetOrderHistory"       # /{order_id}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": BASE + "/",
    "Origin":  BASE,
}

PAGE_SIZE = 48          # orders per page in the list endpoint
POLITE_DELAY = 0.25     # seconds between detail requests (be gentle on a private API)
CHECKPOINT_EVERY = 10   # save progress every N newly-fetched orders


# ── Auth (same 3-step flow as nemlig_unit_price.py) ────────────────────────────
def login(email: str, password: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)

    # Step 1: antiforgery token
    try:
        r = session.get(ANTIFORGERY_URL, timeout=15)
        r.raise_for_status()
        af = r.json().get("antiForgeryToken") or r.json().get("token") or r.text.strip().strip('"')
    except Exception as e:
        sys.exit(f"Login step 1 (antiforgery) failed: {e}")

    session.headers["X-XSRF-TOKEN"] = af
    session.headers["RequestVerificationToken"] = af

    # Step 2: bearer token
    try:
        r = session.post(TOKEN_URL, json={"username": email, "password": password}, timeout=15)
        r.raise_for_status()
        data = r.json()
        bearer = data.get("access_token") or data.get("accessToken") or data.get("token")
    except Exception as e:
        body = getattr(r, "text", "")[:300] if "r" in dir() else ""
        sys.exit(f"Login step 2 (token) failed: {e}\n{body}")

    if bearer:
        session.headers["Authorization"] = f"Bearer {bearer}"

    # Step 3: login (sets the session cookie)
    try:
        r = session.post(LOGIN_URL, json={"username": email, "password": password}, timeout=15)
        r.raise_for_status()
    except Exception as e:
        body = getattr(r, "text", "")[:300] if "r" in dir() else ""
        sys.exit(f"Login step 3 (login) failed: {e}\n{body}")

    return session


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


def order_date_of(o: dict):
    return _first(o, "OrderDate", "orderDate", "Date", "date", "DeliveryDate", default="")


# ── Fetch ──────────────────────────────────────────────────────────────────────
def iter_order_summaries(session, max_orders=None):
    """Yield order-summary dicts, paging with skip/take until exhausted."""
    skip, seen = 0, 0
    while True:
        r = session.get(ORDER_LIST_URL, params={"skip": skip, "take": PAGE_SIZE}, timeout=20)
        r.raise_for_status()
        page = _as_list(r.json())
        if not page:
            return
        for o in page:
            yield o
            seen += 1
            if max_orders and seen >= max_orders:
                return
        if len(page) < PAGE_SIZE:   # last (partial) page
            return
        skip += PAGE_SIZE


def fetch_order_lines(session, order_id):
    """Return the product line items of one order, defensively."""
    r = session.get(f"{ORDER_DETAIL_URL}/{order_id}", timeout=20)
    r.raise_for_status()
    data = r.json()
    lines = data.get("Lines") or data.get("lines") or data.get("OrderLines") or []
    out = []
    for ln in lines:
        pid = _first(ln, "ProductNumber", "ProductId", "Id", "productNumber", "productId")
        if pid is None:
            continue
        out.append({
            "id": str(pid),
            "name": _first(ln, "ProductName", "Name", "Title", "productName", default=""),
            "quantity": _first(ln, "Quantity", "quantity", "Amount", default=0),
            "price": _first(ln, "Amount", "Price", "LineTotal", "amount", default=None),
        })
    return out, data


# ── Aggregate ──────────────────────────────────────────────────────────────────
def new_store():
    return {
        "generated_at": None,
        "orders_scanned": 0,
        "lines_scanned": 0,
        "scanned_order_ids": [],
        "products": {},   # id -> {name, order_count, total_quantity, first_bought, last_bought, last_price}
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
                "last_price": ln["price"],
            }
        else:
            p["order_count"] += 1
            p["total_quantity"] = round(p["total_quantity"] + qty, 3)
            if ln["name"]:
                p["name"] = ln["name"]           # keep the most recent name
            if order_date and order_date > (p["last_bought"] or ""):
                p["last_bought"] = order_date
                p["last_price"] = ln["price"]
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
    session = login(NEMLIG_EMAIL, NEMLIG_PASSWORD)
    print("Logged in. Reading order list…")

    fetched = 0
    try:
        for summary in iter_order_summaries(session, max_orders=args.max_orders):
            oid = order_id_of(summary)
            if oid is None:
                continue
            if str(oid) in already:
                continue
            odate = order_date_of(summary)
            try:
                lines, raw = fetch_order_lines(session, oid)
            except requests.HTTPError as e:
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
