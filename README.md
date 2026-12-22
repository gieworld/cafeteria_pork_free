# 🍽️ KIT Pork-Free Guide

A weekly pork-free guide to the Kumoh National Institute of Technology cafeterias, for students who don't eat pork.

**Dashboard:** https://gieworld.github.io/cafeteria_pork_free/

> ⚠️ **Pork-free guide only — not halal certified.** It checks for pork, nothing else. Always confirm at the counter.

## What it shows

Mon–Fri for three cafeterias, each dish in English with the Korean name from the counter sign:

| Dashboard name | Korean | Page |
|---|---|---|
| Set Meal | 정찬식당 | `restaurant02.do` |
| A La Carte | 일품식당 | `restaurant01.do` |
| Snack Bar | 분식당 | `restaurant04.do` |

A "SERVING NOW" box on today's tab shows what is open right now. The **WEEK** tab puts all five days on one page: what can be eaten and what to ask about.

## How it works

1. **Windows Task Scheduler** on the maintainer's PC runs `update_menu.bat` every hour from 08:00 to 12:00. The kumoh.ac.kr site posts each new week at no fixed hour, so one early run can miss it.
2. `scripts/gen_menu.py` scrapes the three pages. **If the menu hasn't changed, it stops there** — no AI call. A week the AI answered only partly is saved but not marked done, so the next hourly run tries again.
3. If it has changed, it makes one AI call for the whole week:
   - `gemini-4-hydrogen` → `gemini-3.8-flash` → `gemini-3.6-flash` → `nvidia/nemotron-3-ultra-550b-a55b:free` (OpenRouter), 2 attempts each (`MODELS` in `scripts/halal_lib.py`).
   - The last one is a different company on purpose: Gemini's "high demand" 503s hit every Gemini model at once. It passed the hand-checked week but takes ~8 minutes.
   - Free Gemini tier: about 5 requests/minute and 20/day **per model**. An unchanged menu makes no AI call; a changed one makes two (the week, then the pork check).
4. The result is checked in code before it is saved. Dishes the cafeteria itself marks with `*` (돈육 포함) are moved out of the safe lists, whatever the AI said.
5. **Pork check per dish:** every orderable dish, every Set Meal / breakfast main dish and every Set Meal side is searched on the web with Tavily (`TAVILY_API_KEY`, optional, free 1,000 searches/month), then one AI call grades it `pork` / `ask` / `ok` with a one-line reason. Search results are cached per dish in `.cache/search_cache.json` (gitignored), so a dish is searched once ever: a normal week costs ~10-40 of the 1,000 free monthly credits, and a failed run that retries hourly costs nothing extra. Code then applies the hard rules: a name that says pork (돼지, 제육, 삼겹, 돈가스, 순대, ...) is certain pork and skips the search; `corrections.json` overrides the AI (`status`: `unsafe` = pork, `suspicious` = never safe, `ask` = always ask, `safe` = pork-free; matched on the English name or the optional `ko` Korean name, most specific wins); and a dish the cafeteria starred (or the first pass called pork) never comes down further than `ask` — the `*` is sometimes wrong, but a web recipe can't prove this kitchen's version is pork-free. The dashboard shows SAFE OPTIONS / ASK AT COUNTER / CONTAINS PORK (judged-only ones tagged LIKELY), and a Set Meal whose main is `ask` gets verdict `ASK`. Set Meal sides are split into eat / ask at counter / skip, each with its reason; a tray is `SAFE` only when the main and every side are `ok`, otherwise `WORTH IT`.
6. **Sold together:** the verdicts are checked against the raw menu once more. A `*` between two names means "with", not pork, and such a combo is only as good as its worst part: half of `온메밀국수*찐만두` listed alone is `ask`, and when the A La Carte hall only serves the Set Meal tray (Christmas special), its sides are not listed as if they could be ordered alone.
7. `data/menu_data.json` is committed and pushed, and GitHub Pages publishes `index.html`.

Output of scheduled runs goes to `update.log`. Note that the batch file pushes **every** local commit on `main`, so anything committed locally goes live on the next run.

## Setup

1. Create the virtual environment and install dependencies:
   ```bash
   python -m venv venv
   venv\Scripts\pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in:
   - `GEMINI_API_KEY` — https://aistudio.google.com/app/apikey
   - `OPENROUTER_API_KEY` — https://openrouter.ai/keys. Free models may also need *free-model providers* allowed at https://openrouter.ai/settings/privacy, or calls fail with "No endpoints found matching your data policy".

   - `TAVILY_API_KEY` (optional) — https://app.tavily.com. Without it the pork check runs on the AI's general knowledge only.

   Either AI key alone works; models without a key are skipped.
3. Right-click `setup_auto_update.bat` → **Run as administrator** → choose **1**.

The task only runs while you are logged in to Windows. To update by hand, run `update_menu.bat`.

## Checking it works

- **Last scheduled run:** read `update.log`.
- **Schedule:** `schtasks /query /tn "KumohPorkFree_AutoUpdate" /v /fo LIST`
- **Parsing and safety logic:** `python scripts/halal_lib.py` (self-check: pork markers, dates, enforcement, retry order)
- **Dashboard logic:** open the dashboard, then run `selfCheck()` in the browser devtools console.

## Fixing a wrong translation

Every dish, Set Meal sides included, shows its Korean name next to the English, so a bad translation is visible. To stop one coming back, add the Korean word to `glossary.json` under `terms` with the English to use. Keep the key specific: `세발` alone would also match 세발낙지 (small octopus). The pork verdict never depends on the English: search and the pork judge read the Korean name.

## Changing the AI model

Test before editing `MODELS` in `scripts/halal_lib.py`:

```bash
# Hand-checked week: must PASS (includes an unmarked 순대 and a decorative *개강특식*)
python -u scripts/eval_models.py --week=2026-08-31 <model>

# This week, compared with the current menu_data.json
python -u scripts/eval_models.py --ref-file=data/menu_data.json <model>
```

A model should PASS the ground truth, list **0** pork dishes as safe (`DANGEROUS`), and keep Korean names intact. Raw outputs land in `.eval/`.

## Files

| File | Purpose |
|---|---|
| `index.html` | The dashboard |
| `data/menu_data.json` | This week's analysis (published) |
| `scripts/gen_menu.py` | Scrape → analyze → save |
| `scripts/halal_lib.py` | Scraper, prompt, model calls, pork-marker enforcement |
| `scripts/eval_models.py` | Test a model before switching to it |
| `corrections.json` | Manual food corrections fed to the AI |
| `glossary.json` | Korean menu words the AI got wrong, with the English name to use (e.g. 세발무침 is sea sandwort, not chives). Only words in the week's menu are sent to the AI |
| `update_menu.bat` | One update run, plus commit and push |
| `setup_auto_update.bat` | Installs the hourly scheduled task |

---

Made for Kumoh international students 🌍
