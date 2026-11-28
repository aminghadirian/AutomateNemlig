---
name: cookidoo-to-nemlig
description: Turn a pasted Cookidoo shopping list into a filled nemlig.com basket, preferring the products the owner has bought before (from usual_buys.json). Use when the user pastes a Cookidoo/recipe shopping list, or asks to fill the nemlig basket from a list.
---

# Cookidoo list → nemlig basket (using purchase history)

Goal: for every item on the list, put the product **the owner usually buys** into the
nemlig basket in the right amount. Fall back to a sensible new product only when there
is no history match. The owner reviews and pays — **never order or pay.**

Tools: handle-mcp (`compare_basket`, `search_products`, `get_cart`, `set_cart_quantities`)
with `store = "nemlig"` / `stores = ["nemlig"]`, and the file `usual_buys.json` in the
repo root.

## 0. Preconditions

- `usual_buys.json` exists in the repo root. If not, tell the owner to run
  `python nemlig_history.py` (needs `NEMLIG_EMAIL` / `NEMLIG_PASSWORD` set) and stop.
- handle-mcp is logged in: if a handle tool says the nemlig login is missing or expired,
  tell the owner to run `uvx handle-mcp@latest login nemlig` and stop.

## 1. Parse the list

Cookidoo pastes come in two shapes — handle both:
- **Phone:** item name on one line, amount on the next (`hazelnuts` / `100 g`).
- **Laptop:** `name amount unit` on one line, maybe indented (`  harissa 2 tsp`,
  `large eggs 3`, `cucumber ½`, `fresh bean sprouts 50 - 100 g`, `Løg 2 stk.`).
Drop category headers (`dairy products incl. butter`, `vegetables & fresh herbs`, …).
Fractions: `½` = 0.5, `1 ½` = 1.5. Ranges: use the **upper** end (don't run short).

## 2. Translate and normalise (you do this — no dictionary needed)

Items mix English, German and Danish. Turn each into a **Danish grocery search term plus
the amount needed**, the way compare_basket wants it ("hakket kylling 500 g", "æg 3 stk",
"agurk 1 stk"). Write the amount you need, not a pack size. Convert small kitchen units
sensibly (tsp/tbsp of a spice → the product itself, 1 stk; "7 sprigs coriander" →
"koriander 1 stk" bundle).

Mark items the owner most likely **already has** (salt, pepper, oil for frying, small
amounts of dried spices, flour/sugar in tiny amounts). Don't drop them silently — list
them in step 5 and let the owner say which to buy.

## 3. Look up the owner's usual products

`usual_buys.json` is large: **search it, don't read it whole.** For each Danish term,
use Grep (case-insensitive) on `usual_buys.json` for the key word(s), with context so you
see the id line above and the counts below, e.g. pattern `"name": ".*tomat` with
`-i`, `-B 1`, `-A 5`. Each product looks like:

```json
"5006443": {
  "name": "Tomater",
  "order_count": 4,
  "total_quantity": 6.0,
  "first_bought": "2024-02-11",
  "last_bought": "2026-11-03",
  "last_amount": "..."
}
```

Pick the history product that **means the same thing** as the list item (judge by
meaning, not just shared words: "cherry tomatoes" → a cherry/snack tomato product, not
"Tomatpuré"; "milk" for a recipe → the milk they usually buy). Prefer high `order_count`,
then recent `last_bought`. Recent and frequent beats old and rare. If nothing in the
history fits, the item is **new**.

## 4. Find current products and prices

1. Call `compare_basket(items=[...all Danish lines...], stores=["nemlig"])` once for the
   whole list. Each item returns up to 5 candidates with `id`, `quantity` (packs needed),
   `line_total`, `size_fits`, `name_match`, and a `sure` flag.
2. For each item choose, in this order:
   - a candidate whose `id` is the **history id** from step 3 → reason "bought N×";
   - else `search_products(query=<the history product's name>, stores=["nemlig"], limit=10)`
     and take the result whose `id` equals the history id (or, if the id changed, the
     same product name/brand) → work out packs needed from its size → reason "bought N×";
   - else (new item, or the history product is no longer sold) the best candidate:
     `size_fits` and a full `name_match` first, then the lowest `line_total` → reason
     "new — cheapest fit". If `sure` is false or nothing fits, mark it **"check"**.
3. If a history id never shows up in any search result, the ids may differ between the
   order history and the shop's search; match by product name instead and mention it.

## 5. Show the plan and confirm — before touching the basket

Show one table: list item → chosen product (link or id) → packs → price → reason
(`bought 12×` / `new — cheapest fit` / `check`). Under it list the "probably at home"
items and any "check" items. Ask the owner to confirm, skip items, or swap. Do not write
to the basket until they confirm.

## 6. Fill the basket

1. `get_cart(store="nemlig")` to see what is already there.
2. `set_cart_quantities` takes **absolute** counts, so for each chosen id send
   **existing count in the cart + packs to add**. If two list items chose the same
   product, add their packs together. Don't touch products that are not on the plan.
3. Call `set_cart_quantities(store="nemlig", items={id: total, ...})` once.
4. Report per product whether it was added, the new basket total, and the cart `url`
   from the result. Remind the owner to review, swap anything, and pay on nemlig.com
   themselves.
