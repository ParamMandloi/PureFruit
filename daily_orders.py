"""Daily PureFruit orders, capacity, returning customers and staff management.

This feature owns separate tables. Historical subscription records are not touched.
"""
import hashlib
import hmac
import io
import ipaddress
import os
import re
import secrets
import sqlite3
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode

import qrcode
import requests
from flask import abort, flash, redirect, render_template, request, session, url_for, send_file

from telegram_alerts import (send_daily_order_alert, send_daily_payment_report,
                             send_investigated_activity_alert)

JUICES = {
    "ABC": "fruit/abc.webp",
    "Pineapple": "fruit/pineapple.webp",
    "Orange": "fruit/orange.webp",
    "Mosambi": "fruit/mosambi.webp",
    "Watermelon": "fruit/watermelon.webp",
    "Trial Juice": "fruit/purefruit-bottle.webp",
}
WEEKDAY_MENU = ("Mosambi", "ABC", "Pineapple", "Orange", "ABC")
SLOTS = {"morning": "8–9 AM", "afternoon": "4–5 PM"}
STATUSES = ("new", "preparing", "delivered", "cancelled")
VERIFICATION_METHODS = {
    "phone_call": "Resident callback and address check",
    "resident_directory": "Verified society resident contact",
    "doorstep": "Confirmed delivery at doorstep",
    "staff_message": "Customer requested through staff message",
}
MAX_DAILY_ORDERS = 1000
COOKIE_NAME = "purefruit_daily_device"
COOKIE_AGE = 180 * 24 * 3600
OTP_EXPIRY_MINUTES = 5
OTP_RESEND_SECONDS = 60
OTP_MAX_SENDS = 3
OTP_MAX_ATTEMPTS = 5
TRUST_DAYS = 90  # Legacy OTP trust; new staff-confirmed browsers use 180 days.
STAFF_TRUST_DAYS = 180
# SHA-256 of an investigated IP + "|" + browser UA combination, not a personal
# identity. Match only both together and HOLD for review; never accuse or ban
# an entire shared IP or generic Android browser signature.
REVIEW_IP_UA_DIGEST = "08f9e6015e4e6da5ecab05fd9878d548e2885ed88eba1659c61fbff543032516"
# Subscription checkout tied to the same investigated browser/network cluster.
REVIEW_SUBSCRIPTION_REF = "PF-261207-306BE1C59BB7"


def otp_checkout_active():
    """Disabled by default. Legacy opt-in exists for regression/rollback only."""
    return (os.getenv("PUREFRUIT_ORDER_MODE", "frictionless").strip().lower()
            == "otp" and sms_otp_enabled())


def msg91_widget_enabled():
    """Secure server-side MSG91 Widget requires only an authkey and Widget ID.

    The separate client-side widget token is optional and is not transmitted
    when calling the Widget endpoints through Flask's private backend.
    """
    return bool(os.getenv("MSG91_AUTH_KEY", "").strip()
                and os.getenv("MSG91_WIDGET_ID", "").strip())


def sms_otp_enabled():
    """Prefer Widget OTP; retain old SendOTP for previously created orders."""
    return bool(msg91_widget_enabled()
                or (os.getenv("MSG91_AUTH_KEY", "").strip()
                    and os.getenv("MSG91_OTP_TEMPLATE_ID", "").strip()))


def _msg91_safe_rejection_hint(message):
    """Show only a fixed, privacy-safe vocabulary from provider rejections.

    Never expose raw provider text. In particular it may include mobile
    numbers, API keys, customer email addresses or opaque request IDs.
    """
    if not isinstance(message, str):
        return ""
    candidate = " ".join(message.split())
    if not 3 <= len(candidate) <= 300:
        return ""
    allowed = set((
        "a about access account active activate activated activation already "
        "all allow allowed an and api are at authentication auth available "
        "balance blocked cannot cap channel check configuration configured "
        "country credit credits current customer denied disabled do due "
        "email enabled error exceeded expired failed failure for free from "
        "has have in inactive incorrect insufficient invalid is it key "
        "limit message missing mobile monthly must no not number of on "
        "only otp out permission permissions plan please provider quota "
        "rate reached request required restricted retry send sending sent "
        "service sms status subscription the this to token try unable "
        "unavailable unauthorized user valid verification verify wallet "
        "widget with wrong your "
        "address add added blocked browser contact content default demo "
        "delivery for found generated header ip ips kyc live lockdown "
        "money origin outbound payment pending policy profile registered "
        "registration require reset response security selected server "
        "setup source subscribe subscribed subscriber support suspended "
        "temporary temporarily test testing trial unknown upgrade "
        "usage used verify whitelist whitelisted whitelistings"
    ).split())
    # Only permit vocabulary tokens, never arbitrary identifiers, numbers,
    # addresses, URLs or token fragments. Keep the word order and replace
    # every unknown token with a literal redaction.
    tokens = candidate.split()
    safe_tokens = []
    known = 0
    for token in tokens[:22]:
        word = token.strip(".,!?;:()[]{}\\\"'/-").lower()
        if word.isascii() and word.isalpha() and word in allowed:
            safe_tokens.append(token)
            known += 1
        else:
            if not safe_tokens or safe_tokens[-1] != "[redacted]":
                safe_tokens.append("[redacted]")
    return " ".join(safe_tokens)[:150] if known >= 2 else ""


def msg91_widget_send(mobile):
    """Return (opaque provider request ID, safe staff-only failure category).
    
    Never log or render provider response bodies: they may contain account data.
    """
    if not msg91_widget_enabled():
        return None, "Widget credentials missing"
    try:
        # The Widget API supports either a private server-side "authkey"
        # header or a client widget "tokenAuth" field. Use the private authkey
        # here to avoid widget-token activation or rotation mismatches.
        response = requests.post("https://api.msg91.com/api/v5/widget/sendOtp",
            headers={"content-type": "application/json",
                     "authkey": os.environ["MSG91_AUTH_KEY"].strip()},
            json={"widgetId": os.environ["MSG91_WIDGET_ID"].strip(),
                  "identifier": "91" + mobile},
            timeout=8)
        if response.status_code != 200:
            return None, "Provider HTTP " + str(int(response.status_code))
        payload = response.json()
        if not isinstance(payload, dict):
            return None, "Unexpected provider response format"
        request_id = payload.get("message")
        if payload.get("type") == "success":
            if (isinstance(request_id, str)
                    and re.fullmatch(r"[A-Za-z0-9_-]{8,160}", request_id)):
                return request_id, ""
            # Treat malformed success as a protocol problem, NOT a failed SMS:
            # the SMS might have been initiated despite missing reqId.
            return None, "MSG91 returned success without a usable OTP request ID"
        # Categorize known errors without exposing raw MSG91 responses, tokens,
        # mobile numbers or provider request details to the user interface.
        message = str(payload.get("message") or "").lower()
        # Direct Widget API calls do not support CAPTCHA tokens or Invisible
        # OTP. MSG91 enables CAPTCHA by default on newly created widgets.
        if "captcha" in message or "recaptcha" in message:
            return None, "Widget CAPTCHA is enabled — server API incompatible"
        if "invisible" in message:
            return None, "Invisible OTP is enabled — server API incompatible"
        if ("credit" in message or "balance" in message
                or "insufficient" in message or "wallet" in message):
            return None, "Insufficient MSG91 SMS credits or wallet balance"
        if "widget" in message and ("invalid" in message or "not found" in message):
            return None, "Widget ID rejected"
        if "auth" in message or "token" in message or "credential" in message:
            return None, "MSG91 server auth key rejected"
        if "invalid" in message and ("mobile" in message or "number" in message):
            return None, "Mobile number rejected"
        if "limit" in message or "exceeded" in message or "quota" in message:
            return None, "Provider rate limit or quota reached"
        if "country" in message or "restricted" in message or "region" in message:
            return None, "Widget country restriction"
        if "user not found" in message or "account not found" in message:
            return None, "MSG91 account or user not found"
        if ("subscription" in message or "plan" in message
                or "service not" in message or "inactive" in message):
            return None, "MSG91 Widget subscription or SMS service inactive"
        if "sender" in message or "template" in message or "dl t" in message or "dlt" in message:
            return None, "MSG91 sender or SMS template configuration rejected"
        # MSG91 may return an HTTP 200 response with type=error. The
        # provider-specific numeric code is safe to surface to staff, unlike
        # its free-form message (which might include phone or auth details).
        raw_code = str(payload.get("code") or "").strip()
        if re.fullmatch(r"[0-9]{1,5}", raw_code):
            return None, "Provider rejected SMS request (code " + raw_code + ")"
        # Only staff sees this word-level redacted hint. The raw provider
        # message is never stored. Every token outside a public allowlist is
        # replaced with "[redacted]" to avoid leaking private customer data.
        # If even this yields no useful words, return just type and length.
        hint = _msg91_safe_rejection_hint(payload.get("message"))
        if hint:
            return None, "Provider rejected SMS request: " + hint
        provider_type = str(payload.get("type") or "missing")
        if not re.fullmatch(r"[A-Za-z_-]{1,24}", provider_type):
            provider_type = "unknown"
        msg_len = min(len(str(payload.get("message") or "")), 999)
        return None, ("Provider rejected SMS request (type " + provider_type
                      + "; message length " + str(msg_len) + ")")
    except requests.Timeout:
        return None, "Provider timeout"
    except requests.RequestException:
        return None, "Provider network error"
    except (ValueError, TypeError, KeyError):
        return None, "Unexpected provider response"


def msg91_widget_verify(mobile, request_id, otp):
    """Verify OTP AND JWT with MSG91; never trust only a browser-side result."""
    if (not msg91_widget_enabled() or not isinstance(request_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{8,160}", request_id)):
        return False
    try:
        first = requests.post("https://api.msg91.com/api/v5/widget/verifyOtp",
            headers={"content-type": "application/json",
                     "authkey": os.environ["MSG91_AUTH_KEY"].strip()},
            json={"widgetId": os.environ["MSG91_WIDGET_ID"].strip(),
                  "reqId": request_id, "otp": otp},
            timeout=8)
        if first.status_code != 200:
            return False
        result = first.json()
        jwt = result.get("message")
        if (result.get("type") != "success" or not isinstance(jwt, str)
                or not 20 <= len(jwt) <= 8192
                or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", jwt)):
            return False
        # The verified access-token's phone MUST match the ordered mobile.
        # Keep MSG91's main authkey strictly server-side in Railway.
        second = requests.post("https://api.msg91.com/api/v5/widget/verifyAccessToken",
            headers={"content-type": "application/json",
                     "authkey": os.environ["MSG91_AUTH_KEY"].strip()},
            json={"access-token": jwt}, timeout=8)
        if second.status_code != 200:
            return False
        checked = second.json()
        number = checked.get("message")
        if checked.get("type") != "success" or not isinstance(number, str):
            return False
        numeric = re.sub(r"\D", "", number)
        return (hmac.compare_digest(numeric, "91" + mobile)
                or hmac.compare_digest(numeric, mobile))
    except (requests.RequestException, ValueError, TypeError, KeyError):
        return False


def msg91_otp_api(endpoint, mobile, code=None):
    """Server-side provider call. Never expose auth key or OTP in client code."""
    if not sms_otp_enabled():
        return False
    headers = {"authkey": os.environ["MSG91_AUTH_KEY"].strip()}
    url = "https://control.msg91.com/api/v5/otp" + endpoint
    try:
        if code is None:
            response = requests.post(url, headers={**headers, "content-type": "application/json"},
                params={"template_id": os.environ["MSG91_OTP_TEMPLATE_ID"].strip(),
                        "mobile": "91" + mobile, "otp_length": "6",
                        "otp_expiry": str(OTP_EXPIRY_MINUTES)}, json={}, timeout=8)
        else:
            response = requests.get(url, headers=headers,
                params={"mobile": "91" + mobile, "otp": code}, timeout=8)
        if response.status_code != 200:
            return False
        return response.json().get("type") == "success"
    except (requests.RequestException, ValueError, KeyError):
        return False


def build_order_qr_uri(payee_address, payee_name, order):
    """Generate a UPI QR with the exact amount but no unverified receipt claim."""
    params = {
        "pa": payee_address, "pn": payee_name,
        "am": f'{order["total_price"]:.2f}',
        "cu": "INR", "tn": "PureFruit " + order["order_ref"],
    }
    return "upi://pay?" + urlencode(params)

def build_phonepe_payment_uri(payee_address, payee_name, order):
    """Simple UPI pay-to-VPA intent with amount prefilled for PhonePe.

    Unlike the prior merchant-style link, omit merchant transaction reference,
    custom mode and MCC fields for this P2P-style HUF payee. Banks or PhonePe
    may still decline a transaction; manual pay-to-mobile remains the fallback.
    """
    params = {
        "pa": payee_address,
        "pn": payee_name,
        "am": f'{order["total_price"]:.2f}',
        "cu": "INR",
        "tn": "PureFruit juice",
    }
    return "phonepe://pay?" + urlencode(params)


def slots_for_date(target, now):
    """Pure IST date/time rule; exactly 09:00 closes morning and 17:00 closes evening."""
    if target.weekday() == 6 or target < now.date():
        return ()
    if target > now.date():
        return ("morning", "afternoon")
    if now.time() < time(9, 0):
        return ("morning", "afternoon")
    if now.time() < time(17, 0):
        return ("afternoon",)
    return ()




# One-time, reference-specific cleanup requested from the 23 Nov staff screenshot.
# Never bulk-delete orders based on payment status alone.
REQUESTED_TEST_CLEANUP_REFS = (
    "PFD-261122-90762390F949",
    "PFD-261122-75BA5D79B061",
    "PFD-261122-198F10F5CD19",
    "PFD-261123-08F47183A39F",
)


def retire_screenshot_test_orders(con, stamp):
    """Hide exactly the identified test orders; never touch a paid order.

    This is repeat-safe on app startup and preserves records for auditing.
    """
    placeholders = ",".join("?" for _ in REQUESTED_TEST_CLEANUP_REFS)
    query = f"""UPDATE daily_orders SET
        order_type='test', deleted_at=?,
        deleted_reason='User-requested screenshot test cleanup',
        status='cancelled', updated_at=?
        WHERE order_ref IN ({placeholders})
        AND deleted_at IS NULL
        AND payment_status!='paid' AND paid_at IS NULL"""
    return con.execute(query, (stamp, stamp, *REQUESTED_TEST_CLEANUP_REFS)).rowcount


def register_daily_orders(app, get_db, now_ist, csrf_token, require_csrf,
                          staff_only, csv_response, upi_payee_address, upi_payee_name):
    """Register daily routes without changing the existing subscriptions."""

    def next_weekday(day):
        while day.weekday() > 4:
            day += timedelta(days=1)
        return day

    def service_days():
        """Today, next weekday, and the upcoming Saturday trial (when enabled)."""
        now = now_ist()
        today = now.date()
        future = next_weekday(today + timedelta(days=1))
        saturday = today + timedelta(days=(5 - today.weekday()) % 7)
        if saturday == today and now.time() >= time(17, 0):
            saturday += timedelta(days=7)
        dates = {future, saturday}
        if today.weekday() != 6:
            dates.add(today)
        return sorted(dates)

    with get_db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS daily_menu (
            id INTEGER PRIMARY KEY CHECK(id=1),
            service_date TEXT NOT NULL, juice TEXT NOT NULL,
            unit_price INTEGER NOT NULL, is_open INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS daily_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_ref TEXT NOT NULL UNIQUE, nonce TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL, service_date TEXT NOT NULL,
            juice TEXT NOT NULL, portions INTEGER NOT NULL CHECK(portions BETWEEN 1 AND 10),
            unit_price INTEGER NOT NULL, total_price INTEGER NOT NULL,
            delivery_slot TEXT NOT NULL, building_flat TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            order_type TEXT NOT NULL DEFAULT 'actual' CHECK(order_type IN ('actual','test')),
            payment_status TEXT NOT NULL DEFAULT 'unpaid',
            payment_method TEXT NOT NULL DEFAULT '', paid_at TEXT,
            updated_at TEXT NOT NULL
        )""")
        columns = {c[1] for c in con.execute("PRAGMA table_info(daily_orders)")}
        for col, specification in (
            ("name", "TEXT NOT NULL DEFAULT ''"),
            ("phone", "TEXT NOT NULL DEFAULT ''"),
            ("customer_id", "INTEGER"),
            ("deleted_at", "TEXT"),
            ("deleted_reason", "TEXT"),
            ("payment_reported_at", "TEXT"),
            ("archived_at", "TEXT"),
            ("archived_reason", "TEXT NOT NULL DEFAULT ''"),
            ("order_type", "TEXT NOT NULL DEFAULT 'actual' CHECK(order_type IN ('actual','test'))"),
            ("order_type_changed_at", "TEXT"),
            # Existing records remain explicitly 'legacy', never falsely marked verified.
            ("customer_verification", "TEXT NOT NULL DEFAULT 'legacy'"),
            ("customer_verified_at", "TEXT"),
            ("customer_verified_via", "TEXT"),
            ("customer_disputed_at", "TEXT"),
            ("otp_required", "INTEGER NOT NULL DEFAULT 0"),
            ("otp_last_sent_at", "TEXT"),
            ("otp_send_state", "TEXT NOT NULL DEFAULT 'not_sent'"),
            ("otp_send_count", "INTEGER NOT NULL DEFAULT 0"),
            ("otp_attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("otp_provider", "TEXT NOT NULL DEFAULT 'sendotp'"),
            ("otp_widget_req_id", "TEXT"),
            ("otp_send_error", "TEXT NOT NULL DEFAULT ''"),
            ("risk_level", "TEXT NOT NULL DEFAULT ''"),
            ("risk_reason", "TEXT NOT NULL DEFAULT ''"),
            ("order_source", "TEXT NOT NULL DEFAULT 'customer'"),
        ):
            if col not in columns:
                con.execute(f"ALTER TABLE daily_orders ADD COLUMN {col} {specification}")
        con.execute("""CREATE TABLE IF NOT EXISTS daily_menus (
            service_date TEXT PRIMARY KEY, juice TEXT NOT NULL,
            unit_price INTEGER NOT NULL, is_open INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )""")
        # A Saturday trial can change its flavour weekly without changing old orders.
        menu_columns = {c[1] for c in con.execute("PRAGMA table_info(daily_menus)")}
        if "trial_flavour" not in menu_columns:
            con.execute("ALTER TABLE daily_menus ADD COLUMN trial_flavour TEXT NOT NULL DEFAULT ''")
        # Non-destructive one-time migration of the original one-day menu.
        con.execute("""INSERT OR IGNORE INTO daily_menus
            (service_date, juice, unit_price, is_open, updated_at)
            SELECT service_date, juice, unit_price, is_open, updated_at
            FROM daily_menu WHERE id=1""")
        con.execute("""CREATE TABLE IF NOT EXISTS daily_customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
            created_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS daily_customer_devices (
            device_hash TEXT PRIMARY KEY, customer_id INTEGER NOT NULL,
            last_seen_at TEXT NOT NULL,
            FOREIGN KEY(customer_id) REFERENCES daily_customers(id)
        )""")
        # Pseudonymous provenance: compare submissions without storing raw IP
        # addresses or user-agent strings. Older orders have no provenance.
        con.execute("""CREATE TABLE IF NOT EXISTS daily_order_provenance (
            order_ref TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            device_tag TEXT NOT NULL,
            network_tag TEXT NOT NULL,
            agent_tag TEXT NOT NULL
        )""")
        provenance_cols = {c[1] for c in con.execute("PRAGMA table_info(daily_order_provenance)")}
        if "device_hash" not in provenance_cols:
            con.execute("ALTER TABLE daily_order_provenance ADD COLUMN device_hash TEXT")
        con.execute("CREATE INDEX IF NOT EXISTS daily_order_provenance_time_idx ON daily_order_provenance(created_at)")
        con.execute("""CREATE TABLE IF NOT EXISTS daily_order_verification_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_ref TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            action TEXT NOT NULL,
            method TEXT NOT NULL DEFAULT ''
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS daily_order_verification_audit_ref ON daily_order_verification_audit(order_ref)")
        # Deliberately separate from daily_customer_devices, which is populated
        # even when a customer merely types a phone number. Only successful
        # provider-side SMS OTP verification may create these trusted records.
        con.execute("""CREATE TABLE IF NOT EXISTS daily_verified_devices (
            device_hash TEXT NOT NULL,
            phone TEXT NOT NULL,
            profile_hash TEXT NOT NULL,
            display_name TEXT NOT NULL,
            display_flat TEXT NOT NULL,
            verified_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            PRIMARY KEY (device_hash, phone, profile_hash)
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS daily_verified_devices_expiry ON daily_verified_devices(expires_at)")
        con.execute("CREATE INDEX IF NOT EXISTS daily_orders_date_idx ON daily_orders(service_date)")
        con.execute("CREATE INDEX IF NOT EXISTS daily_orders_customer_idx ON daily_orders(customer_id)")
        con.execute("CREATE INDEX IF NOT EXISTS daily_orders_phone_idx ON daily_orders(phone)")
        con.execute("CREATE INDEX IF NOT EXISTS daily_orders_archive_idx ON daily_orders(archived_at, service_date)")
        # Restrict cleanup to the exact four references in the user's screenshot.
        # A row remains untouched if staff has verified payment since then.
        retire_screenshot_test_orders(con, now_ist().isoformat(timespec="seconds"))

    def staff_assisted_active():
        """Staff-assisted status is granted by staff authentication and CSRF.

        Never trust a public form field, user-agent, IP, or cookie alone as
        proof that a request was placed by the PureFruit team.
        """
        return bool(session.get("staff_logged_in") and session.get("daily_assisted_mode"))

    def staff_shared_browser(con, fingerprint):
        """Device used to enter others' orders must never prove customer identity."""
        return bool(con.execute(
            """SELECT 1 FROM daily_order_provenance p
               JOIN daily_orders o ON o.order_ref=p.order_ref
               WHERE p.device_hash=? AND o.order_source='staff_assisted'
               LIMIT 1""", (fingerprint,)).fetchone())

    def customer_profile_hash(name, location):
        # Stable, privacy-conscious comparison of verified identity + address.
        normalized = " ".join(str(name).split()).casefold() + "\\n" + " ".join(str(location).split()).casefold()
        return hmac.new(str(app.secret_key).encode("utf-8"),
                        ("purefruit-profile:" + normalized).encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def request_public_ip():
        """Best-effort public origin IP for REVIEW only, never as identity proof.

        Railway terminates TLS upstream, so remote_addr may be a private proxy.
        Use the closest public X-Forwarded-For hop only on Railway; headers can
        be spoofed and MUST NEVER alone automatically verify or deny a person.
        """
        def parsed(value):
            try:
                item = ipaddress.ip_address(str(value).strip())
                return str(item) if item.is_global else ""
            except ValueError:
                return ""
        direct = parsed(request.remote_addr)
        if direct:
            return direct
        if os.getenv("RAILWAY_ENVIRONMENT_NAME"):
            hops = [parsed(p) for p in request.headers.get("X-Forwarded-For", "").split(",")]
            return next((p for p in reversed(hops) if p), "")
        return ""

    def investigated_signature_match(public_ip, agent):
        if not public_ip or not agent:
            return False
        digest = hashlib.sha256((public_ip + "|" + agent).encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest, REVIEW_IP_UA_DIGEST)

    def device_trust_active(con, fingerprint, phone, name, location, at):
        verified = con.execute(
            """SELECT 1 FROM daily_verified_devices
               WHERE device_hash=? AND phone=? AND profile_hash=? AND expires_at>?""",
            (fingerprint, phone, customer_profile_hash(name, location), at)
        ).fetchone()
        return verified is not None

    def recognized_regular_history(con, device_tag, phone, name, location):
        """Strong same-browser evidence from past completed fulfillment.

        A phone number and apartment match alone never prove identity.
        Require the existing browser cookie plus either two different delivered
        daily service dates or a genuinely paid, confirmed subscription.
        """
        delivered = con.execute(
            """SELECT COUNT(DISTINCT o.service_date) FROM daily_orders o
               JOIN daily_order_provenance p ON p.order_ref=o.order_ref
               WHERE p.device_tag=? AND o.phone=?
                 AND lower(trim(o.name))=lower(trim(?))
                 AND lower(trim(o.building_flat))=lower(trim(?))
                 AND o.status='delivered' AND o.order_type='actual'
                 AND o.order_source!='staff_assisted'
                 AND o.customer_verification!='disputed'
                 AND COALESCE(o.risk_level,'')!='hold'
                 AND o.deleted_at IS NULL""",
            (device_tag, phone, name, location)).fetchone()[0]
        if delivered >= 2:
            return "repeat_deliveries"
        raw = request.cookies.get("purefruit_customer_device", "")
        if not re.fullmatch(r"[0-9a-f]{64}", raw):
            return ""
        sub_hash = hashlib.sha256(raw.encode("ascii")).hexdigest()
        paid = con.execute(
            """SELECT 1 FROM orders o
               JOIN customer_order_devices d ON d.order_ref=o.order_ref
               WHERE d.device_hash=? AND o.phone=?
                 AND lower(trim(o.name))=lower(trim(?))
                 AND lower(trim(o.tower || ' / ' || o.flat))=lower(trim(?))
                 AND o.payment_status='paid'
                 AND o.status IN ('confirmed','completed')
               LIMIT 1""",
            (sub_hash, phone, name, location)).fetchone()
        return "paid_subscription" if paid else ""

    def previous_apartment_activity(con, phone, location, before, before_id=None):
        """History is useful to staff, but does not authenticate this browser.

        Historic orders might predate first-party device provenance, and a
        visitor can type someone else's phone and flat. Therefore this signal
        changes staff wording ONLY, never automatic verification, risk holds
        or the prepare/deliver authorization gate.
        """
        def apartment_key(value):
            return re.sub(r"[^a-z0-9]", "", str(value).casefold())

        target = apartment_key(location)
        if not target:
            return {"orders": 0, "delivery_dates": 0}
        rows = con.execute(
            """SELECT building_flat,service_date,status FROM daily_orders
               WHERE phone=?
                 AND (created_at<? OR (created_at=? AND id<?))
                 AND deleted_at IS NULL AND order_type='actual'
                 AND status!='cancelled' AND customer_verification!='disputed'
                 AND COALESCE(risk_level,'')!='hold'""",
            (phone, before, before, before_id if before_id is not None else 9223372036854775807)).fetchall()
        matches = [row for row in rows
                   if apartment_key(row["building_flat"]) == target]
        delivered_dates = {row["service_date"] for row in matches
                           if row["status"] == "delivered"}
        return {"orders": len(matches), "delivery_dates": len(delivered_dates)}

    def same_order_browser(order_ref):
        """OTP verification is only allowed from the browser that initiated it."""
        raw = request.cookies.get(COOKIE_NAME, "")
        if not re.fullmatch(r"[0-9a-f]{64}", raw):
            return False
        tag = hashlib.sha256(raw.encode("ascii")).hexdigest()[:16]
        with get_db() as con:
            found = con.execute(
                "SELECT device_tag FROM daily_order_provenance WHERE order_ref=?",
                (order_ref,)).fetchone()
        return bool(found and hmac.compare_digest(found["device_tag"], tag))

    def send_sms_otp(order_ref):
        """Bounded provider send; update before network I/O to avoid resend races."""
        if not sms_otp_enabled() or not same_order_browser(order_ref):
            return False
        now = now_ist()
        stamp = now.isoformat(timespec="seconds")
        cutoff = (now - timedelta(hours=1)).isoformat(timespec="seconds")
        with get_db() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM daily_orders WHERE order_ref=? AND deleted_at IS NULL",
                (order_ref,)).fetchone()
            if not row or not row["otp_required"] or row["customer_verification"] != "pending" or row["status"] == "cancelled":
                return False
            if row["otp_send_count"] >= OTP_MAX_SENDS:
                return False
            if row["otp_last_sent_at"]:
                last = datetime.fromisoformat(row["otp_last_sent_at"])
                if (now - last).total_seconds() < OTP_RESEND_SECONDS:
                    return False
            # Limit requests to the same target phone even across different browsers.
            phone_sent = con.execute(
                """SELECT COUNT(*) FROM daily_orders WHERE phone=?
                   AND otp_required=1 AND otp_last_sent_at>=?""",
                (row["phone"], cutoff)).fetchone()[0]
            if phone_sent >= OTP_MAX_SENDS and not row["otp_last_sent_at"]:
                return False
            con.execute(
                """UPDATE daily_orders SET otp_last_sent_at=?,otp_send_count=otp_send_count+1,
                   otp_attempts=0,otp_send_state='sending' WHERE order_ref=?""",
                (stamp, order_ref))
            phone = row["phone"]
        if row["otp_provider"] == "widget":
            req_id, error = msg91_widget_send(phone)
            delivered = bool(req_id)
        else:
            req_id = None
            delivered = msg91_otp_api("", phone)
            error = "" if delivered else "SendOTP provider rejected SMS"
        with get_db() as con:
            con.execute(
                """UPDATE daily_orders SET otp_send_state=?,otp_widget_req_id=?,otp_send_error=?
                   WHERE order_ref=? AND otp_last_sent_at=? AND otp_send_state='sending'""",
                ("sent" if delivered else "failed", req_id, error, order_ref, stamp))
        return delivered

    def send_sms_otp_for_new_order(order_ref, raw_device):
        """First SMS uses the freshly set cookie token, not user-controlled input."""
        with get_db() as con:
            match = con.execute(
                """SELECT p.device_tag, o.otp_required FROM daily_order_provenance p
                   JOIN daily_orders o ON o.order_ref=p.order_ref
                   WHERE p.order_ref=?""", (order_ref,)).fetchone()
        fingerprint = hashlib.sha256(raw_device.encode("ascii")).hexdigest()[:16]
        if match and match["otp_required"] and hmac.compare_digest(match["device_tag"], fingerprint):
            # The device cookie is sent by browser on the next request; reserve
            # the send using a request-local cookie override only here.
            return send_sms_otp_new(order_ref)
        return False

    def send_sms_otp_new(order_ref):
        """One-time initial send, with the same database protections as resend."""
        if not sms_otp_enabled():
            return False
        now = now_ist()
        stamp = now.isoformat(timespec="seconds")
        with get_db() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                """SELECT * FROM daily_orders WHERE order_ref=? AND otp_required=1
                   AND otp_last_sent_at IS NULL AND customer_verification='pending'""",
                (order_ref,)).fetchone()
            if not row:
                return False
            con.execute("""UPDATE daily_orders SET otp_last_sent_at=?,otp_send_count=1,
                otp_send_state='sending' WHERE order_ref=?""", (stamp, order_ref))
        if row["otp_provider"] == "widget":
            req_id, error = msg91_widget_send(row["phone"])
            delivered = bool(req_id)
        else:
            req_id = None
            delivered = msg91_otp_api("", row["phone"])
            error = "" if delivered else "SendOTP provider rejected SMS"
        with get_db() as con:
            con.execute("""UPDATE daily_orders SET otp_send_state=?,otp_widget_req_id=?,otp_send_error=?
                WHERE order_ref=? AND otp_last_sent_at=? AND otp_send_state='sending'""",
                ("sent" if delivered else "failed", req_id, error, order_ref, stamp))
        return delivered

    def origin_tag(kind, value):
        """Pseudonymous correlation aid, not proof of a person's identity."""
        secret = str(app.secret_key).encode("utf-8")
        return hmac.new(secret, (kind + ":" + str(value or "")).encode("utf-8"),
                        hashlib.sha256).hexdigest()[:16]

    def label_for_juice(menu):
        if menu["juice"] == "Trial Juice":
            flavour = (menu.get("trial_flavour") or "").strip()
            return "Trial Juice" + (" · " + flavour if flavour else "")
        return menu["juice"] + " Juice"

    def menus_for_dates(days=None):
        dates = days or service_days()
        placeholders = ",".join("?" for _ in dates)
        with get_db() as con:
            rows = con.execute(
                "SELECT * FROM daily_menus WHERE service_date IN (" + placeholders + ")",
                [d.isoformat() for d in dates]).fetchall()
        return {r["service_date"]: dict(r) for r in rows}

    def order_by_ref(ref):
        with get_db() as con:
            row = con.execute("SELECT * FROM daily_orders WHERE order_ref=?", (ref,)).fetchone()
        return dict(row) if row else None

    def browser_customer():
        if staff_assisted_active():
            # Staff may submit for unrelated flats and phone numbers.
            # Never prefill a resident's private details on a staff form.
            return None
        raw = request.cookies.get(COOKIE_NAME, "")
        if not re.fullmatch(r"[0-9a-f]{64}", raw):
            return None
        hashed = hashlib.sha256(raw.encode("ascii")).hexdigest()
        with get_db() as con:
            if staff_shared_browser(con, hashed):
                # A browser known to take orders for different residents is
                # not evidence of a customer's identity after staff logout.
                return None
            if otp_checkout_active():
                # The optional legacy OTP checkout only prefills previously
                # provider-verified devices.
                row = con.execute(
                    """SELECT display_name AS name, phone, display_flat AS building_flat
                       FROM daily_verified_devices
                       WHERE device_hash=? AND expires_at>?
                       ORDER BY verified_at DESC LIMIT 1""",
                    (hashed, now_ist().isoformat(timespec="seconds"))
                ).fetchone()
                return dict(row) if row else None
            known = con.execute(
                """SELECT display_name AS name, phone, display_flat AS building_flat
                   FROM daily_verified_devices
                   WHERE device_hash=? AND expires_at>?
                   ORDER BY verified_at DESC LIMIT 1""",
                (hashed, now_ist().isoformat(timespec="seconds"))).fetchone()
            if known:
                return dict(known)
            row = con.execute(
                """SELECT c.id, c.name, c.phone
                   FROM daily_customer_devices d JOIN daily_customers c ON c.id=d.customer_id
                   WHERE d.device_hash=?""", (hashed,)).fetchone()
        return dict(row) if row else None

    def choices():
        """Return selectable slots based on IST cutoffs, scheduled menus and cap."""
        now = now_ist()
        days = service_days()
        menus = menus_for_dates(days)
        with get_db() as con:
            counts = {
                r["service_date"]: r["n"] for r in con.execute(
                    """SELECT service_date, COUNT(*) n FROM daily_orders
                       WHERE deleted_at IS NULL AND status!='cancelled'
                       GROUP BY service_date"""
                ).fetchall()
            }
        options = []
        for day in days:
            key = day.isoformat()
            scheduled = menus.get(key)
            if not scheduled or not scheduled["is_open"] or counts.get(key, 0) >= MAX_DAILY_ORDERS:
                continue
            enabled = slots_for_date(day, now)
            heading = "Today" if day == now.date() else day.strftime("%a, %d %b")
            for slot in enabled:
                options.append({
                    "value": key + "|" + slot, "service_date": key,
                    "slot": slot, "slot_label": SLOTS[slot],
                    "heading": heading, "juice": scheduled["juice"],
                    "label": label_for_juice(scheduled),
                    "is_trial": scheduled["juice"] == "Trial Juice",
                    "unit_price": scheduled["unit_price"],
                    "image": JUICES.get(scheduled["juice"], ""),
                    "version": scheduled["updated_at"],
                })
        return options

    def display_menu(options):
        if options:
            return dict(options[0])
        with get_db() as con:
            row = con.execute(
                "SELECT * FROM daily_menus WHERE service_date>=? ORDER BY service_date LIMIT 1",
                (now_ist().date().isoformat(),)).fetchone()
        if row:
            menu = dict(row)
            menu["label"] = label_for_juice(menu)
            return menu
        return {
            "juice": "Fresh", "label": "Fresh Juice",
            "unit_price": 99, "service_date": "", "image": ""
        }

    def render_form(error=None, status=200):
        options = choices()
        selected = display_menu(options)
        customer = browser_customer()
        nonce = secrets.token_hex(16)
        session["daily_nonce"] = nonce
        session["daily_versions"] = {option["service_date"]: option["version"] for option in options}
        response = app.make_response((render_template(
            "daily.html", csrf=csrf_token(), nonce=nonce,
            options=options, menu=selected, customer=customer,
            otp_ready=otp_checkout_active(),
            staff_assisted=staff_assisted_active(),
            image=JUICES.get(selected["juice"], ""), error=error,
            limit=MAX_DAILY_ORDERS
        ), status))
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.post("/staff/daily/assisted/start")
    @staff_only
    def daily_start_staff_assisted():
        require_csrf()
        session["daily_assisted_mode"] = True
        return redirect(url_for("daily_order_page"), code=303)

    @app.post("/staff/daily/assisted/stop")
    @staff_only
    def daily_stop_staff_assisted():
        require_csrf()
        session.pop("daily_assisted_mode", None)
        return redirect(url_for("daily_order_page"), code=303)

    @app.route("/daily", methods=["GET", "POST"])
    @app.route("/order", methods=["GET", "POST"])
    def daily_order_page():
        if request.method == "GET":
            return render_form()
        require_csrf()
        if request.form.get("website"):
            abort(400)
        nonce = request.form.get("nonce", "")
        if not re.fullmatch(r"[0-9a-f]{32}", nonce) or nonce != session.get("daily_nonce"):
            abort(403)
        # Idempotent even if two POSTs race against each other.
        with get_db() as con:
            old = con.execute("SELECT order_ref FROM daily_orders WHERE nonce=?", (nonce,)).fetchone()
        if old:
            return redirect(url_for("daily_confirmation", order_ref=old["order_ref"]), code=303)

        selected = request.form.get("delivery_option", "")
        opt = next((item for item in choices() if item["value"] == selected), None)
        if opt is None or session.get("daily_versions", {}).get(opt["service_date"]) != opt["version"]:
            return render_form("That slot or menu has changed. Please select an available option.", 409)
        raw_qty = request.form.get("portions", "")
        location = " ".join(request.form.get("building_flat", "").split())[:81]
        name = " ".join(request.form.get("customer_name", "").split())[:71]
        phone = re.sub(r"\D", "", request.form.get("customer_mobile", ""))
        if len(phone) == 12 and phone.startswith("91"):
            phone = phone[2:]
        elif len(phone) == 11 and phone.startswith("0"):
            phone = phone[1:]
        if (not re.fullmatch(r"[1-9][0-9]?", raw_qty) or
                not 1 <= int(raw_qty) <= 10 or not 3 <= len(location) <= 80 or
                not 2 <= len(name) <= 70 or not re.fullmatch(r"[6-9][0-9]{9}", phone)):
            return render_form("Enter valid portions, name, 10-digit mobile, and building / flat.", 400)

        qty = int(raw_qty)
        taking_order_for_customer = staff_assisted_active()
        stamp = now_ist().isoformat(timespec="seconds")
        ref = "PFD-" + now_ist().strftime("%y%m%d") + "-" + secrets.token_hex(6).upper()
        raw_device = request.cookies.get(COOKIE_NAME, "")
        if not re.fullmatch(r"[0-9a-f]{64}", raw_device):
            raw_device = secrets.token_hex(32)
        fingerprint = hashlib.sha256(raw_device.encode("ascii")).hexdigest()
        # request.remote_addr may be a gateway address behind Railway. Never
        # accept a caller-supplied forwarded IP header as evidence of identity.
        device_tag = fingerprint[:16]
        public_ip = request_public_ip()
        agent = request.headers.get("User-Agent", "")[:256]
        network_tag = origin_tag("network", public_ip or request.remote_addr)
        agent_tag = origin_tag("agent", agent)
        investigated_match = investigated_signature_match(public_ip, agent)

        try:
            with get_db() as con:
                con.execute("BEGIN IMMEDIATE")
                old = con.execute("SELECT order_ref FROM daily_orders WHERE nonce=?", (nonce,)).fetchone()
                if old:
                    return redirect(url_for("daily_confirmation", order_ref=old["order_ref"]), code=303)
                live = con.execute(
                    "SELECT * FROM daily_menus WHERE service_date=?", (opt["service_date"],)
                ).fetchone()
                if (not live or not live["is_open"] or live["updated_at"] != opt["version"] or
                        not any(item["value"] == selected for item in choices_for_time(live))):
                    return render_form("The menu or time slot has changed. Please refresh.", 409)
                occupied = con.execute(
                    """SELECT COUNT(*) FROM daily_orders
                       WHERE service_date=? AND deleted_at IS NULL AND status!='cancelled'""",
                    (opt["service_date"],)).fetchone()[0]
                if occupied >= MAX_DAILY_ORDERS:
                    return render_form("This delivery date is fully booked. Choose the next available day.", 409)
                # A repeated browser cannot rapidly submit orders for many
                # unrelated residents; no device trust or identity is implied.
                recent_cutoff = (now_ist() - timedelta(hours=1)).isoformat(timespec="seconds")
                if otp_checkout_active():
                    recent_phone = con.execute(
                        """SELECT COUNT(*) FROM daily_orders
                           WHERE phone=? AND otp_required=1 AND created_at>=?
                             AND deleted_at IS NULL""",
                        (phone, recent_cutoff)).fetchone()[0]
                    if recent_phone >= 3:
                        return render_form("Too many recent requests for this mobile. Please contact PureFruit.", 429)
                previous_history = previous_apartment_activity(
                    con, phone, location, stamp)
                shared_staff_cookie = staff_shared_browser(con, fingerprint)
                # Do not infer a resident's identity from an operator's
                # multi-customer browser; staff orders are explicitly trusted
                # through staff authentication, not the client browser cookie.
                trusted_returning = (
                    not taking_order_for_customer and not shared_staff_cookie
                    and device_trust_active(con, fingerprint, phone, name, location, stamp)
                )
                historic_regular = (
                    recognized_regular_history(con, device_tag, phone, name, location)
                    if not taking_order_for_customer and not shared_staff_cookie
                    and not trusted_returning and not otp_checkout_active() else ""
                )
                recent_orders = con.execute(
                    """SELECT COUNT(*) FROM daily_order_provenance p
                       JOIN daily_orders o ON o.order_ref=p.order_ref
                       WHERE p.device_tag=? AND p.created_at>=?
                         AND o.deleted_at IS NULL AND o.order_type='actual'""",
                    (device_tag, recent_cutoff)).fetchone()[0]
                if recent_orders >= 3 and not taking_order_for_customer:
                    return render_form("Too many orders from this browser. Please contact PureFruit to confirm your order.", 429)
                old_subscription_cookie = request.cookies.get("purefruit_customer_device", "")
                known_subscription_device = False
                if re.fullmatch(r"[0-9a-f]{64}", old_subscription_cookie):
                    subscription_device_hash = hashlib.sha256(
                        old_subscription_cookie.encode("ascii")).hexdigest()
                    known_subscription_device = bool(con.execute(
                        """SELECT 1 FROM customer_order_devices
                           WHERE device_hash=? AND order_ref=? LIMIT 1""",
                        (subscription_device_hash, REVIEW_SUBSCRIPTION_REF)).fetchone())
                known_disputed_device = bool(con.execute(
                    """SELECT 1 FROM daily_orders o
                       JOIN daily_order_provenance p ON p.order_ref=o.order_ref
                       WHERE p.device_tag=? AND o.customer_verification='disputed'
                       AND o.created_at>=? AND o.order_source!='staff_assisted'
                       LIMIT 1""",
                    (device_tag, (now_ist()-timedelta(days=30)).isoformat(timespec="seconds"))
                ).fetchone())
                # A shared home network or UA is not evidence of the caller's
                # identity. Risk signals only HOLD orders for independent review.
                conflicting_address = bool(con.execute(
                    """SELECT 1 FROM daily_orders
                       WHERE lower(trim(building_flat))=lower(trim(?)) AND phone!=?
                         AND customer_verification='verified'
                         AND status='delivered' AND deleted_at IS NULL LIMIT 1""",
                    (location, phone)).fetchone())
                risk_reason = (
                    "Investigated IP and browser combination" if investigated_match
                    else "Prior investigated subscription browser" if known_subscription_device
                    else "Previously disputed browser"
                        if known_disputed_device and not taking_order_for_customer
                        and not shared_staff_cookie
                    # One operator serving many genuine flats is normal.
                    # Never use multiple addresses from one cookie alone as
                    # an automatic fraud hold.
                    else "New mobile for a previously verified apartment"
                        if conflicting_address and not taking_order_for_customer else ""
                )
                risk_hold = bool(risk_reason)
                # Do not auto-confirm even a known device when a new red flag
                # arises; staff can clear the hold after independent checking.
                trusted_returning = (
                    taking_order_for_customer or trusted_returning or bool(historic_regular)
                ) and not risk_hold
                if risk_hold:
                    historic_regular = ""

                con.execute(
                    """INSERT INTO daily_customers(phone,name,created_at,last_seen_at)
                       VALUES (?,?,?,?)
                       ON CONFLICT(phone) DO UPDATE SET name=excluded.name,last_seen_at=excluded.last_seen_at""",
                    (phone, name, stamp, stamp))
                customer_id = con.execute(
                    "SELECT id FROM daily_customers WHERE phone=?", (phone,)
                ).fetchone()[0]
                if not taking_order_for_customer and not shared_staff_cookie:
                    con.execute("""INSERT INTO daily_customer_devices(device_hash,customer_id,last_seen_at)
                        VALUES (?,?,?)
                        ON CONFLICT(device_hash) DO UPDATE SET
                        customer_id=excluded.customer_id,last_seen_at=excluded.last_seen_at""",
                        (fingerprint, customer_id, stamp))
                elif taking_order_for_customer:
                    # Previously remembered resident details on this browser
                    # are not appropriate for a business ordering terminal.
                    con.execute("DELETE FROM daily_customer_devices WHERE device_hash=?",
                                (fingerprint,))
                    con.execute("DELETE FROM daily_verified_devices WHERE device_hash=?",
                                (fingerprint,))
                order = {
                    "order_ref": ref, "nonce": nonce, "created_at": stamp,
                    "service_date": opt["service_date"],
                    "juice": label_for_juice(dict(live)) if live["juice"] == "Trial Juice" else live["juice"],
                    "portions": qty, "unit_price": live["unit_price"],
                    "total_price": qty * live["unit_price"], "delivery_slot": opt["slot"],
                    "building_flat": location, "name": name, "phone": phone,
                    "customer_id": customer_id, "updated_at": stamp,
                    "customer_verification": "verified" if trusted_returning else "pending",
                    "customer_verified_at": stamp if trusted_returning else None,
                    "customer_verified_via": (
                        "staff_assisted" if taking_order_for_customer and trusted_returning
                        else historic_regular if historic_regular and trusted_returning
                        else "trusted_device" if trusted_returning else None),
                    "otp_required": int(
                        otp_checkout_active() and not trusted_returning and
                        not taking_order_for_customer),
                    "otp_provider": "widget" if msg91_widget_enabled() else "sendotp",
                    "risk_level": "hold" if risk_hold else "",
                    "risk_reason": risk_reason,
                    "order_source": "staff_assisted" if taking_order_for_customer else "customer",
                    # Only for staff notifications. Not stored as proof.
                    "past_order_count": previous_history["orders"],
                    "past_delivery_dates": previous_history["delivery_dates"],
                }
                con.execute("""INSERT INTO daily_orders (
                    order_ref, nonce, created_at, service_date, juice, portions, unit_price,
                    total_price, delivery_slot, building_flat, name, phone, customer_id,
                    updated_at, customer_verification, customer_verified_at,
                    customer_verified_via, otp_required, otp_provider, risk_level, risk_reason,
                    order_source
                ) VALUES (
                    :order_ref, :nonce, :created_at, :service_date, :juice, :portions, :unit_price,
                    :total_price, :delivery_slot, :building_flat, :name, :phone, :customer_id,
                    :updated_at, :customer_verification, :customer_verified_at,
                    :customer_verified_via, :otp_required, :otp_provider, :risk_level, :risk_reason,
                    :order_source
                )""", order)
                con.execute("""INSERT INTO daily_order_provenance
                    (order_ref, created_at, device_tag, network_tag, agent_tag, device_hash)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                    (ref, stamp, device_tag, network_tag, agent_tag, fingerprint))
                con.execute("DELETE FROM daily_verified_devices WHERE expires_at<=?", (stamp,))
                if historic_regular and trusted_returning and not taking_order_for_customer:
                    # Promote old regular only when linked to independent
                    # fulfillment evidence and this actual browser.
                    expiry = (now_ist() + timedelta(days=STAFF_TRUST_DAYS)).isoformat(timespec="seconds")
                    con.execute("""INSERT INTO daily_verified_devices
                        (device_hash,phone,profile_hash,display_name,display_flat,verified_at,expires_at)
                        VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(device_hash,phone,profile_hash) DO UPDATE SET
                          display_name=excluded.display_name,
                          display_flat=excluded.display_flat,
                          verified_at=excluded.verified_at,expires_at=excluded.expires_at""",
                        (fingerprint,phone,customer_profile_hash(name,location),
                         name,location,stamp,expiry))
                if trusted_returning:
                    con.execute("""INSERT INTO daily_order_verification_audit
                        (order_ref,changed_at,action,method) VALUES (?,?,?,?)""",
                        (ref, stamp, "verify", order["customer_verified_via"]))
                # Only short-lived correlation data is kept, except disputed
                # cases which are retained for manual incident review.
                expiry = (now_ist() - timedelta(days=30)).isoformat(timespec="seconds")
                con.execute("""DELETE FROM daily_order_provenance
                    WHERE created_at<? AND order_ref NOT IN
                    (SELECT order_ref FROM daily_orders WHERE customer_verification='disputed')""",
                    (expiry,))
        except sqlite3.IntegrityError:
            with get_db() as con:
                old = con.execute("SELECT order_ref FROM daily_orders WHERE nonce=?", (nonce,)).fetchone()
            if not old:
                raise
            ref = old["order_ref"]
        else:
            send_daily_order_alert(order)
            # Dedicated real-time alert only for exact previously investigated
            # signals, not every security hold or a shared IP/browser alone.
            if order["risk_reason"] in (
                "Investigated IP and browser combination",
                "Prior investigated subscription browser",
            ):
                send_investigated_activity_alert(
                    route="daily",
                    occurred_at=now_ist().strftime("%Y-%m-%d %H:%M:%S"),
                    action="held",
                    order_ref=ref,
                    match_signal=order["risk_reason"],
                )
        response = redirect(url_for("daily_confirmation", order_ref=ref), code=303)
        response.set_cookie(
            COOKIE_NAME, raw_device, max_age=COOKIE_AGE, secure=app.config["SESSION_COOKIE_SECURE"],
            httponly=True, samesite="Lax", path="/"
        )
        # Cookie is present only on the next request. Send after the request
        # has created the order; first send uses the trusted new device token.
        if order.get("otp_required"):
            send_sms_otp_for_new_order(ref, raw_device)
        return response

    def choices_for_time(scheduled):
        """Validate the instant of submission; use while holding a write transaction."""
        day = date.fromisoformat(scheduled["service_date"])
        now = now_ist()
        if day.weekday() == 6 or day not in service_days():
            return []
        valid = slots_for_date(day, now)
        return [{"value": day.isoformat() + "|" + slot} for slot in valid]

    @app.post("/daily/forget")
    def forget_daily_customer():
        require_csrf()
        raw = request.cookies.get(COOKIE_NAME, "")
        if re.fullmatch(r"[0-9a-f]{64}", raw):
            hashed = hashlib.sha256(raw.encode("ascii")).hexdigest()
            with get_db() as con:
                con.execute("DELETE FROM daily_customer_devices WHERE device_hash=?", (hashed,))
                con.execute("DELETE FROM daily_verified_devices WHERE device_hash=?", (hashed,))
        response = redirect(url_for("daily_order_page"), code=303)
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    @app.get("/daily/thanks/<order_ref>")
    def daily_confirmation(order_ref):
        order = order_by_ref(order_ref)
        if not order or order.get("deleted_at"):
            abort(404)
        # PhonePe gets an amount-prefilled, minimal P2P-style UPI link.
        # The successful pay-to-mobile route stays available if the bank
        # rejects payment to this HUF VPA through a web-initiated intent.
        response = app.make_response(render_template(
            "daily_thanks.html", order=order, slots=SLOTS,
            csrf=csrf_token(), payment_address=upi_payee_address,
            pay_mobile_number="9619140077",
            same_order_browser=same_order_browser(order_ref),
            otp_checkout_active=otp_checkout_active(),
        ))
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.post("/daily/thanks/<order_ref>/resend-otp")
    def daily_resend_otp(order_ref):
        require_csrf()
        order = order_by_ref(order_ref)
        if not order or not order["otp_required"] or not same_order_browser(order_ref):
            abort(403)
        sent = send_sms_otp(order_ref)
        flash("Verification code sent." if sent else
              "Unable to send a code yet. Try again after 60 seconds or contact PureFruit.",
              "success" if sent else "error")
        return redirect(url_for("daily_confirmation", order_ref=order_ref), code=303)

    @app.post("/daily/thanks/<order_ref>/verify-otp")
    def daily_verify_otp(order_ref):
        require_csrf()
        order = order_by_ref(order_ref)
        if not order or not order["otp_required"] or not same_order_browser(order_ref):
            abort(403)
        if order["status"] == "cancelled" or order["customer_verification"] == "disputed":
            abort(409)
        if order["customer_verification"] == "verified":
            return redirect(url_for("daily_confirmation", order_ref=order_ref), code=303)
        code = request.form.get("otp", "").strip()
        if not re.fullmatch(r"[0-9]{6}", code):
            flash("Enter the six-digit SMS code.", "error")
            return redirect(url_for("daily_confirmation", order_ref=order_ref), code=303)
        now = now_ist()
        with get_db() as con:
            con.execute("BEGIN IMMEDIATE")
            live = con.execute("SELECT * FROM daily_orders WHERE order_ref=?",
                               (order_ref,)).fetchone()
            if not live or live["otp_send_state"] != "sent" or not live["otp_last_sent_at"]:
                abort(409, description="Request an SMS code first.")
            if (now - datetime.fromisoformat(live["otp_last_sent_at"])).total_seconds() > 60 * OTP_EXPIRY_MINUTES:
                abort(410, description="SMS code expired. Request a new one.")
            if live["otp_attempts"] >= OTP_MAX_ATTEMPTS:
                abort(429, description="Too many incorrect codes. Request a new one.")
            con.execute("UPDATE daily_orders SET otp_attempts=otp_attempts+1 WHERE order_ref=?", (order_ref,))
        if order["otp_provider"] == "widget":
            valid_otp = msg91_widget_verify(order["phone"], live["otp_widget_req_id"], code)
        else:
            valid_otp = msg91_otp_api("/verify", order["phone"], code)
        if not valid_otp:
            flash("Incorrect or expired code. Check your SMS and try again.", "error")
            return redirect(url_for("daily_confirmation", order_ref=order_ref), code=303)
        stamp = now_ist().isoformat(timespec="seconds")
        with get_db() as con:
            con.execute("BEGIN IMMEDIATE")
            live = con.execute("SELECT * FROM daily_orders WHERE order_ref=?",
                               (order_ref,)).fetchone()
            if (not live or live["customer_verification"] != "pending"
                    or live["status"] == "cancelled" or live["otp_attempts"] > OTP_MAX_ATTEMPTS):
                abort(409)
            con.execute("""UPDATE daily_orders
                SET customer_verification='verified',customer_verified_at=?,
                    customer_verified_via='sms_otp',updated_at=?
                WHERE order_ref=?""", (stamp, stamp, order_ref))
            # Bind the specific verified phone, name and flat to this browser.
            # Future orders matching all three are eligible for one-tap checkout
            # for 90 days, but different customers/details require a new OTP.
            device_hash = hashlib.sha256(
                request.cookies[COOKIE_NAME].encode("ascii")).hexdigest()
            trust_expires = (now_ist() + timedelta(days=TRUST_DAYS)).isoformat(timespec="seconds")
            con.execute("""INSERT INTO daily_verified_devices
                (device_hash,phone,profile_hash,display_name,display_flat,verified_at,expires_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(device_hash,phone,profile_hash) DO UPDATE SET
                display_name=excluded.display_name,display_flat=excluded.display_flat,
                verified_at=excluded.verified_at,expires_at=excluded.expires_at""",
                (device_hash, live["phone"],
                 customer_profile_hash(live["name"], live["building_flat"]),
                 live["name"], live["building_flat"], stamp, trust_expires))
            con.execute("""INSERT INTO daily_order_verification_audit
                (order_ref,changed_at,action,method) VALUES (?,?,?,?)""",
                (order_ref, stamp, "verify", "sms_otp"))
        flash("Mobile verified. Your PureFruit order is confirmed, and this browser is trusted for 90 days.", "success")
        return redirect(url_for("daily_confirmation", order_ref=order_ref), code=303)

    @app.post("/daily/thanks/<order_ref>/payment-made")
    def daily_report_payment(order_ref):
        """Record customer-reported payment, never bank-verified payment.

        Order delivery is already accepted regardless of payment state.
        """
        require_csrf()
        order = order_by_ref(order_ref)
        if not order or order.get("deleted_at") or order["status"] == "cancelled":
            abort(404)
        if not same_order_browser(order_ref):
            abort(403, description="Open the payment page on the same device used to place the order.")
        stamp = now_ist().isoformat(timespec="seconds")
        with get_db() as con:
            changed = con.execute(
                """UPDATE daily_orders SET payment_status='pending_verification',
                   payment_reported_at=?,updated_at=?
                   WHERE order_ref=? AND payment_status='unpaid'
                   AND deleted_at IS NULL AND status!='cancelled'""",
                (stamp, stamp, order_ref),
            ).rowcount
        if changed:
            send_daily_payment_report(order)
            flash("Payment reported. Thank you! Payment and customer confirmation are reviewed separately.", "success")
        return redirect(url_for("daily_confirmation", order_ref=order_ref), code=303)

    @app.get("/daily/qr/<order_ref>.png")
    def daily_payment_qr(order_ref):
        order = order_by_ref(order_ref)
        if not order or order.get("deleted_at") or order["status"] == "cancelled":
            abort(404)
        # Amount-prefilled QR. Receiver remains the selected HUF UPI VPA.
        # Authorization is ultimately the payer app/bank's decision.
        qr = qrcode.QRCode(box_size=7, border=3)
        qr.add_data(build_order_qr_uri(upi_payee_address, upi_payee_name, order))
        qr.make(fit=True)
        buf = io.BytesIO()
        qr.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
        buf.seek(0)
        response = send_file(buf, mimetype="image/png")
        response.headers["Cache-Control"] = "private, no-store"
        return response

    def order_state(order):
        """Staff-facing state, not an assertion of bank credit."""
        if order["customer_verification"] == "disputed":
            return "disputed"
        if order.get("risk_level") == "hold" and order["customer_verification"] != "verified":
            return "hold"
        if order["customer_verification"] == "pending" and order["status"] not in ("delivered", "cancelled"):
            return "unconfirmed"
        if order["status"] == "delivered":
            return "delivered"
        if order["status"] == "cancelled":
            return "cancelled"
        if order["payment_status"] == "paid":
            return "paid"
        if order["payment_status"] == "pending_verification":
            return "reported"
        if order["status"] == "preparing":
            return "preparing"
        return "new"

    def customer_confirmation_bucket(order):
        """Independent of fulfillment and payment: staff action required?"""
        if (order["customer_verification"] == "disputed"
                or order["risk_level"] == "hold"):
            return "hold"
        if order["customer_verification"] == "verified":
            return "ready"
        if order["status"] in ("cancelled", "delivered"):
            return "closed"
        return "needed"

    def customer_confirmation_label(order):
        bucket = customer_confirmation_bucket(order)
        if bucket == "hold":
            return "SECURITY HOLD — DO NOT PREPARE"
        if bucket == "needed":
            if order.get("past_delivery_dates", 0):
                return "PREVIOUS DELIVERIES — CONFIRM ONCE"
            if order.get("past_order_count", 0):
                return "PREVIOUS ORDER DETAILS — CONFIRM ONCE"
            return "FIRST ORDER — CONFIRM RESIDENT"
        if bucket == "ready":
            if order["customer_verified_via"] in (
                "trusted_device", "repeat_deliveries", "paid_subscription"
            ):
                return "REGULAR CUSTOMER — NO CONFIRMATION NEEDED"
            return "CONFIRMED CUSTOMER — NO FURTHER CALL"
        return "COMPLETED / CLOSED"

    @app.get("/staff/daily")
    @app.get("/staff")
    @staff_only
    def daily_admin():
        today = now_ist().date()
        default_day = today if today.weekday() < 6 and now_ist().time() < time(17, 0) else next_weekday(today + timedelta(days=1))
        selected = request.args.get("date", default_day.isoformat())
        try:
            selected = date.fromisoformat(selected).isoformat()
        except ValueError:
            selected = default_day.isoformat()

        view = request.args.get("view", "active")
        if view not in ("active", "archived"):
            view = "active"
        slot_filter = request.args.get("slot", "all")
        if slot_filter not in ("all", "morning", "afternoon"):
            slot_filter = "all"
        state_filter = request.args.get("state", "all")
        if state_filter not in ("all", "new", "hold", "unconfirmed", "disputed", "reported", "paid", "preparing", "delivered", "cancelled", "test"):
            state_filter = "all"
        verification_filter = request.args.get("verification", "all")
        if verification_filter not in ("all", "ready", "needed", "hold"):
            verification_filter = "all"
        try:
            page_number = max(1, int(request.args.get("page", "1")))
        except ValueError:
            page_number = 1
        per_page = 20

        with get_db() as con:
            if view == "archived":
                source_rows = [dict(r) for r in con.execute(
                    """SELECT * FROM daily_orders WHERE archived_at IS NOT NULL
                       AND deleted_at IS NULL
                       AND TRIM(name)!='' AND TRIM(phone)!=''
                       ORDER BY service_date DESC, id DESC LIMIT 1000""")]
            else:
                source_rows = [dict(r) for r in con.execute(
                    """SELECT * FROM daily_orders WHERE service_date=? AND deleted_at IS NULL
                       AND archived_at IS NULL AND TRIM(name)!='' AND TRIM(phone)!=''
                       ORDER BY CASE delivery_slot WHEN 'morning' THEN 0 ELSE 1 END,
                       building_flat COLLATE NOCASE, id""", (selected,))]
            archived_count = con.execute(
                """SELECT COUNT(*) FROM daily_orders WHERE archived_at IS NOT NULL
                   AND deleted_at IS NULL AND TRIM(name)!='' AND TRIM(phone)!=''"""
            ).fetchone()[0]
            upcoming = [dict(r) for r in con.execute(
                "SELECT * FROM daily_menus WHERE service_date>=? ORDER BY service_date LIMIT 8",
                (today.isoformat(),))]
            provenance = {r["order_ref"]: dict(r) for r in con.execute(
                """SELECT order_ref,device_tag,network_tag,agent_tag
                   FROM daily_order_provenance WHERE order_ref IN
                   (SELECT order_ref FROM daily_orders WHERE service_date=?)""",
                (selected,)).fetchall()}
            # Recompute from historic records to cover orders already placed
            # before this UI change (including the affected 8 Dec order).
            for row in source_rows:
                history = previous_apartment_activity(
                    con, row["phone"], row["building_flat"],
                    row["created_at"], row["id"])
                row["past_order_count"] = history["orders"]
                row["past_delivery_dates"] = history["delivery_dates"]

        valid = [r for r in source_rows if r["status"] != "cancelled" and r["order_type"] != "test"]
        actionable = [r for r in valid if r["status"] != "delivered"]
        verification_counts = {
            group: sum(customer_confirmation_bucket(r) == group for r in actionable)
            for group in ("ready","needed","hold")
        }
        status_counts = {key: 0 for key in ("new", "hold", "unconfirmed", "disputed", "reported", "paid", "preparing", "delivered")}
        for row in valid:
            state = order_state(row)
            if state in status_counts:
                status_counts[state] += 1
        stats = {
            "orders": len(valid),
            "remaining": max(0, MAX_DAILY_ORDERS-len(valid)),
            "portions": sum(r["portions"] for r in valid),
            # Only actual, customer-verified, undelivered orders enter the
            # production tally. This remains independent of payment status.
            "prepare_portions": sum(r["portions"] for r in valid
                if r["customer_verification"] == "verified" and r["risk_level"] != "hold"
                and r["status"] not in ("delivered", "cancelled")),
            "verified_portions": sum(r["portions"] for r in valid
                if r["customer_verification"] == "verified"),
            "pending_portions": sum(r["portions"] for r in valid
                if r["customer_verification"] in ("pending", "legacy")),
            "risk_hold": verification_counts["hold"],
            "regular_ready": sum(
                customer_confirmation_bucket(r) == "ready"
                and r["customer_verified_via"] in (
                    "trusted_device","repeat_deliveries","paid_subscription")
                for r in actionable
            ),
            "confirmation_ready": verification_counts["ready"],
            "confirmation_needed": verification_counts["needed"],
            "otp_send_failed": sum(1 for r in valid
                if otp_checkout_active() and r["otp_required"]
                and r["customer_verification"] == "pending"
                and r["otp_send_state"] == "failed"),
            "value": sum(r["total_price"] for r in valid),
            "unpaid": sum(r["payment_status"] != "paid" for r in valid),
            "unconfirmed": sum(r["customer_verification"] in ("pending", "legacy")
                 and r["risk_level"] != "hold"
                 and r["status"] not in ("delivered", "cancelled") for r in valid),
            "disputed": sum(r["customer_verification"] == "disputed" for r in valid),
            "reported": sum(r["payment_status"] == "pending_verification" for r in valid),
            "morning": sum(r["portions"] for r in valid if r["delivery_slot"] == "morning"),
            "afternoon": sum(r["portions"] for r in valid if r["delivery_slot"] == "afternoon"),
            "prepare_morning": sum(r["portions"] for r in valid
                if r["delivery_slot"] == "morning" and r["customer_verification"] == "verified"
                and r["risk_level"] != "hold" and r["status"] not in ("delivered", "cancelled")),
            "prepare_afternoon": sum(r["portions"] for r in valid
                if r["delivery_slot"] == "afternoon" and r["customer_verification"] == "verified"
                and r["risk_level"] != "hold" and r["status"] not in ("delivered", "cancelled")),
        }
        for row in source_rows:
            row["display_state"] = order_state(row)
            row["confirmation_bucket"] = customer_confirmation_bucket(row)
            row["confirmation_label"] = customer_confirmation_label(row)
            row["provenance"] = provenance.get(row["order_ref"], {})
        filtered = [
            row for row in source_rows
            if (slot_filter == "all" or row["delivery_slot"] == slot_filter)
            and (verification_filter == "all"
                 or (row["confirmation_bucket"] == verification_filter
                     and row["status"] not in ("delivered","cancelled")))
            and (state_filter == "all"
                 or (state_filter == "test" and row["order_type"] == "test")
                 or (state_filter != "test" and row["order_type"] != "test"
                     and row["display_state"] == state_filter))
        ]
        if view == "active":
            priority = {"hold": 0, "unconfirmed": 1, "disputed": 2, "new": 3, "reported": 4,
                        "preparing": 4, "paid": 5, "delivered": 6, "cancelled": 7}
            filtered.sort(key=lambda row: (
                priority.get(row["display_state"], 6),
                0 if row["delivery_slot"] == "morning" else 1,
                row["id"],
            ))
        total_filtered = len(filtered)
        total_pages = max(1, (total_filtered + per_page - 1) // per_page)
        page_number = min(page_number, total_pages)
        rows = filtered[(page_number-1)*per_page:page_number*per_page]

        editor_day = request.args.get("edit_date", selected)
        try:
            editor_day = date.fromisoformat(editor_day).isoformat()
        except ValueError:
            editor_day = selected
        menus = menus_for_dates([date.fromisoformat(editor_day)])
        editor_weekday = date.fromisoformat(editor_day).weekday()
        menu = menus.get(editor_day) or {
            "service_date": editor_day,
            "juice": "Trial Juice" if editor_weekday == 5 else WEEKDAY_MENU[editor_weekday] if editor_weekday < 5 else "Mosambi",
            "trial_flavour": "", "unit_price": 99, "is_open": 0
        }
        # Operational diagnostics are visible only to authenticated staff.
        # A provider key being configured does NOT prove an actual SMS arrived.
        otp_security = {
            # Displayed only on the authenticated staff screen to distinguish
            # a newly deployed diagnostic build from an older Railway worker.
            "diagnostics_version": "2026-12-08.4-staff-assisted",
            "mode": ("Legacy SMS OTP testing" if otp_checkout_active()
                     else "No OTP checkout · trusted devices and staff review"),
            "widget_configured": otp_checkout_active(),
            "secure_cookies": bool(app.config.get("SESSION_COOKIE_SECURE")),
            "secret_configured": (
                bool(os.getenv("SECRET_KEY", "").strip())
                and app.secret_key != "LOCAL_DEVELOPMENT_ONLY_CHANGE_ME"
            ),
        }
        return render_template(
            "daily_admin.html", csrf=csrf_token(), menu=menu, juices=JUICES,
            slots=SLOTS, statuses=STATUSES, rows=rows,
            stats=stats, selected=selected, today=today.isoformat(), upcoming=upcoming,
            view=view, archived_count=archived_count, status_counts=status_counts,
            slot_filter=slot_filter, state_filter=state_filter,
            page_number=page_number, total_pages=total_pages,
            total_filtered=total_filtered, per_page=per_page,
            limit=MAX_DAILY_ORDERS, otp_security=otp_security,
            verification_filter=verification_filter, verification_counts=verification_counts,
            public_url=url_for("daily_order_page", _external=True)
        )

    @app.get("/staff/customers")
    @staff_only
    def daily_customers_page():
        """Customer history stays available to staff but off the dispatch screen."""
        q = " ".join(request.args.get("q", "").split())[:60]
        pattern = "%" + q + "%"
        with get_db() as con:
            customers = [dict(r) for r in con.execute("""
                SELECT c.id, c.name, c.phone, c.created_at, c.last_seen_at,
                    COUNT(o.id) AS orders, COALESCE(SUM(o.portions),0) AS portions,
                    COALESCE(SUM(o.total_price),0) AS total_value,
                    MAX(o.service_date) AS last_date
                FROM daily_customers c LEFT JOIN daily_orders o
                  ON o.customer_id=c.id AND o.deleted_at IS NULL
                   AND o.status!='cancelled' AND o.order_type='actual'
                WHERE c.name LIKE ? OR c.phone LIKE ?
                GROUP BY c.id ORDER BY last_date DESC, orders DESC, c.id DESC
                LIMIT 200
            """, (pattern, pattern))]
        return render_template("daily_customers.html", customers=customers, q=q)

    @app.post("/staff/daily/menu")
    @staff_only
    def daily_update_menu():
        require_csrf()
        juice = request.form.get("juice", "")
        trial_flavour = " ".join(request.form.get("trial_flavour", "").split())
        accept_orders = request.form.get("is_open") == "yes"
        try:
            unit_price = int(request.form.get("unit_price", "0"))
            service_date = date.fromisoformat(request.form.get("service_date", ""))
        except (TypeError, ValueError):
            abort(400)
        if (juice not in JUICES or not 50 <= unit_price <= 500 or
                not now_ist().date() <= service_date <= now_ist().date()+timedelta(days=30) or
                service_date.weekday() == 6 or len(trial_flavour) > 80 or
                (service_date.weekday() == 5 and
                 (juice != "Trial Juice" or (accept_orders and not trial_flavour))) or
                (service_date.weekday() < 5 and juice == "Trial Juice")):
            abort(400)
        if juice != "Trial Juice":
            trial_flavour = ""
        stamp = now_ist().isoformat(timespec="seconds")
        with get_db() as con:
            con.execute("""INSERT INTO daily_menus(service_date,juice,trial_flavour,unit_price,is_open,updated_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(service_date) DO UPDATE SET
                juice=excluded.juice,trial_flavour=excluded.trial_flavour,
                unit_price=excluded.unit_price,
                is_open=excluded.is_open,updated_at=excluded.updated_at""", (
                    service_date.isoformat(), juice, trial_flavour, unit_price,
                    1 if accept_orders else 0, stamp))
        flash("Menu saved. Existing orders retain the original fruit and price.", "success")
        return redirect(url_for("daily_admin", date=service_date.isoformat(),
                                edit_date=service_date.isoformat()))

    @app.post("/staff/daily/order/<order_ref>/customer-verification")
    @staff_only
    def daily_customer_verification(order_ref):
        """Staff must verify phone ownership and delivery details out of band."""
        require_csrf()
        action = request.form.get("action", "")
        method = request.form.get("method", "")
        if action not in ("verify", "dispute"):
            abort(400)
        if action == "verify" and (
            method not in VERIFICATION_METHODS or request.form.get("confirmed") != "yes"
        ):
            abort(400, description="Verify through an actual phone call.")
        stamp = now_ist().isoformat(timespec="seconds")
        with get_db() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute(
                "SELECT * FROM daily_orders WHERE order_ref=? AND deleted_at IS NULL",
                (order_ref,)).fetchone()
            if not existing:
                abort(404)
            if existing["status"] == "cancelled" and action == "verify":
                abort(409, description="Cancelled orders cannot be verified for delivery.")
            if action == "verify" and existing["otp_required"] and otp_checkout_active():
                abort(409, description="SMS OTP remains required in legacy testing mode.")
            if action == "dispute":
                con.execute("""UPDATE daily_orders SET customer_verification='disputed',
                    customer_disputed_at=?,customer_verified_at=NULL,customer_verified_via=NULL,
                    risk_level='hold',risk_reason=CASE WHEN risk_reason=''
                        THEN 'Staff flagged disputed order' ELSE risk_reason END,
                    updated_at=? WHERE order_ref=?""", (stamp, stamp, order_ref))
            else:
                staff_message = (method == "staff_message")
                con.execute("""UPDATE daily_orders SET customer_verification='verified',
                    customer_verified_at=?,customer_verified_via=?,
                    customer_disputed_at=NULL,risk_level='',risk_reason='',updated_at=?,
                    order_source=CASE WHEN ? THEN 'staff_assisted' ELSE order_source END
                    WHERE order_ref=?""",
                    (stamp, method, stamp, int(staff_message), order_ref))
                # Store trust ONLY after staff actually checks the customer
                # and apartment relationship. A typed phone or prior order
                # never establishes trust on its own.
                provenance = con.execute(
                    "SELECT device_hash FROM daily_order_provenance WHERE order_ref=?",
                    (order_ref,)).fetchone()
                device_hash = provenance["device_hash"] if provenance else None
                if (isinstance(device_hash, str)
                        and re.fullmatch(r"[0-9a-f]{64}", device_hash)
                        and staff_message):
                    # An operator's browser must NOT become a trusted device
                    # for a resident whose order they entered themselves.
                    con.execute("DELETE FROM daily_customer_devices WHERE device_hash=?",
                                (device_hash,))
                    con.execute("DELETE FROM daily_verified_devices WHERE device_hash=?",
                                (device_hash,))
                elif (isinstance(device_hash, str)
                        and re.fullmatch(r"[0-9a-f]{64}", device_hash)):
                    expiry = (now_ist() + timedelta(days=STAFF_TRUST_DAYS)).isoformat(timespec="seconds")
                    con.execute("""INSERT INTO daily_verified_devices
                        (device_hash,phone,profile_hash,display_name,display_flat,verified_at,expires_at)
                        VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(device_hash,phone,profile_hash) DO UPDATE SET
                          display_name=excluded.display_name,
                          display_flat=excluded.display_flat,
                          verified_at=excluded.verified_at,expires_at=excluded.expires_at""",
                        (device_hash, existing["phone"],
                         customer_profile_hash(existing["name"],existing["building_flat"]),
                         existing["name"],existing["building_flat"],stamp,expiry))
            con.execute("""INSERT INTO daily_order_verification_audit
                (order_ref,changed_at,action,method) VALUES (?,?,?,?)""",
                (order_ref, stamp, action, method if action == "verify" else ""))
        flash(
            "Customer confirmed: eligible for dispatch." if action == "verify"
            else "Order flagged as disputed; do not prepare or deliver.", "success")
        return redirect(url_for("daily_admin", date=existing["service_date"]))

    @app.post("/staff/daily/order/<order_ref>/status")
    @staff_only
    def daily_update_status(order_ref):
        require_csrf()
        new_status = request.form.get("status", "")
        if new_status not in STATUSES:
            abort(400)
        with get_db() as con:
            existing = con.execute(
                "SELECT customer_verification FROM daily_orders WHERE order_ref=? AND deleted_at IS NULL",
                (order_ref,)).fetchone()
            if not existing:
                abort(404)
            if new_status in ("preparing", "delivered") and existing["customer_verification"] != "verified":
                abort(409, description="Independently confirm the resident and apartment before dispatch.")
            cur = con.execute(
                """UPDATE daily_orders SET status=?,updated_at=? WHERE order_ref=?
                   AND deleted_at IS NULL""",
                (new_status, now_ist().isoformat(timespec="seconds"), order_ref))
        return redirect(url_for("daily_admin", date=request.form.get("date", "")))

    @app.post("/staff/daily/order/<order_ref>/paid")
    @staff_only
    def daily_mark_paid(order_ref):
        require_csrf()
        method = request.form.get("payment_method", "")
        if method not in ("cash", "upi") or request.form.get("verified") != "yes":
            abort(400, description="Verify bank credit or cash receipt before marking paid.")
        stamp = now_ist().isoformat(timespec="seconds")
        with get_db() as con:
            cur = con.execute(
                """UPDATE daily_orders SET payment_status='paid',payment_method=?,
                   paid_at=?,updated_at=? WHERE order_ref=? AND payment_status IN ('unpaid','pending_verification')
                   AND deleted_at IS NULL AND status!='cancelled'""",
                (method, stamp, stamp, order_ref))
        if not cur.rowcount and not order_by_ref(order_ref):
            abort(404)
        return redirect(url_for("daily_admin", date=request.form.get("date", "")))

    @app.post("/staff/daily/order/<order_ref>/type")
    @staff_only
    def daily_update_order_type(order_ref):
        """Allow staff to distinguish genuine daily orders from test requests."""
        require_csrf()
        new_type = request.form.get("order_type", "")
        if new_type not in ("actual", "test"):
            abort(400, description="Choose Actual or Test.")
        stamp = now_ist().isoformat(timespec="seconds")
        with get_db() as con:
            result = con.execute(
                """UPDATE daily_orders SET order_type=?,order_type_changed_at=?,
                   updated_at=? WHERE order_ref=? AND deleted_at IS NULL""",
                (new_type, stamp, stamp, order_ref),
            )
        if not result.rowcount:
            abort(404)
        flash(f"Order {order_ref} marked {new_type.title()}.", "success")
        return redirect(url_for("daily_admin", date=request.form.get("date", "")))

    @app.post("/staff/daily/order/<order_ref>/delete")
    @staff_only
    def daily_delete_order(order_ref):
        """Soft-delete staff-classified Test orders only, never verified payments.

        A customer-reported payment is not verified bank credit and may belong
        to a test; retain its original payment status in the audit record.
        """
        require_csrf()
        if request.form.get("confirm_ref") != order_ref:
            abort(400, description="Order reference confirmation is required.")
        stamp = now_ist().isoformat(timespec="seconds")
        with get_db() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute(
                "SELECT * FROM daily_orders WHERE order_ref=?", (order_ref,)
            ).fetchone()
            if not existing:
                abort(404)
            if (existing["order_type"] != "test" or
                    existing["payment_status"] == "paid" or existing["paid_at"] or
                    existing["deleted_at"]):
                flash("Only Test orders without verified payments can be deleted. Actual and paid orders are protected.", "error")
                return redirect(url_for("daily_admin", date=request.form.get("date", "")))
            con.execute(
                """UPDATE daily_orders SET deleted_at=?,
                   deleted_reason='Staff deleted classified Test order',
                   status='cancelled',updated_at=? WHERE order_ref=?""",
                (stamp, stamp, order_ref))
        flash("Test order removed from the dashboard. An audit record is retained.", "success")
        return redirect(url_for("daily_admin", date=request.form.get("date", "")))

    @app.post("/staff/daily/archive-old")
    @staff_only
    def daily_archive_old():
        """Clear older orders from the active list, retaining paid/transaction records."""
        require_csrf()
        if request.form.get("confirm_archive") != "yes":
            abort(400, description="Explicit confirmation is required.")
        stamp = now_ist().isoformat(timespec="seconds")
        with get_db() as con:
            result = con.execute(
                """UPDATE daily_orders
                   SET archived_at=?, archived_reason='Past delivery date',
                       updated_at=?
                   WHERE service_date<? AND archived_at IS NULL AND deleted_at IS NULL""",
                (stamp, stamp, now_ist().date().isoformat()),
            )
        flash(f"{result.rowcount} past order(s) cleared from active lists. All records were retained.", "success")
        return redirect(url_for("daily_admin"))

    @app.post("/staff/daily/order/<order_ref>/restore")
    @staff_only
    def daily_restore_order(order_ref):
        require_csrf()
        stamp = now_ist().isoformat(timespec="seconds")
        with get_db() as con:
            result = con.execute(
                """UPDATE daily_orders SET archived_at=NULL,archived_reason='',
                   updated_at=? WHERE order_ref=? AND archived_at IS NOT NULL
                   AND deleted_at IS NULL""",
                (stamp, order_ref),
            )
        if not result.rowcount:
            abort(404)
        flash("Order restored to its delivery date list.", "success")
        return redirect(url_for("daily_admin", date=request.form.get("date", "")))

    @app.get("/staff/daily.csv")
    @staff_only
    def daily_export():
        selected = request.args.get("date", service_days()[0].isoformat())
        try:
            selected = date.fromisoformat(selected).isoformat()
        except ValueError:
            abort(400)
        with get_db() as con:
            rows = [dict(r) for r in con.execute(
                """SELECT * FROM daily_orders WHERE service_date=? AND deleted_at IS NULL
                   AND archived_at IS NULL AND TRIM(name)!='' AND TRIM(phone)!=''
                   ORDER BY delivery_slot,building_flat""", (selected,))]
        fields = [(k, label) for k, label in (
            ("order_ref", "Reference"), ("created_at", "Order time IST"),
            ("service_date", "Delivery date"), ("juice", "Juice"),
            ("name", "Customer"), ("phone", "Mobile"),
            ("portions", "Portions"), ("unit_price", "Unit price INR"),
            ("total_price", "Total INR"), ("delivery_slot", "Slot"),
            ("building_flat", "Building / Flat"), ("status", "Fulfillment"),
            ("payment_status", "Payment"), ("payment_method", "Payment method"),
            ("order_type", "Actual or Test"))]
        return csv_response(rows, "purefruit-daily-" + selected + ".csv", fields)
