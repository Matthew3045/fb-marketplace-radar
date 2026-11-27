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
SCAN_MODE = os.environ.get("SCAN_MODE", "all").strip().lower()
CUSTOM_QUERY = os.environ.get("CUSTOM_QUERY", "").strip()
SEEN_FILE = "seen_ids.json"

PROFILES = {
    "restoration": [
        {"query": "1966 mercedes", "city": "denver", "min_price": 500, "max_price": 10000, "lane": "Restoration / Classic"},
        {"query": "classic mercedes", "city": "denver", "min_price": 500, "max_price": 10000, "lane": "Restoration / Classic"},
        {"query": "vintage sedan wagon", "city": "denver", "min_price": 500, "max_price": 9000, "lane": "Restoration / Classic"},
    ],
    "swap_build": [
        {"query": "vr6", "city": "denver", "min_price": 500, "max_price": 4500, "lane": "DIY Swap / Build"},
        {"query": "07k vw audi", "city": "denver", "min_price": 500, "max_price": 4500, "lane": "DIY Swap / Build"},
        {"query": "manual rwd coupe sedan", "city": "denver", "min_price": 800, "max_price": 4000, "lane": "DIY Swap / Build"},
        {"query": "v8 project car", "city": "denver", "min_price": 800, "max_price": 4500, "lane": "DIY Swap / Build"},
    ],
    "flip_lemon": [
        {"query": "mechanic special", "city": "denver", "min_price": 200, "max_price": 2000, "lane": "Cheap Flip / Lemon"},
        {"query": "needs work runs", "city": "denver", "min_price": 300, "max_price": 2000, "lane": "Cheap Flip / Lemon"},
        {"query": "bad title or misfire car", "city": "denver", "min_price": 250, "max_price": 2000, "lane": "Cheap Flip / Lemon"},
    ],
}

JUNK_WORDS = {
    "lego", "hot wheels", "matchbox", "diecast", "toy", "toys", "rc car",
    "pajamas", "sleepies", "onesie", "shirt", "hoodie", "shoes", "key fob",
    "keychain", "keyring", "locksmith", "sticker", "decal", "poster",
    "floor mat", "seat cover", "hubcap", "part out", "parts only", "shell only",
    "engine only", "transmission only", "title only", "financing", "down payment",
}

VEHICLE_WORDS = {
    "truck", "pickup", "suv", "sedan", "coupe", "wagon", "hatchback", "van",
    "awd", "4wd", "4x4", "rwd", "fwd", "manual", "automatic", "miles", "mi",
    "title", "runs", "drives", "vr6", "r32", "r36", "07k", "v6", "v8", "i6",
    "turbo", "diesel", "ford", "chevy", "chevrolet", "toyota", "honda",
    "audi", "bmw", "mercedes", "volkswagen", "vw", "subaru", "jeep", "porsche",
}


def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r") as f:
            return set(json.load(f))
    return set()


def save_seen(seen_set):
    with open(SEEN_FILE, "w") as f:
        json.dump(sorted(list(seen_set))[-2000:], f, indent=2)


def http_post_json(url, payload, headers=None):
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=hdrs, method="POST")
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_telegram(text):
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


def evaluate_find(title, price, numeric_price, location, lane, min_p, max_p):
    if GEMINI_API_KEY:
        prompt = (
            "You are evaluating a Facebook Marketplace vehicle for a hands-on mechanic, builder, and flipper in Northglenn/Denver, CO.\n"
            f"Lane: {lane} | Target buy range: ${min_p:,}-${max_p:,} (keep total build/mods/reliability realistic, ~$500-$5,000 extra depending on lane).\n"
            f"Listing: {title} | Price: {price} | Location: {location}\n"
            "Return ONLY these 3 short bullet lines in Telegram HTML (<b> and <i> only, no asterisks):\n"
            "• <b>Why It's Smart / Cheap:</b> ...\n"
            "• <b>What It Could Turn Into:</b> ...\n"
            "• <b>What to Verify First:</b> ..."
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
                print(f"Gemini eval error ({model}): {e}")

    return (
        f"• <b>Why It's Smart / Cheap:</b> Listed at {price} inside your ${min_p:,}–${max_p:,} {lane} window.\n"
        f"• <b>What It Could Turn Into:</b> {lane} build, DIY swap candidate, or quick fix-and-flip.\n"
        f"• <b>What to Verify First:</b> Rust/frame, compression/timing/leaks, title status, and actual local pickup."
    )


def get_searches():
    if CUSTOM_QUERY:
        return [{"query": CUSTOM_QUERY, "city": "denver", "min_price": 200, "max_price": 10000, "lane": "Custom Scan"}]
    if SCAN_MODE in PROFILES:
        return PROFILES[SCAN_MODE]
    combined = []
    for k in ("restoration", "swap_build", "flip_lemon"):
        combined.extend(PROFILES[k][:2])
    return combined


def main():
    seen = load_seen()
    searches = get_searches()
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

        page = context.new_page()

        for item in searches:
            q_encoded = urllib.parse.quote(item["query"])
            url = (
                f"https://www.facebook.com/marketplace/{item['city']}/search/"
                f"?query={q_encoded}&sortBy=creation_time_descend"
            )
            print(f"--- [{item['lane']}] {item['query']} (${item['min_price']}-${item['max_price']}) ---")
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(4000)

            current_url = page.url.lower()
            if "login" in current_url or "checkpoint" in current_url:
                print(f"BLOCKED: Redirected to {page.url}")
                send_telegram(
                    "<b>⚠️ Marketplace Scan Blocked</b>\n━━━━━━━━━━━━━━\n"
                    "Facebook asked for login/checkpoint on this run. Refresh <code>FB_COOKIES_JSON</code> when needed."
                )
                break

            page.mouse.wheel(0, 1800)
            page.wait_for_timeout(2500)

            links = page.locator("a[href*='/marketplace/item/']").all()
            print(f"Found {len(links)} raw links.")

            for link in links[:15]:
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
                analysis = evaluate_find(
                    title_text, price_text, numeric_price, loc_text, item["lane"], min_p, max_p
                )

                msg = (
                    f"<b>🚗 {item['lane']}</b>\n"
                    f"━━━━━━━━━━━━━━\n"
                    f"• <b>Vehicle:</b> {title_text}\n"
                    f"• <b>Price:</b> <b>{price_text}</b>\n"
                    f"• <b>Location:</b> {loc_text}\n"
                    f"{analysis}\n"
                    f"• <a href=\"{clean_url}\">Open Listing</a>"
                )
                send_telegram(msg)
                seen.add(item_id)
                new_hits += 1
                time.sleep(1)

        browser.close()

    save_seen(seen)
    send_telegram(
        f"<b>✅ Scan Complete ({SCAN_MODE})</b>\n━━━━━━━━━━━━━━\n"
        f"• <b>New Qualifying Finds Sent:</b> <b>{new_hits}</b>"
    )
    print(f"Finished. Sent {new_hits} alerts.")


if __name__ == "__main__":
    main()
