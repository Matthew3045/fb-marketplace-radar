import os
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

SEARCHES = [
    {"query": "Audi A4 1.8T manual", "city": "denver", "max_price": 4500},
    {"query": "Mercedes W110", "city": "denver", "max_price": 8000},
    {"query": "LS engine swap", "city": "denver", "max_price": 3500},
    {"query": "Sony FE lens", "city": "denver", "max_price": 900},
]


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


def send_telegram_photo(photo_url, caption):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    try:
        http_post_json(
            url,
            {
                "chat_id": CHAT_ID,
                "photo": photo_url,
                "caption": caption[:1024],
                "parse_mode": "HTML",
            },
        )
        return True
    except Exception as e:
        print("Photo send fallback to text:", e)
        send_telegram_message(caption)
        return False


def build_deal_pitch(title, price, location, search_query, max_price, url):
    if GEMINI_API_KEY:
        prompt = (
            "Evaluate this Facebook Marketplace listing for a hands-on builder, mechanic, "
            "and media creator in Northglenn/Denver, CO.\n"
            f"Search: {search_query} (Max target price: ${max_price})\n"
            f"Title: {title}\n"
            f"Price: {price}\n"
            f"Location: {location}\n\n"
            "Write a punchy Telegram HTML response with:\n"
            "• <b>Why Get It:</b> (1-2 sentences)\n"
            "• <b>Project Ideas:</b> (1-2 concrete builds, swaps, restorations, or content/flip angles)\n"
            "• <b>Why Smart / Cheap:</b> (1-2 sentences on price vs. market/parts/resale value)\n"
            "Use ONLY <b> and <i> tags. No markdown asterisks."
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
                print(f"Gemini {model} error:", e)

    return (
        f"• <b>Why Get It:</b> Matches your <i>{search_query}</i> radar near {location} at {price}.\n"
        f"• <b>Project Ideas:</b> Parts donor, daily/project build, or clean-up &amp; flip.\n"
        f"• <b>Why Smart / Cheap:</b> Listed at or under your ${max_price} cap—worth checking fast before good local listings disappear."
    )


def parse_price(price_str):
    digits = "".join(c for c in price_str if c.isdigit())
    return int(digits) if digits else None


def extract_photo_url(link_locator):
    try:
        imgs = link_locator.locator("img").all()
        for img in imgs:
            src = img.get_attribute("src") or ""
            if src.startswith("http"):
                return src
    except Exception:
        pass
    return ""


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
            except Exception as e:
                print("Cookie load warning:", e)

        page = context.new_page()

        for item in SEARCHES:
            q_encoded = urllib.parse.quote(item["query"])
            url = f"https://www.facebook.com/marketplace/{item['city']}/search/?query={q_encoded}&sortBy=creation_time_descend"
            print(f"Checking: {url}")
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(4000)

            if "login" in page.url.lower():
                print("Facebook redirected to login wall. Add FB_COOKIES_JSON from a burner FB account.")
                break

            page.mouse.wheel(0, 1800)
            page.wait_for_timeout(2500)

            links = page.locator("a[href*='/marketplace/item/']").all()
            for link in links[:20]:
                href = link.get_attribute("href") or ""
                if "/marketplace/item/" not in href:
                    continue
                item_id = href.split("/marketplace/item/")[1].split("/")[0].split("?")[0]
                if not item_id or item_id in seen:
                    continue

                lines = [l.strip() for l in (link.inner_text() or "").split("\n") if l.strip()]
                price_text = lines[0] if lines else "Price N/A"
                title_text = lines[1] if len(lines) > 1 else item["query"]
                loc_text = lines[2] if len(lines) > 2 else item["city"].title()

                numeric_price = parse_price(price_text)
                max_p = item.get("max_price")
                if max_p and numeric_price and numeric_price > max_p:
                    seen.add(item_id)
                    continue

                photo_url = extract_photo_url(link)
                clean_url = f"https://www.facebook.com/marketplace/item/{item_id}/"
                pitch = build_deal_pitch(
                    title_text, price_text, loc_text, item["query"], max_p or 0, clean_url
                )

                msg = (
                    f"<b>🔥 FB Marketplace Find</b>\n"
                    f"━━━━━━━━━━━━━━\n"
                    f"• <b>Item:</b> {title_text}\n"
                    f"• <b>Price:</b> <b>{price_text}</b>\n"
                    f"• <b>Location:</b> {loc_text}\n"
                    f"{pitch}\n"
                    f"• <a href=\"{clean_url}\">Open Listing</a>"
                )

                if photo_url:
                    send_telegram_photo(photo_url, msg)
                else:
                    send_telegram_message(msg)

                seen.add(item_id)
                new_hits += 1
                time.sleep(1)

        browser.close()

    save_seen(seen)
    print(f"Done. Sent {new_hits} new alerts.")


if __name__ == "__main__":
    main()
