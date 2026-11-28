# AutomateNemlig — project briefing

Personal tool for grocery shopping at nemlig.com (Danish online supermarket).
The owner works on Windows (PowerShell), repo at `C:\gitRepos\AutomateNemlig`,
active branch `claude/nemlig-price-comparison-Vxrqk`.

## Goal (current focus)

Paste a recipe shopping list from **Cookidoo** → for each item find the right
product in the right amount on nemlig → **prefer the products the owner has
bought before** (6 years of nemlig order history) → fill the nemlig basket.
The owner then reviews/swaps in the nemlig app and pays themselves.

This is done by the project skill `.claude/skills/cookidoo-to-nemlig/` running
in a **local** Claude session, using the **handle-mcp** server (registered in
`.mcp.json`) plus the history file `usual_buys.json`.

## What's in the repo

| Path | What |
|---|---|
| `nemlig_history.py` | Pages the owner's full nemlig order history → `usual_buys.json` (product id → name, order_count, total_quantity, first/last_bought ISO dates, last_amount). Read-only. Run: `python nemlig_history.py` (full) / `--resume` (new orders only). Needs env vars `NEMLIG_EMAIL`, `NEMLIG_PASSWORD`. |
| `usual_buys.json` | The owner's purchase history map. **Personal data — gitignored, never commit it.** Products sorted most-bought first. Large: search it, don't read it whole. |
| `.mcp.json` | Registers handle-mcp (`uvx handle-mcp@latest`). Its nemlig login is stored by `uvx handle-mcp@latest login nemlig` (not in this repo). |
| `index.html`, `app.js`, `style.css` | Earlier zero-install web app (GitHub Pages at aminghadirian.github.io/AutomateNemlig): reformats Cookidoo lists, translates EN/DE→DA, finds cheapest per amount, shows link panels. No login/basket (browser CORS prevents it). Keep working; not the focus now. |
| `nemlig_unit_price.py` | Old CLI. Its login uses nemlig endpoints that no longer exist (`/webapi/user/antiforgerytoken` → 404). Not needed now; `nemlig_history.py` has the working login. |

## Hard rules

- **Never order or pay.** Only fill the basket; the owner pays on nemlig.com.
- **Never commit credentials or `usual_buys.json`.** Credentials only via env vars.
- nemlig has no public API; everything uses its private website endpoints and can
  break. Current login flow (Nov 2026): `GET /webapi/Token` → `GET /webapi/AntiForgery`
  → `POST /webapi/login` → refresh tokens; Bearer lives ~5 min, renew on 401.
- Cookidoo pastes come in two formats: phone (name line, then amount line) and
  laptop (`name amount unit` on one line, sometimes indented, with `½`, ranges
  like `2 - 3 tbsp`, units like `stk.`). Items mix English, German and Danish.

## History (for context)

Built over a long session: web app (search via CORS proxy, cheapest-per-amount,
Cookidoo reformat, translation, link panels instead of multi-tab `window.open`
because Chrome/Edge block it), then switched to an agent approach inspired by
github.com/NJohansen/handle-mcp: the server finds/prices/fills, the agent picks
— using the owner's history instead of hard-coded "cheapest" rules.
