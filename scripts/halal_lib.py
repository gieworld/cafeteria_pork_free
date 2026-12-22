import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
import json
import os
import re
import hashlib
import time
import html
from datetime import date
from dotenv import load_dotenv

# Load environment variables
load_dotenv()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# Tavily web search feeds the pork judge (assess_pork). Optional: without it the judge
# runs on general knowledge alone. Free plan: 1,000 searches/month, ~25 used per week.
# (Naver's search API was not offered for this account; Gemini search grounding 429s
# on a free key.)
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY")

URLS = {
    "Set Meal": "https://www.kumoh.ac.kr/ko/restaurant02.do",       # 정찬식당
    "A La Carte": "https://www.kumoh.ac.kr/ko/restaurant01.do",     # 일품식당
    "Snack Bar": "https://www.kumoh.ac.kr/ko/restaurant04.do",      # 분식당
}

def get_menu_hash(menu_text):
    """Generate hash of menu text to detect changes."""
    return hashlib.md5(menu_text.encode()).hexdigest()

# --- DATA FETCHING ---
def get_menu_text(url):
    """Scrapes the weekly menu table from the website.

    Raises on any failure. Returning an error *string* here used to feed
    "Error scraping: ..." to Gemini as if it were the menu, so the run
    "succeeded" and overwrote a good menu_data.json with garbage.
    """
    response = requests.get(url, timeout=15)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, 'html.parser')

    menu_table = soup.find('table')
    if not menu_table:
        raise ValueError(f"No menu table found at {url}")

    rows = menu_table.find_all('tr')
    if len(rows) <= 1:
        raise ValueError(f"Menu table at {url} has no data rows")

    menu_text = ""
    for row in rows:
        cols = row.find_all(['th', 'td'])
        row_data = [ele.text.strip().replace('\n', ' ') for ele in cols]
        menu_text += " | ".join(row_data) + "\n"

    return menu_text

def fetch_all_menus():
    """Fetches menus from all cafeterias and returns combined string."""
    print("📥 Fetching menus...")
    full_menu = ""
    for name, url in URLS.items():
        print(f"   - {name}...")
        full_menu += f"--- {name} ---\n{get_menu_text(url)}\n\n"
    return full_menu

def load_corrections():
    """Load manual corrections from corrections.json."""
    # corrections.json is in repo root (parent of scripts/)
    lib_dir = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(lib_dir)
    corrections_file = os.path.join(repo_root, "corrections.json")
    
    try:
        if os.path.exists(corrections_file):
            with open(corrections_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data.get("corrections", [])
    except Exception as e:
        print(f"Warning: Could not load corrections: {e}")
    return []

def glossary_for(menu_text):
    """glossary.json terms that occur in this menu: {korean: english}.

    The AI mistranslated 세발무침 as "seasoned chives"; a term fixed here stays fixed.
    Only the week's own terms go into the prompt, so the file can grow freely.
    """
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "glossary.json")
    try:
        with open(path, encoding="utf-8") as f:
            terms = json.load(f).get("terms", {})
    except (OSError, ValueError) as e:
        print(f"Warning: Could not load glossary: {e}")
        return {}
    return {ko: en for ko, en in terms.items() if ko in menu_text}


_KO_DAY_NAMES = {"월": "Monday", "화": "Tuesday", "수": "Wednesday",
                 "목": "Thursday", "금": "Friday", "토": "Saturday", "일": "Sunday"}


def parse_menu_dates(menu_text):
    """Map day name -> ISO date from the table header ("월(08.31)" -> "2026-08-31").

    The page omits the year, so pick the candidate year nearest today; that keeps
    a December->January week correct.
    """
    today = date.today()
    dates = {}
    # The (?:요일)? matters: without it, "월요일(08.31)" would match the trailing
    # 일 and silently file Monday under Sunday.
    for ko, mm, dd in re.findall(r"([월화수목금토일])(?:요일)?\s*\((\d{1,2})\.(\d{1,2})\)", menu_text):
        candidates = []
        for offset in (-1, 0, 1):
            try:
                candidates.append(date(today.year + offset, int(mm), int(dd)))
            except ValueError:
                pass  # e.g. Feb 29 in a non-leap candidate year
        if candidates:
            nearest = min(candidates, key=lambda d: abs((d - today).days))
            dates.setdefault(_KO_DAY_NAMES[ko], nearest.isoformat())
    return dates


def extract_pork_items(menu_text):
    """Dish names the cafeteria itself flagged with a LEADING "*".

    Site note: "*로 표시된 항목은 돈육이 포함된 메뉴입니다" (items marked * contain pork).
    Skips the two asterisk uses that are NOT pork flags:
      - wrapped on both sides, e.g. "*개강특식*" (semester-opening special) = decoration
      - eligibility footnotes, e.g. "*재학생만 해당" (enrolled students only)
      - glued between two names, e.g. "콩나물밥*달래장" = "A with B". Past menus have
        rice, a fried egg and sauces after it (*미니밥, *후라이, *양념장), so it can't
        mean pork (confirmed with the user 2026-12-22).
    """
    items = []
    # The closing star only counts as decoration when the wrapped text ENDS there.
    # A bare (\*?) made "*돈가스류/*카츠동" swallow the second item's star as its own
    # closer, so the decoration filter threw away BOTH dishes.
    # ponytail: the two footnote literals below are today's exact wording; a reworded
    # footnote leaks one non-dish into the list, which is fail-safe here (an extra
    # name in `avoid`, never a missing one). Generalize only if it actually happens.
    for token, trailing_star in re.findall(r"(?<![가-힣A-Za-z0-9)\]])\*([^\s*]+)(\*(?=\s|$))?", menu_text):
        if trailing_star:
            continue
        name = token.strip("()[]{}<>,.·:;&/")
        if not name or name == "로" or name.startswith("재학생"):
            continue
        if name not in items:
            items.append(name)
    return items


# Tried in order, each twice (ATTEMPTS_PER_MODEL). A "gemini-*" id goes to Google;
# anything else is an OpenRouter id.
# The last one is a different company on purpose: Gemini's "high demand" 503s hit
# every Gemini model at once. Eval 2026-12-17 (hand-checked week of 2026-08-31):
#   nemotron-3-ultra-550b-a55b:free  PASS, 0 starred dishes listed safe, 28/28 Korean
#                                    names kept; slow (~8.5 min for the week)
#   glm-5.3:free, gemma-4-31b-it:free  429 rate-limited every time
#   (nemotron-3-super-120b-a12b:free, the old fallback, left the free tier: 404)
# Free Gemini tier: ~5 RPM and ~20 requests/day PER MODEL. A changed menu costs one
# week call + one pork-judge call, so a normal day stays far below that.
MODELS = ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash",
          "nvidia/nemotron-3-ultra-550b-a55b:free"]
ATTEMPTS_PER_MODEL = 2


def _attempt_plan(models):
    """[m0, m0, m1, m1, ...]: a transient 503/429 gets a second try before moving on."""
    return [m for m in models for _ in range(ATTEMPTS_PER_MODEL)]


def _has_key(model):
    return bool(GEMINI_API_KEY if model.startswith("gemini") else OPENROUTER_API_KEY)


def _generate(model, prompt):
    """One JSON completion from whichever provider owns `model`; returns the raw text."""
    if model.startswith("gemini"):
        # Keep the client in a variable. A temporary Client() is garbage-collected
        # mid-request and closes its connection: "client has been closed".
        client = genai.Client(api_key=GEMINI_API_KEY)
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.1),
        )
        return response.text

    # OpenRouter is one OpenAI-shaped POST, so plain requests - no SDK needed.
    r = requests.post(
        OPENROUTER_URL,
        headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}"},
        json={
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
            "temperature": 0.1,
            # Reasoning tokens count against max_tokens. At 16000 with default effort,
            # dots-3-note-preview spent the whole budget thinking and returned no JSON
            # (finish_reason=length). Low effort plus headroom leaves room for the
            # ~8k-token week of JSON even if a provider ignores the effort hint.
            "reasoning": {"effort": "low"},
            "max_tokens": 32000,
        },
        timeout=600,  # read timeout; free-tier weeks have taken 139-508s
    )
    try:
        body = r.json()
    except ValueError:
        body = {}
    # OpenRouter can also return 200 with an "error" object when the upstream provider fails
    if r.status_code != 200 or "error" in body:
        message = (body.get("error") or {}).get("message") or r.text[:200]
        raise RuntimeError(f"OpenRouter {r.status_code}: {message}")

    choice = body["choices"][0]
    # finish/reasoning show whether a malformed week came from the budget running
    # out mid-JSON or from the model itself; a :free id can route to a variant.
    usage = body.get("usage") or {}
    print(f"   ↪ answered by {body.get('model', model)} (finish={choice.get('finish_reason')}, "
          f"tokens={usage.get('completion_tokens')}, "
          f"reasoning={(usage.get('completion_tokens_details') or {}).get('reasoning_tokens')})")
    if not choice["message"].get("content"):
        raise ValueError(f"{model} returned no content (finish_reason={choice.get('finish_reason')})")
    return choice["message"]["content"]


FIXED_MENU_CAFES = {"Snack Bar"}  # same short menu every weekday -> render collapsed


def _clean_ko(value):
    """Korean name the way the counter sign prints it: without the pork asterisk."""
    return str(value or "").strip().lstrip("*").strip()


def _coerce_dish(item):
    """Normalize one orderable dish to {"en": ..., "ko": ...}.

    The Korean name is what is actually printed on the counter sign, so it is
    the name a student points at. Bare strings (older data files, or a model
    that ignored the schema) still come through with an empty `ko`.
    """
    if isinstance(item, dict):
        return {"en": str(item.get("en") or item.get("menu") or "").strip(),
                "ko": _clean_ko(item.get("ko"))}
    return {"en": str(item).strip(), "ko": ""}


def _site_marked(ko, pork):
    """True when a site-"*"-marked dish is part of this Korean name.

    Substring, not equality: the model copies combos and set meals whole, e.g.
    "치킨크림스튜우동*핫바" (marked item: 핫바) or "일품정식(*돈사태찜)" (돈사태찜).
    Exact match let those through. Over-matching only moves a dish toward avoid.
    """
    ko = str(ko or "").replace("*", "")
    return bool(ko) and any(p in ko for p in pork)


def _coerce_day_result(day, result, pork_items=()):
    """Normalize one day's result and ENFORCE the site's own pork markers.

    Extracting the "*" markers in code and then only *asking* the model to
    respect them left the guarantee probabilistic. This is a food-restriction
    app, so the deterministic check belongs in the deterministic layer: a dish
    the cafeteria itself flagged never stays in a safe list.
    """
    result.setdefault("day", day)
    result.setdefault("cafeterias", [])  # a day dict without it used to blank the page
    pork = set(pork_items)

    for cafe in result["cafeterias"]:
        cafe["fixed_menu"] = cafe.get("name") in FIXED_MENU_CAFES

        # main_dish_ko never went through _coerce_dish, so it kept its leading "*".
        # Set Meal and breakfast verdicts used to skip the marker check entirely.
        breakfast = cafe.get("breakfast")
        for meal in cafe.get("meals", []) + ([breakfast] if isinstance(breakfast, dict) else []):
            if not isinstance(meal, dict) or not meal.get("main_dish_ko"):
                continue
            marked = _site_marked(meal["main_dish_ko"], pork)
            meal["main_dish_ko"] = _clean_ko(meal["main_dish_ko"])
            meal["site_marked"] = marked
            if marked and meal.get("verdict") in ("SAFE", "WORTH IT"):
                print(f"   🛑 Override: {meal.get('main_dish')} ({meal['main_dish_ko']}) is site-marked pork")
                meal["verdict"] = "NOT WORTH"

        # Set Meal sides now carry their Korean name too, so a mistranslation shows
        # next to the original, and a starred side can be checked like any dish.
        for meal in cafe.get("meals", []):
            if not isinstance(meal, dict):
                continue
            eat = [d for d in map(_coerce_dish, meal.get("safe_items", [])) if d["en"]]
            skip = [d for d in map(_coerce_dish, meal.get("skip_items", [])) if d["en"]]
            moved = [d for d in eat if _site_marked(d["ko"], pork)]
            for d in moved:
                print(f"   🛑 Override: side {d['en']} ({d['ko']}) is site-marked pork")
            meal["safe_items"] = [d for d in eat if d not in moved]
            meal["skip_items"] = skip + moved
            if moved and meal.get("verdict") == "SAFE":
                meal["verdict"] = "WORTH IT"

        if cafe.get("type") != "individual":
            continue

        safe, avoid = [], []
        for key in ("safe_options", "avoid"):
            for d in (_coerce_dish(it) for it in cafe.get(key, [])):
                if not d["en"]:
                    continue
                d["site_marked"] = _site_marked(d["ko"], pork)
                if d["site_marked"]:
                    if key == "safe_options":
                        print(f"   🛑 Override: {d['en']} ({d['ko']}) is site-marked pork")
                    avoid.append(d)
                else:
                    (safe if key == "safe_options" else avoid).append(d)
        cafe["safe_options"] = safe
        cafe["avoid"] = list({(d["en"], d["ko"]): d for d in avoid}.values())
    return result


def _build_week_prompt(menu_data, days, corrections_text, pork_items):
    day_list = ", ".join(days)
    glossary = glossary_for(menu_data)
    glossary_text = ("\nGLOSSARY (use exactly these English names for these Korean words):\n"
                     + "".join(f"- {ko}: {en}\n" for ko, en in glossary.items())) if glossary else ""
    pork_list = "\n".join(f"- {i}" for i in pork_items) if pork_items else "(none marked this week)"
    # One JSON object per day, keyed by day name, each matching the original per-day schema.
    return f"""
You are a PORK-FREE food assistant for foreign students in Korea who don't eat pork.

IMPORTANT: We are checking for PORK only, not full halal certification.
This is a PORK-FREE guide, not halal certification.

TARGET DAYS: {day_list}
Analyze EVERY one of these days from the weekly menu data below.

CONTEXT (three cafeterias):
- Set Meal (restaurant02, 정찬식당) = PACKAGE MEAL. Lunch only, ~6000 won. You get all dishes, cannot choose.
- A La Carte (restaurant01, 일품식당) = INDIVIDUAL ORDER. Rotating daily lunch/dinner specials (일품요리). A cheap breakfast (조식 / 천원의 아침밥) is served ONLY during regular semester and is often suspended during vacations/holidays.
- Snack Bar (restaurant04, 분식당) = SNACK COUNTER, individual order. Mostly a fixed short menu (udon, ramen, pork cutlet, sweet & sour chicken). Some days it shows "일품식당에서 주문 가능" (order at the A La Carte hall instead) or "미운영" (not operating) - on those days leave safe_options/avoid empty and say so in `note`.

SITE-MARKED PORK ITEMS (extracted mechanically from the cafeteria's own "*" markers - treat as ABSOLUTE truth):
{pork_list}
Every dish in that list contains pork. It must NEVER appear in safe_items or safe_options, and must appear in avoid / skip_items on the day it is served.

BREAKFAST RULE (CRITICAL - do NOT invent breakfast):
- Only report a breakfast if the menu data for that day ACTUALLY lists breakfast items (look for "조식" / "천원의 아침밥" / explicit 08:20~10:00 items).
- If the data shows NO breakfast for that day (e.g. it only lists "일품요리"/lunch-dinner specials, or shows "미운영"/not operating), set breakfast to: verdict "NONE", main_dish "Not served", reason "Breakfast not served".
- NEVER guess or fabricate a breakfast dish that is not present in the menu data.

CLOSED-DAY RULE:
- If a day shows "미운영" (not operating) or a holiday marker like "[제헌절]", treat that cafeteria as closed: verdict "NONE" and empty safe_options/avoid lists.

ASTERISK PORK MARKER (how to read the raw data yourself):
- A LEADING "*" on a dish name means it contains pork. The site's own note reads: "*로 표시된 항목은 돈육이 포함된 메뉴입니다."
- These asterisks are NOT pork markers - ignore them:
  - text wrapped in asterisks on BOTH sides, e.g. "*개강특식*" (semester-opening special) or "*종강특식*". That is decoration, NOT a pork flag. The dishes in such a meal must be judged by name like any other.
  - eligibility footnotes, e.g. "*재학생만 해당" (enrolled students only).
  - a "*" glued BETWEEN two names, e.g. "온메밀국수*찐만두" = "buckwheat noodles WITH dumplings". It is ONE menu item: list it once, with the full name in `ko` (keep this inner "*"), never split it. It is pork-free only if every part is.
- WARNING: the absence of "*" does NOT guarantee pork-free. Pork can appear WITHOUT a "*", especially inside the "일품정식(...)" set-meal parentheses. So still apply the name rules below to every un-starred item.

PORK DETECTION RULES (apply by dish name, in addition to the * marker):
- CONTAINS PORK: Pork, Ham, Bacon, Sausage, Spam, Tonkatsu/Donkatsu (돈가스/카츠동), Mandu/Dumplings (usually pork), Budae-jjigae, Gamjatang, Jeyuk/Jeyuk-deopbap (제육), Menchi Katsu, Samgyeopsal, Daepaesam, Pork shank (돈사태/돈사태찜), Sundae/blood sausage (순대), anything with "돈"/"돼지" in the Korean name
- PORK-FREE: Chicken, Beef, Fish, Seafood, Tofu, Eggs, Vegetables
- SUSPICIOUS (may contain pork): Ramen (pork broth), Kimchi Stew, Soft Tofu Stew, Curry (often contains pork in Korea)
- "일품정식(...)" = a rotating set meal; judge it ENTIRELY by the dish named inside the parentheses (e.g. "일품정식(돈사태찜" = pork shank -> pork; "일품정식(낙지볶음" = stir-fried octopus -> pork-free).
{corrections_text}{glossary_text}
PACKAGE MEAL WORTHINESS (for Set Meal only):
- SAFE = All items are pork-free
- WORTH IT = Main dish is pork-free, but some side dishes contain pork (can skip those sides)
- NOT WORTH = Main dish contains pork (don't buy this package)
- NONE = No meal available
- MAIN DISH = the tray's protein centerpiece. It is NEVER plain rice (밥, 잡곡밥, 기장밥, 콩나물밥, 추가밥), NEVER kimchi, and never a small side; a rice bowl or bibimbap that carries the protein IS the main. Judge SAFE / WORTH IT / NOT WORTH from this dish and put it in `main_dish`.
- A tray usually has TWO big items: a soup/stew (국, 탕, 찌개, 해장국, 국밥) and a main dish. The main dish is the non-soup protein dish (e.g. 동태무조림 next to 돼지고추장찌개). The soup goes in safe_items or skip_items like a side, so a pork soup with a pork-free main dish is WORTH IT (skip the soup), not NOT WORTH. Only when the tray has no other protein dish is the soup itself the main (e.g. 돼지국밥).

PRICE & TIME RULE (the example values below are placeholders, NOT facts):
- Read `price` and `selling_time` for each meal from the MENU DATA of that day. The cafeteria changes them.
- e.g. "중식 [정식: 6000원] 11:40~13:30" -> price "6000 won", selling_time "11:40~13:30".
- If the data adds an extra service window, append it. e.g. with "(11:00~11:40) 일품식당에서 위의 정식메뉴 운영" -> selling_time "11:40~13:30 (also 11:00~11:40 at the A La Carte hall)".
- If a price or time is genuinely absent from the data, use "" (empty string). NEVER invent a number.

LANGUAGE RULE (CRITICAL - the student has to order at a Korean counter):
- `reason` and `time` MUST be English only. No Korean characters in those.
- A dish the student ORDERS BY NAME carries BOTH names, because the counter sign is in Korean:
  - every `safe_options` / `avoid` / `safe_items` / `skip_items` entry is an OBJECT: {{"en": "English name", "ko": "exact Korean name"}}
  - `main_dish` stays English; add `main_dish_ko` next to it (on Set Meal meals AND on breakfast).
- Every `ko` value MUST be copied VERBATIM from the MENU DATA above, minus any leading "*". Never transliterate, never invent Korean, never translate English back into Korean. If the data has no Korean source for that dish, use "".
- `safe_items` / `skip_items` are Set Meal side dishes. They carry `ko` too, so the student can check the English against the tray.
- Translate what the dish IS, not a guess from one syllable. If unsure what a Korean word means, keep it romanized (e.g. "Sebal-namul") rather than inventing a meaning.

NOT-SERVING NOTE:
- Give each individual-order cafeteria a `note`: one short English line ONLY when it is not serving normally that day - e.g. "Not operating" for 미운영, "Order at the A La Carte hall" for 일품식당에서 주문 가능. Otherwise "".

MENU DATA:
{menu_data}

Return ONLY this JSON (no markdown). Include an entry for EVERY target day:
{{
  "Monday": {{
    "day": "Monday",
    "cafeterias": [
      {{
        "name": "Set Meal",
        "type": "package",
        "meals": [
          {{
            "time": "Lunch",
            "price": "<from data, e.g. 6000 won>",
            "selling_time": "<from data, e.g. 11:40~13:30>",
            "verdict": "SAFE/WORTH IT/NOT WORTH/NONE",
            "main_dish": "the protein centerpiece per the MAIN DISH rule (never plain rice), in English",
            "main_dish_ko": "the same dish's exact Korean name from the data, or ''",
            "safe_items": [{{"en": "Mixed grain rice", "ko": "잡곡밥"}}],
            "skip_items": [{{"en": "Pork stew", "ko": "돼지고추장찌개"}}],
            "reason": "brief explanation"
          }}
        ]
      }},
      {{
        "name": "A La Carte",
        "type": "individual",
        "breakfast": {{
          "price": "<from data, e.g. 1000 won>",
          "selling_time": "<from data, e.g. 08:20~10:00>",
          "verdict": "SAFE/NOT WORTH/NONE (use NONE if breakfast is not in the data)",
          "main_dish": "actual breakfast item from the data, or 'Not served' if none",
          "main_dish_ko": "that item's exact Korean name from the data, or ''",
          "reason": "brief explanation, or 'Breakfast not served' if none"
        }},
        "selling_time": "<from data, e.g. 11:00~14:00, 16:00~18:30>",
        "note": "",
        "safe_options": [{{"en": "Chicken Cream Stew Udon", "ko": "치킨크림스튜우동"}}],
        "avoid": [{{"en": "Tonkotsu Ramen", "ko": "돈코츠라멘"}}]
      }},
      {{
        "name": "Snack Bar",
        "type": "individual",
        "selling_time": "<from data, e.g. 11:00~14:00, 16:00~18:30>",
        "note": "",
        "safe_options": [{{"en": "Udon", "ko": "우동"}}],
        "avoid": [{{"en": "Pork Cutlet Varieties", "ko": "돈가스류"}}]
      }}
    ]
  }}
}}

Repeat the SAME structure for EVERY target day, each keyed by its day name (Monday, Tuesday, ...).
Output raw JSON only: no markdown, no code fences, no comments, and no text before or after the JSON object.

IMPORTANT: EVERY safe_options / avoid / safe_items / skip_items entry MUST be an object with exactly the keys "en" and "ko". Never a bare string.
"""


# --- AI ANALYSIS ---
def analyze_week(menu_data, days):
    """Analyze all weekdays in a SINGLE AI call (first pass; assess_pork refines it).

    Returns a dict mapping day name -> per-day analysis, or None if all attempts failed.
    Days missing from the model's response are simply absent from the returned dict;
    the caller fills those with a placeholder structure.
    """
    # Skip models whose key is absent rather than failing: with one key set, every
    # attempt just goes to that provider.
    models = [m for m in MODELS if _has_key(m)]
    if not models:
        print("❌ No API key for any model in MODELS (need GEMINI_API_KEY and/or OPENROUTER_API_KEY)")
        return None

    corrections = load_corrections()
    corrections_text = ""
    if corrections:
        corrections_text = "\n\nMANUAL CORRECTIONS (OVERRIDE AI):\n"
        for corr in corrections:
            corrections_text += f"- {corr['dish']} at {corr['cafeteria']}: {corr['status'].upper()} - {corr['reason']}\n"

    # The site marks its own pork dishes with "*". Extract them here rather than
    # trusting the model to spot every asterisk in a wall of Korean text.
    pork_items = extract_pork_items(menu_data)
    if pork_items:
        print(f"   🐖 Site-marked pork items: {', '.join(pork_items)}")

    prompt = _build_week_prompt(menu_data, days, corrections_text, pork_items)

    plan = _attempt_plan(models)
    max_retries = len(plan)
    retry_delay = 5  # seconds
    cleaned_text = ""

    for attempt in range(max_retries):
        # A single fallback attempt turned any transient OpenRouter 429 or timeout
        # into a failed run - in exactly the case the fallback exists for.
        model = plan[attempt]
        if attempt and model != plan[attempt - 1]:
            print(f"   ↩️ Switching to fallback model: {model}")
        try:
            cleaned_text = _generate(model, prompt).replace("```json", "").replace("```", "").strip()
            # Always trim to the outermost braces: strips anything the model appends
            # before/after the JSON object (stray text, comments -> "Extra data" errors).
            start = cleaned_text.find("{")
            end = cleaned_text.rfind("}") + 1
            if start != -1 and end > start:
                cleaned_text = cleaned_text[start:end]

            parsed = json.loads(cleaned_text)

            # Normalize each requested day we got back.
            week = {}
            for day in days:
                if day in parsed and isinstance(parsed[day], dict):
                    week[day] = _coerce_day_result(day, parsed[day], pork_items)
            if not week:
                raise ValueError("Response contained none of the requested days")
            if len(week) < len(days):
                missing = [d for d in days if d not in week]
                print(f"   ⚠️ Model omitted {len(missing)} day(s): {', '.join(missing)}")
            return week

        except (json.JSONDecodeError, ValueError) as e:
            print(f"   ⚠️ Parse error on attempt {attempt + 1}/{max_retries}: {e}")
            if attempt < max_retries - 1:
                print(f"   ⏳ Retrying in {retry_delay} seconds...")
                time.sleep(retry_delay)
            else:
                print(f"   ❌ Failed to parse response after {max_retries} attempts")
                print(f"   Raw response: {cleaned_text[:200]}...")

        except Exception as e:
            error_msg = str(e)
            print(f"   ⚠️ {model} error on attempt {attempt + 1}/{max_retries}: {error_msg}")
            if attempt < max_retries - 1:
                wait = retry_delay * 2 if ("quota" in error_msg.lower() or "rate" in error_msg.lower()) else retry_delay
                print(f"   ⏳ Retrying in {wait} seconds...")
                time.sleep(wait)
            else:
                print(f"   ❌ Failed after {max_retries} attempts")

    return None


# --- PORK LIKELIHOOD (search, then judge) ---
# The site's "*" is evidence, not truth: students report starred dishes with no pork
# (갈비탕, 육전, 오징어링튀김 were starred), and the star is sometimes missing
# (unstarred 순대 has been served). So each dish gets one of three levels:
#   "pork" - likely contains pork        -> avoid
#   "ask"  - recipes vary / evidence thin -> ask at the counter
#   "ok"   - likely pork-free             -> safe
# Hard rule, enforced in code: a dish the cafeteria starred, or that the first pass
# called pork, can come down to "ask" at most, never "ok". A web recipe describes
# recipes in general; the star describes this kitchen.
LEVELS = ("pork", "ask", "ok")
# Korean words that NAME pork: a dish carrying one is pork, whatever the judge says,
# and is shown as certain rather than "likely". Kept narrow on purpose: 등심 / 대패
# alone can be beef, and 만두 is only usually pork, so those stay with the judge.
PORK_WORDS = ("돼지", "제육", "삼겹", "목살", "돈코츠", "돈가스", "돈까스", "순대",
              "베이컨", "스팸", "소시지", "소세지", "비엔나", "족발", "보쌈", "돈육")


SEARCH_CACHE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            ".cache", "search_cache.json")


def _search_snippets(name):
    """Top web results for the dish's ingredients: [(title, link, text)], [] if no key.

    One basic Tavily search = 1 credit, so results are cached per dish name on disk.
    Without it, a run whose judge failed re-searched the whole week every hour; with
    it, weekly staples (배추김치, 잡곡밥, the Snack Bar menu) cost one search ever.
    ponytail: no expiry - a dish's recipe doesn't change week to week. Delete
    .cache/search_cache.json to force fresh searches.
    """
    if not TAVILY_API_KEY:
        return []
    try:
        with open(SEARCH_CACHE, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    if name in cache:
        return [tuple(x) for x in cache[name]]
    found = _tavily(name)
    cache[name] = found
    os.makedirs(os.path.dirname(SEARCH_CACHE), exist_ok=True)
    with open(SEARCH_CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=0)
    return found


def _tavily(name):
    r = requests.post(
        "https://api.tavily.com/search",
        headers={"Authorization": f"Bearer {TAVILY_API_KEY}"},
        json={"query": f"{name} 재료 레시피", "max_results": 4, "search_depth": "basic"},
        timeout=20,
    )
    r.raise_for_status()
    plain = lambda s: " ".join(html.unescape(re.sub(r"<[^>]+>", "", s or "")).split())  # noqa: E731
    return [(plain(i.get("title")), i.get("url", ""), plain(i.get("content"))[:300])
            for i in r.json().get("results", [])]


def _judge_prompt(dishes):
    lines = []
    for i, (name, (starred, snippets)) in enumerate(dishes.items(), 1):
        lines.append(f"{i}. {name}" + (" (marked * by the cafeteria)" if starred else ""))
        lines += [f"   - {t}: {d}" for t, _, d in snippets] or ["   - (no search results)"]
    return f"""
You judge whether dishes from a cheap Korean university cafeteria contain PORK
(pork meat, minced pork, ham, bacon, sausage, spam, pork bone broth, lard).

For each dish you get its Korean name, whether the cafeteria marked it with "*"
(their legend says "* = contains pork", but students report the mark is sometimes wrong),
and web search snippets about the dish's ingredients.

Levels:
- "pork": the dish is normally made with pork, or it is marked and there is a plausible way pork gets in
  (processed patty, ham, pork broth, mixed meat, ...).
- "ask": recipes commonly differ (some with pork, some without), or the evidence is thin or conflicting.
- "ok": the dish is normally made without any pork.
"A*B" and "A&B" are one item served together: grade it by its worst part.
Judge the cheap cafeteria version, not a restaurant one. Use the snippets as evidence; when they are
off-topic, use general knowledge and lean to "ask".

"why": one short plain-English sentence saying what the evidence shows. No Korean.

Return ONLY JSON, keyed by the Korean name exactly as given:
{{"<name>": {{"level": "pork|ask|ok", "why": "..."}}}}

DISHES:
{chr(10).join(lines)}
"""


def _correction_for(en, ko, corrections):
    """Most specific manual correction matching the English name or the Korean one.

    English alone missed: the model wrote "King Dumpling Hot Pot" (no "mandu") and
    "Pork Kimchi Stew" (no "jjigae"). The optional "ko" key matches the counter sign.
    """
    en, ko = (en or "").lower(), ko or ""
    hits = [(len(c["dish"]), c) for c in corrections if c.get("dish") and c["dish"].lower() in en]
    hits += [(len(c["ko"]) * 3, c) for c in corrections if c.get("ko") and c["ko"] in ko]  # ~ same specificity
    return max(hits, key=lambda h: h[0], default=(0, None))[1]


def _final_level(starred, prior_pork, judged, correction=None):
    """Combine the evidence. Order: judge -> manual correction -> the star/first-pass cap."""
    level = judged if judged in LEVELS else ("pork" if starred or prior_pork else "ok")
    if correction:
        status = correction.get("status")
        if status == "unsafe":
            level = "pork"
        elif status == "suspicious" and level == "ok":
            level = "ask"
        elif status == "safe":
            level = "ok"
        elif status == "ask":  # genuinely depends on the version, e.g. 야채만두
            level = "ask"
    if (starred or prior_pork) and level == "ok":
        level = "ask"
    return level


def _grade(name, en, starred, prior_pork, judged, corrections):
    """_final_level, but "A*B" / "A&B" is only as good as its worst part.

    Corrections match inside a name, so on a combo "핫바 is safe" would clear
    하이라이스*핫바 whole, and 소불고기 (longer) would outvote the 만두 next to it.
    """
    parts = [x for x in re.split(r"[*&]", name or "") if x]
    if len(parts) < 2:
        return _final_level(starred, prior_pork, judged, _correction_for(en, name, corrections))
    found = [_correction_for("", x, corrections) for x in parts] + [_correction_for(en, "", corrections)]
    if all(c and c.get("status") == "safe" for c in found[:-1]):
        return _final_level(starred, prior_pork, judged, found[0])
    levels = [_final_level(starred, prior_pork, judged, c) for c in found if c and c.get("status") != "safe"]
    return min(levels + [_final_level(starred, prior_pork, judged)], key=LEVELS.index)


def assess_pork(week, pork_items):
    """Search each dish, judge its pork likelihood, and regroup the week by level.

    Returns False when the judge was expected but failed, so the caller can withhold
    the menu hash and retry next hour. Without TAVILY_API_KEY the judge still runs on
    general knowledge; without any working model every dish keeps its first-pass
    verdict (starred / first-pass-pork -> "pork").
    """
    pork = set(pork_items)
    corrections = load_corrections()
    cafes = [c for day in week.values() for c in day.get("cafeterias", [])]
    mains = [m for c in cafes for m in c.get("meals", []) + [c.get("breakfast")]
             if isinstance(m, dict) and m.get("verdict") not in (None, "NONE") and m.get("main_dish_ko")]
    names = {d["ko"] for c in cafes if c.get("type") == "individual"
             for key in ("safe_options", "ask", "avoid") for d in c.get(key, []) if d.get("ko")}
    names |= {m["main_dish_ko"] for m in mains}
    sides = lambda m: [d for key in ("safe_items", "ask_items", "skip_items")  # noqa: E731
                       for d in m.get(key, []) if isinstance(d, dict) and d.get("ko")]
    meals = [m for c in cafes for m in c.get("meals", []) if isinstance(m, dict) and m.get("verdict") != "NONE"]
    names |= {d["ko"] for m in meals for d in sides(m)}

    dishes = {}
    for name in sorted(names):
        if any(w in name for w in PORK_WORDS):
            continue  # the name settles it: no search credit, no judge tokens
        try:
            snippets = _search_snippets(name.replace("*", " "))
        except Exception as e:  # noqa: BLE001 - a dead search still leaves the judge
            print(f"   ⚠️ Web search failed for {name}: {e}")
            snippets = []
        dishes[name] = (_site_marked(name, pork), snippets)
    if not TAVILY_API_KEY:
        print("   ⚠️ No TAVILY_API_KEY: judging dishes without web search")

    judged, ok = {}, False
    for n, model in enumerate(_attempt_plan([m for m in MODELS if _has_key(m)])):
        if n:
            time.sleep(5)
        try:
            raw = _generate(model, _judge_prompt(dishes))
            judged = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
            ok = isinstance(judged, dict)
            if ok:
                break
        except Exception as e:  # noqa: BLE001
            print(f"   ⚠️ Pork judge failed on {model}: {e}")
    if not ok:
        judged = {}
        print("   ❌ Pork judge failed on every model: keeping first-pass verdicts")

    def verdict_for(name, en, prior_pork):
        j = judged.get(name) if isinstance(judged.get(name), dict) else {}
        starred = dishes.get(name, (False, []))[0]
        if any(w in (name or "") for w in PORK_WORDS):
            return "pork", "The name itself says pork.", [], True
        level = _grade(name, en, starred, prior_pork, j.get("level"), corrections)
        why = str(j.get("why") or "")
        if starred and level != "pork":
            why += " The cafeteria marks it * (pork); ask to be sure."
        elif j.get("level") == "ok" and level != "ok":
            why += " Our name check or a manual correction flags it; ask to be sure."
        return level, why.strip(), [link for _, link, _ in dishes.get(name, (False, []))[1][:2] if link], False

    for c in cafes:
        if c.get("type") == "individual":
            groups = {lvl: [] for lvl in LEVELS}
            for key in ("safe_options", "ask", "avoid"):
                for d in c.get(key, []):
                    d["level"], d["why"], d["sources"], d["certain"] = verdict_for(
                        d.get("ko"), d.get("en"), key != "safe_options")
                    groups[d["level"]].append(d)
            c["safe_options"], c["ask"], c["avoid"] = groups["ok"], groups["ask"], groups["pork"]
    for m in mains:
        level, m["main_why"], m["main_sources"], m["main_certain"] = verdict_for(
            m["main_dish_ko"], m.get("main_dish"), m.get("verdict") in ("NOT WORTH", "ASK"))
        m["main_level"] = level
        if level == "pork":
            m["verdict"] = "NOT WORTH"
        elif level == "ask":
            m["verdict"] = "ASK"

    # Set Meal sides get the same three levels. The main shows on its own, so drop it
    # from the side lists. Sides without a Korean name (old data) keep the first pass.
    for m in meals:
        if not sides(m):
            continue
        groups = {lvl: [] for lvl in LEVELS}
        for key in ("safe_items", "ask_items", "skip_items"):
            for d in m.get(key, []):
                d = _coerce_dish(d) if not isinstance(d, dict) else d
                if d.get("ko") and d["ko"] == m.get("main_dish_ko"):
                    continue
                if d.get("ko"):
                    d["level"], d["why"], d["sources"], d["certain"] = verdict_for(
                        d["ko"], d.get("en"), key != "safe_items")
                else:
                    d["level"] = "ok" if key == "safe_items" else "pork"
                groups[d["level"]].append(d)
        m["safe_items"], m["ask_items"], m["skip_items"] = groups["ok"], groups["ask"], groups["pork"]
        # Main edible: SAFE only if every side is too, otherwise WORTH IT (skip/ask some sides)
        if m.get("verdict") in ("SAFE", "WORTH IT"):
            m["verdict"] = "SAFE" if not (groups["ask"] or groups["pork"]) else "WORTH IT"
    return ok


# --- SOLD TOGETHER (no AI) ---
def menu_cells(menu_text):
    """{(cafeteria, day): raw cell text} from fetch_all_menus() output."""
    cells, cafe, cols = {}, None, []
    for line in menu_text.splitlines():
        head = re.match(r"--- (.+) ---$", line)
        if head:
            cafe, cols = head.group(1), []
            continue
        row = line.split(" | ")
        found = [re.match(r"\s*([월화수목금토일])(?:요일)?\s*\(", c) for c in row]
        if any(found):
            cols = [_KO_DAY_NAMES[m.group(1)] if m else None for m in found]
            continue
        for day, text in zip(cols, row):
            if day:
                cells[(cafe, day)] = cells.get((cafe, day), "") + " " + text
    return cells


def _combos(cell):
    """Tokens glued with an inner "*": "온메밀국수*찐만두". Not "A/*B" or "정식(*B)"."""
    return [t.strip("*") for t in cell.split() if re.search(r"[가-힣A-Za-z0-9)\]]\*[^\s*]", t)]


# Printed on almost every tray, so sharing them says nothing: labels, rice, kimchi.
_NOT_TELLING = {"조식", "중식", "석식", "일품요리", "백미밥", "잡곡밥", "추가밥", "기장밥",
                "배추김치", "배추겉절이", "깍두기"}


def _shared_dishes(cell_a, cell_b):
    """Telling dish tokens printed in both cells (no labels, staples, times, [notices])."""
    words = lambda cell: {t.strip("*") for t in re.sub(r"\[[^\]]*\]", " ", cell).split()  # noqa: E731
                          if re.search(r"[가-힣]{2}", t) and "운영" not in t}
    return (words(cell_a) & words(cell_b)) - _NOT_TELLING


_TRAY_NOTE = {"SAFE": "pork-free", "WORTH IT": "main dish is fine, skip or ask about some sides",
              "ASK": "ask about the main dish", "NOT WORTH": "main dish contains pork"}


def apply_sold_together(week, menu_text):
    """Fix verdicts on dishes graded alone but sold with something else. Run last.

    1. The AI split "온메밀국수*찐만두" and called the noodles safe, though the counter
       sells them with dumplings. Half of a combo is "ask" unless every other half
       was listed and is fine too (콩나물밥*달래장).
    2. On special days the A La Carte hall serves the Set Meal tray. Its sides were
       listed as if they could be ordered alone; now the hall just points to the tray.
    """
    cells = menu_cells(menu_text)
    for day, data in week.items():
        cafes = data.get("cafeterias", [])
        for c in cafes:
            combos = _combos(cells.get((c.get("name"), day), ""))

            fine = [d["ko"] for h in [c] + c.get("meals", []) for key in ("safe_options", "safe_items")
                    for d in h.get(key, []) if isinstance(d, dict) and d.get("ko")]
            fine += [m["main_dish_ko"] for m in c.get("meals", [])
                     if m.get("verdict") in ("SAFE", "WORTH IT") and m.get("main_dish_ko")]

            def combo_of(ko, combos=combos, fine=fine):
                """The combo `ko` was split from, if some other part of it isn't fine."""
                return next((x for x in combos if ko and ko != x and any(ko in part for part in x.split("*"))
                             and not all(any(f in part for f in fine) for part in x.split("*"))), None)

            holders = [(c, "safe_options", "ask")] + [(m, "safe_items", "ask_items") for m in c.get("meals", [])]
            for holder, ok_key, ask_key in holders:
                for d in list(holder.get(ok_key, [])):
                    combo = combo_of(d.get("ko")) if isinstance(d, dict) else None
                    if combo:
                        holder[ok_key].remove(d)
                        d["level"] = "ask"
                        d["why"] = f"Sold as one item ({combo}); ask if you can get it without the rest."
                        holder.setdefault(ask_key, []).append(d)
            for m in c.get("meals", []) + [c.get("breakfast") or {}]:
                combo = combo_of(m.get("main_dish_ko"))
                if combo and m.get("verdict") in ("SAFE", "WORTH IT"):
                    m["verdict"], m["main_level"] = "ASK", "ask"
                    m["main_why"] = f"Served as one item ({combo}); ask what comes with it."
                elif m.get("verdict") == "SAFE" and m.get("ask_items"):
                    m["verdict"] = "WORTH IT"

        # Compared on the raw text, so it holds however the AI listed the two halls.
        trays = [(c.get("name"), m) for c in cafes for m in c.get("meals", []) if m.get("verdict") in _TRAY_NOTE]
        for c in cafes:
            if c.get("type") != "individual":
                continue
            for name, m in trays:
                shared = _shared_dishes(cells.get((c.get("name"), day), ""), cells.get((name, day), ""))
                if len(shared) < 3:  # one dish in common is a coincidence, three is the tray
                    continue
                for key in ("safe_options", "ask", "avoid"):
                    c[key] = [d for d in c.get(key, []) if not any(d.get("ko") and d["ko"] in t for t in shared)]
                rest = any(c[key] for key in ("safe_options", "ask", "avoid"))
                c["note"] = f"{'Also serves' if rest else 'Only'} the Set Meal tray today: {_TRAY_NOTE[m['verdict']]}"
    return week


if __name__ == "__main__":
    # Self-check for the two bits of real parsing logic: `python scripts/halal_lib.py`
    sample = """월(08.31) | 화(09.01) | 수(09.02)
조식 [천원의 아침밥] *재학생만 해당 08:20~10:00 든든한제육&돈까스정식 | 일품요리 *돈코츠라멘 *제육덮밥 일품정식(*돈사태찜) | 중식 [정식: 6000원] *개강특식* 기장밥 전복갈비탕 깍두기
"""

    pork = extract_pork_items(sample)
    assert "돈코츠라멘" in pork and "제육덮밥" in pork, pork
    assert "돈사태찜" in pork, "leading * inside parentheses still marks pork"
    assert "개강특식" not in pork, "'*개강특식*' is decoration, not a pork marker"
    assert not any(p.startswith("재학생") for p in pork), "'*재학생만 해당' is a footnote, not a pork marker"

    # Adjacent starred items with no space between them must both survive
    packed = extract_pork_items("*돈가스류/*카츠동 *제육덮밥,*돈코츠라멘")
    assert packed == ["돈가스류", "카츠동", "제육덮밥", "돈코츠라멘"], packed

    dates = parse_menu_dates(sample)
    assert dates["Monday"].endswith("-08-31"), dates
    assert dates["Tuesday"].endswith("-09-01"), dates
    assert dates["Wednesday"].endswith("-09-02"), dates
    assert len(dates) == 3, dates
    # A full day name must not be filed under Sunday via its trailing 일
    assert parse_menu_dates("월요일(08.31)")["Monday"].endswith("-08-31")

    # A site-marked dish never stays in a safe list, whatever the model said
    day = _coerce_day_result("Monday", {"cafeterias": [{
        "name": "A La Carte", "type": "individual",
        "safe_options": [{"en": "Tonkotsu Ramen", "ko": "돈코츠라멘"},
                         {"en": "Udon", "ko": "우동"}],
        "avoid": [],
    }]}, ["돈코츠라멘"])
    cafe = day["cafeterias"][0]
    assert [d["en"] for d in cafe["safe_options"]] == ["Udon"], cafe["safe_options"]
    assert [d["en"] for d in cafe["avoid"]] == ["Tonkotsu Ramen"], cafe["avoid"]
    assert _coerce_day_result("Monday", {})["cafeterias"] == [], "missing cafeterias must default"

    # Set Meal sides: objects with ko; a starred side leaves the eat list
    day = _coerce_day_result("Friday", {"cafeterias": [{"name": "Set Meal", "type": "package", "meals": [{
        "verdict": "SAFE", "main_dish": "Smoked Duck", "main_dish_ko": "훈제오리야채찜",
        "safe_items": [{"en": "Neobiani", "ko": "너비아니&세발무침"}, "Kimchi"], "skip_items": []}]}]},
        ["너비아니&세발무침"])
    meal = day["cafeterias"][0]["meals"][0]
    assert meal["safe_items"] == [{"en": "Kimchi", "ko": ""}], meal
    assert meal["skip_items"][0]["ko"] == "너비아니&세발무침" and meal["verdict"] == "WORTH IT", meal
    assert glossary_for("*너비아니&세발무침 배추김치")["세발무침"].startswith("seasoned sea sandwort")
    assert "세발무침" not in glossary_for("세발낙지볶음"), "glossary keys must not hit unrelated dishes"
    assert "GLOSSARY" in _build_week_prompt("세발무침", ["Friday"], "", [])

    # Combo / set-meal names hold the marked item inside them: still caught
    day = _coerce_day_result("Thursday", {"cafeterias": [
        {"name": "A La Carte", "type": "individual",
         "breakfast": {"verdict": "SAFE", "main_dish": "Spam Tofu", "main_dish_ko": "*스팸두부조림"},
         "safe_options": [{"en": "Udon & Hotbar", "ko": "치킨크림스튜우동*핫바"},
                          {"en": "Pork Shank Set", "ko": "일품정식(*돈사태찜)"},
                          {"en": "Udon", "ko": "우동"}]},
        {"name": "Set Meal", "type": "package",
         "meals": [{"verdict": "SAFE", "main_dish": "Pork Soup", "main_dish_ko": "*돼지국밥&다대기"}]},
    ]}, ["핫바", "돈사태찜", "스팸두부조림", "돼지국밥&다대기"])
    alc, setm = day["cafeterias"]
    assert [d["en"] for d in alc["safe_options"]] == ["Udon"], alc["safe_options"]
    assert all(d["site_marked"] for d in alc["avoid"]) and len(alc["avoid"]) == 2, alc["avoid"]
    assert alc["breakfast"]["verdict"] == "NOT WORTH" and alc["breakfast"]["site_marked"]
    assert setm["meals"][0]["verdict"] == "NOT WORTH", setm["meals"][0]
    assert setm["meals"][0]["main_dish_ko"] == "돼지국밥&다대기"

    # Pork judge: the star caps at "ask", search can't clear it to "ok"
    real_generate, real_keys = _generate, (GEMINI_API_KEY, OPENROUTER_API_KEY)
    real_tavily = TAVILY_API_KEY
    def _judge(model, prompt):
        return json.dumps({"지지고st덮밥": {"level": "ok", "why": "Usually chicken."},
                           "갈비탕": {"level": "pork", "why": "Pork ribs here."},
                           "깐풍치킨덮밥": {"level": "ok", "why": "Chicken."},
                           "라면류": {"level": "ok", "why": "Instant noodles."},
                           "불고기": {"level": "ok", "why": "Beef."}})
    globals().update(_generate=_judge, GEMINI_API_KEY="k", TAVILY_API_KEY=None)
    try:
        assert _correction_for("King Dumpling Hot Pot", "왕만두전골", load_corrections())["dish"] == "wang mandu"
        assert _correction_for("Beef Bulgogi", "소불고기", load_corrections())["status"] == "safe", "소 = beef"
        cs = load_corrections()
        assert _final_level(False, False, "pork", _correction_for("Veg Dumplings", "야채만두", cs)) == "ask"
        assert _final_level(False, False, "ok", _correction_for("King Dumpling Hot Pot", "왕만두전골", cs)) == "pork"
        assert _correction_for("Perilla White Bulgogi", "들깨백불고기", load_corrections())["status"] == "suspicious"
        week = {"Thursday": {"cafeterias": [
            {"name": "A La Carte", "type": "individual",
             "breakfast": {"verdict": "NOT WORTH", "main_dish": "Galbitang", "main_dish_ko": "갈비탕"},
             "safe_options": [{"en": "Kkanpung Chicken Rice Bowl", "ko": "깐풍치킨덮밥"}],
             "avoid": [{"en": "Jijigo-style Rice Bowl", "ko": "지지고st덮밥", "site_marked": True},
                       {"en": "Ramen Varieties", "ko": "라면류"},
                       {"en": "Bulgogi Bowl", "ko": "왕불고기덮밥"},  # judge silent -> stays pork
                       {"en": "Spicy Pork Bowl", "ko": "제육덮밥"}],
             "ask": []},
            {"name": "Set Meal", "type": "package",
             "meals": [{"verdict": "SAFE", "main_dish": "Bulgogi", "main_dish_ko": "불고기"}]}]}}
        assert assess_pork(week, ["지지고st덮밥", "갈비탕"]) is True
    finally:
        globals().update(_generate=real_generate, GEMINI_API_KEY=real_keys[0], TAVILY_API_KEY=real_tavily)
    alc, setm = week["Thursday"]["cafeterias"]
    lv = lambda key: {d["ko"]: d["level"] for d in alc[key]}  # noqa: E731
    assert lv("safe_options") == {"깐풍치킨덮밥": "ok"}, alc["safe_options"]
    assert lv("ask") == {"지지고st덮밥": "ask"}, "starred + judge ok -> ask, never ok"
    assert lv("avoid") == {"라면류": "pork", "왕불고기덮밥": "pork", "제육덮밥": "pork"}, "'ramen' correction (unsafe) beats the judge"
    assert [d["certain"] for d in alc["avoid"] if d["ko"] == "제육덮밥"] == [True], "a pork word in the name is certain"
    assert alc["breakfast"]["verdict"] == "NOT WORTH" and alc["breakfast"]["main_level"] == "pork"
    assert setm["meals"][0]["verdict"] == "ASK", "'bulgogi' correction is suspicious -> ask"

    # Sides: a starred side the judge clears becomes "ask", and the tray is WORTH IT
    globals().update(_generate=lambda model, prompt: json.dumps({
        "다슬기해장국": {"level": "ok", "why": "Snail soup, anchovy broth."},
        "훈제오리": {"level": "ok", "why": "Duck."}, "배추김치": {"level": "ok", "why": "Kimchi."}}),
        GEMINI_API_KEY="k", TAVILY_API_KEY=None)
    try:
        tray = {"verdict": "SAFE", "main_dish": "Smoked Duck", "main_dish_ko": "훈제오리",
                "safe_items": [{"en": "Kimchi", "ko": "배추김치"}, {"en": "Smoked Duck", "ko": "훈제오리"}],
                "skip_items": [{"en": "Snail Soup", "ko": "다슬기해장국"}, {"en": "Pork Stew", "ko": "돼지찌개"}]}
        assess_pork({"Monday": {"cafeterias": [{"name": "Set Meal", "type": "package", "meals": [tray]}]}},
                    ["다슬기해장국"])
    finally:
        globals().update(_generate=real_generate, GEMINI_API_KEY=real_keys[0], TAVILY_API_KEY=real_tavily)
    names = lambda key: [d["ko"] for d in tray[key]]  # noqa: E731
    assert names("safe_items") == ["배추김치"], "main is shown on its own, not as a side"
    assert names("ask_items") == ["다슬기해장국"], tray["ask_items"]
    assert names("skip_items") == ["돼지찌개"] and tray["verdict"] == "WORTH IT", tray
    assert _final_level(False, False, None) == "ok" and _final_level(True, False, None) == "pork"

    # Sold together: half a combo is "ask"; a tray served in the other hall is not a la carte
    raw = ("--- Set Meal ---\n월(12.21) | 목(12.24)\n중식 잡곡밥 | 중식 아욱국 *바베큐폭립 오이피클\n\n"
           "--- A La Carte ---\n월(12.21) | 목(12.24)\n일품요리 온메밀국수*찐만두 우동 *돈가스류/*카츠동 | 일품요리 아욱국 *바베큐폭립 오이피클\n")
    assert _combos(menu_cells(raw)[("A La Carte", "Monday")]) == ["온메밀국수*찐만두"], menu_cells(raw)
    dish = lambda ko: {"en": ko, "ko": ko, "level": "ok"}  # noqa: E731
    week = apply_sold_together({
        "Monday": {"cafeterias": [{"name": "A La Carte", "type": "individual",
                                   "safe_options": [dish("온메밀국수"), dish("우동")], "avoid": [dish("찐만두")]}]},
        "Thursday": {"cafeterias": [
            {"name": "Set Meal", "type": "package", "meals": [{
                "verdict": "NOT WORTH", "main_dish_ko": "바베큐폭립", "safe_items": [dish("아욱국"), dish("오이피클")]}]},
            {"name": "A La Carte", "type": "individual", "note": "",
             "safe_options": [dish("아욱국"), dish("오이피클")], "avoid": [dish("바베큐폭립")]}]}}, raw)
    mon = week["Monday"]["cafeterias"][0]
    assert [d["ko"] for d in mon["safe_options"]] == ["우동"] and [d["ko"] for d in mon["ask"]] == ["온메밀국수"], mon
    thu = week["Thursday"]["cafeterias"][1]
    assert not thu["safe_options"] and not thu["avoid"] and "contains pork" in thu["note"], thu
    assert not _shared_dishes("중식 백미밥 갈비탕 배추김치", "중식 백미밥 소불고기 배추김치"), "staples are not a shared tray"
    # ... even when the AI listed the tray only partly, next to a dish really sold alone
    thu["safe_options"], thu["ask"] = [dish("오이피클")], [dish("일품정식(석식)")]
    apply_sold_together(week, raw)
    assert not thu["safe_options"] and len(thu["ask"]) == 1 and thu["note"].startswith("Also serves"), thu

    # A glued "*" means "with": no pork mark, both halves graded, the worst wins
    assert extract_pork_items("콩나물밥*달래장 *제육덮밥 정식(*돈사태찜) *육전*밥") == ["제육덮밥", "돈사태찜", "육전"]
    cs = load_corrections()
    grade = lambda name, judged="ok": _grade(name, "", False, False, judged, cs)  # noqa: E731
    assert grade("콩나물밥*달래장") == "ok" and grade("온메밀국수*찐만두") == "pork"
    assert grade("하이라이스*핫바", "ask") == "ask", "a safe half must not clear the other half"
    assert grade("소불고기*만두") == "pork" and grade("소불고기&만두") == "pork"
    assert grade("소불고기*핫바", "pork") == "ok", "every half corrected to safe"
    raw = "--- A La Carte ---\n월(12.21)\n일품요리 콩나물밥*달래장\n"
    week = {"Monday": {"cafeterias": [{"name": "A La Carte", "type": "individual",
                                       "safe_options": [dish("콩나물밥"), dish("달래장")]}]}}
    assert len(apply_sold_together(week, raw)["Monday"]["cafeterias"][0]["safe_options"]) == 2, "both halves fine"
    week["Monday"]["cafeterias"][0]["safe_options"].pop()
    assert not apply_sold_together(week, raw)["Monday"]["cafeterias"][0]["safe_options"], "unlisted half -> ask"

    # Retry order: primary twice, then fallback twice (the fallback used to get one shot)
    import time as _time
    tried, real_generate, real_sleep = [], _generate, _time.sleep
    real_keys = (GEMINI_API_KEY, OPENROUTER_API_KEY)

    def _always_503(model, prompt):
        tried.append(model)
        raise RuntimeError("503 simulated")

    globals().update(_generate=_always_503, GEMINI_API_KEY="k", OPENROUTER_API_KEY="k")
    _time.sleep = lambda seconds: None
    try:
        assert analyze_week("no menu", ["Monday"]) is None
    finally:
        globals().update(_generate=real_generate, GEMINI_API_KEY=real_keys[0], OPENROUTER_API_KEY=real_keys[1])
        _time.sleep = real_sleep
    assert tried == [m for m in MODELS for _ in range(ATTEMPTS_PER_MODEL)], tried

    # ASCII-only output so this runs on a bare Windows console (no PYTHONIOENCODING).
    print(f"halal_lib self-check OK ({len(pork)} pork items, {len(dates)} dates)")
