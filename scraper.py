import os
import re
import json
import time
import urllib.parse
import urllib.request
from playwright.sync_api import sync_playwright

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
FB_COOKIES_JSON = os.environ.get("FB_COOKIES_JSON", "").strip()
SEEN_FILE = "seen_ids.json"

# Tune queries, min_price, and max_price anytime
SEARCHES = [
    {"query": "manual car", "city": "denver", "min_price": 800, "max_price": 15000},
    {"query": "pickup truck", "city": "denver", "min_price": 1500, "max_price": 25000},
    {"query": "project car", "city": "denver", "min_price": 500, "max_price": 10000},
    {"query": "audi bmw mercedes", "city": "denver", "min_price": 1000, "max_price": 15000},
]

JUNK_WORDS = {
    "lego", "hot wheels", "matchbox", "diecast", "toy", "toys", "rc car",
    "pajamas", "sleepies", "onesie", "shirt", "hoodie", "shoes", "key fob",
    "keychain", "keyring", "locksmith", "sticker", "decal", "poster", "frame",
    "floor mat", "seat cover", "hubcap", "wheel only", "tire only",
}

VEHICLE_WORDS = {
    "truck", "pickup", "suv", "sedan", "coupe", "wagon", "hatchback", "van",
    "awd", "4wd", "4x4", "rwd", "fwd", "manual", "automatic", "miles", "mi",
    "title", "runs", "drives", "v6", "v8", "turbo", "diesel", "ford", "chevy",
    "chevrolet", "toyota", "honda", "nissan", "audi", "bmw", "mercedes",
    "volkswagen", "vw", "subaru", "jeep", "dodge", "ram", "gmc", "lexus",
    "acura", "mazda", "hyundai", "kia", "porsche", "volvo",
}


def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r") as f:
            return set(json.load(f))
    return set()


def save_seen(seen_set):
    with open(SEEN_FILE, "w") as f:
        json.dump(sorted(list(seen_set))[-2000:], f, indent=2)


def http_post_json(url, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_telegram_message(text):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    http_post_json(
        url,
        {
            "chat_id": CHAT_ID,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
    )


def extract_card_fields(raw_text, fallback_title, fallback_city):
    lines = [l.strip() for l in (raw_text or "").split("\n") if l.strip()]
    price_text = "Price N/A"
    numeric_price = None
    non_price_lines = []

    for line in lines:
        if numeric_price is None and "$" in line:
            m = re.search(r"\$\s*([0-9,]+)", line)
            if m:
                val = int(m.group(1).replace(",", ""))
                if val > 0:
                    numeric_price = val
                    price_text = f"${val:,}"
                    continue
        if line.lower() in ("just listed", "price reduced", "pending"):
            continue
        non_price_lines.append(line)

    title_text = non_price_lines[0] if non_price_lines else fallback_title
    loc_text = non_price_lines[1] if len(non_price_lines) > 1 else fallback_city.title()
    return price_text, numeric_price, title_text, loc_text


def looks_like_real_vehicle(title_text, full_text):
    blob = f"{title_text} {full_text}".lower()
    if any(bad in blob for bad in JUNK_WORDS):
        return False
    if re.search(r"\b(19[5-9]\d|20[0-2]\d)\b", blob):
        return True
    return any(w in re.findall(r"[a-z0-9]+", blob) for w in VEHICLE_WORDS)


def build_car_note(title, price, location, search_query, min_price, max_price):
    if GEMINI_API_KEY:
        prompt = (
            "Quick car/truck deal check for a builder/driver in Northglenn/Denver, CO.\n"
            f"Query: {search_query} | Target range: ${min_price}-${max_price}\n"
            f"Listing: {title} | Price: {price} | Location: {location}\n"
            "Write 3 short bullet lines in Telegram HTML (<b> and <i> only, no asterisks):\n"
            "• <b>Why Get It:</b> ...\n"
            "• <b>Project / Use Angle:</b> ...\n"
            "• <b>Price Check:</b> ..."
        )
        for model in ("gemini-3.8-flash", "gemini-3.5-flash-lite"):
            try:
                res = http_post_json(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}",
                    {"contents": [{"parts": [{"text": prompt}]}]},
                )
                candidates = res.get("candidates") or []
                if candidates:
                    parts = (candidates[0].get("content") or {}).get("parts") or []
                    if parts and parts[0].get("text"):
                        return parts[0]["text"].strip()
            except Exception as e:
                print(f"Gemini note fallback ({model}): {e}")

    return (
        f"• <b>Why Get It:</b> Local {search_query} listing in {location} at {price}.\n"
        f"• <b>Project / Use Angle:</b> Daily driver, project build, or flip candidate.\n"
        f"• <b>Price Check:</b> Inside your ${min_price:,}–${max_price:,} range."
    )


def main():
    seen = load_seen()
    new_hits = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 900},
        )

        if FB_COOKIES_JSON:
            try:
                cookies = json.loads(FB_COOKIES_JSON)
                for c in cookies:
                    if c.get("sameSite") not in ("Strict", "Lax", "None"):
                        c["sameSite"] = "Lax"
                context.add_cookies(cookies)
                print("Loaded FB_COOKIES_JSON.")
            except Exception as e:
                print("Cookie load warning:", e)
        else:
            print("No FB_COOKIES_JSON set — running without login cookies.")

        page = context.new_page()

        for item in SEARCHES:
            q_encoded = urllib.parse.quote(item["query"])
            url = (
                f"https://www.facebook.com/marketplace/{item['city']}/search/"
                f"?query={q_encoded}&sortBy=creation_time_descend"
            )
            print(f"--- Search: {item['query']} (${item['min_price']}-${item['max_price']}) ---")
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(4000)

            current_url = page.url.lower()
            if "login" in current_url or "checkpoint" in current_url:
                print(f"BLOCKED: Facebook redirected to {page.url}")
                break

            page.mouse.wheel(0, 1800)
            page.wait_for_timeout(2500)

            links = page.locator("a[href*='/marketplace/item/']").all()
            print(f"Found {len(links)} raw listing links.")

            kept = 0
            for link in links[:20]:
                href = link.get_attribute("href") or ""
                if "/marketplace/item/" not in href:
                    continue
                item_id = href.split("/marketplace/item/")[1].split("/")[0].split("?")[0]
                if not item_id or item_id in seen:
                    continue

                raw_text = link.inner_text() or ""
                price_text, numeric_price, title_text, loc_text = extract_card_fields(
                    raw_text, item["query"], item["city"]
                )

                min_p = item.get("min_price", 0)
                max_p = item.get("max_price", 9999999)
                if numeric_price is None or numeric_price < min_p or numeric_price > max_p:
                    seen.add(item_id)
                    continue

                if not looks_like_real_vehicle(title_text, raw_text):
                    seen.add(item_id)
                    continue

                clean_url = f"https://www.facebook.com/marketplace/item/{item_id}/"
                note = build_car_note(
                    title_text, price_text, loc_text, item["query"], min_p, max_p
                )

                msg = (
                    f"<b>🚗 Car / Truck Find</b>\n"
                    f"━━━━━━━━━━━━━━\n"
                    f"• <b>Vehicle:</b> {title_text}\n"
                    f"• <b>Price:</b> <b>{price_text}</b>\n"
                    f"• <b>Location:</b> {loc_text}\n"
                    f"{note}\n"
                    f"• <a href=\"{clean_url}\">Open Listing</a>"
                )
                send_telegram_message(msg)
                seen.add(item_id)
                new_hits += 1
                kept += 1
                time.sleep(1)

            print(f"Sent {kept} filtered vehicle alerts for '{item['query']}'.")

        browser.close()

    save_seen(seen)
    print(f"Finished. Total new vehicle alerts sent: {new_hits}.")


if __name__ == "__main__":
    main()
