# TCG Stock & Restock Monitor — A First-Principles Guide

This repository tracks Trading Card Game (TCG) product pages for two things that matter when buying limited releases:

1. **New listings** — products that have never been seen before.
2. **Restocks** — known products that transitioned from **out of stock** to **in stock**.

This document is written so **anyone** can understand the problem from first principles first, and then see how every file in this repository solves a specific piece of it.

---

## Part 1 — Inventory Monitoring from First Principles

If you strip away frameworks, cloud services, and AI agents, *every* stock/restock monitor—from a 50-line hobby script to commercial sneaker or GPU drop trackers—is just a loop over **four universal building blocks**:

### 1. A Clock (Scheduler)
Something has to wake up and ask *"should I check right now?"* on a cadence (every minute, every 5 minutes, or every hour).
- Examples: `cron`, macOS `launchd`, GitHub Actions, a `while True` loop with `sleep`, or Antigravity's schedule sidecar.

### 2. A Fetcher & Parser (Turning a Webpage into Structured Rows)
Websites are built for human eyes, not programs. The fetcher retrieves a page and extracts a clean list of records shaped like:

```text
(product_id, title, url, price, availability)
```

There are **three tiers** of fetching, from simplest to heaviest:

| Tier | How It Works | Pros | Cons |
| :--- | :--- | :--- | :--- |
| **Tier 1: Direct JSON / API** | Request a structured endpoint (e.g., Shopify's `/collections/<handle>/products.json`) over plain HTTP. | Fastest (milliseconds), zero UI fragility, tiny bandwidth. | Not every store exposes stock accurately or leaves endpoints open. |
| **Tier 2: Static HTML Parsing** | Fetch raw HTML and extract fields with CSS selectors (e.g., BeautifulSoup). | Fast and lightweight; works well for server-rendered grids like Layton Gaming's `#Collection ul.grid--view-items`. | Breaks if products are loaded later by JavaScript. |
| **Tier 3: Real / Headless Browser** | Load the page in a browser engine (Playwright, Puppeteer, or an agent browser) and wait for JS to render the DOM. | Handles client-side widgets (like Hobbiesville's `.store-pass-product` cards) and dynamic layouts. | Slower, heavier on CPU/memory. |

### 3. A State & Diff Engine (Memory)
A single snapshot only tells you *what is on the page right now*. It cannot tell you what **changed**.

By saving the previous snapshot (the **baseline**) and comparing the new scrape against it, you detect **state transitions**:

- **`unseen → seen`** = **New listing** (split into *new in-stock* vs. *new other* so buyable items stand out).
- **`out_of_stock → in_stock`** = **Restock** (usually the highest-priority alert).
- **`in_stock → in_stock`** = No change (stay quiet).
- **`in_stock → out_of_stock`** = Sold out (update state silently so you can catch the next restock).

### 4. A Notifier (Delivery)
When the diff finds something actionable, surface it—ordered by urgency:
1. Restocks
2. New in-stock listings
3. Other new listings (e.g., listed as Sold Out / Notify Me)
4. Errors (so you know if a monitor went blind)

---

### Real-World Failure Modes That Break Naive Scrapers

Writing a quick scraper takes 10 minutes. Keeping it trustworthy for weeks requires handling these failure modes:

1. **Unstable URLs cause duplicate alerts.**
   Stores frequently append tracking parameters (`?srsltid=...`, `?variant=123`), change capitalization, URL-encode characters (`%20`, `%3A`), or prefix links with `/collections/<name>/products/...`. If you use the raw URL as the product key, the same box looks "brand new" every time a query parameter changes.
   *Fix:* Canonicalize to a **normalized product handle**.

2. **Tricky availability strings cause false positives.**
   A naive `if "in stock" in text:` matches `"Not in stock"`. A naive `if "available" in text:` matches `"Unavailable - Notify Me"`.
   *Fix:* Always check **out-of-stock** phrases *before* **in-stock** phrases.

3. **Transient `"unknown"` scrapes trigger fake restocks.**
   If a page partially renders and one card fails to show its stock badge, marking it `"unknown"` and overwriting `"in_stock"` can distort history.
   *Fix:* If a scrape returns `"unknown"` for an item whose previous status is already known (`"in_stock"` or `"out_of_stock"`), **preserve the known status**.

4. **Top-30 pagination churn.**
   Collection pages usually show only the top 30 items sorted by *Recently Added*. When item #30 gets pushed off the page and later returns to the top 30, a naive diff that deletes missing items from the baseline would alert it as "brand new" all over again.
   *Fix:* **Retain older baseline items** that weren't in the current top-30 scrape.

5. **One broken site corrupts or blocks healthy sites.**
   If site A times out or returns malformed markup, a single monolithic run might crash before checking site B—or overwrite site A's baseline with an empty list (which would then trigger 30 fake "new item" alerts on the next healthy run).
   *Fix:* **Per-target error isolation**. On error, never touch that target's baseline; record `consecutive_errors` in a health file and keep processing the other targets.

6. **Crashes or overlapping runs corrupt JSON state.**
   Writing directly with `open("baseline.json", "w")` truncates the file first. If a crash happens mid-write—or two runs overlap—you end up with a half-written, unreadable JSON file.
   *Fix:* **Exclusive file locking** (`fcntl.flock`) + **atomic writes** (write to temp file → `flush()` → `os.fsync()` → `os.replace()`).

---

## Part 2 — Architecture Overview

This project intentionally **decouples fetching from diffing**:

```text
┌─────────────────────────────────────────────┐
│  Antigravity Schedule Sidecar               │
│  (CRON_TZ=America/Los_Angeles 0 * * * *)    │
└─────────────────────┬───────────────────────┘
                      │ triggers agentapi new-conversation
                      ▼
┌─────────────────────────────────────────────┐
│  Parallel Browser Scrapers                  │
│   • Hobbiesville (3 collection URLs)        │
│   • Layton Gaming (2 collection URLs)       │
│   (1 retry after 10s on failed/empty page)  │
└─────────────────────┬───────────────────────┘
                      │ writes snapshot
                      ▼
             latest_scrape.json
                      │
                      ▼
┌─────────────────────────────────────────────┐
│  monitor.py batch-diff (pure Python stdlib) │
│   • zero network calls                      │
│   • fcntl.flock + atomic temp/fsync/replace │
│   • per-target error isolation              │
└──────────┬────────────────────┬─────────────┘
           │                    │
           ▼                    ▼
     baselines/*.json      run_health.json
   (tracked inventory)  (consecutive_errors)
           │
           ▼
   Prioritized Alert Summary
   (Restocks → New In-Stock → Other New → Errors)
```

### Why keep `monitor.py` pure (no network calls)?
- **Easy to test:** You can verify every edge case in milliseconds with local temp directories and zero internet access.
- **Easy to swap:** If you ever replace the browser fetcher with a Playwright script or a direct Shopify JSON fetcher, `monitor.py` and `targets.json` do not need to change at all.
- **Safe to run:** The diff engine only reads config/input JSON and writes local state files.

---

## Part 3 — How the Current Code Implements Each Piece

### 1. `targets.json` — Declarative Configuration
Instead of hardcoding URLs and CSS selectors inside Python logic, everything about *what* to watch and *how* to read each site lives in [`targets.json`](targets.json):

- **Retry policy:** `"retry_wait_seconds": 10`, `"max_retries": 1`.
- **Health file:** `"health_file": "run_health.json"`.
- **Per-site extraction rules (`"sites"`):**
  - **`hobbiesville`** (`https://www.hobbiesville.com`): Waits for visible `.store-pass-product` cards matching `rect.width > 50 && rect.height > 50 && rect.left >= 0`, ignores `.shopify-collection-seo-results__list`, confirms `Sort: Recently Added`, and sets `"require_results_counter": false` so smaller collections (`<=30` items, like Collection Boxes) don't fail unnecessarily.
  - **`laytongaming`** (`https://laytongaming.com`): Confirms `select#SortBy == "created-descending"`, reads `.filters-toolbar__product-count`, extracts rows from `#Collection ul.grid--view-items > li.grid__item--collection-template` (`a.grid-view-item__link`, `.grid-view-item__title`, `dl.price`), and marks an item `"Sold Out"` if `dl.price.price--sold-out` or a visible `.price__badge--sold-out` is present (otherwise `"In Stock"`).
- **Monitored targets (`"targets"`):** 5 collections, each with a stable `id`, `site`, human-readable `name`, `url`, and a **relative `state_file`** (`baselines/hobbiesville-mtg-all.json`, `baselines/hobbiesville-mtg-booster-boxes.json`, `baselines/hobbiesville-mtg-collection-boxes.json`, `baselines/laytongaming-magic-online.json`, `baselines/laytongaming-pokemon-online.json`).

### 2. `monitor.py` — The State & Diff Engine
Written using **Python 3 standard library only** (compatible with Python 3.9+, zero third-party packages, zero network calls).

Key functions and how they prevent the failure modes from Part 1:

- **`resolve_path(config_path, rel_or_abs)`**
  Resolves relative `state_file` and `health_file` paths relative to `targets.json`'s directory rather than the caller's current working directory. That means running `monitor.py` from anywhere always updates the same state files.

- **`normalize_handle(url_or_handle)`**
  Uses `urllib.parse.urlsplit` to drop query strings and fragments, splits the path, grabs the segment immediately after `/products/` (or the last non-empty segment for bare handles), and returns `unquote(seg).strip().lower()`.
  - `https://www.hobbiesville.com/collections/mtg/products/MTG-Booster%20Box/?variant=123` → `"mtg-booster box"`
  - `https://laytongaming.com/products/Final-Fantasy-Play-Box/` → `"final-fantasy-play-box"`

- **`normalize_availability(raw)`**
  Lowercases and collapses whitespace, then checks **`OUT_OF_STOCK_TERMS` first** (`"out of stock"`, `"sold out"`, `"unavailable"`, `"notify me"`, `"not in stock"`, `"backorder"`, `"coming soon"`, etc.) before checking **`IN_STOCK_TERMS`** (`"in stock"`, `"available"`, `"add to cart"`, `"buy now"`, `"pre-order"`, etc.). Anything else returns `"unknown"`.

- **`_dedupe_items(raw_items, default_site, base_url)`**
  If the same product handle appears more than once in a single scrape, it merges duplicates using `AVAILABILITY_RANK` (`in_stock: 2 > out_of_stock: 1 > unknown: 0`), and backfills missing `price`/`title`/`url` fields.

- **`file_lock(lock_path)` & `atomic_write_json(path, payload)`**
  - `file_lock` acquires an exclusive advisory lock (`fcntl.flock(fd, fcntl.LOCK_EX)`) on `.monitor.lock` next to `targets.json`, preventing overlapping runs from clobbering each other.
  - `atomic_write_json` writes JSON to a `NamedTemporaryFile` in the **same directory**, calls `flush()` and `os.fsync()`, and then swaps it into place with `os.replace()`. Because `os.replace()` is atomic on the same filesystem, readers always see either the complete old file or the complete new file—never a half-written one.

- **`batch_diff(config_path, input_data, allow_init=False)`**
  Accepts either `{"targets": {"<id>": {"items": [...], "error": null}}}` or a list of `{"target_id": "<id>", ...}` objects. For each target:
  1. **Error isolation:** If `error` is truthy, `ok` is `False`, `items` is missing/invalid, or item parsing fails, it leaves that target's baseline untouched, increments `consecutive_errors` in `run_health.json`, records `last_error` / `last_error_at`, and moves on to the remaining targets.
  2. **First-time seeding (`--allow-init`):** When a baseline file doesn't exist yet, failing without `--allow-init` protects you from accidentally wiping/re-seeding due to a typo or wrong path. Passing `--allow-init` creates the baseline cleanly with `0` alerts.
  3. **Diffing existing baselines:**
     - Unseen handle → added to `new_in_stock` (if `in_stock`) or `new_other`.
     - Known handle with `scraped == "unknown"` and known previous status → **preserves previous status** (`preserved_unknown_count` incremented).
     - Known handle transitioning `out_of_stock → in_stock` → added to `restocks`.
     - Older baseline handles missing from the current scrape are **retained** in the file so they won't re-alert later.
  4. **Health tracking:** On success, resets `consecutive_errors` to `0`, clears `last_error`, and sets `last_success_at` in `run_health.json`.

- **`get_status(config_path)` (`status` CLI command)**
  Read-only inspection of every configured target: baseline existence, `updated_at`, total tracked item count, counts broken down by `in_stock` / `out_of_stock` / `unknown`, and health metrics (`consecutive_errors`, `last_success_at`, `last_error`, `last_error_at`).

### 3. `test_monitor.py` — Isolated Unit Tests
Uses Python's built-in `unittest` and `tempfile.TemporaryDirectory()` so tests never touch your real baselines or `run_health.json`. It covers 6 test cases:
1. `test_resolve_path_relative_to_config_dir` — relative path resolution works from any working directory.
2. `test_normalize_handle` — query strings, `/collections/.../products/...`, URL encoding, uppercase, trailing slashes, bare handles, and invalid URLs.
3. `test_normalize_availability_out_of_stock_precedence` — out-of-stock phrases beat in-stock phrases (`"Unavailable - Notify Me"`, `"Not in stock"`).
4. `test_missing_baseline_requires_allow_init` — missing baseline errors without `--allow-init`, then seeds cleanly with `--allow-init` and resets `consecutive_errors`.
5. `test_batch_diff_detects_new_restock_preserves_unknown_and_retains_offpage` — new in-stock, new out-of-stock, restock transition, preserving known status on `unknown`, and retaining off-page items.
6. `test_error_isolation_and_consecutive_errors_and_no_tmp_files` — errored target baseline stays untouched while healthy target updates, `consecutive_errors` increments properly, `get_status` reports accurately, and no `.tmp` files are left behind.

### 4. Antigravity Sidecar (`~/.gemini/config/sidecars/tcg-stock-monitor/sidecar.json`)
A **sidecar** is a local background helper process supervised by the Antigravity App. Because a normal chat turn ends once the agent replies, scheduled automations use `"builtin": "schedule"` to run a cron clock in the background:

- **Schedule:** `"CRON_TZ=America/Los_Angeles 0 * * * *"` (top of every hour, Pacific time).
- **Action:** Launches `agentapi new-conversation` with a self-contained prompt that reads `targets.json`, scrapes both sites in parallel via browser subagents (retrying once after 10s on failure/empty), writes `latest_scrape.json`, runs `monitor.py batch-diff --allow-init`, and reports alerts (**Restocks first**, then **New In-Stock**, then **Other New**, then errors).
- **Least-privilege permissions (`agent_permissions.access_grants`):**
  - `read_file(/Users/hemakatakam/Projects/tcg-stock-monitor)`
  - `write_file(/Users/hemakatakam/Projects/tcg-stock-monitor)`
  - `command(python3 /Users/hemakatakam/Projects/tcg-stock-monitor/monitor.py)`
  - `execute_url(hobbiesville.com)`
  - `execute_url(laytongaming.com)`
- **Safety:** Newly created sidecars start **disabled** until you explicitly review and enable them in the Antigravity Automations tab.

---

## Part 4 — Running, Testing, and Going Standalone

### Common Commands

```bash
# Run the unit test suite
python3 -m unittest discover -s /Users/hemakatakam/Projects/tcg-stock-monitor -v

# Check current baselines and health (read-only)
python3 /Users/hemakatakam/Projects/tcg-stock-monitor/monitor.py status \
  --config /Users/hemakatakam/Projects/tcg-stock-monitor/targets.json

# Diff a scrape file against baselines (seeding missing baselines if --allow-init is passed)
python3 /Users/hemakatakam/Projects/tcg-stock-monitor/monitor.py batch-diff \
  --config /Users/hemakatakam/Projects/tcg-stock-monitor/targets.json \
  --input /Users/hemakatakam/Projects/tcg-stock-monitor/latest_scrape.json \
  --allow-init
```

### What's Tracked in Git vs. Ignored
See [`.gitignore`](.gitignore):
- **Committed:** code, config, tests, and this guide (`monitor.py`, `targets.json`, `test_monitor.py`, `README.md`, `.gitignore`, `baselines/.gitkeep`).
- **Ignored (local runtime state):** `.monitor.lock`, `baselines/*.json`, `run_health.json`, `latest_scrape.json`, `__pycache__/`, `*.pyc`, `*.tmp`.

### Running This Without Antigravity
You do **not** need Antigravity or an LLM to run this monitor. Because `monitor.py` and `targets.json` are standalone, you can swap out only the scheduler + fetcher + notifier:

1. **Fetcher:** Write a small script using Playwright (for JS-rendered pages like Hobbiesville) and/or `urllib`/BeautifulSoup (for static HTML or Shopify JSON) that outputs the same `latest_scrape.json` shape.
2. **Runner:** Have it invoke `python3 monitor.py batch-diff --config targets.json --input latest_scrape.json`.
3. **Notifier:** When `restock_count > 0` or `new_in_stock_count > 0`, POST the alerts to a Discord/Slack webhook, Pushover, email, or macOS notification.
4. **Scheduler:** Register a `cron` job or macOS `launchd` plist to run it every 1–5 minutes.

| Approach | Speed & Cadence | Cost | UI Change Resilience | Setup Effort |
| :--- | :--- | :--- | :--- | :--- |
| **Standalone script + `launchd` + webhook** | Fast (seconds); easy to poll every **1–5 min** | \$0 (no LLM tokens) | More brittle if CSS/DOM changes | Higher (Playwright, plist, webhook) |
| **Antigravity sidecar + browser agent** | Slower; best for **hourly** checks | Uses model tokens per run | Agent can adapt to minor UI quirks | Lowest (scheduler, browser, logs built in) |
