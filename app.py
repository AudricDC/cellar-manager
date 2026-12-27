import hmac
import re
import threading
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

DATA_DIR = Path(__file__).parent / "data"
# "csv" (local files in data/) or "gsheets" (needs .streamlit/secrets.toml, see secrets.toml.example)
BACKEND = "gsheets"

WINE_COLOURS = ["Red", "White", "Rosé", "Sparkling", "Sweet"]
CELLARS = ["Audric France", "Audric Portugal", "Adrien", "Dad's"]
BEER_FORMATS = ["25 cl", "33 cl", "35.5 cl", "37.5 cl", "44 cl", "47.5 cl", "50 cl", "66 cl", "75 cl"]
BEST_BEFORE_WARNING = timedelta(days=60)

# One CSV file / Google Sheet tab per table
TABLES = {
    "Wines": ["ID", "Name", "Producer", "Colour", "Vintage", "Region", "Grape", "Quantity", "Cellar", "Location",
              "Drink from", "Drink until", "Price", "Est. price", "Purchase date", "Rating", "Community score",
              "Food pairing", "Notes"],
    "Beers": ["ID", "Name", "Brewery", "Country", "Style", "Vintage", "ABV", "Format", "Quantity", "Cellar", "Location",
              "Best before", "Drink from", "Drink until", "Price", "Est. price", "Purchase date", "Rating", "Community score",
              "Food pairing", "Notes"],
    "Tastings": ["Date", "Type", "Name", "Producer", "Vintage", "Bottles", "Rating", "Occasion", "Notes"],
}
# Price = what you paid. Est. price = current market price found online.
# Rating = your own score, 0.25 to 5 in steps of 0.25 (like Untappd). Community score = online score with its source, e.g. "4.1/5 Vivino".
NOTES_MAX = 255  # max characters for Notes (bottles and tastings)
NUMERIC = {"Vintage", "Quantity", "Drink from", "Drink until", "Price", "Est. price", "ABV", "Rating", "Bottles"}
DATES = {"Purchase date", "Best before", "Date"}
# Per bottle table: icon, singular label, producer column
KINDS = {
    "Wines": {"icon": "🍷", "label": "wine", "producer": "Producer"},
    "Beers": {"icon": "🍺", "label": "beer", "producer": "Brewery"},
}

st.set_page_config(page_title="La Cave", page_icon="🍷", layout="centered")


# --- Google Sheets backend -------------------------------------------------
# Requires `gspread` in requirements.txt and .streamlit/secrets.toml.
# One spreadsheet with a tab per table (Wines, Beers, Tastings), created if missing.
@st.cache_resource
def get_client():
    import gspread

    return gspread.service_account_from_dict(dict(st.secrets["gcp_service_account"]))


@st.cache_resource
def get_spreadsheet():
    return get_client().open_by_key(st.secrets["sheet_id"])


# Backup: a separate spreadsheet (secrets "backup_sheet_id") with two overwritten copies of every tab.
# "session" is refreshed each time the app is opened, "daily" at most once a day, so opening the app
# twice after a mistake can't overwrite both copies.
BACKUP_INFO = "Backup info"
TIMEZONE = ZoneInfo("Europe/Paris")


def backup_sheets() -> list[str]:
    """Copy the live tabs (exact copies, formats included) over the backup tabs. Returns the slots refreshed."""
    backup_id = st.secrets.get("backup_sheet_id")
    if not backup_id:
        return []
    backup = get_client().open_by_key(backup_id)
    tabs = {ws.title: ws for ws in backup.worksheets()}
    info = tabs.get(BACKUP_INFO) or backup.add_worksheet(BACKUP_INFO, rows=10, cols=2)
    saved = {row[0]: row[1] for row in info.get_all_values()[1:] if len(row) > 1}
    now = datetime.now(TIMEZONE)
    slots = ["session"] + ([] if saved.get("daily", "").startswith(f"{now:%Y-%m-%d}") else ["daily"])
    for slot in slots:
        requests = []
        for table in TABLES:
            name = f"{table} ({slot})"
            copy = get_worksheet(table).copy_to(backup_id)  # lands as "Copy of …"
            if name in tabs:
                requests.append({"deleteSheet": {"sheetId": tabs[name].id}})
            requests.append({"updateSheetProperties": {"properties": {"sheetId": copy["sheetId"], "title": name},
                                                       "fields": "title"}})
        backup.batch_update({"requests": requests})  # delete the old copies and rename the new ones at once
        saved[slot] = f"{now:%Y-%m-%d %H:%M}"
    info.update([["Copy", "Saved at (Paris time)"]] + [[k, saved[k]] for k in ("session", "daily") if k in saved],
                "A1", value_input_option="RAW")
    return slots


BACKUP_LOCK = threading.Lock()  # two visits at once must not copy and delete the same tabs together


def run_backup(outcome: dict) -> None:
    try:
        with BACKUP_LOCK:
            outcome["slots"] = backup_sheets()
    except Exception as e:  # the app must keep working without its backup
        outcome["error"] = str(e) or type(e).__name__


def backup_once_per_visit() -> None:
    """Start the backup in the background (it takes ~8 s) once per visit; report a failure on a later click."""
    if BACKEND != "gsheets":
        return
    outcome = st.session_state.get("backup")
    if outcome is None:
        st.session_state.backup = outcome = {}
        threading.Thread(target=run_backup, args=(outcome,), daemon=True).start()
    elif outcome.get("error") and not outcome.get("reported"):
        outcome["reported"] = True
        st.toast(f"Backup failed: {outcome['error']}", icon="⚠️")


def get_worksheet(table: str):
    import gspread

    sheet = get_spreadsheet()
    try:
        return sheet.worksheet(table)
    except gspread.WorksheetNotFound:
        ws = sheet.add_worksheet(table, rows=1000, cols=len(TABLES[table]))
        ws.append_row(TABLES[table])
        return ws


def read_sheet(table: str) -> pd.DataFrame:
    # Raw values, not the French display ("12,5", "05/12/2026"): numbers come back as numbers
    records = get_worksheet(table).get_all_records(value_render_option="UNFORMATTED_VALUE",
                                                   numericise_ignore=["all"])
    df = pd.DataFrame(records)
    for col in DATES & set(df.columns):
        # Dates typed in the sheet come back as day counts since 1899-12-30
        df[col] = df[col].map(lambda v: (pd.Timestamp("1899-12-30") + pd.Timedelta(days=v)).date()
                              if isinstance(v, (int, float)) and not isinstance(v, bool) else v)
    return df


def write_sheet(table: str, df: pd.DataFrame) -> None:
    ws = get_worksheet(table)
    # Real numbers for numeric columns, text everywhere else (RAW: no locale guessing)
    rows = [[float(v) if col in NUMERIC and v != "" else v for col, v in zip(TABLES[table], row)]
            for row in df.values.tolist()]
    rows = [[int(v) if isinstance(v, float) and v.is_integer() else v for v in row] for row in rows]
    if ws.col_count < len(TABLES[table]):  # a column was added to the table since the tab was created
        ws.add_cols(len(TABLES[table]) - ws.col_count)
    old_row_count = len(ws.col_values(1))
    ws.update([TABLES[table]] + rows, "A1", value_input_option="RAW")
    # Clear leftover rows if bottles were deleted
    new_row_count = len(rows) + 1
    if old_row_count > new_row_count:
        ws.batch_clear([f"A{new_row_count + 1}:{chr(64 + len(TABLES[table]))}{old_row_count}"])
# ---------------------------------------------------------------------------


# --- Local CSV backend -----------------------------------------------------
def csv_path(table: str) -> Path:
    return DATA_DIR / f"{table.lower()}.csv"


def read_csv(table: str) -> pd.DataFrame:
    if not csv_path(table).exists():
        return pd.DataFrame(columns=TABLES[table])
    return pd.read_csv(csv_path(table), dtype=str, encoding="utf-8-sig")


def write_csv(table: str, df: pd.DataFrame) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    # utf-8-sig so Excel shows accents correctly when opening the CSV
    df.to_csv(csv_path(table), index=False, encoding="utf-8-sig")
# ---------------------------------------------------------------------------


read_raw, write_raw = (read_sheet, write_sheet) if BACKEND == "gsheets" else (read_csv, write_csv)


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def normalize(table: str, df: pd.DataFrame) -> pd.DataFrame:
    """Typed columns: numbers, dates, text. Gives an ID to bottles without one."""
    df = df.reindex(columns=TABLES[table]).copy()
    for col in df.columns:
        if col in NUMERIC:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        elif col in DATES:
            df[col] = pd.to_datetime(df[col], errors="coerce").dt.date
        else:
            df[col] = df[col].astype(object).fillna("").astype(str)
    if "Quantity" in df:
        df["Quantity"] = df["Quantity"].fillna(0).astype(int)
    if "Bottles" in df:  # tastings logged before this column existed were one bottle each
        df["Bottles"] = df["Bottles"].fillna(1).clip(lower=1).astype(int)
    if "ID" in df:
        missing = df["ID"].str.strip() == ""
        df.loc[missing, "ID"] = [new_id() for _ in range(missing.sum())]
    return df.reset_index(drop=True)


def format_number(value) -> str:
    if pd.isna(value):
        return ""
    return str(int(value)) if float(value).is_integer() else str(value)


def serialize(table: str, df: pd.DataFrame) -> pd.DataFrame:
    """Plain text values for storage: ISO dates, numbers without trailing .0."""
    out = df.reindex(columns=TABLES[table]).copy()
    for col in out.columns:
        if col in DATES:
            out[col] = pd.to_datetime(out[col], errors="coerce").dt.strftime("%Y-%m-%d")
        elif col in NUMERIC:
            out[col] = out[col].map(format_number)
    return out.fillna("").astype(str)


def get(table: str) -> pd.DataFrame:
    cached = st.session_state.data.get(table)
    # Reload when missing, or when columns changed since it was loaded (app code updated while running)
    if cached is None or list(cached.columns) != TABLES[table]:
        st.session_state.data[table] = normalize(table, read_raw(table))
    return st.session_state.data[table]


def save(table: str, df: pd.DataFrame) -> None:
    df = normalize(table, df)
    if "Name" in df:
        df = df[df["Name"].str.strip() != ""].reset_index(drop=True)
    write_raw(table, serialize(table, df))
    st.session_state.data[table] = df


def wine_status(row: pd.Series) -> str:
    year = date.today().year
    drink_from, drink_until = row["Drink from"], row["Drink until"]
    if pd.notna(drink_until) and year > drink_until:
        return "⚠️ Past peak"
    if pd.notna(drink_until) and year == drink_until:
        return "⏳ Drink this year"
    if pd.notna(drink_from) and year < drink_from:
        return "🕰️ Too young"
    if pd.notna(drink_from) or pd.notna(drink_until):
        return "✅ Ready"
    return ""


def beer_status(row: pd.Series) -> str:
    # A drinking window (beers to age: stouts, lambics, barley wines…) wins over the printed best before date
    if pd.notna(row["Drink from"]) or pd.notna(row["Drink until"]):
        return wine_status(row)
    best_before = row["Best before"]
    if pd.isna(best_before):
        return ""
    if best_before < date.today():
        return "⚠️ Past best before"
    if best_before <= date.today() + BEST_BEFORE_WARNING:
        return "⏳ Drink soon"
    return "✅ OK"


def status(table: str, row: pd.Series) -> str:
    return wine_status(row) if table == "Wines" else beer_status(row)


def is_urgent(status_text: str) -> bool:
    return status_text.startswith(("⚠️", "⏳"))


def describe(table: str, row: pd.Series) -> tuple[str, str]:
    """Card title and identity line for a bottle (what it is)."""
    title = " ".join(filter(None, [row["Name"], format_number(row["Vintage"])]))
    if table == "Wines":
        details = [row["Producer"], row["Colour"], row["Region"], row["Grape"]]
    else:
        abv = f"{format_number(row['ABV'])}%" if pd.notna(row["ABV"]) else ""
        details = [row["Brewery"], row["Country"], row["Style"], abv, row["Format"]]
    return title, " · ".join(d for d in details if d)


def euros(value) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".") + " €"


def cellar_line(table: str, row: pd.Series) -> str:
    """Card second line: when to drink, scores, prices, location."""
    parts = []
    years = [format_number(row["Drink from"]), format_number(row["Drink until"])]
    if any(years):
        parts.append(f"🗓️ {'–'.join(y or '?' for y in years)}")
    if table == "Beers" and pd.notna(row["Best before"]):
        parts.append(f"⌛ best before {row['Best before']:%d/%m/%Y}")
    parts.append(status(table, row))
    if row["Community score"]:
        parts.append(f"🌐 {row['Community score']}")
    prices = []
    if pd.notna(row["Price"]):
        prices.append(f"paid {euros(row['Price'])}")
    if pd.notna(row["Est. price"]):
        prices.append(f"est. {euros(row['Est. price'])}")
    if prices:
        parts.append("💶 " + " / ".join(prices))
    where = " – ".join(p for p in [row["Cellar"], row["Location"]] if p)
    if where:
        parts.append(f"📍 {where}")
    return " · ".join(p for p in parts if p)


def bottle_value(df: pd.DataFrame) -> float:
    """Estimated value: estimated price, or what you paid when there is no estimate."""
    return float((df["Quantity"] * df["Est. price"].fillna(df["Price"]).fillna(0)).sum())


def change_quantity(table: str, bottle_id: str, delta: int) -> None:
    df = get(table).copy()
    mask = df["ID"] == bottle_id
    df.loc[mask, "Quantity"] = (df.loc[mask, "Quantity"] + delta).clip(lower=0)
    save(table, df)


@st.dialog("🥂 Drink")
def drink_dialog(table: str, bottle_id: str) -> None:
    row = get(table).set_index("ID").loc[bottle_id]
    title, _ = describe(table, row)
    st.markdown(f"**{title}**")
    with st.form("drink"):
        left, right = st.columns(2)
        tasted_on = left.date_input("Date", value=date.today())
        bottles = right.number_input("Bottles drunk", min_value=1, max_value=max(1, int(row["Quantity"])),
                                     value=1, step=1)
        rating = st.number_input("My rating (0.25-5)", min_value=0.25, max_value=5.0, value=None, step=0.25)
        occasion = st.text_input("Occasion", placeholder="Dinner with friends…")
        notes = st.text_area("Tasting notes", max_chars=NOTES_MAX)
        if st.form_submit_button("Log it and remove the bottles", type="primary"):
            change_quantity(table, bottle_id, -int(bottles))
            tasting = {
                "Date": tasted_on,
                "Type": KINDS[table]["label"].capitalize(),
                "Name": row["Name"],
                "Producer": row[KINDS[table]["producer"]],
                "Vintage": row.get("Vintage"),
                "Bottles": bottles,
                "Rating": rating,
                "Occasion": occasion,
                "Notes": notes,
            }
            save("Tastings", pd.concat([get("Tastings"), pd.DataFrame([tasting])], ignore_index=True))
            st.rerun()


# --- ✨ Suggestions (Claude + web search) ------------------------------------
# Needs `anthropic_api_key` in .streamlit/secrets.toml (or ANTHROPIC_API_KEY in the environment).
CLAUDE_MODEL = "claude-opus-5-5"
TEXT, INTEGER, NUMBER = ["string", "null"], ["integer", "null"], ["number", "null"]
SCORE_HELP = "Score found online with its source, e.g. '{}'. null if you did not find one: never invent it."
PRICE_HELP = "Typical current retail price for one bottle in euros (French shops if possible), from web results."
# Per table: (column, JSON key, JSON type, description for Claude)
SUGGEST_FIELDS = {
    "Wines": [
        ("Producer", "producer", TEXT, "Producer, domaine or château."),
        ("Region", "region", TEXT, "Appellation or region, e.g. 'Côtes du Rhône'."),
        ("Grape", "grape", TEXT, "Grape varieties, main one first, separated by ' / ', e.g. 'Grenache / Syrah'."),
        ("Drink from", "drink_from", INTEGER, "First year of the drinking window."),
        ("Drink until", "drink_until", INTEGER, "Last year of the drinking window."),
        ("Community score", "community_score", TEXT, SCORE_HELP.format("4.1/5 Vivino")),
        ("Est. price", "est_price", NUMBER, PRICE_HELP),
        ("Food pairing", "food_pairing", TEXT, "3 to 5 dishes or foods that go well with it, comma separated, "
                                               "short, e.g. 'Roast lamb, beef stew, mushrooms, aged Comté'."),
    ],
    "Beers": [
        ("Brewery", "brewery", TEXT, "Brewery name."),
        ("Country", "country", TEXT, "Country of the brewery, in English."),
        ("Style", "style", TEXT, "Beer style, e.g. 'NEIPA', 'Imperial Stout', 'Belgian Tripel'."),
        ("ABV", "abv", NUMBER, "Alcohol by volume in %."),
        ("Drink from", "drink_from", INTEGER, "First year of the drinking window, from the style's ageing potential "
                                              "and the vintage/bottling year. Fresh styles (IPA, NEIPA, pils): "
                                              "the purchase year."),
        ("Drink until", "drink_until", INTEGER, "Last year of the drinking window. Fresh styles: drink within "
                                                "months, so the same or next year."),
        ("Community score", "community_score", TEXT, SCORE_HELP.format("3.9/5 Untappd")),
        ("Est. price", "est_price", NUMBER, PRICE_HELP),
        ("Food pairing", "food_pairing", TEXT, "3 to 5 dishes or foods that go well with it, comma separated, "
                                               "short, e.g. 'Roast lamb, beef stew, mushrooms, aged Comté'."),
    ],
}
SUGGEST_PROMPT = """Today is {today}. Here is a {label} from my cellar:
{known}

Search the web to identify it, then call record_suggestion once with:
- details that are missing or wrong ({fields}),
- its community score ({score_sites}) and a typical current retail price in euros.
Prefer the exact {vintage}. For a score or price that is not for this exact bottle, say so in `comment`.
Use null for anything you cannot find or estimate reasonably. Write `comment` in one or two short sentences."""


def anthropic_client():
    import anthropic

    try:
        api_key = st.secrets.get("anthropic_api_key")
    except Exception:  # no secrets.toml
        api_key = None
    return anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()


def record_tool(table: str) -> dict:
    properties = {key: {"type": kind, "description": desc} for _, key, kind, desc in SUGGEST_FIELDS[table]}
    properties["comment"] = {"type": "string", "description": "Short note: confidence, which vintage/size the "
                                                               "price or score refers to."}
    properties["sources"] = {"type": "array", "items": {"type": "string"}, "description": "URLs you used."}
    return {
        "name": "record_suggestion",
        "description": f"Record the details found for the {KINDS[table]['label']}. Call it once, at the end.",
        "strict": True,
        "input_schema": {"type": "object", "properties": properties, "required": list(properties),
                         "additionalProperties": False},
    }


def ask_claude(table: str, row: pd.Series) -> dict:
    """Ask Claude (with web search) for details, score and price. Returns the record_suggestion input."""
    skip = {"ID", "Quantity", "Cellar", "Location", "Purchase date", "Rating", "Est. price", "Community score"}
    known = "\n".join(
        f"- {col}: {format_number(value) if col in NUMERIC else value}"
        for col, value in row.items()
        if col not in skip and not (pd.isna(value) or value == "")
    )
    wine = table == "Wines"
    prompt = SUGGEST_PROMPT.format(
        today=date.today().isoformat(), label=KINDS[table]["label"], known=known,
        fields=", ".join(col for col, *_ in SUGGEST_FIELDS[table] if col not in ("Community score", "Est. price")),
        score_sites="Vivino, CellarTracker or critics" if wine else "Untappd or RateBeer",
        vintage="vintage" if wine else "beer and year if given (not the brewery's other beers)",
    )
    messages = [{"role": "user", "content": prompt}]
    for _ in range(5):  # web search can pause a long turn: resume it
        response = anthropic_client().beta.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=16000,
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            tools=[{"type": "web_search_20260318", "name": "web_search", "max_uses": 5}, record_tool(table)],
            messages=messages,
        )
        for block in response.content:
            if block.type == "tool_use" and block.name == "record_suggestion":
                return dict(block.input)
        if response.stop_reason == "refusal":
            raise RuntimeError("Claude declined this request.")
        if response.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": response.content})
    raise RuntimeError("Claude did not return a suggestion. Try again.")


def as_text(col: str, value) -> str:
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return ""
    return format_number(value) if col in NUMERIC else str(value).strip()


def confirm_api_call(bottle_id: str) -> bool:
    """Gate before every paid Claude call: the password must be typed each time."""
    try:
        expected = st.secrets.get("suggest_password")
    except FileNotFoundError:
        expected = None
    if not expected:
        st.error("✨ is locked: add `suggest_password` to the app's secrets.")
        return False
    st.warning("This asks Claude with web search, paid from your API credits (about €0.05-0.25).", icon="💳")
    with st.form(f"confirm-{bottle_id}", border=False, clear_on_submit=True):
        password = st.text_input("Password", type="password")
        go = st.form_submit_button("✨ Search", type="primary")
    if not go:
        return False
    if not hmac.compare_digest(password.encode(), str(expected).encode()):
        st.error("Wrong password.")
        return False
    return True


@st.dialog("✨ Suggestions", width="large")
def suggest_dialog(table: str, bottle_id: str) -> None:
    import anthropic

    row = get(table).set_index("ID").loc[bottle_id]
    st.markdown(f"**{describe(table, row)[0]}**")
    cache = st.session_state.setdefault("suggestions", {})
    if bottle_id not in cache and not confirm_api_call(bottle_id):
        return
    if bottle_id not in cache:
        with st.spinner("Searching the web… (up to a minute)"):
            try:
                cache[bottle_id] = ask_claude(table, row)
            except anthropic.AuthenticationError:
                st.error("Invalid Anthropic API key: check `anthropic_api_key` in `.streamlit/secrets.toml`.")
                return
            except TypeError as e:  # the SDK raises this when no key is configured at all
                if "authentication method" not in str(e):
                    raise
                st.error("No Anthropic API key: add `anthropic_api_key` to `.streamlit/secrets.toml`.")
                return
            except anthropic.RateLimitError:
                st.error("Too many requests right now: try again in a minute.")
                return
            except anthropic.APIStatusError as e:
                st.error(f"Claude API error ({e.status_code}): {e.message}")
                return
            except anthropic.APIConnectionError:
                st.error("Network error: check your connection.")
                return
            except anthropic.AnthropicError as e:  # e.g. no key configured at all
                st.error(f"Claude is not set up: {e}")
                return
            except RuntimeError as e:
                st.error(str(e))
                return
    found = cache[bottle_id]

    st.caption("Tick what to keep. Current values are struck through.")
    chosen = {}
    for col, key, *_ in SUGGEST_FIELDS[table]:
        new, current = as_text(col, found.get(key)), as_text(col, row[col])
        if not new or new == current:
            continue
        unit = " €" if col == "Est. price" else ""
        label = f"**{col}**: {new}{unit}" + (f" ~~{current}{unit}~~" if current else "")
        # Fill empty cells by default, never overwrite your values unless you tick them
        if st.checkbox(label, value=not current, key=f"pick-{bottle_id}-{col}"):
            chosen[col] = found[key]
    if found.get("comment"):
        st.info(found["comment"], icon="💬")
    if found.get("sources"):
        st.caption("Sources: " + " · ".join(f"[{i}]({url})" for i, url in enumerate(found["sources"], 1)))

    with st.container(horizontal=True):
        if st.button("Apply", type="primary", disabled=not chosen):
            df = get(table).copy()
            mask = df["ID"] == bottle_id
            for col, value in chosen.items():
                df.loc[mask, col] = value
            save(table, df)
            cache.pop(bottle_id)
            st.toast(f"Updated {', '.join(chosen)}", icon="✨")
            st.rerun()
        if st.button("🔄 Search again"):
            cache.pop(bottle_id)
            st.rerun(scope="fragment")
# ---------------------------------------------------------------------------


def add_form(table: str) -> None:
    with st.form(f"add-{table}", clear_on_submit=True):
        name = st.text_input("Name *")
        left, right = st.columns(2)
        if table == "Wines":
            extra = {
                "Producer": left.text_input("Producer"),
                "Colour": right.selectbox("Colour", WINE_COLOURS),
                "Vintage": left.number_input("Vintage", min_value=1900, max_value=2100, value=None, step=1),
                "Region": right.text_input("Region / appellation"),
                "Grape": left.text_input("Grape"),
                "Drink from": right.number_input("Drink from (year)", min_value=1900, max_value=2200, value=None),
                "Drink until": left.number_input("Drink until (year)", min_value=1900, max_value=2200, value=None),
            }
        else:
            extra = {
                "Brewery": left.text_input("Brewery"),
                "Country": right.text_input("Country"),
                "Style": left.text_input("Style", placeholder="IPA, stout, sour…"),
                "Vintage": right.number_input("Vintage (year on the bottle)", min_value=1900, max_value=2100,
                                              value=None, step=1),
                "ABV": left.number_input("ABV %", min_value=0.0, max_value=70.0, value=None, step=0.1),
                "Format": right.selectbox("Format", BEER_FORMATS, index=1),
                "Best before": left.date_input("Best before", value=None),
                "Drink from": right.number_input("Drink from (year)", min_value=1900, max_value=2200, value=None),
                "Drink until": left.number_input("Drink until (year)", min_value=1900, max_value=2200, value=None),
            }
        quantity = right.number_input("Quantity", min_value=1, value=1, step=1)
        cellar = left.selectbox("Cellar", CELLARS, index=None, placeholder="Whose cellar?")
        location = right.text_input("Location", placeholder="Rack A, shelf 2…")
        price = left.number_input("Price per bottle (€)", min_value=0.0, value=None, step=0.5)
        purchased = st.date_input("Purchase date", value=date.today())
        notes = st.text_area("Notes", max_chars=NOTES_MAX)
        if st.form_submit_button(f"Add {KINDS[table]['label']}", type="primary"):
            if not name.strip():
                st.error("Name is required.")
                return
            bottle = {"ID": new_id(), "Name": name.strip(), **extra, "Quantity": quantity,
                      "Cellar": cellar or "", "Location": location,
                      "Price": price, "Purchase date": purchased, "Notes": notes}
            save(table, pd.concat([get(table), pd.DataFrame([bottle])], ignore_index=True))
            st.toast(f"Added {name}", icon=KINDS[table]["icon"])
            st.rerun()  # refresh counters and cards with the new bottle


# Multi-choice filters in the Filters popover, per table (Status is computed, the rest are columns)
FILTERS = {
    "Wines": ["Colour", "Status", "Region", "Producer", "Cellar"],
    "Beers": ["Style", "Status", "Brewery", "Country", "Format", "Cellar"],
}
# Sort choices: column and ascending order; None = bottles to drink soon first
SORTS = {
    "Drink first": None,
    "Name (A→Z)": ("Name", True),
    "Producer (A→Z)": ("_producer", True),  # shown as "Brewery (A→Z)" on beers
    "Vintage (oldest first)": ("Vintage", True),
    "Vintage (newest first)": ("Vintage", False),
    "Drink until (soonest)": ("Drink until", True),
    "Best before (soonest)": ("Best before", True),
    "Community score (best)": ("_score", False),
    "My rating (best)": ("Rating", False),
    "Estimated price (highest)": ("Est. price", False),
    "Quantity (most)": ("Quantity", False),
}


def score_value(text: str) -> float:
    """Community score on a 0-100 scale, to sort '4.1/5 Untappd' and '94 pts Parker' alike."""
    if match := re.search(r"(\d+(?:\.\d+)?)\s*/\s*(\d+)", text):
        return float(match[1]) / float(match[2]) * 100
    if match := re.search(r"\d+(?:\.\d+)?", text):
        value = float(match[0])
        return value * 20 if value <= 5 else value * 5 if value <= 20 else value
    return float("nan")


def filtered(table: str, df: pd.DataFrame) -> pd.DataFrame:
    df = df.assign(Status=[status(table, row) for _, row in df.iterrows()] if len(df) else [])
    fixed = {"Colour": WINE_COLOURS, "Cellar": CELLARS, "Format": BEER_FORMATS}
    sorts = [s for s in SORTS if table == "Beers" or s != "Best before (soonest)"]
    # Search, Filters and Sort on one row: compact on a phone, one click away on the laptop
    state = st.session_state
    active = (sum(bool(state.get(f"filter-{table}-{col}")) for col in FILTERS[table])
              + bool(state.get(f"empty-{table}")))
    sort_key = f"sort-{table}"
    with st.container(horizontal=True, vertical_alignment="bottom", gap="small"):
        search = st.text_input("Search", key=f"search-{table}", placeholder="Name, producer, region, location…",
                               label_visibility="collapsed")
        with st.popover(f"Filters ({active})" if active else "Filters", icon=":material/filter_list:",
                        width="content"):
            chosen = {}
            for col in FILTERS[table]:
                present = {v for v in df[col] if v}
                options = [v for v in fixed[col] if v in present] if col in fixed else sorted(present)
                chosen[col] = st.multiselect(col, options, key=f"filter-{table}-{col}")
            show_empty = st.toggle("Show finished bottles", key=f"empty-{table}")
        with st.popover("Sort", icon=":material/sort:", width="content"):
            sort = st.radio("Sort by", sorts, key=sort_key, label_visibility="collapsed",
                            format_func=lambda s: s.replace("Producer", KINDS[table]["producer"]))

    if search:
        text = df.drop(columns="ID").astype(object).fillna("").astype(str).agg(" ".join, axis=1)
        df = df[text.str.contains(search, case=False, regex=False)]
    for col, values in chosen.items():
        if values:
            df = df[df[col].isin(values)]
    if not show_empty:
        df = df[df["Quantity"] > 0]
    if SORTS[sort] is None:  # bottles to drink soon first, then by name
        df = df.assign(_key=~df["Status"].map(is_urgent)).sort_values(["_key", "Name"])
    else:
        col, ascending = SORTS[sort]
        if col == "_score":
            key = df["Community score"].map(score_value)
        elif col == "_producer":  # bottles without a producer go last
            key = df[KINDS[table]["producer"]].replace("", None)
        else:
            key = df[col]
        df = df.assign(_key=key)
        df = df.sort_values(["_key", "Name"], ascending=[ascending, True], na_position="last")
    return df.drop(columns=["_key", "Status"])


INTEGERS = {"Vintage", "Quantity", "Drink from", "Drink until"}
FIELD_LABELS = {"Price": "Paid (€ per bottle)", "Est. price": "Estimated price (€)", "Rating": "My rating (0.25-5)",
                "Community score": "Community score (online)", "ABV": "ABV %"}


def field_input(table: str, col: str, value, key: str):
    """One edit widget per column, typed like the column."""
    label = FIELD_LABELS.get(col, col)
    empty = value is None or (not isinstance(value, str) and pd.isna(value))
    if col in ("Colour", "Format", "Cellar"):
        options = {"Colour": WINE_COLOURS, "Format": BEER_FORMATS, "Cellar": CELLARS}[col]
        options = options + ([value] if value and value not in options else [])
        return st.selectbox(label, options, index=None if empty or not value else options.index(value), key=key)
    if col in INTEGERS:
        limits = {"Quantity": (0, 9999)}.get(col, (1900, 2200))
        return st.number_input(label, *limits, value=None if empty else int(value), step=1, key=key)
    if col == "Rating":
        return st.number_input(label, min_value=0.25, max_value=5.0, value=None if empty else float(value),
                               step=0.25, key=key)
    if col in NUMERIC:
        return st.number_input(label, min_value=0.0, value=None if empty else float(value),
                               step=0.1 if col == "ABV" else 0.5, key=key)
    if col in DATES:
        return st.date_input(label, value=None if empty else value, key=key)
    if col == "Notes":  # older notes longer than the limit stay editable instead of crashing
        return st.text_area(label, value=value, key=key, max_chars=max(NOTES_MAX, len(value)))
    if col == "Food pairing":
        return st.text_area(label, value=value, key=key)
    return st.text_input(label, value=value, key=key)


@st.dialog("ℹ️ Bottle details", width="large")
def info_dialog(table: str, bottle_id: str) -> None:
    row = get(table).set_index("ID").loc[bottle_id]
    title, details = describe(table, row)
    st.markdown(f"**{title}**")
    st.caption(cellar_line(table, row))
    with st.form(f"edit-{bottle_id}", border=False):
        columns = [c for c in TABLES[table] if c not in ("ID", "Food pairing", "Notes")]
        left, right = st.columns(2)
        values = {}
        for i, col in enumerate(columns):
            with left if i % 2 == 0 else right:
                values[col] = field_input(table, col, row.get(col), key=f"edit-{bottle_id}-{col}")
        for col in ("Food pairing", "Notes"):  # long text: full width
            values[col] = field_input(table, col, row[col], key=f"edit-{bottle_id}-{col}")
        if st.form_submit_button("💾 Save changes", type="primary"):
            if not str(values["Name"] or "").strip():
                st.error("Name is required.")
                return
            df = get(table).copy()
            mask = df["ID"] == bottle_id
            for col, value in values.items():
                df.loc[mask, col] = value.strip() if isinstance(value, str) else value
            save(table, df)
            st.toast(f"Saved {values['Name']}", icon="✅")
            st.rerun()

    st.divider()
    with st.container(horizontal=True, vertical_alignment="center"):
        sure = st.checkbox("Yes, delete this bottle", key=f"confirm-delete-{bottle_id}")
        if st.button("🗑️ Delete", disabled=not sure, key=f"delete-{bottle_id}"):
            df = get(table)
            save(table, df[df["ID"] != bottle_id])
            st.toast(f"Deleted {title}", icon="🗑️")
            st.rerun()


def render_cards(table: str, df: pd.DataFrame) -> None:
    if df.empty:
        st.info(f"No {KINDS[table]['label']} to show.")
    for _, row in df.iterrows():
        title, details = describe(table, row)
        with st.container(border=True):
            st.markdown(f"**{title}**")
            pairing = f"🍽️ {row['Food pairing']}" if row["Food pairing"] else ""
            for line in (details, cellar_line(table, row), pairing):
                if line:
                    st.caption(line)
            with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                qty = int(row["Quantity"])
                st.markdown(f"**{qty}** bottle{'s' if qty != 1 else ''}")
                st.button("➖", key=f"dec-{row['ID']}", on_click=change_quantity, args=(table, row["ID"], -1),
                          disabled=qty <= 0, help="Remove one (no tasting logged)")
                st.button("➕", key=f"inc-{row['ID']}", on_click=change_quantity, args=(table, row["ID"], 1),
                          help="Add one")
                if st.button("🥂 Drink", key=f"drink-{row['ID']}", disabled=qty <= 0):
                    drink_dialog(table, row["ID"])
                if st.button("✨", key=f"suggest-{row['ID']}", help="Suggest details, score and price from the web"):
                    suggest_dialog(table, row["ID"])
                if st.button("ℹ️", key=f"info-{row['ID']}", help="All details: view, edit or delete"):
                    info_dialog(table, row["ID"])


def render_table(table: str) -> None:
    st.caption("Edit any cell, add or delete rows, then save. Filters don't apply here.")
    number = {"min_value": 0, "step": 1, "format": "%d"}
    config = {
        "Quantity": st.column_config.NumberColumn(**number, default=1),
        "Price": st.column_config.NumberColumn("Price (€)", min_value=0.0, format="%.2f", help="What you paid"),
        "Est. price": st.column_config.NumberColumn("Est. price (€)", min_value=0.0, format="%.2f",
                                                    help="Current market price found online"),
        "Purchase date": st.column_config.DateColumn(format="YYYY-MM-DD"),
        "Rating": st.column_config.NumberColumn(min_value=0.25, max_value=5.0, step=0.25, format="%.2f ⭐",
                                                help="Your own score"),
        "Community score": st.column_config.TextColumn(help="Online score with its source, e.g. 4.1/5 Vivino"),
        "Vintage": st.column_config.NumberColumn(**number),
        "Drink from": st.column_config.NumberColumn(**number),
        "Drink until": st.column_config.NumberColumn(**number),
        "Cellar": st.column_config.SelectboxColumn(options=CELLARS),
        "Notes": st.column_config.TextColumn(max_chars=NOTES_MAX),
    }
    if table == "Wines":
        config |= {
            "Colour": st.column_config.SelectboxColumn(options=WINE_COLOURS),
        }
    else:
        config |= {
            "ABV": st.column_config.NumberColumn("ABV %", min_value=0.0, step=0.1, format="%.1f"),
            "Format": st.column_config.SelectboxColumn(options=BEER_FORMATS),
            "Best before": st.column_config.DateColumn(format="YYYY-MM-DD"),
        }
    edited = st.data_editor(
        get(table),
        key=f"editor-{table}",
        num_rows="dynamic",
        hide_index=True,
        column_order=[c for c in TABLES[table] if c != "ID"],
        column_config=config,
    )
    if st.button("💾 Save", key=f"save-{table}", type="primary"):
        save(table, edited)
        st.toast("Saved", icon="✅")
        st.rerun()


def render_bottles(table: str) -> None:
    df = get(table)
    in_stock = df[df["Quantity"] > 0]
    with st.container(horizontal=True, horizontal_alignment="distribute"):
        st.metric("Bottles", int(in_stock["Quantity"].sum()), width="content")
        st.metric("References", len(in_stock), width="content")
        st.metric("Estimated value", f"{bottle_value(in_stock):,.0f} €", width="content",
                  help="Quantity × estimated price (or price paid when there is no estimate)")

    with st.expander(f"➕ Add a {KINDS[table]['label']}"):
        add_form(table)

    view = st.segmented_control("View", ["Cards", "Table"], default="Cards", key=f"view-{table}",
                                label_visibility="collapsed")
    if view == "Table":
        render_table(table)
    else:
        render_cards(table, filtered(table, df))


def render_overview() -> None:
    wines, beers, tastings = get("Wines"), get("Beers"), get("Tastings")
    this_year = pd.to_datetime(tastings["Date"], errors="coerce").dt.year == date.today().year
    with st.container(horizontal=True, horizontal_alignment="distribute"):
        st.metric("🍷 Wines", int(wines["Quantity"].sum()), width="content")
        st.metric("🍺 Beers", int(beers["Quantity"].sum()), width="content")
        st.metric("Estimated value", f"{bottle_value(wines) + bottle_value(beers):,.0f} €", width="content",
                  help="Quantity × estimated price (or price paid when there is no estimate)")
        st.metric("Tastings this year", int(this_year.sum()), width="content")

    st.subheader("⏳ To drink soon")
    soon = [
        {"": KINDS[table]["icon"], "Bottle": describe(table, row)[0], "Qty": int(row["Quantity"]), "Status": s}
        for table in KINDS
        for _, row in get(table).iterrows()
        if row["Quantity"] > 0 and is_urgent(s := status(table, row))
    ]
    if soon:
        st.dataframe(pd.DataFrame(soon), hide_index=True)
    else:
        st.caption("Nothing urgent. 👌")

    left, right = st.columns(2)
    with left:
        st.subheader("🍷 By colour")
        by_colour = wines[wines["Quantity"] > 0].groupby("Colour")["Quantity"].sum()
        st.dataframe(by_colour.rename("Bottles"))
    with right:
        st.subheader("🍺 By style")
        by_style = beers[beers["Quantity"] > 0].groupby("Style")["Quantity"].sum()
        st.dataframe(by_style.rename("Bottles"))

    for table, kind in KINDS.items():
        st.subheader(f"📝 {kind['label'].capitalize()} tastings")
        render_tastings(table, tastings)


def render_tastings(table: str, tastings: pd.DataFrame) -> None:
    """Tastings of one kind (wine or beer), newest first. Edit cells or delete rows, then save."""
    kind = KINDS[table]
    label = kind["label"].capitalize()
    recent = tastings[tastings["Type"] == label]
    if recent.empty:
        st.caption(f"No {kind['label']} tastings yet: use 🥂 Drink on a bottle.")
        return
    recent = recent.sort_values("Date", ascending=False, na_position="last")
    key = f"tastings-{table}"
    edited = st.data_editor(
        recent, key=key, num_rows="dynamic", hide_index=True, height=min(400, 38 + 35 * (len(recent) + 1)),
        column_order=[c for c in TABLES["Tastings"] if c != "Type"],
        column_config={
            "Date": st.column_config.DateColumn(format="YYYY-MM-DD"),
            "Producer": kind["producer"],
            "Vintage": st.column_config.NumberColumn(min_value=0, step=1, format="%d"),
            "Bottles": st.column_config.NumberColumn(min_value=1, step=1, format="%d", default=1),
            "Rating": st.column_config.NumberColumn(min_value=0.25, max_value=5.0, step=0.25, format="%.2f ⭐"),
            "Notes": st.column_config.TextColumn(max_chars=NOTES_MAX),
        },
    )
    st.caption("Edit any cell, or select rows and delete them, then save. "
               "Changing or deleting a tasting doesn't change the bottle count: use ➖ / ➕ on its card.")
    if st.button("💾 Save tastings", key=f"save-{key}", type="primary"):
        edited = edited.assign(Type=label)
        save("Tastings", pd.concat([tastings[tastings["Type"] != label], edited], ignore_index=True))
        st.session_state.pop(key, None)
        st.toast("Tastings saved", icon="✅")
        st.rerun()


st.session_state.setdefault("data", {})
backup_once_per_visit()

st.title("🍷🍺 La Cave")
wines_tab, beers_tab, cellar_tab = st.tabs(["🍷 Wines", "🍺 Beers", "📊 Cellar"])
with wines_tab:
    render_bottles("Wines")
with beers_tab:
    render_bottles("Beers")
with cellar_tab:
    render_overview()

if st.button("🔄 Reload data"):
    st.session_state.data = {}
    st.rerun()
