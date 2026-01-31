import os
import csv
import asyncio
import sqlite3
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

# =============================
# Config
# =============================
load_dotenv()

TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
FA_API_KEY = os.getenv("FLIGHTAWARE_API_KEY")
FR24_URL = os.getenv("FR24_PUBLIC_FLIGHTS_URL")

if not TG_TOKEN or not FA_API_KEY or not FR24_URL:
    raise RuntimeError("Missing required environment variables")

FA_BASE = "https://aeroapi.flightaware.com/aeroapi"
LOCAL_TZ = ZoneInfo("America/Los_Angeles")
STATUS_UPDATE_SECONDS = 120
UA = "Mozilla/5.0"

# =============================
# OpenFlights databases
# =============================
def load_airports(path="airports.dat"):
    airports = {}
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 6:
                continue
            name = row[1].strip()
            city = row[2].strip()
            country = row[3].strip()
            iata = row[4].strip().upper()
            if iata and iata != "\\N":
                airports[iata] = {"name": name, "city": city, "country": country}
    return airports

def load_airlines(path="airlines.dat"):
    airlines_by_iata = {}
    airlines_by_icao = {}
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 7:
                continue
            name = row[1].strip()
            iata = row[3].strip().upper() if row[3].strip() != "\\N" else ""
            icao = row[4].strip().upper() if row[4].strip() != "\\N" else ""
            country = row[6].strip()
            data = {"name": name, "country": country, "iata": iata, "icao": icao}
            if iata:
                airlines_by_iata[iata] = data
            if icao:
                airlines_by_icao[icao] = data
    return airlines_by_iata, airlines_by_icao

def load_planes(path="planes.dat"):
    planes = {}
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 3:
                continue
            name = row[0].strip()
            iata = row[1].strip().upper() if row[1].strip() != "\\N" else ""
            icao = row[2].strip().upper() if row[2].strip() != "\\N" else ""
            if icao:
                planes[icao] = name
            if iata:
                planes[iata] = name
    return planes

AIRPORTS = load_airports("airports.dat")
AIRLINES_IATA, AIRLINES_ICAO = load_airlines("airlines.dat")
PLANES = load_planes("planes.dat")

def format_airport(code: str) -> str:
    if not code:
        return "—"
    code = code.upper()
    a = AIRPORTS.get(code)
    if not a:
        return code
    parts = [a["name"]]
    if a.get("city"):
        parts.append(a["city"])
    if a.get("country"):
        parts.append(a["country"])
    return f"{', '.join(parts)} ({code})"

def format_airline(code: str) -> str:
    if not code:
        return "—"
    code = code.upper()
    a = AIRLINES_ICAO.get(code) or AIRLINES_IATA.get(code)
    if not a:
        return code
    country = a.get("country") or ""
    return f"{a['name']}, {country} ({code})" if country else f"{a['name']} ({code})"

def format_aircraft(code: str) -> str:
    if not code:
        return "—"
    code = code.upper()
    name = PLANES.get(code)
    return f"{name} ({code})" if name else code

# =============================
# DB (Telegram chats)
# =============================
db = sqlite3.connect("flights_tg.db")
cur = db.cursor()

cur.execute("""
CREATE TABLE IF NOT EXISTS chat_settings (
    chat_id INTEGER PRIMARY KEY,
    status_message_id INTEGER
)
""")
db.commit()

# =============================
# Core helpers
# =============================
def fa_headers():
    return {"x-apikey": FA_API_KEY, "User-Agent": UA}

def parse_iso(ts):
    if not ts:
        return None
    if ts.endswith("Z"):
        ts = ts.replace("Z", "+00:00")
    return datetime.fromisoformat(ts)

def countdown(dt):
    if not dt:
        return "—"
    delta = dt.astimezone(LOCAL_TZ) - datetime.now(tz=LOCAL_TZ)
    mins = max(0, int(delta.total_seconds() // 60))
    h, m = divmod(mins, 60)
    return f"{h}h {m}m" if h else f"{m}m"

# =============================
# FR24 parsing (ALL columns)
# =============================
def parse_fr24(html):
    soup = BeautifulSoup(html, "html.parser")
    flights = []

    for tr in soup.select("tr"):
        tds = [td.get_text(strip=True) for td in tr.select("td")]
        if len(tds) < 11:
            continue

        flights.append({
            "date": tds[0],
            "flight": tds[1],
            "reg": tds[2] or None,
            "origin": tds[3],
            "dest": tds[4],
            "dist": tds[5] or None,
            "sched_dep": tds[6],
            "sched_arr": tds[7],
            "airline": tds[8],
            "aircraft": tds[9],
            "seat": tds[10] or None,
        })

    return flights

def get_next_two_flights(flights):
    def flight_dt(f):
        try:
            return datetime.fromisoformat(f"{f['date']} {f['sched_dep']}")
        except Exception:
            return datetime.max

    today = date.today().isoformat()
    future = [f for f in flights if f["date"] >= today]
    if not future:
        return None, None

    future.sort(key=flight_dt)
    return future[0], (future[1] if len(future) > 1 else None)

def get_fa_instance(flight_no, fr24_date):
    target = datetime.fromisoformat(fr24_date).date()
    d = datetime.fromisoformat(fr24_date).replace(tzinfo=LOCAL_TZ)

    start = (d - timedelta(hours=12)).astimezone(ZoneInfo("UTC")).isoformat()
    end = (d + timedelta(hours=36)).astimezone(ZoneInfo("UTC")).isoformat()

    r = requests.get(
        f"{FA_BASE}/flights/{flight_no}",
        headers=fa_headers(),
        params={"start": start, "end": end, "max_pages": 1},
        timeout=20
    )
    if r.status_code != 200:
        return None

    candidates = []
    for f in r.json().get("flights", []):
        if f.get("actual_on"):
            continue

        off = parse_iso(f.get("scheduled_off")) or parse_iso(f.get("estimated_off"))
        if not off:
            continue

        off_local = off.astimezone(LOCAL_TZ)
        if off_local.date() != target:
            continue

        candidates.append((off_local, f))

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]

# =============================
# Render message (Telegram MarkdownV2-safe-ish)
# =============================
def render_status(fr, fa, after):
    if not fr:
        return "🧭 *Hana’s Next Flight*\n\nNo upcoming flights detected."

    lines = []
    lines.append("🧭 *Hana’s Next Flight*")
    lines.append("")
    lines.append(f"*{fr['flight']}*")
    lines.append(f"{format_airport(fr['origin'])} → {format_airport(fr['dest'])}")
    lines.append("")
    lines.append(f"*Scheduled*\n{fr['date']} · {fr['sched_dep']} → {fr['sched_arr']}")
    lines.append("")
    lines.append(f"*Airline:* {format_airline(fr['airline'])}")
    lines.append(f"*Aircraft:* {format_aircraft(fr['aircraft'])}")

    if fr.get("reg"):
        lines.append(f"*Registration:* {fr['reg']}")
    if fr.get("seat"):
        lines.append(f"*Seat:* {fr['seat']}")
    if fr.get("dist"):
        lines.append(f"*Distance:* {fr['dist']}")

    lines.append("")
    if fa:
        off = parse_iso(fa.get("scheduled_off")) or parse_iso(fa.get("estimated_off"))
        status = fa.get("status", "Scheduled")
        lines.append(f"*Departs in:* {countdown(off)}")
        lines.append(f"*Status:* {status}")
        if fa.get("fa_flight_id"):
            lines.append(f"*Live map:* https://flightaware.com/live/flight/id/{fa['fa_flight_id']}")
    else:
        lines.append("*Status:* 📅 Flight confirmed · ⏳ Timing pending from FlightAware")

    if after:
        lines.append("")
        lines.append("🗓️ *After that*")
        lines.append(f"*{after['flight']}*")
        lines.append(f"{format_airport(after['origin'])} → {format_airport(after['dest'])}")
        lines.append(f"{after['date']} · {after['sched_dep']} → {after['sched_arr']}")
        lines.append(f"*Airline:* {format_airline(after['airline'])}")
        lines.append(f"*Aircraft:* {format_aircraft(after['aircraft'])}")
        if after.get("reg"):
            lines.append(f"*Registration:* {after['reg']}")
        if after.get("seat"):
            lines.append(f"*Seat:* {after['seat']}")
        if after.get("dist"):
            lines.append(f"*Distance:* {after['dist']}")

    return "\n".join(lines)

async def build_status_text():
    r = requests.get(FR24_URL, headers={"User-Agent": UA}, timeout=20)
    flights = parse_fr24(r.text) if r.status_code == 200 else []
    next_f, after = get_next_two_flights(flights)
    fa = get_fa_instance(next_f["flight"], next_f["date"]) if next_f else None
    return render_status(next_f, fa, after)

# =============================
# Commands
# =============================
async def set_status_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    # Send placeholder
    msg = await context.bot.send_message(chat_id=chat_id, text="Updating…")

    # Save
    cur.execute("""
        INSERT INTO chat_settings (chat_id, status_message_id)
        VALUES (?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
        status_message_id=excluded.status_message_id
    """, (chat_id, msg.message_id))
    db.commit()

    # Pin
    try:
        await context.bot.pin_chat_message(chat_id=chat_id, message_id=msg.message_id, disable_notification=True)
    except:
        pass

    # Instant refresh
    text = await build_status_text()
    await context.bot.edit_message_text(chat_id=chat_id, message_id=msg.message_id, text=text, parse_mode=ParseMode.MARKDOWN)

    await update.message.reply_text("✅ Status message created, pinned, and refreshed.")

async def refresh_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    cur.execute("SELECT status_message_id FROM chat_settings WHERE chat_id=?", (chat_id,))
    row = cur.fetchone()
    if not row:
        await update.message.reply_text("❌ No status message set. Run /set_status_message first.")
        return

    msg_id = row[0]
    text = await build_status_text()

    try:
        await context.bot.edit_message_text(chat_id=chat_id, message_id=msg_id, text=text, parse_mode=ParseMode.MARKDOWN)
        await update.message.reply_text("🔄 Refreshed.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Could not edit message: {e}")

# =============================
# Background Loop
# =============================
async def background_refresh(app: Application):
    while True:
        cur.execute("SELECT chat_id, status_message_id FROM chat_settings")
        chats = cur.fetchall()

        for chat_id, msg_id in chats:
            try:
                text = await build_status_text()
                await app.bot.edit_message_text(chat_id=chat_id, message_id=msg_id, text=text, parse_mode=ParseMode.MARKDOWN)
            except:
                pass

        await asyncio.sleep(STATUS_UPDATE_SECONDS)

# =============================
# Main
# =============================
def main():
    app = Application.builder().token(TG_TOKEN).build()

    app.add_handler(CommandHandler("set_status_message", set_status_message))
    app.add_handler(CommandHandler("refresh_status", refresh_status))

    async def on_startup(app_: Application):
        app_.create_task(background_refresh(app_))

    app.post_init = on_startup
    app.run_polling()

if __name__ == "__main__":
    main()
