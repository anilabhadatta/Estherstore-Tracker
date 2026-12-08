import os
import time
import threading
import requests
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
from mail_senders import SmtpSender, HourMailerSender, MailSenderFactory

# Load environment variables
load_dotenv()

# --- Configuration ---
DEFAULT_API_URL = "https://api.estherstore.in/api/products"
DEFAULT_TARGET_MODELS = "6201,6401,6601,6701"

API_URL = os.getenv("API_URL", DEFAULT_API_URL).strip()
CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "60").strip())

# Mail Configuration
HOURMAILER_API_KEY = os.getenv("HOURMAILER_API_KEY", "").strip()
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587").strip())
SMTP_USERNAME = os.getenv("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
SMTP_FROM = os.getenv("SMTP_FROM", "").strip()
TO_EMAILS = os.getenv("TO_EMAILS", "").split(",")
# ---------------------

# Build mail factory — senders tried in order; first success wins
mail_factory = MailSenderFactory([
    SmtpSender(SMTP_HOST, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD, SMTP_FROM),  # Priority 1
    HourMailerSender(HOURMAILER_API_KEY),                                        # Priority 2 (fallback)
])

# Tracks the set of in-stock product IDs from the last check to detect additions/removals.
# None = first successful check (no prior state).
previous_in_stock_ids = None


def get_target_models():
    raw_models = os.getenv("TARGET_MODELS", DEFAULT_TARGET_MODELS)
    return frozenset(m.strip().upper() for m in raw_models.split(",") if m.strip())


def format_price(price_paise):
    if price_paise is None:
        return "N/A"
    try:
        rupees = float(price_paise) / 100.0
        return f"₹{rupees:g}"
    except (ValueError, TypeError):
        return str(price_paise)


def get_product_key(product):
    """Return unique identifier for a product entry."""
    if product.get("id") is not None:
        return str(product["id"])
    model = str(product.get("model", "")).strip().upper()
    variant = str(product.get("variant", "")).strip().lower()
    return f"{model}:{variant}" if variant else model


def is_product_in_stock(product):
    """Check whether product is marked in_stock and has available quantity > 0."""
    in_stock = bool(product.get("in_stock"))
    available = product.get("available")
    if available is None:
        return in_stock
    try:
        return in_stock and int(available) > 0
    except (ValueError, TypeError):
        return in_stock


def escape_markdown(text):
    """Escape characters that break Telegram legacy Markdown parsing."""
    s = str(text)
    for ch in ("_", "*", "`", "["):
        s = s.replace(ch, f"\\{ch}")
    return s


def send_email(subject, body):
    recipients = [e.strip() for e in os.getenv("TO_EMAILS", "").split(",") if e.strip()]
    if not recipients:
        print("Skipping email notification — TO_EMAILS not configured.")
        return
    mail_factory.send(recipients, subject, body)


def send_telegram(product_list):
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not all([TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID]):
        print("Skipping Telegram notification — credentials not configured.")
        return

    try:
        text_msg = "📦 *Estherstore Stock Alert!*\n\n"
        for p in product_list:
            name = escape_markdown(p.get("product_name", f"Model {p.get('model', '')}"))
            model = escape_markdown(p.get("model", ""))
            variant = escape_markdown(p.get("variant", ""))
            available = escape_markdown(p.get("available", "N/A"))
            price_str = escape_markdown(format_price(p.get("price_paise")))

            text_msg += f"🖥️ *{name}*\n"
            text_msg += f"🏷️ Model: {model} ({variant})\n"
            text_msg += f"📊 Available: {available} | 💰 {price_str}\n"
            text_msg += "------------------------\n"

        text_msg += "🔗 https://estherstore.in"

        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text_msg,
            "parse_mode": "Markdown",
        }

        response = requests.post(url, json=payload, timeout=10)
        if response.status_code == 200:
            print("Telegram message sent successfully!")
        else:
            print(f"Failed to send Telegram message: {response.text}")
    except Exception as e:
        print(f"Failed to send Telegram message: {e}")


def _make_single_twilio_call(account_sid, auth_token, call_url, twiml_msg, call_from, call_to, max_retries, retry_delay):
    from twilio.rest import Client
    from twilio.http.http_client import TwilioHttpClient

    # Initialize a new client per thread with a strict 15-second timeout to prevent hangs
    http_client = TwilioHttpClient(timeout=15.0)
    client = Client(account_sid, auth_token, http_client=http_client)

    for attempt in range(max_retries):
        try:
            call_params = {
                "to": call_to,
                "from_": call_from,
            }
            if call_url:
                call_params["url"] = call_url
            else:
                call_params["twiml"] = twiml_msg

            call = client.calls.create(**call_params)
            print(f"[{call_to}] Phone call initiated (Attempt {attempt+1}/{max_retries}). Call SID: {call.sid}")

            # Poll the call status to see if the user picked up
            while True:
                time.sleep(1)
                call_status = client.calls(call.sid).fetch().status
                if call_status in ["queued", "ringing", "in-progress"]:
                    continue
                else:
                    break

            print(f"[{call_to}] Call ended with status: {call_status}")
            if call_status == "completed":
                print(f"[{call_to}] Call was picked up successfully! Suppressing further retries.")
                return  # Picked up — stop retrying
            else:
                print(f"[{call_to}] Call was not answered. (Status: {call_status})")

        except Exception as e:
            err_msg = str(e)
            print(f"[{call_to}] Failed to place phone call on attempt {attempt+1}: {e}")
            # If trial account rejects raw twiml parameter, switch to webhook URL
            if ("trial accounts have limitations" in err_msg or "disallowed parameters" in err_msg) and not call_url:
                call_url = "https://webhooks.twilio.com/v1/Voice/Template/voice_auto_response"
                print(f"[{call_to}] Switched to Twilio Voice Template URL: {call_url}")

        if attempt < max_retries - 1:
            print(f"[{call_to}] Retrying call in {retry_delay} seconds...")
            time.sleep(retry_delay)


def make_twilio_call(new_products):
    TWILIO_CALL_ENABLED = os.getenv("TWILIO_CALL_ENABLED", "false").strip().lower() == "true"

    if not TWILIO_CALL_ENABLED:
        print("Skipping Twilio voice call — disabled via TWILIO_CALL_ENABLED flag.")
        return

    TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
    TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    TWILIO_CALL_FROM = os.getenv("TWILIO_CALL_FROM", "").strip()
    twilio_call_to_raw = os.getenv("TWILIO_CALL_TO", "").strip()
    call_url = os.getenv("TWILIO_CALL_URL", "https://webhooks.twilio.com/v1/Voice/Template/voice_auto_response").strip()

    try:
        max_retries = int(os.getenv("TWILIO_CALL_MAX_RETRIES", "3").strip())
        retry_delay = int(os.getenv("TWILIO_CALL_RETRY_DELAY_SEC", "20").strip())
    except ValueError:
        max_retries = 3
        retry_delay = 20

    if not all([TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_CALL_FROM]):
        print("Skipping Twilio voice call — Twilio credentials or TWILIO_CALL_FROM not configured.")
        return

    call_to_numbers = [num.strip() for num in twilio_call_to_raw.split(",") if num.strip()]
    if not call_to_numbers:
        print("Skipping Twilio voice call — no destination numbers configured in TWILIO_CALL_TO.")
        return

    try:
        models_spoken = ", ".join(sorted({str(p.get("model", "")) for p in new_products if p.get("model")}))
        twiml_msg = f"<Response><Say>Estherstore stock alert! Router model {models_spoken} is now in stock.</Say></Response>"

        print(f"Initiating Twilio calls to {len(call_to_numbers)} number(s) in the background...")
        for number in call_to_numbers:
            t = threading.Thread(
                target=_make_single_twilio_call,
                args=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, call_url, twiml_msg, TWILIO_CALL_FROM, number, max_retries, retry_delay),
            )
            t.daemon = True
            t.start()

    except Exception as e:
        print(f"Failed to initialize Twilio background threads: {e}")


def fetch_products(api_url):
    headers = {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en-US,en;q=0.9",
        "origin": "https://estherstore.in",
        "referer": "https://estherstore.in/",
        "user-agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
    }

    response = None
    for attempt in range(3):
        try:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] Checking {api_url} (Attempt {attempt+1}/3)...")
            response = requests.get(api_url, headers=headers, timeout=15)
            if response.status_code == 200:
                break
            print(f"Failed to fetch products, status code: {response.status_code}. Retrying...")
        except Exception as e:
            print(f"Error fetching products: {type(e).__name__} - {e}. Retrying...")
        time.sleep(2)

    if not response or response.status_code != 200:
        print("Skipping check after 3 failed API attempts.")
        return None

    try:
        data = response.json()
    except Exception:
        print(f"Error parsing JSON. Response snippet: {response.text[:300]}")
        return None

    products = data.get("products") if isinstance(data, dict) else data
    if not isinstance(products, list):
        print(f"Unexpected response structure. Payload: {str(data)[:200]}")
        return None

    return products


def process_products(products, target_models):
    global previous_in_stock_ids

    in_stock_products = []
    seen_keys = set()

    for product in products:
        if not isinstance(product, dict):
            continue
        model = str(product.get("model", "")).strip().upper()
        if model in target_models and is_product_in_stock(product):
            key = get_product_key(product)
            if key not in seen_keys:
                seen_keys.add(key)
                in_stock_products.append(product)

    current_in_stock_ids = frozenset(get_product_key(p) for p in in_stock_products)

    if in_stock_products:
        print(f"Found {len(in_stock_products)} matching product(s) in stock!")
        for p in in_stock_products:
            print(
                f" - {p.get('product_name')} [Model {p.get('model')}] "
                f"(Available: {p.get('available')}, Price: {format_price(p.get('price_paise'))})"
            )

        # Determine newly added in-stock products since last check.
        # If no items were added (even if user picked up the previous call and items remain in stock),
        # notifications and phone calls are suppressed.
        added = current_in_stock_ids - previous_in_stock_ids if previous_in_stock_ids is not None else current_in_stock_ids

        if not added:
            print("No new stock additions since last check — skipping email, Telegram, and call.")
        else:
            if previous_in_stock_ids is None:
                change_reason = f"First detection: {len(added)} item(s) in stock."
            else:
                change_reason = f"{len(added)} new item(s) came in stock."

            print(f"{change_reason} Sending notifications...")
            ist_timezone = timezone(timedelta(hours=5, minutes=30))
            current_ist_time = datetime.now(ist_timezone).strftime("%Y-%m-%d %H:%M:%S")

            added_models = sorted({str(p.get("model", "")) for p in in_stock_products if get_product_key(p) in added})
            subject = f"Estherstore Stock Alert: Model {', '.join(added_models)} In Stock!"

            body = f"<p><strong>Mail generated at:</strong> {current_ist_time} IST</p>"
            body += f"<p><strong>Change detected:</strong> {change_reason}</p>"
            body += "<p><strong>Store:</strong> <a href='https://estherstore.in'>https://estherstore.in</a></p>"
            body += "<table border='1' cellpadding='8' cellspacing='0' style='border-collapse:collapse; font-family:sans-serif; font-size:13px; text-align:left;'>"
            body += "<tr style='background-color:#1a1a2e; color:#ffffff;'>"
            body += "<th>Product Name</th><th>Model</th><th>Variant</th><th>Available</th><th>Price</th>"
            body += "</tr>"

            # Show ALL currently in-stock target products; highlight newly added ones in green with ★ NEW badge
            for i, p in enumerate(in_stock_products):
                p_id = get_product_key(p)
                name = p.get("product_name", "")
                model = p.get("model", "")
                variant = p.get("variant", "")
                available = p.get("available", "N/A")
                price_str = format_price(p.get("price_paise"))
                is_new = p_id in added

                if is_new:
                    row_style = "background-color:#d4edda; font-weight:bold;"
                elif i % 2 == 0:
                    row_style = "background-color:#f9f9f9;"
                else:
                    row_style = ""

                badge = (
                    ' &nbsp;<span style="background:#28a745;color:#fff;padding:1px 6px;'
                    'border-radius:4px;font-size:11px;">★ NEW</span>'
                    if is_new else ""
                )

                body += (
                    f"<tr style='{row_style}'>"
                    f"<td>{name}{badge}</td><td>{model}</td><td>{variant}</td>"
                    f"<td>{available}</td><td>{price_str}</td>"
                    f"</tr>"
                )

            body += "</table>"

            send_email(subject, body)

            new_products = [p for p in in_stock_products if get_product_key(p) in added]
            if not new_products:
                new_products = in_stock_products

            if new_products:
                send_telegram(new_products)
                make_twilio_call(new_products)

        # Always update state to reflect current in-stock list (removes out-of-stock items)
        previous_in_stock_ids = current_in_stock_ids
    else:
        print(f"No target models ({', '.join(sorted(target_models))}) in stock at this time.")
        # Reset state so any model returning to stock triggers fresh notifications & call
        previous_in_stock_ids = current_in_stock_ids


def check_stock_availability():
    # Reload environment variables in case .env was modified
    load_dotenv(override=True)
    api_url = os.getenv("API_URL", DEFAULT_API_URL).strip()
    target_models = get_target_models()

    products = fetch_products(api_url)
    if products is None:
        return  # Keep previous_in_stock_ids unchanged on transient fetch errors

    process_products(products, target_models)


def main():
    target_models = get_target_models()
    print("Starting Estherstore stock tracker...")
    print(f"API: {API_URL}")
    print(f"Target Models: {', '.join(sorted(target_models))}")
    print(f"Checking every {CHECK_INTERVAL_SECONDS} seconds. Notifications sent only when stock list gains new items.\n")

    while True:
        check_stock_availability()
        interval = int(os.getenv("CHECK_INTERVAL_SECONDS", str(CHECK_INTERVAL_SECONDS)).strip())
        print(f"Waiting for {interval} seconds before next check...\n")
        time.sleep(interval)


if __name__ == "__main__":
    main()
