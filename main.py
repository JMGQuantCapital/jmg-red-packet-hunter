import os, re, json, time, urllib.request, urllib.parse, xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from html import unescape

STATE_PATH = Path("state.json")
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
if not TOKEN:
    raise SystemExit("Missing TELEGRAM_BOT_TOKEN GitHub secret")

# Bing News RSS is used as a public discovery feed. It is not a complete
# Binance Square crawler and results may be delayed or incomplete.
DEFAULT_QUERY = 'site:binance.com/en/square "red packet" OR "red packet code"'
FEED_URLS = [
    "https://www.bing.com/news/search?q=" + urllib.parse.quote(DEFAULT_QUERY) + "&format=rss"
]
KEYWORDS = ("red packet", "redpacket", "red-packet", "red envelope")
CODE_LABEL = re.compile(
    r"(?:code|usdt|bnb|eth|btc|sol|xrp|doge|pepe|ton|not|dogs|trx|ltc|"
    r"gift|packet)\s*[:：=\-]?\s*([A-Z0-9]{6,12})",
    re.IGNORECASE
)

def load_state():
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"offset": 0, "chat_id": None, "seen": [], "last_run": None}

def save_state(state):
    # Bound state growth to keep the repository file small.
    state["seen"] = state.get("seen", [])[-2000:]
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")

def telegram(method, payload=None):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    data = urllib.parse.urlencode(payload or {}).encode()
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "JMG-Red-Packet-Hunter/1.0"})
    with urllib.request.urlopen(req, timeout=20) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error for {method}: {result}")
    return result["result"]

def send_message(chat_id, text):
    return telegram("sendMessage", {
        "chat_id": str(chat_id),
        "text": text,
        "disable_web_page_preview": "true"
    })

def process_telegram_updates(state):
    # A user who sends /start privately establishes the destination chat ID.
    updates = telegram("getUpdates", {"offset": state.get("offset", 0), "timeout": 0})
    force_scan = False
    for update in updates:
        state["offset"] = max(state.get("offset", 0), update["update_id"] + 1)
        message = update.get("message") or update.get("edited_message")
        if not message:
            continue
        text = (message.get("text") or "").strip()
        command = text.split("@", 1)[0].split()[0] if text else ""
        chat = message.get("chat", {})
        if chat.get("type") != "private":
            continue
        if command == "/start":
            state["chat_id"] = chat.get("id")
            send_message(
                state["chat_id"],
                "JMG Red Packet Hunter V1.0 is connected.\\n"
                "I will send alerts when the scheduled public-source scan finds a possible code.\\n"
                "Alerts are unverified until you check them in the official Binance app."
            )
        elif state.get("chat_id") == chat.get("id") and command == "/status":
            send_message(chat["id"], "Hunter service is running when its GitHub Actions schedule executes. It is a scheduled scanner, not a continuous 24/7 process.")
        elif state.get("chat_id") == chat.get("id") and command == "/help":
            send_message(chat["id"], "Commands: /start, /status, /scan, /latest, /help. Scanning is scheduled; it is not continuous.")
        elif state.get("chat_id") == chat.get("id") and command == "/scan":
            force_scan = True
            send_message(chat["id"], "Manual scan requested. I am checking the configured public RSS discovery feed now.")
        elif state.get("chat_id") == chat.get("id") and command == "/latest":
            latest = state.get("latest", [])
            if latest:
                send_message(chat["id"], "Latest discovered candidates (unverified):\\n" + "\\n".join(latest[-10:]))
            else:
                send_message(chat["id"], "No candidate codes have been discovered yet.")
    return state, force_scan

def fetch_feed(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 JMG-Red-Packet-Hunter/1.0"})
    with urllib.request.urlopen(req, timeout=25) as response:
        raw = response.read()
    root = ET.fromstring(raw)
    entries = []
    # RSS 2.0 and Atom support
    for item in root.findall(".//item"):
        entries.append({
            "title": item.findtext("title", default=""),
            "link": item.findtext("link", default=""),
            "summary": item.findtext("description", default=""),
            "published": item.findtext("pubDate", default="")
        })
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for item in root.findall(".//a:entry", ns):
        link_el = item.find("a:link", ns)
        entries.append({
            "title": item.findtext("a:title", default="", namespaces=ns),
            "link": link_el.attrib.get("href", "") if link_el is not None else "",
            "summary": item.findtext("a:summary", default="", namespaces=ns),
            "published": item.findtext("a:published", default="", namespaces=ns)
        })
    return entries

def parse_date(value):
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        except Exception:
            return None

def clean_html(value):
    value = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", unescape(value)).strip()

def find_codes(text):
    found = []
    for match in CODE_LABEL.finditer(text.upper()):
        code = match.group(1).upper()
        if any(c.isalpha() for c in code) and any(c.isdigit() for c in code):
            if code not in found:
                found.append(code)
    return found

def main():
    state = load_state()
    state, force_scan = process_telegram_updates(state)
    if not state.get("chat_id"):
        print("No private chat registered yet. Open your bot and send /start.")
        save_state(state)
        return

    now = datetime.now(timezone.utc)
    seen = set(state.get("seen", []))
    alerts = []
    for feed_url in FEED_URLS:
        try:
            entries = fetch_feed(feed_url)
        except Exception as exc:
            print(f"Feed fetch failed: {exc}")
            continue
        for entry in entries:
            title = clean_html(entry.get("title", ""))
            summary = clean_html(entry.get("summary", ""))
            text = f"{title} {summary}"
            lowered = text.lower()
            if not any(word in lowered for word in KEYWORDS):
                continue
            published = parse_date(entry.get("published", ""))
            if published and published < now - timedelta(hours=48):
                continue
            codes = find_codes(text)
            for code in codes:
                key = code
                if key in seen:
                    continue
                seen.add(key)
                stamp = published.strftime("%Y-%m-%d %H:%M UTC") if published else "Publication time unavailable"
                link = entry.get("link") or "Source link unavailable"
                alerts.append(
                    "🎁 POSSIBLE BINANCE RED PACKET CODE\\n"
                    f"Code: {code}\\n"
                    "Status: UNVERIFIED — check manually\\n"
                    f"Source time: {stamp}\\n"
                    f"Source: {title[:220]}\\n"
                    f"Link: {link}\\n\\n"
                    "Only try codes in the official Binance app. Do not make repeated guesses."
                )
    for alert in alerts[:15]:
        try:
            send_message(state["chat_id"], alert)
            time.sleep(0.5)
        except Exception as exc:
            print(f"Telegram send failed: {exc}")
    state["seen"] = list(seen)
    state["latest"] = (state.get("latest", []) + [
        f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} — {a.splitlines()[1].replace('Code: ', '')}"
        for a in alerts[:15]
    ])[-30:]
    state["last_run"] = now.isoformat()
    save_state(state)
    print(f"Scan complete. New candidate alerts sent: {min(len(alerts), 15)}")

if __name__ == "__main__":
    main()
