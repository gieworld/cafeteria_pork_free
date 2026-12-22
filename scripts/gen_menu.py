import os
import sys
import json
import warnings

# Silence warnings
warnings.filterwarnings("ignore")
os.environ['GRPC_VERBOSITY'] = 'ERROR'
os.environ['GLOG_minloglevel'] = '2'

from datetime import datetime

# Path setup - ensure we can import halal_lib from scripts/
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, SCRIPT_DIR)  # Add scripts/ to path for halal_lib

import halal_lib

DATA_FILE = os.path.join(BASE_DIR, "data", "menu_data.json")


def placeholder_day(day):
    """Fallback structure for a day the AI could not analyze, so the dashboard isn't missing it.

    Prices and times are deliberately EMPTY. They used to be hardcoded, which the
    dashboard's "serving now" box then read as a real service window and turned
    into confident claims about a day we know nothing about. Empty strings make
    that box stay quiet, which is the honest answer here.
    """
    return {
        "day": day,
        "cafeterias": [
            {
                "name": "Set Meal",
                "type": "package",
                "meals": [
                    {"time": "Lunch", "price": "", "selling_time": "", "verdict": "NONE", "main_dish": "N/A", "safe_items": [], "ask_items": [], "skip_items": [], "reason": "Analysis failed - please check manually"}
                ]
            },
            {
                "name": "A La Carte",
                "type": "individual",
                "breakfast": {"price": "", "selling_time": "", "verdict": "NONE", "main_dish": "N/A", "reason": "Analysis failed"},
                "selling_time": "",
                "note": "Analysis failed - check the cafeteria page",
                "safe_options": [],
                "avoid": []
            },
            {
                "name": "Snack Bar",
                "type": "individual",
                "fixed_menu": True,
                "selling_time": "",
                "note": "Analysis failed - check the cafeteria page",
                "safe_options": [],
                "avoid": []
            }
        ]
    }


def main():
    print("=" * 50)
    print(f"🌍 KIT Pork-Free Generator - {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print("=" * 50)
    
    # Authenticate
    if not (os.getenv("GEMINI_API_KEY") or os.getenv("OPENROUTER_API_KEY")):
        print("❌ Missing API key! Set GEMINI_API_KEY and/or OPENROUTER_API_KEY in .env or secrets.")
        sys.exit(1)

    # 1. Fetch Menu
    print("📥 Fetching menus from Kumoh website...")
    try:
        full_menu = halal_lib.fetch_all_menus()
    except Exception as e:
        # Never analyze a partial/failed scrape: that used to overwrite good data.
        print(f"\n❌ Scraping failed: {e}")
        print("   Keeping existing menu_data.json untouched.")
        sys.exit(1)

    menu_hash = halal_lib.get_menu_hash(full_menu)
    menu_dates = halal_lib.parse_menu_dates(full_menu)
    if not menu_dates:
        # Not fatal - the menu itself is still usable - but say so, otherwise the
        # date-driven parts of the dashboard just go dark with no explanation.
        print("⚠️ Could not read any dates from the table header; the site's format may have changed.")
    
    # 2. Check for Changes (Optimization)
    print(f"🔑 Menu Hash: {menu_hash}")
    
    existing_data = {}
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                existing_data = json.load(f)
        except Exception as e:
            print(f"⚠️ Could not read existing {DATA_FILE}: {e}")


    old_hash = existing_data.get("menu_hash")
    
    if old_hash == menu_hash:
        print("\n✨ Menu has NOT changed. Skipping analysis & file update.")
        print(f"   (Local file already up to date with hash {menu_hash})")
        return

    # 3. Analyze ALL weekdays (Mon-Fri) in a single AI call
    # We want the dashboard to show the whole week
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]

    print("\n🤖 Menu CHANGED! Starting AI analysis...")
    print("   (Analyzing the whole week in 1 AI call)")

    analysis = halal_lib.analyze_week(full_menu, days)

    # 3b. Bail out if the call failed entirely - don't clobber good existing data
    if not analysis:
        print("\n❌ AI analysis failed. Keeping existing menu_data.json untouched.")
        sys.exit(1)

    # 3c. Second pass: search each dish and grade it pork / ask / ok
    print("\n🔎 Checking each dish's pork likelihood (web search + AI judge)...")
    judged = halal_lib.assess_pork(analysis, halal_lib.extract_pork_items(full_menu))
    halal_lib.apply_sold_together(analysis, full_menu)

    week_data = {}
    success_count = 0
    for day in days:
        result = analysis.get(day)
        if result:
            success_count += 1
            week_data[day] = result
        else:
            print(f"   ⚠️ No result for {day}, using placeholder structure")
            week_data[day] = placeholder_day(day)

        # Real date from the table header, so the dashboard can tell which week this is.
        if menu_dates.get(day):
            week_data[day]["date"] = menu_dates[day]

    # 4. Build Final JSON Structure
    output = {
        "updated_at": datetime.now().isoformat(),
        # Only a complete week earns the hash. A partial one is still saved (better
        # than last week's data), but without the hash the next hourly run retries
        # instead of skipping and leaving placeholder days up until the menu changes.
        # Same for a week the pork judge never graded: it would stay ungraded all week.
        "menu_hash": menu_hash if success_count == len(days) and judged else None,
        # Earliest date we parsed, not specifically Monday's: a week whose 월 column
        # is missing still knows when it starts.
        "week_start": min(menu_dates.values()) if menu_dates else None,
        "week_data": week_data
    }

    # 5. Save
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    if success_count < len(days):
        print(f"\n⚠️ Only {success_count}/{len(days)} days analyzed successfully; the rest use placeholder data.")
        print("   Menu hash not saved, so the next run analyzes again.")
    print(f"\n✅ Helper: Saved NEW analysis to {DATA_FILE}")
    print("=" * 50)

if __name__ == "__main__":
    main()
