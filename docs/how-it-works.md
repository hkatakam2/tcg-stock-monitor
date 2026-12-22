# How the TCG Stock Monitor Works (Plain English)

Yes — the monitor compares the **current run** against the **previous run** to detect changes.

Think of the system as having two parts:
- **What's on the websites right now:** `latest_scrape.json`
- **The monitor's memory of previous runs:** the 5 files inside `baselines/` (one file per monitored page)

---

## The 3 Steps of Every Run

### 1. Take a fresh snapshot of all 5 pages
The browser visits the 5 store pages, reads each product's title, price, and whether it is **In Stock** or **Sold Out**, and saves everything into `latest_scrape.json`.

### 2. Compare the fresh snapshot against the saved memory
`monitor.py` opens each page's saved file in `baselines/` and compares every product one by one:
- **Sold Out before → In Stock now:** triggers a **Restock** alert.
- **Never seen before + In Stock:** triggers a **New In-Stock Listing** alert.
- **Never seen before + Sold Out:** triggers an **Other New Listing** alert.
- **Same status as before** (still In Stock, or still Sold Out): **no alert**.

### 3. Save the updated memory for the next run
After comparing, `monitor.py` updates the 5 files in `baselines/` with the latest statuses so the *next* run compares against *this* run.

---

## Built-In Safety Rules

- **If a page fails to load:** `monitor.py` does **not** touch that page's file in `baselines/` (so an empty or broken scrape never wipes out its memory). Instead, it records the failure and increments `consecutive_errors` in `run_health.json`.
- **If an older product drops off page 1:** `monitor.py` keeps that product in `baselines/` instead of deleting it, so you don't get a fake "brand new item" alert if it reappears later.

---

## What Each File Is For

| File / Directory | Plain-English Role |
| :--- | :--- |
| `targets.json` | The list of the 5 store pages to watch and how to read each site. |
| `latest_scrape.json` | The fresh snapshot from the most recent run (what's on the sites right now). |
| `baselines/` | The monitor's saved memory — one JSON file per monitored page (`<site>-<collection>.json`). |
| `monitor.py` | The program that compares `latest_scrape.json` to `baselines/`, reports alerts, and updates memory. |
| `run_health.json` | Tracks whether each page succeeded or failed (`consecutive_errors`, `last_success_at`, `last_error`). |

---

## What "0 Alerts" Means

When a run reports **0 alerts**, it means every product in `latest_scrape.json` matched what was already saved in `baselines/` — nothing restocked and nothing new was listed since the previous run.
