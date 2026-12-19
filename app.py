import os
import csv
import io
import math
import smtplib
import secrets
import uuid
import json
import re
import time
import base64
import threading
from functools import wraps
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone, date
import calendar
import random
from email.message import EmailMessage
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo
from flask import Flask, render_template, request, redirect, url_for, session, flash, send_from_directory, jsonify, Response, abort
from supabase import create_client, Client
from dotenv import load_dotenv
from werkzeug.exceptions import HTTPException
from werkzeug.security import generate_password_hash, check_password_hash
from pywebpush import webpush, WebPushException
from report_pdf import build_report_pdf, build_cashflow_report_pdf, build_money_fun_facts_pdf, build_trip_report_pdf
from trip_accounting import calculate_trip_balances, suggested_settlements, trip_payables_for_user
from dashboard_finance import (
    calculate_dashboard_flow,
    calculate_safe_to_spend,
    compute_safe_to_spend,
    filter_commitments_through_date,
    filter_commitments_to_current_month,
    get_dashboard_period_start,
)
from feedback_validation import FEEDBACK_CATEGORIES, validate_feedback_form
from admin_validation import validate_admin_feedback_update, parse_admin_page
from login_performance import load_login_profile_state
from user_nicknames import generate_random_nickname

load_dotenv()

app = Flask(__name__)
MINTO_VERSION = "2.0.1"
app.secret_key = os.environ["SECRET_KEY"]


@app.before_request
def start_request_timing():
    """Capture server-side request duration without recording URLs or user data."""
    request.environ["minto_request_started_at"] = time.perf_counter()


# How long a logged-in session survives with no activity at all — separate
# from the Supabase access token's 1-hour life, which refresh_if_needed()
# renews automatically as long as this outer session is still alive.
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=365)
# Cookie hardening. Lax stops other sites from making a logged-in browser
# submit this app's POST forms (there are no CSRF tokens). Secure keeps the
# cookie off plain HTTP; set SESSION_COOKIE_SECURE=0 only for local http dev.
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", "1") != "0"



@app.before_request
def validate_unsafe_request_origin():
    """Reject cross-origin state-changing browser requests.

    The app uses SameSite=Lax session cookies, but also validates request
    origin for unsafe methods so cookie policy is not the only CSRF defense.
    """
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None

    # Server-to-server cron calls do not carry browser Origin/Referer headers.
    # This exact endpoint has its own constant-time X-Minto-Cron-Secret check,
    # so it can safely bypass browser-only origin validation.
    if request.path == "/internal/daily-expense-notifications":
        return None

    fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
    if fetch_site == "cross-site":
        return "Cross-site request blocked.", 403

    origin = request.headers.get("Origin")
    if not origin:
        # Some browsers omit Origin on form submissions; accept a same-host
        # Referer instead. If both headers are absent, only an explicit
        # same-origin Fetch Metadata header is sufficient.
        origin = request.headers.get("Referer")
        if not origin and fetch_site == "same-origin":
            return None
        if not origin:
            return "Request origin could not be verified.", 403

    try:
        parsed_origin = urlsplit(origin)
        if parsed_origin.scheme not in {"http", "https"} or not parsed_origin.netloc:
            raise ValueError("Invalid origin")
    except (TypeError, ValueError):
        return "Request origin could not be verified.", 403

    if parsed_origin.netloc.lower() != request.host.lower():
        return "Cross-origin request blocked.", 403

    return None


@app.after_request
def log_request_timing(response):
    """Log total dynamic request time and expose it for browser waterfall analysis."""
    started_at = request.environ.get("minto_request_started_at")
    if started_at is not None and request.endpoint != "static":
        elapsed_ms = (time.perf_counter() - started_at) * 1000
        endpoint = request.endpoint or "unmatched"
        app.logger.info(
            "request_stage=total method=%s endpoint=%s status=%s elapsed_ms=%.1f",
            request.method,
            endpoint,
            response.status_code,
            elapsed_ms,
        )
        response.headers["Server-Timing"] = f"app;dur={elapsed_ms:.1f}"
    return response


@app.after_request
def add_no_cache_headers(response):
    """Every page here reflects a specific logged-in session — if a browser
    (or a backgrounded/suspended mobile tab) serves a disk-cached copy of one
    without re-checking with the server, someone could see stale content
    (e.g. an old page's state) sitting behind a nav bar rendered fresh for
    whatever their *current* session actually is. Cheap to disable caching
    entirely here since this isn't a content site where caching matters.
    Static assets (favicon, etc.) are exempt — they already have their own
    ?v= cache-busting query param when they actually change."""
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


MODES = ("personal", "trip")
# Profile avatars are WebP portraits stored as static/avatars/avatar-NN.webp.
# Keep the legacy database column name for compatibility and translate existing emoji values on login.
PROFILE_AVATARS = [f"avatar-{i:02d}" for i in range(1, 11)]
LEGACY_PROFILE_EMOJI_MAP = {
    "😀": "avatar-01", "😃": "avatar-02", "😄": "avatar-03", "😁": "avatar-04",
    "😆": "avatar-05", "😅": "avatar-06", "😂": "avatar-07", "🤣": "avatar-08",
    "😊": "avatar-09", "😇": "avatar-10", "🙂": "avatar-11", "🙃": "avatar-12",
    "😉": "avatar-13", "😌": "avatar-14", "😍": "avatar-15", "🥰": "avatar-16",
    "😘": "avatar-01", "😗": "avatar-02", "😙": "avatar-03", "😚": "avatar-04",
    "😋": "avatar-05", "😛": "avatar-06", "😜": "avatar-07", "🤪": "avatar-08",
    "🤨": "avatar-09", "🧐": "avatar-10", "🤓": "avatar-11", "😎": "avatar-12",
    "🥳": "avatar-13", "🤩": "avatar-14", "🦊": "avatar-15", "🐼": "avatar-16",
    "👤": "avatar-01",
}

# In Trip mode the app shows trip pages and nothing else. This is an allow
# list rather than a block list on purpose: any page added later is hidden in
# Trip mode by default instead of leaking personal finances onto a screen
# that's being shared around a group.
TRIP_MODE_ENDPOINTS = {
    "trips", "trip_detail", "trip_home", "trip_chat", "trip_chat_api", "chat_hub", "trip_chat_unread_counts", "friends", "update_trip", "add_trip_friends", "remove_trip_friend",
    "add_trip_expense", "edit_trip_expense", "delete_trip_expense", "link_trip_expense_to_personal", "delete_trip",
    "add_trip_settlement", "add_trip_advance", "update_trip_settlement_status", "update_trip_status", "set_mode",
    "accept_trip_expense_share", "reject_trip_expense_share", "reassign_rejected_trip_share",
    "record_trip_settlement_receipt", "linked_transaction", "delete_linked_trip_expense_transaction", "download_trip_report",
    # The signed-in user's Profile and its settings are available in both
    # modes. Other Personal finance pages remain blocked while in Trip mode.
    "profile", "update_profile_name", "update_profile_emoji", "update_profile_contact_sharing",
    "update_profile_genz_mode", "update_profile_color_theme", "update_profile_theme",
    "update_daily_expense_notifications", "update_trip_chat_notifications",
    "profile_change_password", "update_browser_push_notifications",
    "update_profile_username", "send_friend_request", "respond_friend_request",
    "remove_minto_friend", "save_friend_sharing_preferences",
    # Shared information and chat destinations linked from pages shown in both modes.
    "info", "privacy_policy", "terms_conditions", "whats_new",
    "friend_wishlist_data", "direct_friend_chat", "delete_trip_advance",
    "passkey_token", "passkey_flag",
    "logout", "login", "signup", "favicon", "health", "static",
    "service_worker", "web_manifest", "realtime_token",
}


def home_url():
    """Where 'home' is depends on the mode: the entry form for Personal, the
    current trip for Trip mode."""
    if session.get("mode") == "trip":
        return url_for("trip_home")
    return url_for("entry")


def wants_json_response():
    """Whether the browser requested a JSON response for an in-place save."""
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def load_saved_mode(client, user_id):
    """The mode this user left the app in last time, so logging back in during
    a trip puts them straight back into it. Falls back to Personal if it
    can't be read (no profile row yet, or the app_mode column isn't there)."""
    try:
        rows = client.table("profiles").select("app_mode").eq("id", user_id).execute().data
        if rows and rows[0].get("app_mode") in MODES:
            return rows[0]["app_mode"]
    except Exception:
        pass
    return "personal"


def load_saved_theme(client, user_id):
    """Load the user's saved appearance preference. Falls back to light for
    older profiles that do not have a theme value yet."""
    try:
        rows = client.table("profiles").select("theme").eq("id", user_id).execute().data
        if rows and rows[0].get("theme") in ("light", "dark"):
            return rows[0]["theme"]
    except Exception:
        pass
    return "light"


def save_theme(client, user_id, theme):
    if theme not in ("light", "dark"):
        return False
    try:
        client.table("profiles").upsert({"id": user_id, "theme": theme}).execute()
        return True
    except Exception:
        return False


COLOR_THEMES = ("grove", "tide", "rosewater", "terra", "ink")


def load_saved_color_theme(client, user_id):
    """Load the user's accent palette, falling back safely for older schemas."""
    try:
        rows = client.table("profiles").select("color_theme").eq("id", user_id).execute().data
        if rows and rows[0].get("color_theme") in COLOR_THEMES:
            return rows[0]["color_theme"]
    except Exception:
        pass
    return "grove"


def save_color_theme(client, user_id, color_theme):
    if color_theme not in COLOR_THEMES:
        return False
    try:
        client.table("profiles").upsert({"id": user_id, "color_theme": color_theme}).execute()
        return True
    except Exception:
        app.logger.exception("Could not save colour palette preference")
        return False


def load_genz_mode(client, user_id):
    """Load the optional lighter, Gen Z wording preference."""
    try:
        rows = client.table("profiles").select("genz_mode").eq("id", user_id).execute().data
        return bool(rows and rows[0].get("genz_mode"))
    except Exception:
        return False


def save_genz_mode(client, user_id, enabled):
    try:
        client.table("profiles").upsert({
            "id": user_id,
            "genz_mode": bool(enabled),
        }).execute()
        return True
    except Exception:
        app.logger.exception("Could not save Minto tone preference")
        return False


def load_biometric_flag(client, user_id):
    """Whether this account turned biometric login on. Safe on databases that
    don't have the column yet."""
    try:
        rows = client.table("profiles").select("biometric_enabled").eq("id", user_id).execute().data
        return bool(rows and rows[0].get("biometric_enabled"))
    except Exception:
        return False


def load_profile_avatar(client, user_id):
    """Load the saved illustrated avatar and migrate legacy emoji values."""
    try:
        rows = (
            client.table("profiles")
            .select("profile_emoji")
            .eq("id", user_id)
            .limit(1)
            .execute()
            .data
        )
        saved = rows[0].get("profile_emoji") if rows else None
    except Exception:
        # Do not attempt a write when the profile read failed. The UI can use
        # the default for this request and retry on the next page load.
        app.logger.exception("Could not load profile avatar")
        return "avatar-01"

    if saved in PROFILE_AVATARS:
        return saved

    avatar = LEGACY_PROFILE_EMOJI_MAP.get(saved, "avatar-01")
    # Migrate a legacy emoji or missing/invalid value, but don't let a failed
    # migration break rendering of otherwise usable pages.
    try:
        client.table("profiles").upsert(
            {"id": user_id, "profile_emoji": avatar}
        ).execute()
    except Exception:
        app.logger.exception("Could not migrate profile avatar")
    return avatar


def save_profile_avatar(client, user_id, avatar):
    """Persist only a known avatar symbol; callers update the session on success."""
    if avatar not in PROFILE_AVATARS:
        return False
    try:
        client.table("profiles").upsert(
            {"id": user_id, "profile_emoji": avatar}
        ).execute()
        return True
    except Exception:
        app.logger.exception("Could not save profile avatar")
        return False


def load_credit_card_setup_completed(client, user_id):
    """Return whether this user has completed the one-time first credit-card
    payment setup. Older profiles safely fall back to False if the column has
    not been added yet."""
    try:
        rows = (
            client.table("profiles")
            .select("credit_card_setup_completed")
            .eq("id", user_id)
            .execute()
            .data
        )
        return bool(rows and rows[0].get("credit_card_setup_completed"))
    except Exception:
        return False


def save_credit_card_setup_completed(client, user_id):
    try:
        client.table("profiles").upsert({
            "id": user_id,
            "credit_card_setup_completed": True,
        }).execute()
        return True
    except Exception:
        return False


def load_display_name(client, user_id):
    """The name shown in the top bar. Empty when none is saved yet (or the
    display_name column isn't there), in which case the email name is used."""
    try:
        rows = client.table("profiles").select("display_name").eq("id", user_id).execute().data
        return (rows[0].get("display_name") or "") if rows else ""
    except Exception:
        return ""


def save_mode(client, user_id, mode):
    try:
        client.table("profiles").upsert({"id": user_id, "app_mode": mode}).execute()
    except Exception:
        # The session already holds the mode for this visit; remembering it
        # across logins is a convenience, so a failure here is not worth an error page.
        pass


@app.before_request
def keep_trip_mode_trip_only():
    # Background JSON endpoints must keep their JSON contract in Trip mode.
    # Redirecting /api/notifications to trip_home caused a 302 -> /trips chain
    # every time the notification inbox polled, making the Trips page appear
    # to continuously ping itself.
    if request.path == "/api/notifications":
        return None

    if (
        session.get("user_id")
        and session.get("mode") == "trip"
        and request.endpoint
    ):
        is_authorized_admin_route = (
            request.endpoint.startswith("admin_")
            and _is_admin_user_id(session.get("user_id"))
        )
        if request.endpoint not in TRIP_MODE_ENDPOINTS and not is_authorized_admin_route:
            return redirect(url_for("trip_home"))


@app.context_processor
def inject_template_globals():
    """asset_version busts the browser's favicon/logo cache when the image
    changes. app_mode tells every page (mainly the nav) whether the user is
    in Personal or Trip mode."""
    mode = session.get("mode", "personal") if session.get("user_id") else "personal"
    # The anon key is public by design (it ships to every browser); passkey
    # sign-in and enrolment run in the browser and need it.
    name = (session.get("display_name") or "").strip()
    if not name:
        name = (session.get("email") or "").split("@")[0]

    context_started = time.perf_counter()
    avatar_started = time.perf_counter()
    profile_avatar = "avatar-01"
    if session.get("user_id"):
        profile_avatar = session.get("profile_avatar")
        if profile_avatar not in PROFILE_AVATARS:
            profile_avatar = load_profile_avatar(get_user_client(), session["user_id"])
            session["profile_avatar"] = profile_avatar
    avatar_elapsed_ms = (time.perf_counter() - avatar_started) * 1000

    admin_started = time.perf_counter()
    is_chat_screen = request.endpoint in {"chat_hub", "direct_friend_chat", "trip_chat"}
    is_admin_user = (
        _template_is_admin_user_id(session.get("user_id"))
        if session.get("user_id") and not is_chat_screen else False
    )
    admin_elapsed_ms = (time.perf_counter() - admin_started) * 1000
    if session.get("user_id"):
        app.logger.info(
            "request_stage=template_context endpoint=%s avatar_ms=%.1f admin_role_ms=%.1f elapsed_ms=%.1f",
            request.endpoint or "unmatched",
            avatar_elapsed_ms,
            admin_elapsed_ms,
            (time.perf_counter() - context_started) * 1000,
        )

    # Load all of this user's account names for duplicate detection. This is
    # intentionally limited to account-related screens and uses the complete
    # account set (not the active/filtered options shown by an individual form).
    duplicate_account_names = set()
    account_label = lambda source: (source.get("name") or "") if isinstance(source, dict) else ""
    account_related_path = (
        request.path in {
            "/", "/pay-cc-bill", "/profile/finance-audit", "/withdraw-cash",
            "/bank-transfer", "/fixed-expenses", "/sources", "/transactions",
            "/dashboard", "/reports",
        }
        or request.path.startswith("/trips/")
    )
    if session.get("user_id") and account_related_path:
        try:
            account_rows = (
                get_user_client()
                .table("user_sources")
                .select("name,account_identifier,account_identifier_position")
                .eq("user_id", session["user_id"])
                .execute()
                .data or []
            )
            account_name_counts = defaultdict(int)
            for account_row in account_rows:
                normalized_name = (account_row.get("name") or "").strip().casefold()
                if normalized_name:
                    account_name_counts[normalized_name] += 1
            duplicate_account_names = {
                name for name, count in account_name_counts.items() if count > 1
            }

            def account_label(source):
                if not isinstance(source, dict):
                    return ""
                name = (source.get("name") or "").strip()
                normalized_name = name.casefold()
                identifier = str(source.get("account_identifier") or "").strip()
                if normalized_name not in duplicate_account_names or len(identifier) != 4 or not identifier.isdigit():
                    return name
                masked_identifier = (
                    identifier + "••••"
                    if source.get("account_identifier_position") == "first"
                    else "••••" + identifier
                )
                return f"{name} · {masked_identifier}"
        except Exception:
            # Account labels must never prevent the underlying page from loading.
            app.logger.exception("Could not load duplicate account identifiers")

    return {
        "wrapped_default_month": (datetime.now(APP_TZ).date().replace(day=1) - timedelta(days=1)).strftime("%Y-%m"),
        "asset_version": "6",
        "minto_version": MINTO_VERSION,
        "app_mode": mode,
        "user_theme": session.get("theme", "light") if session.get("user_id") else "light",
        "color_theme": session.get("color_theme", "grove") if session.get("user_id") else "grove",
        "genz_mode": bool(session.get("genz_mode", False)) if session.get("user_id") else False,
        "nav_name": name,
        "is_admin_user": is_admin_user,
        "profile_avatar": profile_avatar,
        "duplicate_account_names": duplicate_account_names,
        "account_label": account_label,
        "supabase_url": SUPABASE_URL,
        "supabase_anon_key": SUPABASE_ANON_KEY,
    }


SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_ANON_KEY = os.environ["SUPABASE_ANON_KEY"]

# Optional server-side Supabase key, used only by the monthly-report cron.
# Never expose this key to the browser.
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
MONTHLY_REPORT_CRON_SECRET = os.environ.get("MONTHLY_REPORT_CRON_SECRET", "")
DAILY_EXPENSE_CRON_SECRET = os.environ.get("DAILY_EXPENSE_CRON_SECRET", MONTHLY_REPORT_CRON_SECRET)
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
VAPID_CLAIMS = {"sub": os.environ.get("VAPID_SUBJECT", "mailto:support@minto.app")}

# SMTP is environment-driven so Minto is not tied to one mail provider.
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", SMTP_USERNAME)

# Credit-card dashboard warning thresholds: plain numbers, not a black box.
CC_SPEND_SHARE_WARNING = float(os.environ.get("CC_SPEND_SHARE_WARNING", "50"))
CC_UTILIZATION_WARNING = float(os.environ.get("CC_UTILIZATION_WARNING", "70"))

# Reports and "this month" follow Indian time, not UTC, so a job that runs just
# after midnight IST on the 1st still reports the month that just ended.
APP_TZ = ZoneInfo("Asia/Kolkata")
MAX_AMOUNT = 100_000_000  # one hundred million rupees: a sanity ceiling

# How often login_required re-checks with Supabase's Auth service that the
# session's user still actually exists. An access token stays valid (passes
# signature checks) until its own expiry no matter what happens to the
# underlying auth.users row — deleting the user doesn't revoke tokens already
# issued to them — so without this check, a browser that was logged in before
# a user gets deleted (e.g. from the Supabase dashboard) would keep working
# for up to an hour with no way to detect it short of an insert failing.
# Lower to 0 to check on every single request instead (safer, adds one extra
# Auth API round trip per page load).
USER_VERIFY_INTERVAL_SECONDS = 300

# Soft-deactivation is checked once per short session window instead of on
# every request. Auth token verification remains independently time-limited.
ACCOUNT_STATUS_CHECK_INTERVAL_SECONDS = 60

# The navigation badge is presentation-only; admin_required still checks the
# role directly before granting access to protected admin pages.
TEMPLATE_ADMIN_ROLE_CACHE_SECONDS = 300

# The categories every user starts with, for the expense/investment
# sub-category chips on the Add Entry form. Kept short and generic on
# purpose — anyone can add their own on top via /categories/add, stored per
# user in user_categories, and "Other" is always pinned last regardless of
# how many custom ones someone has added.
FIXED_EXPENSE_CATEGORIES = [
    "food", "travel", "bills", "shopping", "health",
    "insurance", "entertainment", "groceries", "rent",
]
FIXED_INVESTMENT_CATEGORIES = [
    "mutual_fund", "stocks", "sip", "fixed_deposit", "recurring_deposit",
    "gold", "ppf_nps", "crypto",
]

TRIP_EXPENSE_CATEGORIES = [
    ("food", "🍛 Food"),
    ("fuel", "⛽ Fuel"),
    ("stay", "🏨 Stay"),
    ("toll", "🛣️ Toll"),
    ("parking", "🅿️ Parking"),
    ("tickets", "🎟️ Tickets"),
    ("transport", "🚕 Transport"),
    ("shopping", "🛍️ Shopping"),
    ("entertainment", "🎉 Entertainment"),
    ("vehicle", "🔧 Vehicle"),
    ("medical", "💊 Medical"),
    ("other", "📦 Other"),
]
TRIP_EXPENSE_CATEGORY_KEYS = {key for key, _ in TRIP_EXPENSE_CATEGORIES}



def get_categories(client, user_id, kind, fixed_list):
    """The chip list for one category kind ('expense' or 'investment'):
    the fixed defaults everyone gets, plus this user's own custom ones from
    user_categories, with 'other' always pinned last as a catch-all."""
    custom = (
        client.table("user_categories")
        .select("name")
        .eq("user_id", user_id)
        .eq("kind", kind)
        .order("name")
        .execute()
        .data
    )
    custom_names = [c["name"] for c in custom]
    return fixed_list + custom_names + ["other"]


def get_entry_categories(client, user_id):
    """Load both entry-form category lists with one Supabase request."""
    rows = (
        client.table("user_categories")
        .select("kind, name")
        .eq("user_id", user_id)
        .in_("kind", ["expense", "investment"])
        .order("name")
        .execute()
        .data
    ) or []
    custom = {"expense": [], "investment": []}
    for row in rows:
        kind = row.get("kind")
        if kind in custom:
            custom[kind].append(row["name"])
    return (
        FIXED_EXPENSE_CATEGORIES + custom["expense"] + ["other"],
        FIXED_INVESTMENT_CATEGORIES + custom["investment"] + ["other"],
    )


def parse_money(raw, *, allow_zero=False, default=None):
    """A finite rupee amount rounded to paise, or None if it isn't usable.
    Rejects blanks (unless a default is given), text, nan/inf, negatives,
    zero (unless allow_zero) and absurdly large numbers."""
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(str(raw).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0 or value > MAX_AMOUNT:
        return None
    if value == 0 and not allow_zero:
        return None
    return round(value, 2)


def parse_iso_date(raw):
    """Parse Minto dates from ISO (YYYY-MM-DD) or UI (DD-MON-YYYY) input."""
    if raw is None:
        return None
    value = str(raw).strip()
    if not value:
        return None

    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        pass

    parts = value.upper().split("-")
    if len(parts) != 3 or len(parts[0]) not in (1, 2) or len(parts[1]) != 3 or len(parts[2]) != 4:
        return None

    months = {
        "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4,
        "MAY": 5, "JUN": 6, "JUL": 7, "AUG": 8,
        "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
    }
    month = months.get(parts[1])
    if month is None:
        return None

    try:
        return date(int(parts[2]), month, int(parts[0]))
    except (TypeError, ValueError):
        return None


def insert_entry_and_transaction(client, user_id, entry_text, txn_fields, idempotency_key=None):
    """Insert an entry/transaction pair atomically, with a legacy fallback before migration."""
    try:
        result = client.rpc("create_minto_personal_transaction", {
            "p_user_id": user_id,
            "p_entry_text": entry_text,
            "p_transaction": {
                "currency": "INR",
                **txn_fields,
            },
            "p_idempotency_key": idempotency_key,
        }).execute().data
    except Exception as exc:
        error_message = str(exc).lower()
        missing_rpc = (
            getattr(exc, "code", None) == "PGRST202"
            or (
                "create_minto_personal_transaction" in error_message
                and ("schema cache" in error_message or "could not find the function" in error_message)
            )
        )
        if not missing_rpc:
            raise

        # Keep saves working if the app deploy reaches production before the
        # one-time SQL migration has been applied. This path can be removed
        # after the RPC is installed and verified.
        app.logger.warning("Atomic transaction RPC missing; using the legacy save path")
        entry_payload = {
            "user_id": user_id,
            "entry_text": entry_text,
            "mode": "manual",
        }
        if idempotency_key:
            entry_payload["idempotency_key"] = idempotency_key
        try:
            entry_row = client.table("entries").insert(entry_payload).execute()
            entry_id = entry_row.data[0]["id"]
        except Exception:
            if idempotency_key:
                existing = (
                    client.table("entries")
                    .select("id")
                    .eq("user_id", user_id)
                    .eq("idempotency_key", idempotency_key)
                    .limit(1)
                    .execute()
                    .data
                )
                if existing:
                    return existing[0]["id"]
            raise
        try:
            client.table("transactions").insert({
                "id": entry_id,
                "user_id": user_id,
                "currency": "INR",
                **txn_fields,
            }).execute()
        except Exception:
            try:
                client.table("entries").delete().eq("id", entry_id).eq("user_id", user_id).execute()
            except Exception:
                pass
            raise
        return entry_id

    if isinstance(result, int):
        return result
    if isinstance(result, list) and result:
        result = result[0]
    if isinstance(result, dict) and len(result) == 1:
        result = next(iter(result.values()))
    if isinstance(result, int):
        return result
    raise RuntimeError("Transaction save did not return an entry id.")


def source_ids_for(client):
    """Ids of this user's accounts (RLS already limits the query to them)."""
    rows = client.table("user_sources").select("id").execute().data
    return {r["id"] for r in rows}


ENTRY_DIRECTIONS = ("in", "out")
ENTRY_CATEGORIES = ("expense", "income", "investment", "lending", "transfer")


def get_client() -> Client:
    """A plain (unauthenticated) client — used for signup/login itself."""
    return create_client(SUPABASE_URL, SUPABASE_ANON_KEY)


def get_service_client():
    """Server-only Supabase client for protected Net Worth metadata.
    This key is never sent to the browser. Net Worth password hashes are
    deliberately kept outside user-readable RLS."""
    if not SUPABASE_SERVICE_ROLE_KEY:
        return None
    return create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)



def _is_admin_user_id(user_id):
    if not user_id:
        return False
    service = get_service_client()
    if service is None:
        return False
    try:
        return bool(service.table("admin_roles").select("user_id").eq("user_id", str(user_id)).limit(1).execute().data)
    except Exception as exc:
        app.logger.warning("Administrator role lookup failed (%s)", type(exc).__name__)
        return False


def _template_is_admin_user_id(user_id):
    """Cache the navigation-only admin badge; protected routes still recheck."""
    if not user_id:
        return False
    now = time.time()
    try:
        checked_at = float(session.get("template_admin_checked_at") or 0)
    except (TypeError, ValueError):
        checked_at = 0.0
    same_user = session.get("template_admin_user_id") == str(user_id)
    has_cached_role = "template_admin_role" in session
    if (
        same_user
        and has_cached_role
        and 0 <= now - checked_at < TEMPLATE_ADMIN_ROLE_CACHE_SECONDS
    ):
        return bool(session.get("template_admin_role"))

    is_admin = _is_admin_user_id(user_id)
    session["template_admin_user_id"] = str(user_id)
    session["template_admin_role"] = is_admin
    session["template_admin_checked_at"] = now
    return is_admin


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("info"))
        if get_service_client() is None:
            abort(503)
        if not _is_admin_user_id(session.get("user_id")):
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def net_worth_is_unlocked():
    expires_at = session.get("net_worth_unlock_expires")
    try:
        if expires_at and time.time() < float(expires_at):
            return True
    except (TypeError, ValueError):
        pass
    session.pop("net_worth_unlocked", None)
    session.pop("net_worth_unlock_expires", None)
    return False


def unlock_net_worth_session():
    session["net_worth_unlocked"] = True
    session["net_worth_unlock_expires"] = time.time() + 15 * 60


def lock_net_worth_session():
    session.pop("net_worth_unlocked", None)
    session.pop("net_worth_unlock_expires", None)


def net_worth_password_hash_exists():
    service = get_service_client()
    if service is None:
        return False
    try:
        rows = service.table("net_worth_security").select("user_id").eq(
            "user_id", session["user_id"]
        ).limit(1).execute().data
        return bool(rows)
    except Exception:
        app.logger.exception("Could not check Net Worth password configuration")
        return False


def get_net_worth_snapshots(limit=12):
    service = get_service_client()
    if service is None:
        return []
    try:
        return (
            service.table("net_worth_snapshots")
            .select("*")
            .eq("user_id", session["user_id"])
            .order("snapshot_date", desc=True)
            .limit(limit)
            .execute()
            .data
        )
    except Exception:
        app.logger.exception("Could not load Net Worth snapshots")
        return []


def get_latest_personal_data_archive(data_type):
    service = get_service_client()
    if service is None:
        return None, False
    try:
        rows = (
            service.table("personal_data_soft_delete_archives")
            .select("id,deleted_at,row_counts")
            .eq("user_id", session["user_id"])
            .eq("data_type", data_type)
            .is_("restored_at", "null")
            .order("deleted_at", desc=True)
            .limit(1)
            .execute()
            .data
            or []
        )
        return (rows[0] if rows else None), True
    except Exception:
        app.logger.exception("Could not load the personal data recovery archive")
        return None, False


def get_net_worth_manual_items():
    service = get_service_client()
    if service is None:
        return []
    try:
        return (
            service.table("net_worth_items")
            .select("*")
            .eq("user_id", session["user_id"])
            .eq("active", True)
            .order("item_type")
            .order("category")
            .order("name")
            .execute()
            .data
        )
    except Exception:
        app.logger.exception("Could not load Net Worth items")
        return []


def compute_net_worth_manual_totals(items):
    assets = sum(
        float(i.get("amount") or 0) for i in items
        if i.get("item_type") == "asset"
    )
    liabilities = sum(
        float(i.get("amount") or 0) for i in items
        if i.get("item_type") == "liability"
    )
    return assets, liabilities


def get_card_cycle_dates(statement_day, today=None):
    """Return the current billing-cycle boundaries and next bill dates.
    Statement day is the day the statement is generated. The active cycle is
    the day after the last statement through today."""
    if not statement_day:
        return None
    today = today or datetime.now(APP_TZ).date()
    statement_day = int(statement_day)

    def stmt_date(year, month):
        return date(
            year,
            month,
            min(statement_day, calendar.monthrange(year, month)[1]),
        )

    current_stmt = stmt_date(today.year, today.month)
    if today >= current_stmt:
        last_stmt = current_stmt
        if today.month == 12:
            next_stmt = stmt_date(today.year + 1, 1)
        else:
            next_stmt = stmt_date(today.year, today.month + 1)
    else:
        if today.month == 1:
            last_stmt = stmt_date(today.year - 1, 12)
        else:
            last_stmt = stmt_date(today.year, today.month - 1)
        next_stmt = current_stmt

    return {
        "last_statement_date": last_stmt,
        "next_statement_date": next_stmt,
        "cycle_start": last_stmt + timedelta(days=1),
    }


def get_active_cc_loans(client, user_id):
    """Active credit-card loan/EMI rows keyed by card/source id."""
    try:
        rows = (
            client.table("credit_card_loans")
            .select("*")
            .eq("user_id", user_id)
            .eq("active", True)
            .order("created_at", desc=True)
            .execute()
            .data
        )
    except Exception:
        app.logger.exception("Could not load credit-card loans")
        return {}

    loans = {}
    for row in rows:
        source_id = row.get("source_id")
        if source_id is not None and int(source_id) not in loans:
            loans[int(source_id)] = row
    return loans


def get_credit_card_forecasts(credit_cards, all_txns, today=None, cc_loans=None):
    """Calculate each card's expected next statement from transactions in the
    active billing cycle. Existing opening/current outstanding is never treated
    as the next bill; only new cycle activity is forecast."""
    today = today or datetime.now(APP_TZ).date()
    by_card = defaultdict(list)
    for txn in all_txns:
        sid = txn.get("source_id")
        if sid is not None:
            by_card[sid].append(txn)

    cc_loans = cc_loans or {}
    forecasts = []
    for card in credit_cards:
        item = dict(card)
        info = get_card_cycle_dates(card.get("statement_day"), today)
        loan = cc_loans.get(int(card["id"]))
        item["cc_loan"] = loan
        item["loan_outstanding"] = float(loan.get("outstanding_amount") or 0) if loan else 0.0
        item["loan_emi"] = min(
            float(loan.get("monthly_emi") or 0),
            item["loan_outstanding"],
        ) if loan else 0.0
        item["cycle_configured"] = bool(
            card.get("billing_cycle_enabled") and card.get("statement_day")
        )
        item["expected_bill"] = item["loan_emi"]
        item["expected_bill_date"] = None
        item["due_date"] = None

        if info and item["cycle_configured"]:
            expected = item["loan_emi"]
            for txn in by_card.get(card["id"], []):
                txn_date = parse_iso_date(txn.get("transaction_date"))
                if not txn_date or txn_date < info["cycle_start"] or txn_date > today:
                    continue
                if txn.get("is_previous_card_bill"):
                    continue
                if txn.get("affects_source_balance") is False:
                    continue
                if txn.get("category") == "transfer":
                    continue
                amount = float(txn.get("amount") or 0)
                if txn.get("direction") == "out":
                    expected += amount
                elif txn.get("direction") == "in":
                    expected -= amount
            item["expected_bill"] = max(round(expected, 2), 0.0)
            item["expected_bill_date"] = info["next_statement_date"]
            due_days = int(card.get("payment_due_days") or 0)
            item["due_date"] = info["next_statement_date"] + timedelta(days=due_days)
            item["cycle_start"] = info["cycle_start"]
            item["last_statement_date"] = info["last_statement_date"]

        forecasts.append(item)

    return forecasts


def get_upcoming_commitments(client, user_id, credit_card_forecasts, horizon_days=31, fixed_items_by_month=None):
    """Return currently expected payments due within the next horizon."""
    today = datetime.now(APP_TZ).date()
    cutoff = today + timedelta(days=horizon_days)
    commitments = []
    fixed_items_by_month = fixed_items_by_month or {}

    for card in credit_card_forecasts:
        due = card.get("due_date")
        amount = float(card.get("expected_bill") or 0)
        if due and amount > 0 and today <= due <= cutoff:
            commitments.append({
                "kind": "credit_card",
                "name": f"{card['name']} card bill",
                "amount": amount,
                "due_date": due,
            })

    # Load every calendar month intersecting the planning horizon. A fixed
    # two-month list misses commitments when a 31-day horizon crosses into a
    # third month (for example, January 31 through March 3).
    month_anchor = today.replace(day=1)
    last_month = cutoff.replace(day=1)
    month_anchors = []
    while month_anchor <= last_month:
        month_anchors.append(month_anchor)
        month_anchor = (month_anchor.replace(day=28) + timedelta(days=4)).replace(day=1)

    for month_anchor in month_anchors:
        month_key = (month_anchor.year, month_anchor.month)
        fixed = fixed_items_by_month.get(month_key)
        if fixed is None:
            try:
                fixed = get_fixed_expenses_for_month(
                    client, user_id, month_anchor.year, month_anchor.month
                )
            except Exception:
                fixed = []
        for item in fixed:
            due = item.get("due_date")
            if isinstance(due, datetime):
                due = due.date()
            if not due or item.get("paid") or due > cutoff:
                continue
            commitments.append({
                "kind": "investment" if item.get("kind") == "investment" else "fixed",
                "name": item["name"],
                "amount": float(item["amount"] or 0),
                "due_date": due,
            })

    commitments.sort(key=lambda x: (x["due_date"], x["name"]))
    return commitments


class SessionRefreshUnavailable(Exception):
    """A temporary Auth API failure; preserve the user's existing session."""


class SessionExpired(Exception):
    """The saved Supabase session is no longer usable; ask the user to sign in."""


# Supabase refresh tokens rotate on every successful refresh. Keep a short-lived,
# process-local map of token aliases so concurrent requests carrying the same
# signed Flask cookie can reuse the newest token pair instead of refreshing the
# same parent token twice. This coordinator assumes one Gunicorn worker per
# Railway instance; see the deployment note in the repository.
_AUTH_REFRESH_CACHE = {}
_AUTH_REFRESH_CACHE_LOCK = threading.Lock()
_AUTH_REFRESH_CACHE_TTL_SECONDS = 12 * 60 * 60
_AUTH_REFRESH_CACHE_MAX_ALIASES = 4096


def _refresh_token_fingerprint(token):
    import hashlib
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _get_auth_refresh_state(refresh_token):
    fingerprint = _refresh_token_fingerprint(refresh_token)
    now = time.time()
    with _AUTH_REFRESH_CACHE_LOCK:
        # Remove aliases belonging to sessions that have not been used recently.
        for alias, state in list(_AUTH_REFRESH_CACHE.items()):
            if now - state["last_used"] > _AUTH_REFRESH_CACHE_TTL_SECONDS:
                _AUTH_REFRESH_CACHE.pop(alias, None)

        state = _AUTH_REFRESH_CACHE.get(fingerprint)
        if state is None:
            state = {
                "lock": threading.Lock(),
                "access_token": session.get("access_token"),
                "refresh_token": refresh_token,
                "expires_at": session.get("expires_at"),
                "last_used": now,
            }
            _AUTH_REFRESH_CACHE[fingerprint] = state
        else:
            state["last_used"] = now
        return fingerprint, state


def _remember_auth_refresh_state(fingerprint, state):
    now = time.time()
    state["last_used"] = now
    with _AUTH_REFRESH_CACHE_LOCK:
        # Keep both the consumed token and the newly issued token as aliases
        # to the same state. Requests already in flight may still carry either.
        _AUTH_REFRESH_CACHE[fingerprint] = state
        _AUTH_REFRESH_CACHE[_refresh_token_fingerprint(state["refresh_token"])] = state
        if len(_AUTH_REFRESH_CACHE) > _AUTH_REFRESH_CACHE_MAX_ALIASES:
            for alias, cached_state in list(_AUTH_REFRESH_CACHE.items()):
                if now - cached_state["last_used"] > _AUTH_REFRESH_CACHE_TTL_SECONDS:
                    _AUTH_REFRESH_CACHE.pop(alias, None)
            while len(_AUTH_REFRESH_CACHE) > _AUTH_REFRESH_CACHE_MAX_ALIASES:
                _AUTH_REFRESH_CACHE.pop(next(iter(_AUTH_REFRESH_CACHE)))


def refresh_if_needed(client):
    """Refresh once per browser session inside this app process.

    Supabase rotates refresh tokens. Requests arriving with an older cookie
    after another request has already refreshed it reuse the newest pair from
    the coordinator cache. A transient refresh failure never clears a session;
    a definitively rejected token still requires a new login.
    """
    refresh_token = session.get("refresh_token")
    expires_at = session.get("expires_at")
    if not refresh_token or expires_at is None:
        if session.get("user_id"):
            app.logger.info("Supabase session is incomplete; requiring sign-in")
            session.clear()
            raise SessionExpired
        return

    fingerprint, state = _get_auth_refresh_state(refresh_token)
    with state["lock"]:
        # A parallel request may already have rotated this cookie's token.
        latest_expires_at = state.get("expires_at")
        latest_refresh_token = state.get("refresh_token")
        latest_access_token = state.get("access_token")
        if latest_refresh_token and latest_refresh_token != refresh_token:
            session["refresh_token"] = latest_refresh_token
            session["access_token"] = latest_access_token
            session["expires_at"] = latest_expires_at
            refresh_token = latest_refresh_token
            expires_at = latest_expires_at
            fingerprint = _refresh_token_fingerprint(refresh_token)
        else:
            # Seed the coordinator from the browser cookie on first use.
            state["access_token"] = session.get("access_token")
            state["refresh_token"] = refresh_token
            state["expires_at"] = expires_at

        if datetime.now(timezone.utc).timestamp() < float(expires_at) - 60:
            state["last_used"] = time.time()
            return

        try:
            result = client.auth.refresh_session(refresh_token)
            session["access_token"] = result.session.access_token
            session["refresh_token"] = result.session.refresh_token
            session["expires_at"] = result.session.expires_at
            state["access_token"] = result.session.access_token
            state["refresh_token"] = result.session.refresh_token
            state["expires_at"] = result.session.expires_at
            _remember_auth_refresh_state(fingerprint, state)
        except Exception as exc:
            message = str(exc).lower()
            terminal_auth_errors = (
                "invalid refresh token",
                "refresh token not found",
                "refresh token expired",
                "refresh token revoked",
                "already used",
            )
            if any(marker in message for marker in terminal_auth_errors):
                app.logger.info(
                    "Supabase refresh token is no longer valid; requiring sign-in (%s)",
                    type(exc).__name__,
                )
                session.clear()
                raise SessionExpired from exc

            app.logger.warning(
                "Supabase token refresh temporarily failed (%s)", type(exc).__name__
            )
            raise SessionRefreshUnavailable from exc

def get_user_client() -> Client:
    """A client carrying the logged-in user's access token, so Supabase's
    row-level-security policies scope every query to that user automatically.
    Refreshes the token first if it's close to expiring (see refresh_if_needed)."""
    client = get_client()
    refresh_if_needed(client)
    token = session.get("access_token")
    if token:
        client.postgrest.auth(token)
    return client


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    if isinstance(e, SessionExpired):
        session.clear()
        flash("Your session has expired. Please log in again.")
        return redirect(url_for("login"))

    if isinstance(e, SessionRefreshUnavailable):
        return (
            "Minto is temporarily reconnecting to your account. Your session is still active. Please retry in a moment.",
            503,
            {"Retry-After": "5"},
        )

    # Ordinary web errors (unknown address, wrong method) used to fall through
    # to `raise e` below and turn into "Internal Server Error". Visitors who
    # aren't logged in get the public info page instead; everyone else gets
    # the normal error page.
    if isinstance(e, HTTPException):
        if (
            not session.get("user_id")
            and e.code in (404, 405)
            and not request.path.startswith("/static/")
        ):
            return redirect(url_for("info"))
        if request.path.startswith("/static/") or (e.code or 500) >= 500 or e.code in (301, 302, 303, 307, 308):
            return e
        # Logged-in users get a page that looks like the rest of Minto
        # instead of the bare browser-default error text.
        return render_template("error.html", code=e.code, title=e.name), e.code

    message = str(e).lower()
    session_is_dead = (
        # Access/refresh token itself is bad or expired.
        ("jwt" in message and ("expired" in message or "invalid" in message))
        # The logged-in user's auth.users row is gone (e.g. deleted from the
        # Supabase dashboard) but their browser still holds an old, technically
        # unexpired access token — inserts then fail with a foreign key
        # violation like 'is not present in table "users"', which isn't a JWT
        # error but means exactly the same thing: this session is no longer valid.
        or ("foreign key" in message and "users" in message)
    )
    if session_is_dead:
        session.clear()
        flash("Your session is no longer valid. Please log in again.")
        return redirect(url_for("login"))
    raise e


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("info"))

        guard_started = time.perf_counter()
        account_status_ms = 0.0
        account_status_cache_hit = False
        account_status_now = time.time()
        try:
            status_checked_at = float(session.get("account_status_checked_at") or 0)
        except (TypeError, ValueError):
            status_checked_at = 0.0

        account_status_cache_hit = (
            session.get("account_status_checked_user_id") == session["user_id"]
            and 0 <= account_status_now - status_checked_at
            < ACCOUNT_STATUS_CHECK_INTERVAL_SECONDS
        )
        if not account_status_cache_hit:
            status_started = time.perf_counter()
            try:
                status_client = get_user_client()
                status_rows = status_client.table("profiles").select("is_deleted").eq("id", session["user_id"]).limit(1).execute().data or []
                if status_rows and status_rows[0].get("is_deleted") is True:
                    session.clear()
                    flash("This account has been deactivated. Please contact support if you believe this is a mistake.")
                    return redirect(url_for("login"))
                session["account_status_checked_at"] = account_status_now
                session["account_status_checked_user_id"] = session["user_id"]
            except SessionExpired:
                # A dead refresh token must not be swallowed by this
                # best-effort account-status check; the global handler sends
                # the user to sign in instead of allowing a later KeyError/500.
                raise
            except Exception as status_exc:
                # This guard already allows the request when the status read
                # is unavailable. Cache that attempt briefly to avoid making
                # every save wait on the same failing profile lookup.
                session["account_status_checked_at"] = account_status_now
                session["account_status_checked_user_id"] = session["user_id"]
                app.logger.warning("Account status check failed (%s)", type(status_exc).__name__)
            finally:
                account_status_ms = (time.perf_counter() - status_started) * 1000
        profile_started = time.perf_counter()
        if session.get("theme") not in ("light", "dark"):
            session["theme"] = load_saved_theme(get_user_client(), session["user_id"])
        if session.get("color_theme") not in COLOR_THEMES:
            session["color_theme"] = load_saved_color_theme(get_user_client(), session["user_id"])
        if "genz_mode" not in session:
            session["genz_mode"] = load_genz_mode(get_user_client(), session["user_id"])
        profile_elapsed_ms = (time.perf_counter() - profile_started) * 1000

        now = datetime.now(timezone.utc).timestamp()
        last_verified = session.get("verified_at", 0)
        auth_verify_ms = 0.0
        if now - last_verified > USER_VERIFY_INTERVAL_SECONDS:
            client = get_user_client()  # also refreshes the access token if it's stale
            verify_started = time.perf_counter()
            try:
                # Asks Supabase's Auth service directly whether this user
                # still exists, rather than trusting the JWT's own claim to
                # still be valid — this is the actual source of truth that
                # a deleted user can no longer pass.
                client.auth.get_user(session["access_token"])
                auth_verify_ms = (time.perf_counter() - verify_started) * 1000
                session["verified_at"] = now
            except Exception as exc:
                auth_verify_ms = (time.perf_counter() - verify_started) * 1000
                app.logger.warning(
                    "request_stage=auth_verify outcome=failure endpoint=%s elapsed_ms=%.1f error_type=%s",
                    request.endpoint or "unmatched",
                    auth_verify_ms,
                    type(exc).__name__,
                )
                session.clear()
                flash("Your account is no longer valid. Please log in again.")
                return redirect(url_for("login"))

        app.logger.info(
            "request_stage=auth_guard endpoint=%s account_status_ms=%.1f account_status_cache_hit=%s profile_preferences_ms=%.1f auth_verify_ms=%.1f elapsed_ms=%.1f",
            request.endpoint or "unmatched",
            account_status_ms,
            account_status_cache_hit,
            profile_elapsed_ms,
            auth_verify_ms,
            (time.perf_counter() - guard_started) * 1000,
        )
        return view(*args, **kwargs)
    return wrapped


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "GET" and session.get("user_id"):
        return redirect(home_url())

    if request.method == "POST":
        email = request.form["email"].strip()
        password = request.form["password"]
        client = get_client()
        try:
            result = client.auth.sign_up({"email": email, "password": password})
        except Exception as e:
            flash(f"Signup failed: {e}")
            return render_template("signup.html")

        if result.user is None:
            flash("Signup failed - check the email/password and try again.")
            return render_template("signup.html")

        user_id = result.user.id
        if result.session:
            client.postgrest.auth(result.session.access_token)
        try:
            client.table("profiles").upsert({
                "id": user_id,
                "display_name": generate_random_nickname(),
            }).execute()
        except Exception:
            pass  # profile row may already exist, or email confirmation is pending

        # Show the onboarding/info page after this user's first successful login.
        session["show_info"] = True
        flash("Account created. Check your email if confirmation is required, then log in.")
        return redirect(url_for("login"))

    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    # Never show the login form to someone who's already authenticated —
    # without this, a stale/cached copy of this page could sit alongside a
    # nav bar that still (correctly) shows "Log out", making it look like
    # the two are out of sync.
    if request.method == "GET" and session.get("user_id"):
        return redirect(home_url())

    if request.method == "POST":
        login_started = time.perf_counter()
        email = request.form["email"].strip()
        password = request.form["password"]
        client = get_client()
        auth_started = time.perf_counter()
        try:
            result = client.auth.sign_in_with_password({"email": email, "password": password})
        except Exception as e:
            app.logger.warning(
                "login_stage=auth outcome=failure elapsed_ms=%.1f error_type=%s",
                (time.perf_counter() - auth_started) * 1000,
                type(e).__name__,
            )
            flash(f"Login failed: {e}")
            return render_template("login.html")

        app.logger.info(
            "login_stage=auth outcome=success elapsed_ms=%.1f",
            (time.perf_counter() - auth_started) * 1000,
        )

        # Start from a clean session so no account-specific values (including
        # the previous user's avatar) can survive an account switch.
        session.clear()
        session.permanent = True  # survive browser restarts, not just the tab
        session["user_id"] = result.user.id
        session["email"] = result.user.email
        session["access_token"] = result.session.access_token
        session["refresh_token"] = result.session.refresh_token
        session["expires_at"] = result.session.expires_at

        # Fetch login preferences in one request instead of five sequential
        # PostgREST round trips. Older schemas fall back to the existing
        # per-setting loaders, preserving compatibility during migrations.
        profile_started = time.perf_counter()
        user_client = get_user_client()
        profile_state = load_login_profile_state(user_client, result.user.id)
        if profile_state is None:
            session["mode"] = load_saved_mode(user_client, result.user.id)
            session["theme"] = load_saved_theme(user_client, result.user.id)
            session["genz_mode"] = load_genz_mode(user_client, result.user.id)
            session["display_name"] = load_display_name(user_client, result.user.id)
            session["biometric_enabled"] = load_biometric_flag(user_client, result.user.id)
            profile_source = "legacy_fallback"
        else:
            saved_mode = profile_state.get("app_mode")
            session["mode"] = saved_mode if saved_mode in MODES else "personal"
            saved_theme = profile_state.get("theme")
            session["theme"] = saved_theme if saved_theme in ("light", "dark") else "light"
            session["genz_mode"] = bool(profile_state.get("genz_mode", False))
            session["display_name"] = profile_state.get("display_name") or ""
            session["biometric_enabled"] = bool(profile_state.get("biometric_enabled", False))
            profile_source = "combined_query"

        # Give older accounts a nickname once, but never replace a name the
        # user has already chosen in their profile.
        if not (session.get("display_name") or "").strip():
            nickname = generate_random_nickname()
            try:
                user_client.table("profiles").upsert({
                    "id": result.user.id,
                    "display_name": nickname,
                }).execute()
                session["display_name"] = nickname
            except Exception as nickname_error:
                app.logger.warning("Default nickname could not be saved (%s)", type(nickname_error).__name__)

        # Always fetch the avatar for the authenticated user at login.
        # Do not reuse a value left in a session from another account.
        avatar_started = time.perf_counter()
        session["profile_avatar"] = load_profile_avatar(user_client, result.user.id)
        app.logger.info(
            "login_stage=profile_preferences source=%s elapsed_ms=%.1f",
            profile_source,
            (time.perf_counter() - profile_started) * 1000,
        )
        app.logger.info(
            "login_stage=profile_avatar outcome=loaded elapsed_ms=%.1f",
            (time.perf_counter() - avatar_started) * 1000,
        )

        # New users see Minto's short introduction once before entering the app.
        if session.pop("show_info", False):
            app.logger.info(
                "login_stage=complete outcome=success elapsed_ms=%.1f",
                (time.perf_counter() - login_started) * 1000,
            )
            return redirect(url_for("info"))

        app.logger.info(
            "login_stage=complete outcome=success elapsed_ms=%.1f",
            (time.perf_counter() - login_started) * 1000,
        )
        return redirect(home_url())

    return render_template("login.html")


def _jwt_exp(token):
    """The expiry baked into an access token (unix seconds)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:
        return int(time.time()) + 3300


@app.route("/auth/passkey-login", methods=["POST"])
def passkey_login():
    """Finishes a Face ID / fingerprint sign-in. The browser runs the passkey
    ceremony with Supabase Auth, then hands us the session it got back. We
    don't trust it blindly: Supabase is asked whether the token is genuine
    before a Flask session is created for that user."""
    data = request.get_json(silent=True) or {}
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    if not access_token or not refresh_token:
        return jsonify(error="Missing session."), 400

    try:
        user = get_client().auth.get_user(access_token).user
    except Exception:
        return jsonify(error="Could not verify that sign-in."), 401
    if not user:
        return jsonify(error="Could not verify that sign-in."), 401

    session.clear()
    session.permanent = True
    session["user_id"] = user.id
    session["email"] = user.email
    session["access_token"] = access_token
    session["refresh_token"] = refresh_token
    session["expires_at"] = _jwt_exp(access_token)
    session["verified_at"] = time.time()
    user_client = get_user_client()
    # Passkey login follows the same fresh-avatar path as password login.
    session["profile_avatar"] = load_profile_avatar(user_client, user.id)
    session["mode"] = load_saved_mode(user_client, user.id)
    session["theme"] = load_saved_theme(user_client, user.id)
    session["display_name"] = load_display_name(user_client, user.id)
    if not (session.get("display_name") or "").strip():
        nickname = generate_random_nickname()
        try:
            user_client.table("profiles").upsert({
                "id": user.id,
                "display_name": nickname,
            }).execute()
            session["display_name"] = nickname
        except Exception as nickname_error:
            app.logger.warning("Passkey default nickname could not be saved (%s)", type(nickname_error).__name__)
    session["biometric_enabled"] = load_biometric_flag(user_client, user.id)
    return jsonify(ok=True, redirect=home_url())


@app.route("/auth/passkey-flag", methods=["POST"])
@login_required
def passkey_flag():
    """Remembers whether biometric login is on for this account so the page
    can show the right option immediately. The passkeys themselves live in
    Supabase Auth; the browser lists and removes them (the Python client has
    no passkey API) and then reports the result here."""
    enabled = bool((request.get_json(silent=True) or {}).get("enabled"))
    try:
        get_user_client().table("profiles").upsert(
            {"id": session["user_id"], "biometric_enabled": enabled}
        ).execute()
    except Exception:
        return jsonify(ok=False), 200  # column not added yet: the page still works
    session["biometric_enabled"] = enabled
    return jsonify(ok=True)


@app.route("/auth/passkey-token", methods=["POST"])
@login_required
def passkey_token():
    """Hands the logged-in user's fresh tokens to the page so it can enrol a
    passkey. The session is refreshed first and the new tokens saved, so the
    page's copy never needs to refresh (which would rotate the refresh token
    and knock this Flask session out)."""
    # login_required already called get_user_client(), which runs the
    # coordinated refresh path. Do not rotate the same refresh token again here.
    get_user_client()
    return jsonify(
        access_token=session["access_token"],
        refresh_token=session["refresh_token"],
    )


def _format_member_since(created):
    if not created:
        return None
    if hasattr(created, "strftime"):
        return created.strftime("%d-%b-%Y").upper()
    return str(created)[:10]


def load_friend_center(client, query=""):
    """Load public friend data through RPCs that never return account UUIDs."""
    empty = {"friends": [], "incoming_requests": [], "outgoing_requests": [], "friend_search": []}
    try:
        empty["friends"] = client.rpc("list_minto_friends").execute().data or []
        for person in empty["friends"]:
            avatar = person.get("profile_emoji")
            if avatar in LEGACY_PROFILE_EMOJI_MAP:
                avatar = LEGACY_PROFILE_EMOJI_MAP[avatar]
            person["profile_avatar"] = avatar if avatar in PROFILE_AVATARS else "avatar-01"
        try:
            contacts = client.rpc("list_minto_friend_contacts").execute().data or []
            contact_by_username = {item.get("username"): item for item in contacts}
            for person in empty["friends"]:
                contact = contact_by_username.get(person.get("username"), {})
                person["phone"] = contact.get("phone")
                person["email"] = contact.get("email")
        except Exception:
            app.logger.exception("Could not load opted-in friend contact details")
        try:
            preferences = client.rpc("list_minto_friend_sharing_preferences").execute().data or []
            preference_by_username = {item.get("username"): item for item in preferences}
            for person in empty["friends"]:
                preference = preference_by_username.get(person.get("username"), {})
                person["share_email"] = bool(preference.get("share_email", False))
                person["share_phone"] = bool(preference.get("share_phone", False))
                person["share_wishlist"] = bool(preference.get("share_wishlist", False))
                person["shared_wishlist_available"] = bool(preference.get("shared_wishlist_available", False))
        except Exception:
            app.logger.exception("Could not load per-friend sharing preferences")
            for person in empty["friends"]:
                person.setdefault("share_email", False)
                person.setdefault("share_phone", False)
                person.setdefault("share_wishlist", False)
                person.setdefault("shared_wishlist_available", False)
        empty["incoming_requests"] = client.rpc(
            "list_minto_friend_requests", {"p_direction": "incoming"}
        ).execute().data or []
        empty["outgoing_requests"] = client.rpc(
            "list_minto_friend_requests", {"p_direction": "outgoing"}
        ).execute().data or []
        for person in empty["incoming_requests"] + empty["outgoing_requests"]:
            avatar = person.get("profile_emoji")
            if avatar in LEGACY_PROFILE_EMOJI_MAP:
                avatar = LEGACY_PROFILE_EMOJI_MAP[avatar]
            person["profile_avatar"] = avatar if avatar in PROFILE_AVATARS else "avatar-01"
        for person in empty["friend_search"]:
            avatar = person.get("profile_emoji")
            if avatar in LEGACY_PROFILE_EMOJI_MAP:
                avatar = LEGACY_PROFILE_EMOJI_MAP[avatar]
            person["profile_avatar"] = avatar if avatar in PROFILE_AVATARS else "avatar-01"
        normalized = (query or "").strip().lower()
        if len(normalized) >= 2:
            empty["friend_search"] = client.rpc(
                "search_minto_users", {"p_query": normalized}
            ).execute().data or []
    except Exception:
        # An unapplied migration should not make Profile or Personal Mode fail.
        app.logger.exception("Could not load the Minto Friends section")
    return empty


@app.route("/friends/sharing", methods=["POST"])
@login_required
def save_friend_sharing_preferences():
    username = (request.form.get("username") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{3,24}", username):
        flash("Choose a valid friend.")
        return redirect(url_for("friends"))
    preferences = {
        "p_username": username,
        "p_share_email": request.form.get("share_email") == "on",
        "p_share_phone": request.form.get("share_phone") == "on",
        "p_share_wishlist": request.form.get("share_wishlist") == "on",
    }
    try:
        get_user_client().rpc("set_minto_friend_sharing_preferences", preferences).execute()
        flash("Sharing preferences saved for @" + username + ".")
    except Exception:
        app.logger.exception("Could not save friend sharing preferences")
        flash("Couldn't save sharing preferences. Check that the latest friend-sharing SQL migration has been applied.")
    return redirect(url_for("friends"))


@app.route("/friends/<username>/wishlist/data")
@login_required
def friend_wishlist_data(username):
    """Return only wishlist rows the owner has explicitly shared with this friend."""
    username = (username or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{3,24}", username):
        abort(404)
    try:
        result = get_user_client().rpc(
            "get_minto_friend_shared_wishlist", {"p_username": username}
        ).execute().data or []
        return jsonify({"items": result})
    except Exception:
        app.logger.exception("Could not load a friend's shared wishlist modal")
        return jsonify({"error": "Couldn't load this wishlist. It may not be shared with you."}), 503


@app.route("/friends/<username>/wishlist")
@login_required
def view_friend_wishlist(username):
    username = (username or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{3,24}", username):
        abort(404)
    try:
        result = get_user_client().rpc(
            "get_minto_friend_shared_wishlist", {"p_username": username}
        ).execute().data or []
    except Exception:
        app.logger.exception("Could not load a friend's shared wishlist")
        flash("Couldn't load this wishlist. It may not be shared with you.")
        return redirect(url_for("friends"))
    if not result:
        flash("This friend hasn't shared their wishlist with you.")
        return redirect(url_for("friends"))
    return render_template("friend_wishlist.html", friend_name=result[0].get("display_name") or username,
                           friend_username=username, wishlist=result)


@app.route("/friends")
@login_required
def friends():
    client = get_user_client()
    try:
        rows = client.table("profiles").select("username").eq("id", session["user_id"]).limit(1).execute().data
        username = rows[0].get("username") if rows else ""
    except Exception:
        username = ""
    query = (request.args.get("friend_q") or "").strip()
    return render_template(
        "friends.html",
        username=username or "",
        profile_avatars=PROFILE_AVATARS,
        friend_query=query,
        **load_friend_center(client, query),
    )


FEEDBACK_PAGE_SIZE = 10


def _fetch_feedback_history(client, user_id, page):
    """Fetch only the signed-in user's private feedback, newest first."""
    offset = (page - 1) * FEEDBACK_PAGE_SIZE
    result = (
        client.table("user_feedback")
        .select("id,category,rating,message,status,created_at", count="exact")
        .eq("user_id", user_id)
        .order("created_at", desc=True)
        .range(offset, offset + FEEDBACK_PAGE_SIZE - 1)
        .execute()
    )
    rows = result.data or []
    total = result.count or 0
    total_pages = max(1, (total + FEEDBACK_PAGE_SIZE - 1) // FEEDBACK_PAGE_SIZE)
    return rows, total_pages


@app.route("/feedback", methods=["GET", "POST"])
@login_required
def feedback():
    client = get_user_client()
    user_id = session["user_id"]
    page_raw = request.args.get("page", "1")
    try:
        page = max(1, min(int(page_raw), 1000000))
    except (TypeError, ValueError):
        page = 1

    form_values = {"category": "", "rating": "", "rating_value": None, "message": ""}
    errors = {}
    feedback_error = None
    submitted = request.args.get("submitted") == "1"
    response_status = 200

    if request.method == "POST":
        form_values, errors = validate_feedback_form(request.form)
        if not errors:
            payload = {
                "user_id": user_id,
                "category": form_values["category"],
                "rating": form_values["rating_value"],
                "message": form_values["message"],
            }
            try:
                result = (
                    client.table("user_feedback")
                    .insert(payload)
                    .select("id")
                    .execute()
                )
                if not result.data:
                    raise RuntimeError("Feedback insert returned no confirmation row")
            except Exception as exc:
                # Never log the private message or expose database details.
                app.logger.warning(
                    "Feedback submission failed for user %s (%s)",
                    user_id,
                    type(exc).__name__,
                )
                feedback_error = (
                    "We couldn't submit your feedback right now. "
                    "Your message is still here. Please try again."
                )
                response_status = 503
            else:
                return redirect(url_for("feedback", submitted="1"))
        else:
            response_status = 400

    history_error = None
    try:
        feedback_rows, total_pages = _fetch_feedback_history(client, user_id, page)
    except Exception as exc:
        # Keep private content out of logs and do not expose provider errors.
        app.logger.warning(
            "Feedback history load failed for user %s (%s)",
            user_id,
            type(exc).__name__,
        )
        feedback_rows, total_pages = [], 1
        history_error = "Your feedback history couldn't be loaded. Please try again later."

    return render_template(
        "feedback.html",
        categories=FEEDBACK_CATEGORIES,
        form_values=form_values,
        errors=errors,
        feedback_rows=feedback_rows,
        history_error=history_error,
        feedback_error=feedback_error,
        submitted=submitted,
        page=page,
        total_pages=total_pages,
        has_previous=page > 1,
        has_next=page < total_pages,
    ), response_status


@app.route("/wishlist", methods=["GET", "POST"])
@login_required
def wishlist():
    client = get_user_client()
    user_id = session["user_id"]
    error = None
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        target = parse_money(request.form.get("target_amount") or "")
        saved = parse_money(request.form.get("saved_amount") or "0")
        target_date = (request.form.get("target_date") or "").strip() or None
        priority = request.form.get("priority") or "medium"
        notes = (request.form.get("notes") or "").strip() or None
        if not name or len(name) > 120:
            error = "Enter an item name up to 120 characters."
        elif target is None or target <= 0 or saved is None or saved < 0:
            error = "Enter valid target and saved amounts."
        elif priority not in ("low", "medium", "high"):
            error = "Choose a valid priority."
        elif target_date and parse_iso_date(target_date) is None:
            error = "Choose a valid target date."
        else:
            try:
                client.table("wishlists").insert({"user_id": user_id, "name": name, "target_amount": target, "saved_amount": min(saved, target), "target_date": target_date, "priority": priority, "notes": notes, "status": "active"}).execute()
                flash("Wishlist item added.", "success")
                return redirect(url_for("wishlist"))
            except Exception:
                app.logger.exception("Could not create wishlist item")
                error = "Could not save item. Run the wishlist SQL migration in Supabase and try again."
    try:
        items = client.table("wishlists").select("*").eq("user_id", user_id).order("created_at", desc=False).execute().data or []
    except Exception:
        app.logger.exception("Could not load wishlist")
        items = []
        error = error or "Wishlist is not available yet. Run the wishlist SQL migration in Supabase."
    active = [item for item in items if item.get("status") == "active"]
    total_target = sum(float(item.get("target_amount") or 0) for item in active)
    total_saved = sum(float(item.get("saved_amount") or 0) for item in active)
    return render_template("wishlist.html", items=items, total_target=total_target, total_saved=total_saved, error=error)


@app.route("/wishlist/<int:item_id>/update", methods=["POST"])
@login_required
def update_wishlist_item(item_id):
    client = get_user_client()
    user_id = session["user_id"]
    action = request.form.get("action") or "save"
    try:
        owned = client.table("wishlists").select("id").eq("id", item_id).eq("user_id", user_id).limit(1).execute().data or []
        if not owned:
            flash("Wishlist item not found.", "error")
            return redirect(url_for("wishlist"))
        query = client.table("wishlists").update({"updated_at": datetime.now(timezone.utc).isoformat()})
        if action == "delete":
            client.table("wishlists").delete().eq("id", item_id).eq("user_id", user_id).execute()
            flash("Wishlist item deleted.", "success")
        elif action in ("active", "paused", "purchased"):
            client.table("wishlists").update({"status": action, "updated_at": datetime.now(timezone.utc).isoformat()}).eq("id", item_id).eq("user_id", user_id).execute()
            flash("Wishlist status updated.", "success")
        elif action == "edit":
            name = (request.form.get("name") or "").strip()
            target = parse_money(request.form.get("target_amount") or "")
            saved = parse_money(request.form.get("saved_amount") or "")
            target_date = (request.form.get("target_date") or "").strip() or None
            priority = request.form.get("priority") or "medium"
            notes = (request.form.get("notes") or "").strip() or None
            if not name or len(name) > 120:
                flash("Enter an item name up to 120 characters.", "error")
            elif target is None or target <= 0 or saved is None or saved < 0:
                flash("Enter valid target and saved amounts.", "error")
            elif priority not in ("low", "medium", "high"):
                flash("Choose a valid priority.", "error")
            elif target_date and parse_iso_date(target_date) is None:
                flash("Choose a valid target date.", "error")
            else:
                client.table("wishlists").update({
                    "name": name,
                    "target_amount": target,
                    "saved_amount": min(saved, target),
                    "target_date": target_date,
                    "priority": priority,
                    "notes": notes,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }).eq("id", item_id).eq("user_id", user_id).execute()
                flash("Wishlist item updated.", "success")
        else:
            target = parse_money(request.form.get("target_amount") or "")
            saved = parse_money(request.form.get("saved_amount") or "")
            if target is None or target <= 0 or saved is None or saved < 0:
                flash("Enter valid target and saved amounts.", "error")
            else:
                client.table("wishlists").update({"target_amount": target, "saved_amount": min(saved, target), "updated_at": datetime.now(timezone.utc).isoformat()}).eq("id", item_id).eq("user_id", user_id).execute()
                flash("Wishlist progress updated.", "success")
    except Exception:
        app.logger.exception("Could not update wishlist item")
        flash("Could not update this item. Please try again.", "error")
    return redirect(url_for("wishlist"))


@app.route("/profile/change-password", methods=["POST"])
@login_required
def profile_change_password():
    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")
    email = (session.get("email") or "").strip()

    if not email or not current_password:
        flash("Enter your current password to continue.", "error")
        return redirect(url_for("profile"))
    if len(new_password) < 8:
        flash("Your new password must be at least 8 characters long.", "error")
        return redirect(url_for("profile"))
    if new_password != confirm_password:
        flash("The new passwords do not match.", "error")
        return redirect(url_for("profile"))
    if new_password == current_password:
        flash("Choose a password different from your current password.", "error")
        return redirect(url_for("profile"))

    try:
        # Keep verification and password update on the same Supabase Auth client.
        # get_user_client() authenticates PostgREST requests only; it does not
        # attach the user's access token to the Auth client used by update_user().
        auth_client = get_client()
        auth_client.auth.sign_in_with_password({
            "email": email,
            "password": current_password,
        })
        auth_client.auth.update_user({"password": new_password})
        flash("Password updated successfully.", "success")
    except Exception as exc:
        # Do not expose provider details or credentials to the user, but record
        # the exception type in logs so auth/configuration failures are diagnosable.
        app.logger.warning(
            "Password change failed for authenticated user; error_type=%s",
            type(exc).__name__,
            exc_info=True,
        )
        flash("Password could not be changed. Check your current password and try again.", "error")
    return redirect(url_for("profile"))


@app.route("/profile/reset-password", methods=["POST"])
@login_required
def profile_reset_password():
    flash("Email-based password reset requires SMTP to be configured. Use the direct password change form instead.", "error")
    return redirect(url_for("profile"))


@app.route("/profile")
@login_required
def profile():
    def log_profile_stage(stage, started_at):
        app.logger.info(
            "profile_stage=%s elapsed_ms=%.1f",
            stage,
            (time.perf_counter() - started_at) * 1000,
        )

    stage_started = time.perf_counter()
    client = get_user_client()
    log_profile_stage("client_setup", stage_started)
    user_id = session["user_id"]
    email = session.get("email") or ""
    access_token = session.get("access_token")  # threads can't read the session

    def count(table):
        count_started = time.perf_counter()
        try:
            query = client.table(table).select("id", count="exact")
            if table != "trips":
                query = query.eq("user_id", user_id)
            return query.limit(1).execute().count
        except Exception:
            return None
        finally:
            log_profile_stage(f"count_{table}", count_started)

    def saved_name():
        profile_started = time.perf_counter()
        try:
            # "*" returns whichever columns exist, so one missing column
            # (say theme) can never hide the others (like the display name).
            rows = client.table("profiles").select("*").eq("id", user_id).execute().data
            return rows[0] if rows else {}
        except Exception:
            return None
        finally:
            log_profile_stage("profile_data_query", profile_started)

    def member_since():
        auth_started = time.perf_counter()
        try:
            return client.auth.get_user(access_token).user.created_at
        except Exception:
            return None
        finally:
            log_profile_stage("member_since_auth_lookup", auth_started)

    parallel_started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=5) as pool:
        accounts_f = pool.submit(count, "user_sources")
        transactions_f = pool.submit(count, "transactions")
        trips_f = pool.submit(count, "trips")
        name_f = pool.submit(saved_name)
        since_f = pool.submit(member_since)
        accounts = accounts_f.result()
        transactions = transactions_f.result()
        trips = trips_f.result()
        profile_data = name_f.result() or {}
        since = since_f.result()
    log_profile_stage("parallel_profile_loads_wall_time", parallel_started)

    name = profile_data.get("display_name") or ""
    color_theme = profile_data.get("color_theme") if profile_data.get("color_theme") in COLOR_THEMES else session.get("color_theme", "grove")
    session["color_theme"] = color_theme
    theme = profile_data.get("theme") if profile_data.get("theme") in ("light", "dark") else session.get("theme", "light")
    profile_avatar = profile_data.get("profile_emoji") if profile_data.get("profile_emoji") in PROFILE_AVATARS else load_profile_avatar(client, user_id)
    biometric_enabled = bool(profile_data.get("biometric_enabled"))
    genz_mode = bool(profile_data.get("genz_mode"))
    accounts_started = time.perf_counter()
    try:
        expense_accounts = (
            client.table("user_sources")
            .select("id,name,source_type,account_identifier,account_identifier_position,upi_id")
            .eq("active", True)
            .order("name")
            .execute()
            .data
        )
    except Exception:
        expense_accounts = []
    log_profile_stage("expense_accounts_query", accounts_started)
    session["display_name"] = name  # keeps the top bar in step
    session["profile_avatar"] = profile_avatar
    session["theme"] = theme
    session["biometric_enabled"] = biometric_enabled
    display_name = name or (email.split("@")[0] if email else "Minto user")
    render_started = time.perf_counter()
    response = render_template(
        "profile.html",
        display_name=display_name,
        has_custom_name=bool(name),
        email=email,
        member_since=_format_member_since(since),
        accounts=accounts,
        transactions=transactions,
        trips=trips,
        theme=theme,
        profile_avatar=profile_avatar,
        profile_avatars=PROFILE_AVATARS,
        biometric_enabled=biometric_enabled,
        monthly_salary=profile_data.get("monthly_salary") or "",
        salary_day=profile_data.get("salary_day") or "",
        reminder_days_before=profile_data.get("reminder_days_before") or 5,
        genz_mode=genz_mode,
        username=profile_data.get("username") or "",
        expense_accounts=expense_accounts,
        default_expense_source_id=profile_data.get("default_expense_source_id"),
        contact_phone=profile_data.get("phone") or "",
        share_phone=bool(profile_data.get("share_phone_with_friends")),
        upi_id=profile_data.get("upi_id") or "",
        share_upi=bool(profile_data.get("share_upi_with_trip_members")),
        share_email=bool(profile_data.get("share_email_with_friends")),
        daily_expense_notifications_enabled=bool(profile_data.get("daily_expense_notifications_enabled")),
        trip_chat_notifications_enabled=profile_data.get("trip_chat_notifications_enabled") is not False,
        browser_push_enabled=bool(profile_data.get("daily_expense_notifications_enabled")) and profile_data.get("trip_chat_notifications_enabled") is not False,
        vapid_public_key=VAPID_PUBLIC_KEY,
    )
    log_profile_stage("template_render", render_started)
    return response


@app.route("/profile/trip-chat-notifications", methods=["POST"])
@login_required
def update_trip_chat_notifications():
    payload = request.get_json(silent=True) or {}
    enabled = payload.get("enabled") is True
    client = get_user_client()
    user_id = session["user_id"]
    if enabled:
        if not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY:
            return jsonify(ok=False, error="Push notifications are not configured on the server yet."), 503
        subscription = payload.get("subscription")
        keys = (subscription or {}).get("keys") or {}
        endpoint = (subscription or {}).get("endpoint")
        p256dh, auth = keys.get("p256dh"), keys.get("auth")
        if not all(isinstance(v, str) and v for v in (endpoint, p256dh, auth)):
            return jsonify(ok=False, error="Allow notifications on this device and try again."), 400
        parsed = urlsplit(endpoint)
        host = (parsed.hostname or "").lower()
        allowed = host == "fcm.googleapis.com" or host == "updates.push.services.mozilla.com" or host.endswith(".push.services.mozilla.com") or host.endswith(".push.apple.com")
        if parsed.scheme != "https" or not allowed or parsed.username or parsed.password or parsed.port not in (None, 443):
            return jsonify(ok=False, error="This browser's push service endpoint is not supported."), 400
        try:
            client.table("profiles").upsert({"id": user_id, "trip_chat_notifications_enabled": True}).execute()
            client.table("trip_chat_push_subscriptions").upsert({"user_id": user_id, "endpoint": endpoint, "p256dh": p256dh, "auth": auth, "updated_at": datetime.now(timezone.utc).isoformat()}, on_conflict="endpoint").execute()
        except Exception:
            app.logger.exception("Could not enable trip chat notifications for user %s", user_id)
            return jsonify(ok=False, error="Could not save Trip Chat notification settings. Apply the trip chat notification SQL migration and retry."), 503
    else:
        try:
            client.table("profiles").upsert({"id": user_id, "trip_chat_notifications_enabled": False}).execute()
            client.table("trip_chat_push_subscriptions").delete().eq("user_id", user_id).execute()
        except Exception:
            app.logger.exception("Could not disable trip chat notifications for user %s", user_id)
            return jsonify(ok=False, error="Could not update Trip Chat notification settings."), 503
    return jsonify(ok=True, enabled=enabled)


@app.route("/profile/browser-push", methods=["POST"])
@login_required
def update_browser_push_notifications():
    """Master switch for all Minto browser push alerts on this account/device."""
    payload = request.get_json(silent=True) or {}
    enabled = payload.get("enabled") is True
    client = get_user_client()
    user_id = str(session["user_id"])

    if enabled:
        if not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY:
            return jsonify(ok=False, error="Push notifications are not configured on the server yet."), 503
        subscription = payload.get("subscription")
        keys = (subscription or {}).get("keys") or {}
        endpoint = (subscription or {}).get("endpoint")
        p256dh, auth = keys.get("p256dh"), keys.get("auth")
        if not all(isinstance(value, str) and value for value in (endpoint, p256dh, auth)):
            return jsonify(ok=False, error="Allow notifications on this device and try again."), 400
        parsed = urlsplit(endpoint)
        host = (parsed.hostname or "").lower()
        allowed = (
            host == "fcm.googleapis.com"
            or host == "updates.push.services.mozilla.com"
            or host.endswith(".push.services.mozilla.com")
            or host.endswith(".push.apple.com")
        )
        if parsed.scheme != "https" or not allowed or parsed.username or parsed.password or parsed.port not in (None, 443):
            return jsonify(ok=False, error="This browser's push endpoint is not supported."), 400
        try:
            timezone_name = str(payload.get("timezone") or "Asia/Kolkata")
            ZoneInfo(timezone_name)
            now = datetime.now(timezone.utc).isoformat()
            client.table("profiles").upsert({
                "id": user_id,
                "daily_expense_notifications_enabled": True,
                "daily_expense_timezone": timezone_name,
                "trip_chat_notifications_enabled": True,
            }).execute()
            subscription_row = {
                "user_id": user_id, "endpoint": endpoint, "p256dh": p256dh,
                "auth": auth, "updated_at": now,
            }
            client.table("daily_expense_push_subscriptions").upsert(
                subscription_row, on_conflict="endpoint"
            ).execute()
            client.table("trip_chat_push_subscriptions").upsert(
                subscription_row, on_conflict="endpoint"
            ).execute()
        except (TypeError, ValueError, KeyError):
            return jsonify(ok=False, error="Choose a valid device time zone."), 400
        except Exception:
            app.logger.exception("Could not enable all browser notifications for user %s", user_id)
            # Best-effort rollback keeps a partially completed opt-in from
            # silently enabling only one notification category.
            try:
                client.table("profiles").upsert({
                    "id": user_id,
                    "daily_expense_notifications_enabled": False,
                    "trip_chat_notifications_enabled": False,
                }).execute()
                client.table("daily_expense_push_subscriptions").delete().eq("user_id", user_id).execute()
                client.table("trip_chat_push_subscriptions").delete().eq("user_id", user_id).execute()
            except Exception:
                app.logger.exception("Browser notification opt-in rollback failed for user %s", user_id)
            return jsonify(ok=False, error="Could not save browser notification settings. Confirm both push migrations are installed and retry."), 503
        return jsonify(ok=True, enabled=True)

    endpoint = ((payload.get("endpoint") or "").strip())
    if not endpoint:
        return jsonify(ok=False, error="This browser has no registered push subscription to disable."), 400
    try:
        # Remove only this browser's endpoint. Other phones/browsers on the
        # same account keep their subscriptions and account-level delivery.
        client.table("daily_expense_push_subscriptions").delete().eq(
            "user_id", user_id
        ).eq("endpoint", endpoint).execute()
        client.table("trip_chat_push_subscriptions").delete().eq(
            "user_id", user_id
        ).eq("endpoint", endpoint).execute()
        daily_remaining = client.table("daily_expense_push_subscriptions").select(
            "id"
        ).eq("user_id", user_id).limit(1).execute().data or []
        chat_remaining = client.table("trip_chat_push_subscriptions").select(
            "id"
        ).eq("user_id", user_id).limit(1).execute().data or []
        client.table("profiles").upsert({
            "id": user_id,
            "daily_expense_notifications_enabled": bool(daily_remaining),
            "trip_chat_notifications_enabled": bool(chat_remaining),
        }).execute()
    except Exception:
        app.logger.exception("Could not disable browser notifications for user %s", user_id)
        return jsonify(ok=False, error="Could not update browser notification settings."), 503
    return jsonify(ok=True, enabled=False)


@app.route("/profile/daily-expense-notifications", methods=["POST"])
@login_required
def update_daily_expense_notifications():
    """Enable/disable daily expense push notifications for this account/device."""
    payload = request.get_json(silent=True) or {}
    enabled = payload.get("enabled") is True
    client = get_user_client()
    user_id = session["user_id"]

    if enabled:
        if not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY:
            return jsonify(ok=False, error="Daily notifications are not configured yet."), 503
        if not isinstance(payload.get("subscription"), dict):
            return jsonify(ok=False, error="Allow notifications on this device and try again."), 400
        subscription = payload["subscription"]
        endpoint = subscription.get("endpoint")
        keys = subscription.get("keys") or {}
        p256dh, auth = keys.get("p256dh"), keys.get("auth")
        if not all(isinstance(v, str) and v for v in (endpoint, p256dh, auth)):
            return jsonify(ok=False, error="The browser returned an invalid notification subscription."), 400
        # Push endpoints are user-supplied URLs. Restrict them to known public
        # browser push services so an authenticated request cannot turn the
        # delivery worker into an arbitrary URL fetcher.
        parsed_endpoint = urlsplit(endpoint)
        push_host = (parsed_endpoint.hostname or "").lower()
        allowed_push_host = (
            push_host == "fcm.googleapis.com"
            or push_host == "updates.push.services.mozilla.com"
            or push_host.endswith(".push.services.mozilla.com")
            or push_host.endswith(".push.apple.com")
        )
        if (
            parsed_endpoint.scheme != "https"
            or not allowed_push_host
            or parsed_endpoint.username
            or parsed_endpoint.password
            or parsed_endpoint.port not in (None, 443)
        ):
            return jsonify(ok=False, error="This browser's push service endpoint is not supported."), 400
        try:
            timezone_name = str(payload.get("timezone") or "Asia/Kolkata")
            ZoneInfo(timezone_name)
        except (TypeError, ValueError):
            return jsonify(ok=False, error="Choose a valid device time zone."), 400
        try:
            client.table("profiles").upsert({
                "id": user_id,
                "daily_expense_notifications_enabled": True,
                "daily_expense_timezone": timezone_name,
            }).execute()
            client.table("daily_expense_push_subscriptions").upsert({
                "user_id": user_id,
                "endpoint": endpoint,
                "p256dh": p256dh,
                "auth": auth,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }, on_conflict="endpoint").execute()
        except Exception:
            app.logger.exception("Could not enable daily expense notifications for user %s", user_id)
            return jsonify(ok=False, error="Could not save notification settings. Run the notification SQL migration and try again."), 503
        return jsonify(ok=True, enabled=True)

    try:
        client.table("profiles").upsert({
            "id": user_id,
            "daily_expense_notifications_enabled": False,
        }).execute()
        client.table("daily_expense_push_subscriptions").delete().eq("user_id", user_id).execute()
    except Exception:
        app.logger.exception("Could not disable daily expense notifications for user %s", user_id)
        return jsonify(ok=False, error="Could not update notification settings. Please try again."), 503
    return jsonify(ok=True, enabled=False)


@app.route("/profile/daily-expense-notifications/test", methods=["POST"])
@login_required
def send_daily_expense_notification_test():
    """Send a one-time remote push to the current user's registered devices."""
    if not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY:
        return jsonify(ok=False, error="Push notifications are not configured on the server."), 503

    user_id = session["user_id"]
    admin = _admin_client()
    try:
        profiles = admin.table("profiles").select(
            "daily_expense_notifications_enabled"
        ).eq("id", user_id).limit(1).execute().data or []
        if not profiles or not profiles[0].get("daily_expense_notifications_enabled"):
            return jsonify(ok=False, error="Enable daily expense notifications before sending a test."), 400

        subscriptions = admin.table("daily_expense_push_subscriptions").select(
            "id,endpoint,p256dh,auth"
        ).eq("user_id", user_id).execute().data or []
        if not subscriptions:
            return jsonify(ok=False, error="No push subscription is registered. Turn notifications off and on to register this device."), 404

        payload = json.dumps({
            "title": "Minto · Test notification",
            "body": "Your device received a remote push from Minto. Daily notifications are ready to be tested.",
            "url": "/profile",
            "tag": "minto-daily-expense-test",
        })
        delivered = 0
        expired = 0
        errors = []

        for subscription in subscriptions:
            try:
                webpush(
                    subscription_info={
                        "endpoint": subscription["endpoint"],
                        "keys": {"p256dh": subscription["p256dh"], "auth": subscription["auth"]},
                    },
                    data=payload,
                    vapid_private_key=VAPID_PRIVATE_KEY,
                    vapid_claims=dict(VAPID_CLAIMS),
                    ttl=300,
                )
                delivered += 1
            except WebPushException as push_error:
                status = getattr(getattr(push_error, "response", None), "status_code", None)
                if status in (404, 410):
                    admin.table("daily_expense_push_subscriptions").delete().eq(
                        "id", subscription["id"]
                    ).execute()
                    expired += 1
                else:
                    errors.append(status or type(push_error).__name__)
                    app.logger.warning(
                        "Test daily expense push failed for user %s with status %s",
                        user_id, status or "unknown",
                    )
            except Exception as push_error:
                errors.append(type(push_error).__name__)
                app.logger.warning(
                    "Test daily expense push failed for user %s (%s)",
                    user_id, type(push_error).__name__,
                )

        if delivered:
            return jsonify(ok=True, sent=delivered, expired=expired)
        if expired and not errors:
            return jsonify(ok=False, error="The saved push subscription has expired. Turn notifications off and on to register this device.", expired=expired), 410
        return jsonify(ok=False, error="Minto could not deliver the test push. Check the server logs for the push-provider error.", expired=expired), 502
    except Exception:
        app.logger.exception("Test daily expense notification failed for user %s", user_id)
        return jsonify(ok=False, error="Could not send the test notification. Please try again."), 500


def send_daily_expense_notifications():
    """Save one daily expense summary in each opted-in user's inbox.

    The scheduler may run every five minutes. The first ten minutes of the
    local day form a delivery window, and a unique user/date claim ensures
    only one inbox item is created even when multiple runs overlap. Web Push
    is optional and is attempted only when keys and subscriptions exist.
    """
    admin = _admin_client()
    profiles = admin.table("profiles").select(
        "id,daily_expense_timezone"
    ).eq("daily_expense_notifications_enabled", True).execute().data or []
    sent = skipped = failed = 0
    now_utc = datetime.now(timezone.utc)
    push_public_key = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    push_private_key = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    push_configured = bool(push_public_key and push_private_key)

    for profile in profiles:
        user_id = str(profile["id"])
        date_key = None
        claim_created = False
        inbox_saved = False
        try:
            timezone_name = profile.get("daily_expense_timezone") or "Asia/Kolkata"
            user_tz = ZoneInfo(timezone_name)
            local_now = now_utc.astimezone(user_tz)
            # Railway Cron has a five-minute minimum interval. Keep a
            # ten-minute window so a delayed first run still catches midnight.
            if local_now.hour != 0 or local_now.minute >= 10:
                skipped += 1
                continue

            summary_date = local_now.date() - timedelta(days=1)
            date_key = summary_date.isoformat()

            # Claim this user/date before building the summary so overlapping
            # cron runs cannot create duplicate inbox notifications.
            try:
                admin.table("daily_expense_notification_sends").insert({
                    "user_id": user_id,
                    "summary_date": date_key,
                }).execute()
                claim_created = True
            except Exception as claim_error:
                if "duplicate" in str(claim_error).lower() or "unique" in str(claim_error).lower():
                    skipped += 1
                    continue
                raise

            rows = admin.table("transactions").select(
                "amount,description,raw_text,expense_category"
            ).eq("user_id", user_id).eq("category", "expense").eq(
                "direction", "out"
            ).eq("transaction_date", date_key).order("id").execute().data or []
            total = sum(float(row.get("amount") or 0) for row in rows)
            if rows:
                details = []
                for row in rows[:3]:
                    label = (
                        row.get("description") or row.get("raw_text")
                        or row.get("expense_category") or "Expense"
                    ).strip()
                    label = " ".join(label.split())[:32]
                    details.append(f"{label}: ₹{float(row.get('amount') or 0):,.0f}")
                remaining = len(rows) - len(details)
                detail_text = " · ".join(details)
                if remaining:
                    detail_text += f" · +{remaining} more"
                title = f"Your {summary_date.strftime('%d %b')} expenses"
                message = f"₹{total:,.2f} spent · {detail_text}"
            else:
                title = f"No expenses for {summary_date.strftime('%d %b')}"
                message = "Forgot to add an entry? Open Minto to update your daily expenses."

            # The in-app inbox is the primary delivery channel. Keep the claim
            # once this insert succeeds, even if optional Web Push later fails.
            admin.table("user_notifications").insert({
                "user_id": user_id,
                "title": title[:80],
                "message": message[:240],
            }).execute()
            inbox_saved = True
            sent += 1

            if not push_configured:
                continue

            subscriptions = admin.table("daily_expense_push_subscriptions").select(
                "id,endpoint,p256dh,auth"
            ).eq("user_id", user_id).execute().data or []
            if not subscriptions:
                continue

            payload = json.dumps({
                "title": title,
                "body": message[:240],
                "url": "/?minto_open=notifications",
                "tag": f"daily-expenses-{date_key}",
            })
            for subscription in subscriptions:
                try:
                    webpush(
                        subscription_info={
                            "endpoint": subscription["endpoint"],
                            "keys": {
                                "p256dh": subscription["p256dh"],
                                "auth": subscription["auth"],
                            },
                        },
                        data=payload,
                        vapid_private_key=push_private_key,
                        vapid_claims=dict(VAPID_CLAIMS),
                        ttl=86400,
                    )
                except WebPushException as push_error:
                    status = getattr(getattr(push_error, "response", None), "status_code", None)
                    if status in (404, 410):
                        admin.table("daily_expense_push_subscriptions").delete().eq(
                            "id", subscription["id"]
                        ).execute()
                    else:
                        app.logger.warning(
                            "Daily expense push failed for user %s with status %s",
                            user_id, status or "unknown",
                        )
                except Exception as push_error:
                    app.logger.warning(
                        "Daily expense push failed for user %s (%s)",
                        user_id, type(push_error).__name__,
                    )
        except Exception as exc:
            failed += 1
            app.logger.warning(
                "Daily expense notification processing failed for user %s (%s)",
                user_id, type(exc).__name__, exc_info=True,
            )
            # If the inbox write failed, release the claim so the next cron
            # run can retry. Never release it after an inbox item was saved.
            if claim_created and not inbox_saved and date_key:
                try:
                    admin.table("daily_expense_notification_sends").delete().eq(
                        "user_id", user_id
                    ).eq("summary_date", date_key).execute()
                except Exception:
                    app.logger.exception(
                        "Could not release daily notification claim for user %s",
                        user_id,
                    )
    return {"sent": sent, "skipped": skipped, "failed": failed}


def send_due_and_trip_notifications():
    """Send one consolidated due-payment alert and one trip-start alert per user/day."""
    if not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY:
        raise RuntimeError("VAPID keys must be configured.")
    admin = _admin_client()
    profiles = admin.table("profiles").select(
        "id,daily_expense_timezone"
    ).eq("daily_expense_notifications_enabled", True).execute().data or []
    sent = skipped = failed = 0
    now_utc = datetime.now(timezone.utc)

    for profile in profiles:
        user_id = str(profile["id"])
        try:
            user_tz = ZoneInfo(profile.get("daily_expense_timezone") or "Asia/Kolkata")
            local_now = now_utc.astimezone(user_tz)
            if local_now.hour != 8 or local_now.minute >= 10:
                continue
            tomorrow = local_now.date() + timedelta(days=1)
            subscriptions = admin.table("daily_expense_push_subscriptions").select(
                "id,endpoint,p256dh,auth"
            ).eq("user_id", user_id).execute().data or []
            if not subscriptions:
                skipped += 1
                continue

            client = admin
            notifications = []

            # Build a fresh snapshot so paid, removed, and rescheduled items are excluded.
            try:
                sources = client.table("user_sources").select("*").eq(
                    "user_id", user_id
                ).eq("active", True).execute().data or []
                transactions = client.table("transactions").select(
                    "source_id,amount,direction,category,transaction_date,is_previous_card_bill,affects_source_balance"
                ).eq("user_id", user_id).execute().data or []
                cards = [row for row in sources if row.get("source_type") == "credit_card"]
                loans = get_active_cc_loans(client, user_id)
                forecasts = get_credit_card_forecasts(cards, transactions, today=local_now.date(), cc_loans=loans)
                commitments = get_upcoming_commitments(client, user_id, forecasts, horizon_days=1)
                # Include recurring income alongside fixed expenses and card bills.
                incomes = get_fixed_incomes_for_month(client, user_id, tomorrow.year, tomorrow.month)
                for item in incomes:
                    due = item.get("due_date")
                    if isinstance(due, datetime):
                        due = due.date()
                    if due == tomorrow and not item.get("paid"):
                        commitments.append({
                            "kind": "income", "name": item.get("name") or "Recurring income",
                            "amount": float(item.get("amount") or 0), "due_date": due,
                        })
                due_items = [item for item in commitments if item.get("due_date") == tomorrow]
                due_items.sort(key=lambda item: (item.get("kind", ""), item.get("name", "").lower()))
                if due_items:
                    total = sum(float(item.get("amount") or 0) for item in due_items)
                    lines = [
                        f"{item['name']}: ₹{float(item.get('amount') or 0):,.0f}"
                        for item in due_items[:4]
                    ]
                    if len(due_items) > 4:
                        lines.append(f"+{len(due_items) - 4} more")
                    notifications.append({
                        "type": "upcoming_due",
                        "title": f"{len(due_items)} item{'s' if len(due_items) != 1 else ''} due tomorrow",
                        "body": f"Total ₹{total:,.0f} · " + " · ".join(lines),
                        "url": "/?minto_open=reminders",
                        "tag": f"upcoming-due-{tomorrow.isoformat()}",
                    })
            except Exception:
                app.logger.exception("Could not build due reminders for user %s", user_id)

            try:
                trips = get_accessible_trip_rows(
                    client, user_id,
                    "id,name,destination,start_date,end_date,status,active,created_at"
                )
                starting = []
                for trip in trips:
                    start = parse_iso_date(trip.get("start_date"))
                    if start == tomorrow and trip.get("status") == "planned" and trip.get("active", True):
                        starting.append(trip)
                starting.sort(key=lambda trip: (trip.get("name") or "").lower())
                if starting:
                    lines = [
                        f"{trip.get('name') or 'Trip'}" + (f" · {trip['destination']}" if trip.get("destination") else "")
                        for trip in starting[:4]
                    ]
                    if len(starting) > 4:
                        lines.append(f"+{len(starting) - 4} more")
                    target = f"/trips/{starting[0]['id']}" if len(starting) == 1 else "/trips?notification=upcoming"
                    notifications.append({
                        "type": "trip_start",
                        "title": "Your trip starts tomorrow" if len(starting) == 1 else f"{len(starting)} trips start tomorrow",
                        "body": " · ".join(lines),
                        "url": target,
                        "tag": f"trip-start-{tomorrow.isoformat()}",
                    })
            except Exception:
                app.logger.exception("Could not build trip reminders for user %s", user_id)

            for notification in notifications:
                try:
                    admin.table("scheduled_notification_sends").insert({
                        "user_id": user_id,
                        "notification_type": notification["type"],
                        "notification_date": tomorrow.isoformat(),
                    }).execute()
                except Exception as claim_error:
                    if "duplicate" in str(claim_error).lower() or "unique" in str(claim_error).lower():
                        skipped += 1
                        continue
                    raise

                delivered = 0
                payload = json.dumps({
                    "title": notification["title"],
                    "body": notification["body"][:240],
                    "url": notification["url"],
                    "tag": notification["tag"],
                })
                for subscription in subscriptions:
                    try:
                        webpush(
                            subscription_info={
                                "endpoint": subscription["endpoint"],
                                "keys": {"p256dh": subscription["p256dh"], "auth": subscription["auth"]},
                            },
                            data=payload,
                            vapid_private_key=VAPID_PRIVATE_KEY,
                            vapid_claims=dict(VAPID_CLAIMS),
                            ttl=86400,
                        )
                        delivered += 1
                    except WebPushException as push_error:
                        status = getattr(getattr(push_error, "response", None), "status_code", None)
                        if status in (404, 410):
                            admin.table("daily_expense_push_subscriptions").delete().eq(
                                "id", subscription["id"]
                            ).execute()
                if delivered:
                    sent += 1
                else:
                    admin.table("scheduled_notification_sends").delete().eq(
                        "user_id", user_id
                    ).eq("notification_type", notification["type"]).eq(
                        "notification_date", tomorrow.isoformat()
                    ).execute()
                    failed += 1
        except Exception:
            failed += 1
            app.logger.exception("Scheduled notification processing failed for user %s", user_id)
    return {"sent": sent, "skipped": skipped, "failed": failed}


@app.route("/internal/daily-expense-notifications", methods=["POST"])
def daily_expense_notifications_cron():
    """Call every minute from Railway Cron using X-Minto-Cron-Secret."""
    if not DAILY_EXPENSE_CRON_SECRET:
        return jsonify(error="Daily expense notification cron is not configured."), 503
    supplied = request.headers.get("X-Minto-Cron-Secret", "")
    if not secrets.compare_digest(supplied.encode("utf-8"), DAILY_EXPENSE_CRON_SECRET.encode("utf-8")):
        return jsonify(error="Unauthorized."), 401
    try:
        daily = send_daily_expense_notifications()
        scheduled = send_due_and_trip_notifications()
        return jsonify({"daily_expenses": daily, "scheduled": scheduled})
    except Exception:
        app.logger.exception("Daily expense notification run failed")
        return jsonify(error="Daily expense notification run failed. See server logs."), 500


@app.route("/profile/finance-audit", methods=["GET", "POST"])
@login_required
def monthly_finance_audit():
    client = get_user_client()
    user_id = session["user_id"]
    today = datetime.now(APP_TZ).date()
    requested_month = request.args.get("month") or request.form.get("audit_month")
    try:
        month_start = date.fromisoformat(requested_month) if requested_month else today.replace(day=1)
        if month_start.day != 1:
            raise ValueError("month must be the first day")
    except (TypeError, ValueError):
        flash("Choose a valid audit month.")
        return redirect(url_for("monthly_finance_audit"))
    cutoff = min(today, date(month_start.year, month_start.month, calendar.monthrange(month_start.year, month_start.month)[1]))
    if month_start < today.replace(day=1):
        cutoff = date(month_start.year, month_start.month, calendar.monthrange(month_start.year, month_start.month)[1])

    if request.method == "POST":
        action = request.form.get("reminder_action")
        if action:
            try:
                client.rpc("set_monthly_finance_audit_reminder", {
                    "p_reminder_month": month_start.isoformat(),
                    "p_action": action,
                    "p_snooze_hours": 24,
                }).execute()
                flash("Reminder preference saved.")
            except Exception:
                app.logger.exception("Monthly finance audit reminder update failed")
                flash("Couldn't save the reminder preference. Please run the Monthly Finance Audit SQL migration.")
            return redirect(url_for("monthly_finance_audit", month=month_start.isoformat()))
        try:
            source_id = int(request.form.get("source_id", ""))
            actual_text = (request.form.get("actual_balance") or "").strip()
            if not actual_text or not re.fullmatch(r"\d+(?:\.\d{1,2})?", actual_text):
                raise ValueError("Enter an actual balance with up to two decimal places.")
            actual = float(actual_text)
            source_rows = client.table("user_sources").select(
                "id,source_type,opening_balance"
            ).eq("id", source_id).eq("user_id", user_id).eq("active", True).limit(1).execute().data or []
            if not source_rows:
                raise ValueError("Account not found or not accessible.")
            selected_source = source_rows[0]
            ledger_rows = client.table("transactions").select(
                "amount,direction,affects_source_balance"
            ).eq("user_id", user_id).eq("source_id", source_id).lte(
                "transaction_date", cutoff.isoformat()
            ).execute().data or []
            total_in = total_out = 0.0
            for ledger_row in ledger_rows:
                if ledger_row.get("amount") is None or ledger_row.get("affects_source_balance") is False:
                    continue
                if ledger_row.get("direction") == "in":
                    total_in += float(ledger_row["amount"])
                elif ledger_row.get("direction") == "out":
                    total_out += float(ledger_row["amount"])
            opening = float(selected_source.get("opening_balance") or 0)
            expected = max(opening + total_out - total_in, 0) if selected_source["source_type"] == "credit_card" else opening + total_in - total_out
            client.rpc("save_monthly_finance_audit", {
                "p_source_id": source_id,
                "p_audit_month": month_start.isoformat(),
                "p_cutoff_date": cutoff.isoformat(),
                "p_expected_balance": expected,
                "p_actual_balance": actual,
                "p_note": (request.form.get("note") or "").strip() or None,
            }).execute()
            client.rpc("set_monthly_finance_audit_reminder", {
                "p_reminder_month": month_start.isoformat(),
                "p_action": "complete",
                "p_snooze_hours": 24,
            }).execute()
            flash("Account reconciliation saved.")
        except ValueError as exc:
            flash(str(exc))
        except Exception:
            app.logger.exception("Monthly finance audit save failed")
            flash("Couldn't save the audit. Confirm the database migration is installed and try again.")
        return redirect(url_for("monthly_finance_audit", month=month_start.isoformat()))

    try:
        sources = client.table("user_sources").select(
            "id,name,source_type,opening_balance,active,account_identifier,account_identifier_position"
        ).eq("user_id", user_id).eq("active", True).order("name").execute().data or []
        txns = client.table("transactions").select(
            "source_id,amount,direction,transaction_date,affects_source_balance"
        ).eq("user_id", user_id).lte("transaction_date", cutoff.isoformat()).execute().data or []
        existing = client.table("monthly_finance_audits").select("*").eq(
            "user_id", user_id
        ).eq("audit_month", month_start.isoformat()).execute().data or []
        reminder_rows = client.table("monthly_finance_audit_reminders").select("*").eq(
            "user_id", user_id
        ).eq("reminder_month", month_start.isoformat()).execute().data or []
    except Exception:
        app.logger.exception("Monthly finance audit data load failed")
        flash("Monthly Finance Audit tables are unavailable. Run monthly_finance_audit_migration.sql in Supabase.")
        sources, txns, existing, reminder_rows = [], [], [], []

    flows = defaultdict(lambda: {"in": 0.0, "out": 0.0})
    for txn in txns:
        sid = txn.get("source_id")
        if sid is None or txn.get("amount") is None or txn.get("affects_source_balance") is False:
            continue
        flows[sid][txn.get("direction")] += float(txn.get("amount") or 0)
    audit_by_source = {row["source_id"]: row for row in existing}
    audits = []
    for source in sources:
        f = flows[source["id"]]
        opening = float(source.get("opening_balance") or 0)
        if source["source_type"] == "credit_card":
            expected = max(opening + f["out"] - f["in"], 0)
        else:
            expected = opening + f["in"] - f["out"]
        old = audit_by_source.get(source["id"], {})
        audits.append({
            "source": source,
            "expected": round(expected, 2),
            "audit": old,
            "difference": round(float(old.get("actual_balance") or 0) - expected, 2) if old.get("actual_balance") is not None else None,
        })
    reminder = reminder_rows[0] if reminder_rows else {}
    return render_template(
        "monthly_finance_audit.html",
        audits=audits,
        audit_month=month_start,
        cutoff_date=cutoff,
        previous_month=(month_start.replace(day=1) - timedelta(days=1)).replace(day=1),
        next_month=(month_start.replace(day=28) + timedelta(days=4)).replace(day=1),
        reminder=reminder,
        today=today,
    )


@app.route("/profile/contact-sharing", methods=["POST"])
@login_required
def update_profile_contact_sharing():
    wants_json = wants_json_response()
    phone = (request.form.get("phone") or "").strip()[:32]
    share_phone = request.form.get("share_phone") == "on"
    share_email = request.form.get("share_email") == "on"
    upi_id = (request.form.get("upi_id") or "").strip().lower()[:100]
    share_upi = request.form.get("share_upi") == "on" and bool(upi_id)
    if upi_id and not re.fullmatch(r"[a-zA-Z0-9._-]{2,64}@[a-zA-Z0-9.-]{2,64}", upi_id):
        error = "Enter a valid UPI ID or leave it blank."
        if wants_json:
            return jsonify(ok=False, error=error), 400
        flash(error)
        return redirect(url_for("profile"))
    if phone and not re.fullmatch(r"[+0-9() .-]{7,32}", phone):
        if wants_json:
            return jsonify(ok=False, error="Enter a valid phone number or leave it blank."), 400
        flash("Enter a valid phone number or leave it blank.")
        return redirect(url_for("profile"))
    try:
        get_user_client().table("profiles").upsert({
            "id": session["user_id"],
            "phone": phone or None,
            "share_phone_with_friends": share_phone,
            "share_email_with_friends": share_email,
            "upi_id": upi_id or None,
            "share_upi_with_trip_members": share_upi,
        }).execute()
        if wants_json:
            return jsonify(ok=True, message="Contact preferences saved.", phone=phone, upi_id=upi_id)
        flash("Contact sharing preferences saved.")
    except Exception:
        app.logger.exception("Could not save friend contact preferences")
        if wants_json:
            return jsonify(ok=False, error="Couldn't save contact preferences. Please try again."), 500
        flash("Couldn't save contact preferences. Run the contact-sharing and trip UPI SQL migrations first.")
    return redirect(url_for("profile"))


@app.route("/profile/username", methods=["POST"])
@login_required
def update_profile_username():
    username = (request.form.get("username") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{3,24}", username):
        flash("Usernames must be 3–24 characters using letters, numbers, or underscores.")
        return redirect(url_for("friends"))
    try:
        get_user_client().table("profiles").upsert({
            "id": session["user_id"], "username": username,
        }).select("id").execute()
        flash("Your Minto username is saved.")
    except Exception as exc:
        message = str(exc).lower()
        if "duplicate" in message or "unique" in message:
            flash("That username is already in use. Try another one.")
        else:
            app.logger.exception("Could not save username")
            flash("Couldn't save your username. Please try again.")
    return redirect(url_for("friends"))


@app.route("/profile/default-expense-account", methods=["POST"])
@login_required
def update_default_expense_account():
    user_id = session["user_id"]
    return_endpoint = "sources" if request.form.get("return_to") == "sources" else "profile"
    raw_source_id = (request.form.get("source_id") or "").strip()
    source_id = None
    if raw_source_id:
        try:
            source_id = int(raw_source_id)
        except ValueError:
            flash("Choose a valid account.")
            return redirect(url_for(return_endpoint))
        owned = get_user_client().table("user_sources").select("id").eq("id", source_id).eq("active", True).execute().data
        if not owned:
            flash("Choose one of your active accounts.")
            return redirect(url_for(return_endpoint))
    try:
        get_user_client().table("profiles").upsert({
            "id": user_id, "default_expense_source_id": source_id,
        }).execute()
        flash("Default expense account updated." if source_id else "Default expense account cleared.")
    except Exception:
        app.logger.exception("Could not save default expense account")
        flash("Couldn't save that account preference. Run the Minto 2.0 migration first.")
    return redirect(url_for(return_endpoint))


@app.route("/friends/requests", methods=["POST"])
@login_required
def send_friend_request():
    username = (request.form.get("username") or "").strip().lower()
    try:
        result = get_user_client().rpc("send_friend_request", {"p_username": username}).execute().data
        state = result[0] if isinstance(result, list) and result else result
        messages = {
            "sent": "Friend request sent.",
            "pending": "You already have a request waiting for this person.",
            "incoming": "They already sent you a request. Accept it below.",
            "friend": "You are already Minto friends.",
        }
        flash(messages.get(state, "Friend request updated."))
    except Exception as exc:
        message = str(exc).lower()
        if "no minto user" in message:
            flash("No Minto user found. Check the username and try again.")
        elif "yourself" in message:
            flash("You cannot add yourself as a friend.")
        else:
            app.logger.exception("Could not send Minto friend request")
            flash("Couldn't send that request. Check the username and try again.")
    return redirect(url_for("friends"))


@app.route("/friends/requests/<int:request_id>", methods=["POST"])
@login_required
def respond_friend_request(request_id):
    action = (request.form.get("action") or "").strip().lower()
    if action not in ("accept", "reject"):
        flash("Choose accept or reject.")
    else:
        try:
            get_user_client().rpc("respond_friend_request", {
                "p_request_id": request_id, "p_action": action,
            }).execute()
            flash("Friend request accepted." if action == "accept" else "Friend request rejected.")
        except Exception:
            app.logger.exception("Could not respond to Minto friend request")
            flash("Couldn't update that request. Refresh Friends and try again.")
    return redirect(url_for("friends"))


@app.route("/friends/remove", methods=["POST"])
@login_required
def remove_minto_friend():
    username = (request.form.get("username") or "").strip().lower()
    try:
        result = get_user_client().rpc("remove_minto_friend", {"p_username": username}).execute().data
        removed = result[0] if isinstance(result, list) and result else result
        flash("Friend removed. Shared trip history remains intact." if removed else "That friend was not found.")
    except Exception:
        app.logger.exception("Could not remove Minto friend")
        flash("Couldn't remove that friend. Please try again.")
    return redirect(url_for("friends"))


@app.route("/profile/genz-mode", methods=["POST"])
@login_required
def update_profile_genz_mode():
    wants_json = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    enabled = request.form.get("enabled", "").strip().lower() in ("1", "true", "on", "yes")
    saved = save_genz_mode(get_user_client(), session["user_id"], enabled)
    if saved:
        session["genz_mode"] = enabled
    if wants_json:
        return jsonify(ok=saved, enabled=enabled), (200 if saved else 500)
    flash("Gen Z mode " + ("on." if enabled else "off."))
    return redirect(url_for("profile"))


@app.route("/profile/emoji", methods=["POST"])
@login_required
def update_profile_emoji():
    wants_json = wants_json_response()
    avatar = request.form.get("profile_avatar", "").strip()
    if save_profile_avatar(get_user_client(), session["user_id"], avatar):
        session["profile_avatar"] = avatar
        if wants_json:
            return jsonify(
                ok=True,
                message="Profile avatar updated.",
                avatar=avatar,
                avatar_url=url_for("static", filename=f"avatars/{avatar}.webp"),
            )
        flash("Profile avatar updated.")
    else:
        if wants_json:
            if avatar not in PROFILE_AVATARS:
                return jsonify(ok=False, error="Please choose a valid profile avatar."), 400
            return jsonify(ok=False, error="Couldn't save your avatar. Please try again."), 500
        flash("Please choose a valid profile avatar.")
    return redirect(url_for("profile"))


@app.route("/profile/money-plan", methods=["POST"])
@login_required
def update_money_plan():
    client = get_user_client()
    user_id = session["user_id"]

    salary = parse_money(request.form.get("monthly_salary"))
    try:
        salary_day = int(request.form.get("salary_day", "").strip()) if request.form.get("salary_day", "").strip() else None
        reminder_days = int(request.form.get("reminder_days_before", "5").strip())
    except ValueError:
        salary_day, reminder_days = None, 0

    if salary is None:
        flash("Enter your monthly salary.")
    elif salary_day is None or not 1 <= salary_day <= 31:
        flash("Choose a salary day between 1 and 31.")
    elif not 1 <= reminder_days <= 30:
        flash("Reminder days must be between 1 and 30.")
    else:
        try:
            client.table("profiles").upsert({
                "id": user_id,
                "monthly_salary": salary,
                "salary_day": salary_day,
                "reminder_days_before": reminder_days,
            }).execute()
            flash("Money plan settings updated.")
        except Exception:
            app.logger.exception("Could not save money plan")
            flash("Couldn't save your money plan settings. Please run the latest database update first.")
    return redirect(url_for("profile"))


@app.route("/profile/theme", methods=["POST"])
@login_required
def update_profile_theme():
    # The profile page's toggle calls this with fetch(). It gets a plain
    # status code back; a flash message would otherwise sit in the session and
    # pop up on whatever page is opened next.
    wants_json = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    theme = request.form.get("theme", "light").strip().lower()
    if theme not in ("light", "dark"):
        if wants_json:
            return jsonify(ok=False), 400
        flash("Invalid theme selection.")
        return redirect(url_for("profile"))

    saved = save_theme(get_user_client(), session["user_id"], theme)
    if saved:
        session["theme"] = theme
    if wants_json:
        return jsonify(ok=saved), (200 if saved else 500)
    flash("Appearance updated." if saved else "Couldn't save your appearance preference. Please try again.")
    return redirect(url_for("profile"))


@app.route("/profile/color-theme", methods=["POST"])
@login_required
def update_profile_color_theme():
    wants_json = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    color_theme = request.form.get("color_theme", "grove").strip().lower()
    if color_theme not in COLOR_THEMES:
        if wants_json:
            return jsonify(ok=False), 400
        flash("Invalid colour palette selection.")
        return redirect(url_for("profile"))

    saved = save_color_theme(get_user_client(), session["user_id"], color_theme)
    if saved:
        session["color_theme"] = color_theme
    if wants_json:
        return jsonify(ok=saved), (200 if saved else 500)
    flash("Colour palette updated." if saved else "Couldn't save your palette. Please try again.")
    return redirect(url_for("profile"))


@app.route("/profile/name", methods=["POST"])
@login_required
def update_profile_name():
    wants_json = wants_json_response()
    name = " ".join(request.form.get("display_name", "").split())[:40]
    client = get_user_client()
    try:
        client.table("profiles").upsert(
            {"id": session["user_id"], "display_name": name or None}
        ).execute()
        session["display_name"] = name
        display_name = name or (session.get("email") or "").split("@")[0] or "Minto user"
        if wants_json:
            return jsonify(ok=True, message="Name updated.", display_name=display_name)
        flash("Name updated.")
    except Exception:
        if wants_json:
            return jsonify(ok=False, error="Couldn't save your name. Please try again."), 500
        flash("Couldn't save your name. Please try again.")
    return redirect(url_for("profile"))


# ---------------------------------------------------------------------------
# Reports: the file is built on the fly and sent straight to the user's device.
# Only a small history row (range, row count, time) is saved, never the report.
# ---------------------------------------------------------------------------

def _parse_report_dates(args):
    try:
        d_from = date.fromisoformat(args.get("from", ""))
        d_to = date.fromisoformat(args.get("to", ""))
    except ValueError:
        return None, None, "Pick a start date and an end date."
    if d_from > d_to:
        return None, None, "The start date must be on or before the end date."
    return d_from, d_to, None


def _fetch_report_history(client, user_id, offset=0, limit=10):
    """Fetch report history in small pages, newest first."""
    try:
        offset = max(int(offset or 0), 0)
        limit = min(max(int(limit or 10), 1), 10)
        rows = (
            client.table("report_history")
            .select("id, date_from, date_to, report_type, row_count, file_format, created_at")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .range(offset, offset + limit)
            .execute()
            .data
        )
        # One extra row lets us tell the UI whether another page exists.
        return {
            "items": rows[:limit],
            "has_more": len(rows) > limit,
        }
    except Exception:
        return {"items": [], "has_more": False}



@app.route("/planner")
@login_required
def planner():
    """Current-month planning view built from salary, unpaid commitments and recorded spending."""
    def log_planner_stage(stage, started_at):
        app.logger.info(
            "planner_stage=%s elapsed_ms=%.1f",
            stage,
            (time.perf_counter() - started_at) * 1000,
        )

    stage_started = time.perf_counter()
    client = get_user_client()
    log_planner_stage("client_setup", stage_started)
    user_id = session["user_id"]
    today = datetime.now(APP_TZ).date()
    month_start = today.replace(day=1)
    month_end = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)

    stage_started = time.perf_counter()
    profile_rows = (
        client.table("fixed_incomes")
        .select("amount, due_day")
        .eq("user_id", user_id)
        .eq("active", True)
        .eq("is_salary", True)
        .limit(1)
        .execute()
        .data
    )
    log_planner_stage("salary_recurring_income_query", stage_started)
    salary_row = profile_rows[0] if profile_rows else {}
    profile_settings = {
        "monthly_salary": salary_row.get("amount"),
        "salary_day": salary_row.get("due_day"),
    }
    salary_cycle = get_salary_cycle(profile_settings, today)

    stage_started = time.perf_counter()
    fixed_items = get_fixed_expenses_for_month(client, user_id, today.year, today.month)
    log_planner_stage("fixed_expenses", stage_started)
    stage_started = time.perf_counter()
    unpaid_fixed = [
        item for item in fixed_items
        if not item.get("paid") and item.get("amount")
    ]
    unpaid_fixed.sort(key=lambda x: (x.get("due_date") or month_end, x.get("name") or ""))
    log_planner_stage("fixed_commitment_processing", stage_started)

    stage_started = time.perf_counter()
    savings, credit_cards, all_txns = compute_source_balances(client, user_id)
    log_planner_stage("source_balances", stage_started)

    stage_started = time.perf_counter()
    cc_loans = get_active_cc_loans(client, user_id)
    log_planner_stage("active_credit_card_loans", stage_started)

    stage_started = time.perf_counter()
    card_forecasts = get_credit_card_forecasts(credit_cards, all_txns, today, cc_loans)
    log_planner_stage("credit_card_forecasts", stage_started)
    expected_bills = [
        {
            "kind": "credit_card",
            "name": f"{card['name']} card bill",
            "amount": float(card.get("expected_bill") or 0),
            "due_date": card.get("due_date"),
        }
        for card in card_forecasts
        if card.get("due_date")
        and card["due_date"].year == today.year
        and card["due_date"].month == today.month
        and float(card.get("expected_bill") or 0) > 0
    ]

    commitments = [
        {
            "kind": "investment" if item.get("kind") == "investment" else "fixed",
            "name": item["name"],
            "amount": float(item["amount"] or 0),
            "due_date": item.get("due_date"),
        }
        for item in unpaid_fixed
    ] + expected_bills
    stage_started = time.perf_counter()
    commitments.sort(key=lambda x: (x.get("due_date") or month_end, x.get("name") or ""))

    commitment_total = round(sum(item["amount"] for item in commitments), 2)
    log_planner_stage("commitment_processing", stage_started)

    stage_started = time.perf_counter()
    txns = (
        client.table("transactions")
        .select("direction, category, amount, transaction_date, expense_category")
        .eq("user_id", user_id)
        .gte("transaction_date", month_start.isoformat())
        .lte("transaction_date", today.isoformat())
        .order("transaction_date", desc=True)
        .execute()
        .data
    )
    log_planner_stage("month_transactions_query", stage_started)
    stage_started = time.perf_counter()
    excluded_categories = {"transfer", "lending", "trip_expense_payment", "trip_settlement"}
    spent_so_far = round(sum(
        float(txn.get("amount") or 0)
        for txn in txns
        if txn.get("direction") == "out"
        and txn.get("category") not in excluded_categories
        and txn.get("amount")
    ), 2)
    log_planner_stage("spending_calculation", stage_started)

    stage_started = time.perf_counter()
    planned_salary = round(float(profile_settings.get("monthly_salary") or 0), 2)
    after_commitments = round(planned_salary - commitment_total, 2)
    remaining_plan = round(after_commitments - spent_so_far, 2)

    days_left = max((month_end - today).days + 1, 1)
    weeks_left = max(days_left / 7, 1)
    daily_plan = round(max(remaining_plan, 0) / days_left, 2)
    weekly_plan = round(max(remaining_plan, 0) / weeks_left, 2)

    due_items = []
    for item in commitments:
        due = item.get("due_date")
        days_until = (due - today).days if due else None
        due_items.append({
            **item,
            "days_until": days_until,
            "due_label": "Today" if days_until == 0 else (
                "Tomorrow" if days_until == 1 else (
                    f"In {days_until} days" if days_until is not None and days_until > 1 else "Due"
                )
            ),
        })
    log_planner_stage("budget_and_due_item_calculations", stage_started)

    stage_started = time.perf_counter()
    response = render_template(
        "planner.html",
        today=today,
        month_label=today.strftime("%B %Y"),
        month_start=month_start,
        month_end=month_end,
        salary_cycle=salary_cycle,
        planned_salary=planned_salary,
        commitment_total=commitment_total,
        after_commitments=after_commitments,
        spent_so_far=spent_so_far,
        remaining_plan=remaining_plan,
        days_left=days_left,
        daily_plan=daily_plan,
        weekly_plan=weekly_plan,
        commitments=due_items,
    )
    log_planner_stage("template_render", stage_started)
    return response


@app.route("/reports")
@login_required
def reports():
    stage_started = time.perf_counter()
    client = get_user_client()
    app.logger.info("reports_stage=client_setup elapsed_ms=%.1f", (time.perf_counter() - stage_started) * 1000)
    today = datetime.now(APP_TZ).date()

    stage_started = time.perf_counter()
    history = _fetch_report_history(client, session["user_id"], offset=0, limit=10)
    app.logger.info("reports_stage=history_query elapsed_ms=%.1f", (time.perf_counter() - stage_started) * 1000)

    stage_started = time.perf_counter()
    response = render_template(
        "reports.html",
        default_from=today.replace(day=1).isoformat(),
        default_to=today.isoformat(),
        history=history,
    )
    app.logger.info("reports_stage=template_render elapsed_ms=%.1f", (time.perf_counter() - stage_started) * 1000)
    return response


@app.route("/reports/history")
@login_required
def reports_history():
    stage_started = time.perf_counter()
    client = get_user_client()
    app.logger.info("reports_history_stage=client_setup elapsed_ms=%.1f", (time.perf_counter() - stage_started) * 1000)
    try:
        offset = max(int(request.args.get("offset", 0)), 0)
    except (TypeError, ValueError):
        offset = 0

    stage_started = time.perf_counter()
    history = _fetch_report_history(client, session["user_id"], offset=offset, limit=10)
    app.logger.info("reports_history_stage=history_query elapsed_ms=%.1f", (time.perf_counter() - stage_started) * 1000)

    stage_started = time.perf_counter()
    response = jsonify(history)
    app.logger.info("reports_history_stage=json_response elapsed_ms=%.1f", (time.perf_counter() - stage_started) * 1000)
    return response


def _fetch_transactions(client, user_id, d_from, d_to, columns):
    """Every transaction in the range. Supabase returns at most 1000 rows per
    request, so this pages through them."""
    rows, start = [], 0
    total_started = time.perf_counter()
    while True:
        page_started = time.perf_counter()
        batch = (
            client.table("transactions")
            .select(columns)
            .eq("user_id", user_id)
            .gte("transaction_date", d_from.isoformat())
            .lte("transaction_date", d_to.isoformat())
            .order("transaction_date")
            .order("id")
            .range(start, start + 999)
            .execute()
            .data
        )
        rows.extend(batch)
        app.logger.info(
            "report_stage=transaction_page page=%s elapsed_ms=%.1f",
            start // 1000 + 1,
            (time.perf_counter() - page_started) * 1000,
        )
        if len(batch) < 1000:
            app.logger.info(
                "report_stage=transaction_fetch_total pages=%s elapsed_ms=%.1f",
                start // 1000 + 1,
                (time.perf_counter() - total_started) * 1000,
            )
            return rows
        start += 1000


@app.route("/transactions/download.csv")
@login_required
def download_transactions_csv():
    d_from, d_to, error = _parse_report_dates(request.args)
    if error:
        flash(error)
        return redirect(url_for("dashboard"))

    direction = request.args.get("direction", "").strip()
    category = request.args.get("category", "").strip()
    if direction not in ("", "in", "out"):
        direction = ""
    allowed_categories = {"income", "expense", "investment", "transfer", "lending"}
    if category not in allowed_categories:
        category = ""

    client = get_user_client()
    user_id = session["user_id"]
    rows = _fetch_transactions(
        client, user_id, d_from, d_to,
        "id, transaction_date, direction, category, expense_category, investment_category, amount, currency, description, raw_text, source_id, user_sources(name, source_type, account_identifier, account_identifier_position)",
    )
    if direction:
        rows = [row for row in rows if row.get("direction") == direction]
    if category:
        rows = [row for row in rows if row.get("category") == category]

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([
        "Transaction ID", "Date", "Direction", "Type", "Category",
        "Description", "Amount", "Currency", "Account", "Account Type",
    ])
    for row in rows:
        source = row.get("user_sources") or {}
        writer.writerow([
            row.get("id", ""),
            row.get("transaction_date", ""),
            row.get("direction", ""),
            row.get("category", ""),
            row.get("expense_category") or row.get("investment_category") or "",
            row.get("description") or row.get("raw_text") or "",
            row.get("amount", ""),
            row.get("currency") or "INR",
            source.get("name", ""),
            source.get("source_type", ""),
        ])

    filename = f"minto-transactions-{d_from.isoformat()}-to-{d_to.isoformat()}.csv"
    return Response(
        "\ufeff" + output.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.route("/reports/download")
@login_required
def download_report():
    d_from, d_to, error = _parse_report_dates(request.args)
    if error:
        flash(error)
        return redirect(url_for("reports"))

    client = get_user_client()
    user_id = session["user_id"]

    stage_started = time.perf_counter()
    rows = _fetch_transactions(
        client, user_id, d_from, d_to,
        "*, user_sources(name, source_type, account_identifier, account_identifier_position)",
    )
    app.logger.info("report_stage=current_period_transactions elapsed_ms=%.1f", (time.perf_counter() - stage_started) * 1000)
    if not rows:
        flash("No transactions between those dates.")
        return redirect(url_for("reports"))

    # The period right before this one (same length), for the "vs previous" stat.
    span = (d_to - d_from).days + 1
    prev_to = d_from - timedelta(days=1)
    prev_from = prev_to - timedelta(days=span - 1)
    stage_started = time.perf_counter()
    try:
        prev_rows = _fetch_transactions(client, user_id, prev_from, prev_to, "amount, category")
        prev_spend = sum(float(r["amount"] or 0) for r in prev_rows if r.get("category") == "expense")
    except Exception:
        prev_spend = None
    app.logger.info("report_stage=previous_period_comparison elapsed_ms=%.1f", (time.perf_counter() - stage_started) * 1000)

    name = (session.get("display_name") or "").strip() or (session.get("email") or "").split("@")[0] or "Minto user"
    report_type = (request.args.get("type") or "expense").strip().lower()
    if report_type not in ("expense", "cashflow", "funfacts"):
        report_type = "expense"
    stage_started = time.perf_counter()
    try:
        if report_type == "cashflow":
            pdf = build_cashflow_report_pdf(name, d_from, d_to, rows)
        elif report_type == "funfacts":
            pdf = build_money_fun_facts_pdf(name, d_from, d_to, rows)
        else:
            pdf = build_report_pdf(name, d_from, d_to, rows, prev_spend)
    except Exception as e:
        app.logger.exception("Report PDF failed")
        flash("Couldn't build the report. Please try again.")
        return redirect(url_for("reports"))
    app.logger.info("report_stage=pdf_generation elapsed_ms=%.1f", (time.perf_counter() - stage_started) * 1000)

    # Log that a report was made (range and size only, never the report itself).
    # Never blocks the download.
    if request.args.get("history") != "1":
        try:
            client.table("report_history").insert({
                "user_id": user_id,
                "date_from": d_from.isoformat(),
                "date_to": d_to.isoformat(),
                "report_type": report_type,
                "row_count": len(rows),
                "file_format": "pdf",
            }).execute()
        except Exception:
            pass

    filename = f"minto-{report_type}-report-{d_from.isoformat()}-to-{d_to.isoformat()}.pdf"
    return Response(
        pdf,
        mimetype="application/pdf",
        headers={
            "Content-Disposition": f'{"inline" if request.args.get("view") == "1" else "attachment"}; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


# ---------------------------------------------------------------------------
# Monthly report email. A scheduler (for example a Railway cron) calls
# POST /internal/monthly-reports with the secret header once a month.
# ---------------------------------------------------------------------------

def _admin_client():
    if not SUPABASE_SERVICE_ROLE_KEY:
        raise RuntimeError("SUPABASE_SERVICE_ROLE_KEY is not configured.")
    return create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)


def _send_report_email(to_email, user_name, report_month, pdf_bytes):
    if not all((SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD, SMTP_FROM)):
        raise RuntimeError("SMTP settings are not configured.")

    label = report_month.strftime("%B %Y")
    message = EmailMessage()
    message["Subject"] = f"Your Minto report for {label}"
    message["From"] = SMTP_FROM
    message["To"] = to_email
    message.set_content(
        f"Hi {user_name},\n\n"
        f"Attached is your Minto spending report for {label}.\n\n"
        "It includes your average daily spend, category-wise spending, "
        "spend by account and a few useful highlights.\n\n"
        "Minto"
    )
    message.add_attachment(
        pdf_bytes,
        maintype="application",
        subtype="pdf",
        filename=f"minto-report-{report_month.strftime('%Y-%m')}.pdf",
    )

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.send_message(message)


def _previous_month_range(today=None):
    """First and last day of the month before `today`, in Indian time."""
    today = today or datetime.now(APP_TZ).date()
    first_this = today.replace(day=1)
    last_previous = first_this - timedelta(days=1)
    return last_previous.replace(day=1), last_previous


def send_monthly_reports(max_sends=100):
    """Email last month's report to every confirmed user who has activity.

    Safe to call repeatedly: a row in monthly_report_sends is claimed *before*
    the email goes out (the unique rule means only one caller can claim it),
    and released again if anything fails so the next run retries. At most
    `max_sends` emails go out per call so one request never runs long; the
    response says when there is more to do."""
    month_from, month_to = _previous_month_range()
    span = (month_to - month_from).days + 1
    prev_to = month_from - timedelta(days=1)
    prev_from = prev_to - timedelta(days=span - 1)
    admin = _admin_client()

    users, page = [], 1
    while True:
        result = admin.auth.admin.list_users(page=page, per_page=1000)
        batch = result.users if hasattr(result, "users") else getattr(result, "data", result)
        batch = batch or []
        users.extend(batch)
        if len(batch) < 1000:
            break
        page += 1

    sent = skipped = failed = 0
    more = False
    for user in users:
        email = getattr(user, "email", None)
        if not email or not getattr(user, "email_confirmed_at", None):
            skipped += 1
            continue
        user_id = str(getattr(user, "id", ""))
        claimed = False
        try:
            already = admin.table("monthly_report_sends").select("id").eq(
                "user_id", user_id
            ).eq("report_month", month_from.isoformat()).limit(1).execute().data
            if already:
                skipped += 1
                continue

            rows = _fetch_transactions(
                admin, user_id, month_from, month_to, "*, user_sources(name, source_type, account_identifier, account_identifier_position)"
            )
            if not rows:
                skipped += 1
                continue

            if sent >= max_sends:
                more = True
                break

            # Claim first. A duplicate-key error here means another run got there first.
            admin.table("monthly_report_sends").insert({
                "user_id": user_id,
                "report_month": month_from.isoformat(),
            }).execute()
            claimed = True

            # The name chosen on the Profile page lives in profiles.display_name.
            profile = admin.table("profiles").select("display_name").eq("id", user_id).limit(1).execute().data
            name = ((profile[0].get("display_name") if profile else None)
                    or (getattr(user, "user_metadata", {}) or {}).get("display_name")
                    or email.split("@")[0])

            prev_rows = _fetch_transactions(admin, user_id, prev_from, prev_to, "amount, category")
            prev_spend = sum(float(r["amount"] or 0) for r in prev_rows if r.get("category") == "expense")

            pdf = build_report_pdf(name, month_from, month_to, rows, prev_spend)
            _send_report_email(email, name, month_from, pdf)
            sent += 1
        except Exception as exc:
            if claimed:
                try:
                    admin.table("monthly_report_sends").delete().eq(
                        "user_id", user_id
                    ).eq("report_month", month_from.isoformat()).execute()
                except Exception:
                    app.logger.exception("Could not release report claim for %s", user_id)
            if "duplicate" in str(exc).lower() or "unique" in str(exc).lower():
                skipped += 1
            else:
                failed += 1
                app.logger.exception("Monthly report failed for user %s", user_id)

    return {
        "sent": sent, "skipped": skipped, "failed": failed, "more": more,
        "report_month": month_from.isoformat(),
    }


@app.route("/internal/monthly-reports", methods=["POST"])
def monthly_reports_cron():
    """Cron endpoint. Protect with a long random secret; never expose the service key."""
    if not MONTHLY_REPORT_CRON_SECRET:
        return jsonify(error="Cron endpoint is not configured."), 503

    supplied = request.headers.get("X-Minto-Cron-Secret", "")
    # Compare as bytes: comparing non-ASCII text would raise instead of failing.
    if not secrets.compare_digest(supplied.encode("utf-8"), MONTHLY_REPORT_CRON_SECRET.encode("utf-8")):
        return jsonify(error="Unauthorized."), 401

    try:
        return jsonify(send_monthly_reports())
    except Exception:
        app.logger.exception("Monthly report run failed")
        return jsonify(error="Monthly report run failed. See the server logs."), 500


@app.route("/info")
def info():
    return render_template("info.html")


@app.route("/privacy")
def privacy_policy():
    return render_template("privacy.html")


@app.route("/terms")
def terms_conditions():
    return render_template("terms.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/net-worth", methods=["GET", "POST"])
@login_required
def net_worth():
    client = get_user_client()
    user_id = session["user_id"]
    service = get_service_client()

    if service is None:
        flash("Net Worth protection needs SUPABASE_SERVICE_ROLE_KEY on the server.")
        return redirect(url_for("dashboard"))

    password_configured = net_worth_password_hash_exists()

    if request.method == "POST":
        action = request.form.get("action")

        if action == "setup-password":
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")
            if len(password) < 8:
                flash("Use a Net Worth password with at least 8 characters.")
            elif password != confirm:
                flash("The passwords do not match.")
            else:
                try:
                    service.table("net_worth_security").upsert({
                        "user_id": user_id,
                        "password_hash": generate_password_hash(password),
                    }).execute()
                    unlock_net_worth_session()
                    flash("Net Worth password created.")
                except Exception:
                    app.logger.exception("Could not save Net Worth password")
                    flash("Couldn't create the Net Worth password. Please run the database update first.")
            return redirect(url_for("net_worth"))

        if action == "unlock":
            password = request.form.get("password", "")
            try:
                rows = service.table("net_worth_security").select(
                    "password_hash"
                ).eq("user_id", user_id).limit(1).execute().data
                password_hash = rows[0]["password_hash"] if rows else None
                if password_hash and check_password_hash(password_hash, password):
                    unlock_net_worth_session()
                    flash("Net Worth unlocked for 15 minutes.")
                else:
                    flash("Incorrect Net Worth password.")
            except Exception:
                app.logger.exception("Could not verify Net Worth password")
                flash("Couldn't unlock Net Worth. Please try again.")
            return redirect(url_for("net_worth"))

        if action == "lock":
            lock_net_worth_session()
            return redirect(url_for("net_worth"))

        if not net_worth_is_unlocked():
            flash("Unlock Net Worth before changing its data.")
            return redirect(url_for("net_worth"))

        if action == "change-password":
            current_password = request.form.get("current_password", "")
            new_password = request.form.get("new_password", "")
            confirm = request.form.get("confirm_password", "")
            try:
                rows = service.table("net_worth_security").select(
                    "password_hash"
                ).eq("user_id", user_id).limit(1).execute().data
                stored_hash = rows[0]["password_hash"] if rows else None
                if not stored_hash or not check_password_hash(stored_hash, current_password):
                    flash("Current Net Worth password is incorrect.")
                elif len(new_password) < 8:
                    flash("Use a new Net Worth password with at least 8 characters.")
                elif new_password != confirm:
                    flash("The new passwords do not match.")
                else:
                    service.table("net_worth_security").update({
                        "password_hash": generate_password_hash(new_password),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }).eq("user_id", user_id).execute()
                    unlock_net_worth_session()
                    flash("Net Worth password changed.")
            except Exception:
                app.logger.exception("Could not change Net Worth password")
                flash("Couldn't change the Net Worth password.")
            return redirect(url_for("net_worth"))

        data_actions = {
            "soft-delete-personal-finance": ("personal_finance", "delete", "DELETE PERSONAL FINANCE"),
            "soft-delete-net-worth": ("net_worth", "delete", "DELETE NET WORTH"),
            "restore-personal-finance": ("personal_finance", "restore", "RESTORE PERSONAL FINANCE"),
            "restore-net-worth": ("net_worth", "restore", "RESTORE NET WORTH"),
        }
        if action in data_actions:
            data_type, operation, expected_phrase = data_actions[action]
            current_password = request.form.get("net_worth_password", "")
            confirmation = " ".join(request.form.get("confirm_phrase", "").upper().split())
            try:
                password_rows = (
                    service.table("net_worth_security")
                    .select("password_hash")
                    .eq("user_id", user_id)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                stored_hash = password_rows[0].get("password_hash") if password_rows else None
                if not stored_hash or not check_password_hash(stored_hash, current_password):
                    flash("The Net Worth password is incorrect.")
                elif confirmation != expected_phrase:
                    flash(f'Type "{expected_phrase}" exactly to confirm.')
                else:
                    rpc_name = (
                        "soft_delete_my_personal_data"
                        if operation == "delete"
                        else "restore_my_personal_data"
                    )
                    rpc_data = client.rpc(rpc_name, {"p_data_type": data_type}).execute().data
                    if isinstance(rpc_data, list) and rpc_data:
                        rpc_data = rpc_data[0]
                    if isinstance(rpc_data, str):
                        try:
                            rpc_data = json.loads(rpc_data)
                        except (TypeError, ValueError):
                            pass
                    if isinstance(rpc_data, dict) and rpc_name in rpc_data:
                        rpc_data = rpc_data[rpc_name]

                    result_key = "archived" if operation == "delete" else "restored"
                    if isinstance(rpc_data, dict) and not rpc_data.get(result_key, False):
                        flash("There is no matching data to clear or restore.")
                    elif operation == "delete":
                        flash("That data was soft-deleted. You can restore it from this page.")
                    else:
                        flash("That data set was restored.")
            except Exception:
                app.logger.exception("Could not process personal data soft deletion or restore")
                flash(
                    "Couldn't complete that request. Make sure the personal-data recovery "
                    "database migration has been applied, then try again."
                )
            return redirect(url_for("net_worth"))

        if action == "add-item":
            name = " ".join(request.form.get("name", "").split())[:80]
            item_type = request.form.get("item_type")
            category = request.form.get("category")
            amount = parse_money(request.form.get("amount"), allow_zero=True)
            item_date = parse_iso_date(request.form.get("as_of_date")) or datetime.now(APP_TZ).date()
            notes = (request.form.get("notes") or "").strip()[:300] or None
            allowed_categories = {
                "asset": {
                    "cash", "investment", "gold", "vehicle", "property",
                    "fixed_deposit", "recurring_deposit", "ppf_nps",
                    "loan_receivable", "other",
                },
                "liability": {"loan_payable", "other"},
            }
            if (
                not name
                or item_type not in allowed_categories
                or category not in allowed_categories[item_type]
                or amount is None
                or amount < 0
            ):
                flash("Check the Net Worth item details.")
            else:
                try:
                    service.table("net_worth_items").insert({
                        "user_id": user_id,
                        "name": name,
                        "item_type": item_type,
                        "category": category,
                        "amount": amount,
                        "as_of_date": item_date.isoformat(),
                        "notes": notes,
                    }).execute()
                    flash(f"{name} added to Net Worth.")
                except Exception:
                    app.logger.exception("Could not add Net Worth item")
                    flash("Couldn't add that item. Please run the database update first.")
            return redirect(url_for("net_worth"))

        if action == "save-snapshot":
            try:
                savings, credit_cards, all_txns = compute_source_balances(client, user_id)
                items = get_net_worth_manual_items()
                snapshot_wealth = compute_net_worth(
                    all_txns, savings, credit_cards, items, get_trip_payables(client, user_id)
                )
                snapshot_date = parse_iso_date(request.form.get("snapshot_date")) or datetime.now(APP_TZ).date()
                service.table("net_worth_snapshots").upsert({
                    "user_id": user_id,
                    "snapshot_date": snapshot_date.isoformat(),
                    "net_worth": snapshot_wealth["net_worth"],
                    "notes": (request.form.get("snapshot_notes") or "").strip()[:300] or None,
                }).execute()
                flash(f"Net Worth snapshot saved for {snapshot_date.strftime('%d-%b-%Y').upper()}.")
            except Exception:
                app.logger.exception("Could not save Net Worth snapshot")
                flash("Couldn't save the snapshot. Please run the database update first.")
            return redirect(url_for("net_worth"))

        if action == "delete-item":
            item_id = request.form.get("item_id")
            if item_id and item_id.isdigit():
                try:
                    service.table("net_worth_items").delete().eq(
                        "id", int(item_id)
                    ).eq("user_id", user_id).execute()
                    flash("Net Worth item removed.")
                except Exception:
                    flash("Couldn't remove that item.")
            return redirect(url_for("net_worth"))

    unlocked = net_worth_is_unlocked()
    latest_finance_archive = None
    latest_net_worth_archive = None
    soft_delete_ready = False
    if unlocked:
        latest_finance_archive, finance_ready = get_latest_personal_data_archive("personal_finance")
        latest_net_worth_archive, net_worth_ready = get_latest_personal_data_archive("net_worth")
        soft_delete_ready = finance_ready and net_worth_ready
    manual_items = get_net_worth_manual_items() if unlocked else []
    savings, credit_cards, all_txns = compute_source_balances(client, user_id)
    trip_payables = get_trip_payables(client, user_id) if unlocked else 0
    wealth = compute_net_worth(all_txns, savings, credit_cards, manual_items, trip_payables) if unlocked else None
    cc_loans = get_active_cc_loans(client, user_id)
    card_forecasts = get_credit_card_forecasts(credit_cards, all_txns, cc_loans=cc_loans)
    snapshots = get_net_worth_snapshots() if unlocked else []
    return render_template(
        "net_worth.html",
        password_configured=password_configured,
        unlocked=unlocked,
        wealth=wealth,
        manual_items=manual_items,
        card_forecasts=card_forecasts,
        snapshots=snapshots,
        latest_finance_archive=latest_finance_archive,
        latest_net_worth_archive=latest_net_worth_archive,
        soft_delete_ready=soft_delete_ready,
        today=datetime.now(APP_TZ).date().isoformat(),
    )


@app.route("/net-worth/lock", methods=["POST"])
@login_required
def lock_net_worth():
    lock_net_worth_session()
    return redirect(url_for("dashboard"))


def get_lending_summary(client, user_id, transaction_rows=None):
    """Return all-time per-person lending balances and known counterparties.

    Pass preloaded transaction rows to avoid a second history query when the
    caller already has the full transaction set.
    """
    if transaction_rows is None:
        rows = (
            client.table("transactions")
            .select("counterparty, amount, direction")
            .eq("user_id", user_id)
            .eq("category", "lending")
            .execute()
            .data
        )
    else:
        rows = (
            row for row in transaction_rows
            if row.get("category") == "lending"
        )

    lent_by_person = defaultdict(float)
    for t in rows:
        if not t.get("amount"):
            continue
        person = t.get("counterparty") or "Unspecified"
        lent_by_person[person] += float(t["amount"]) if t["direction"] == "out" else -float(t["amount"])

    known_names = sorted(lent_by_person.keys())
    outstanding = sorted(
        ({"name": n, "amount": a} for n, a in lent_by_person.items() if round(a, 2) != 0),
        key=lambda x: -x["amount"],
    )
    return known_names, outstanding


@app.route("/", methods=["GET", "POST"])
@login_required
def entry():
    client = get_user_client()
    user_id = session["user_id"]
    wants_json = wants_json_response()

    if request.method == "POST":
        raw_amount = request.form.get("amount")
        # Default to Out when the direction control is omitted or left unselected.
        direction = request.form.get("direction") or "out"
        category = request.form.get("category")
        expense_category = request.form.get("expense_category") or None
        investment_category = request.form.get("investment_category") or None
        counterparty = (request.form.get("counterparty") or "").strip() or None
        source_id = request.form.get("source_id") or None
        source_type_filter = request.form.get("source_type_filter")
        notes = (request.form.get("notes") or "").strip() or None
        raw_date = request.form.get("transaction_date") or None

        amount = parse_money(raw_amount)
        problem = None
        if amount is None:
            problem = "Enter an amount greater than zero."
        elif direction not in ENTRY_DIRECTIONS or category not in ENTRY_CATEGORIES:
            problem = "Choose In or Out and a transaction type."
        elif category == "expense" and not expense_category:
            problem = "Choose an expense category."
        elif category == "expense" and expense_category not in get_categories(client, user_id, "expense", FIXED_EXPENSE_CATEGORIES):
            problem = "Choose a valid expense category."
        elif category == "investment" and not investment_category:
            problem = "Choose an investment category."
        elif category == "investment" and investment_category not in get_categories(client, user_id, "investment", FIXED_INVESTMENT_CATEGORIES):
            problem = "Choose a valid investment category."
        elif category == "lending" and not counterparty:
            problem = "Add who the money was lent to or came back from."
        elif source_type_filter not in ("savings", "credit_card"):
            problem = "Choose whether this entry uses cash/bank or a card."
        elif raw_date and parse_iso_date(raw_date) is None:
            problem = "That date doesn't look right."
        elif category in ("expense", "income", "investment", "lending", "transfer") and not source_id:
            problem = "Choose a cash/bank account or card."
        elif source_id:
            try:
                selected_source_id = int(source_id)
                source_rows = (
                    client.table("user_sources")
                    .select("id, source_type")
                    .eq("user_id", user_id)
                    .eq("active", True)
                    .eq("id", selected_source_id)
                    .limit(1)
                    .execute()
                    .data
                )
                if not source_rows:
                    problem = "Pick one of your active accounts."
                elif (
                    (source_type_filter == "savings" and source_rows[0]["source_type"] not in ("savings", "cash"))
                    or
                    (source_type_filter == "credit_card" and source_rows[0]["source_type"] != "credit_card")
                ):
                    problem = "Choose an account matching the selected source type."
            except (TypeError, ValueError):
                problem = "Pick one of your accounts."
        if problem:
            if wants_json:
                return jsonify(ok=False, error=problem), 400
            flash(problem)
            return redirect(url_for("entry", **({"modal": "1"} if request.args.get("modal") == "1" else {})))

        transaction_row = {
            "direction": direction,
            "category": category,
            "expense_category": expense_category if category == "expense" else None,
            "investment_category": investment_category if category == "investment" else None,
            "counterparty": counterparty if category == "lending" else None,
            "source_id": int(source_id) if source_id else None,
            "amount": amount,
            "description": notes,
            "raw_text": notes,
        }
        if raw_date:
            transaction_row["transaction_date"] = raw_date
        # else: omitted entirely so the column's own DB default (today) applies —
        # explicitly sending null here would fail the not-null constraint.
        try:
            insert_entry_and_transaction(
                client,
                user_id,
                notes or f"{direction} {amount} {category}",
                transaction_row,
                idempotency_key=(request.form.get("submission_key") or "").strip() or None,
            )
        except Exception:
            if wants_json:
                return jsonify(ok=False, error="Couldn't save that entry. Please try again."), 500
            flash("Couldn't save that entry. Please try again.")
            return redirect(url_for("entry"))

        if wants_json:
            return jsonify(
                ok=True,
                message="Saved.",
                next_submission_key=str(uuid.uuid4()),
            )

        if request.args.get("modal") == "1":
            return redirect(url_for("entry", modal="1", saved="1"))
        flash("Saved.")
        return redirect(url_for("entry"))

    sources = (
        client.table("user_sources")
        .select("*")
        .eq("active", True)
        .order("name")
        .execute()
        .data
    )
    savings_sources = [s for s in sources if s["source_type"] in ("savings", "cash")]
    cc_sources = [s for s in sources if s["source_type"] == "credit_card"]
    known_counterparties, outstanding_loans = get_lending_summary(client, user_id)
    expense_categories, investment_categories = get_entry_categories(client, user_id)
    return render_template(
        "entry.html",
        savings_sources=savings_sources,
        cc_sources=cc_sources,
        known_counterparties=known_counterparties,
        outstanding_loans=outstanding_loans,
        expense_categories=expense_categories,
        investment_categories=investment_categories,
        today=datetime.now(APP_TZ).date().isoformat(),
        submission_key=str(uuid.uuid4()),
    )


@app.route("/pay-cc-bill", methods=["GET", "POST"])
@login_required
def pay_cc_bill():
    """Record a card payment as linked bank/cash -> card transfer legs.
    Optional CC Loan / EMI allocation reduces the separate loan balance while
    the transfer still reduces the card's actual outstanding amount."""
    client = get_user_client()
    user_id = session["user_id"]

    sources = (
        client.table("user_sources")
        .select("*")
        .eq("active", True)
        .order("name")
        .execute()
        .data
    )
    savings_sources = [s for s in sources if s["source_type"] in ("savings", "cash")]
    cc_sources = [s for s in sources if s["source_type"] == "credit_card"]
    cc_loans = get_active_cc_loans(client, user_id)
    latest_statements = {}
    try:
        statement_rows = client.table("credit_card_statements").select(
            "id,source_id,statement_date,billed_amount,paid_amount"
        ).eq("user_id", user_id).order("statement_date", desc=True).execute().data or []
        for statement in statement_rows:
            latest_statements.setdefault(statement["source_id"], statement)
    except Exception:
        app.logger.info("Credit-card statement history is not available for payment prefill.")

    for card in cc_sources:
        statement = latest_statements.get(card["id"])
        card["billed_remaining"] = max(
            round(float(statement.get("billed_amount") or 0) - float(statement.get("paid_amount") or 0), 2),
            0.0,
        ) if statement else 0.0
        card["billed_statement_date"] = statement.get("statement_date") if statement else None

    # First card payment asks whether it is for spending before Minto started.
    ask_previous_bill = not load_credit_card_setup_completed(client, user_id)

    def render_form():
        return render_template(
            "pay_cc_bill.html",
            savings_sources=savings_sources,
            cc_sources=cc_sources,
            cc_loans=cc_loans,
            ask_previous_bill=ask_previous_bill,
            form=request.form,
        )

    if request.method == "POST":
        amount = parse_money(request.form.get("amount"))
        from_source_id = request.form.get("from_source_id")
        to_source_id = request.form.get("to_source_id")
        notes = (request.form.get("notes") or "").strip() or None
        previous_card_bill = request.form.get("previous_card_bill")
        payment_type = request.form.get("payment_type") or "regular"

        pay_from_ids = {str(s["id"]) for s in savings_sources}
        card_ids = {str(s["id"]) for s in cc_sources}

        if amount is None:
            flash("Enter an amount greater than zero.")
            return render_form()
        if from_source_id not in pay_from_ids or to_source_id not in card_ids:
            flash("Pick an account to pay from and a card to pay off.")
            return render_form()
        if payment_type not in ("regular", "loan"):
            flash("Choose regular card bill or CC loan / EMI.")
            return render_form()
        if ask_previous_bill and previous_card_bill not in ("yes", "no"):
            flash("Say whether this bill is for spending from before you started using Minto.")
            return render_form()

        selected_loan = cc_loans.get(int(to_source_id)) if payment_type == "loan" else None
        if payment_type == "loan" and not selected_loan:
            flash("Set up a CC loan / EMI for this card first.")
            return render_form()

        if selected_loan:
            loan_outstanding = float(selected_loan.get("outstanding_amount") or 0)
            if amount > loan_outstanding:
                flash("The payment cannot be greater than the remaining CC loan balance.")
                return render_form()

        is_previous_card_bill = ask_previous_bill and previous_card_bill == "yes"
        selected_statement = latest_statements.get(int(to_source_id)) if payment_type == "regular" else None
        transfer_group = str(uuid.uuid4())
        description = notes or ("CC loan / EMI payment" if payment_type == "loan" else "Credit card bill payment")

        def leg(direction, source_id):
            fields = {
                "direction": direction,
                "category": "transfer",
                "source_id": int(source_id),
                "amount": amount,
                "description": description,
                "raw_text": description,
                "transfer_group": transfer_group,
            }
            if is_previous_card_bill:
                fields["is_previous_card_bill"] = True
            return insert_entry_and_transaction(client, user_id, description, fields)

        entry_ids = []
        try:
            entry_ids.append(leg("out", from_source_id))
            entry_ids.append(leg("in", to_source_id))

            if selected_loan:
                old_loan_outstanding = float(selected_loan.get("outstanding_amount") or 0)
                new_loan_outstanding = max(round(old_loan_outstanding - amount, 2), 0.0)

                client.table("credit_card_loans").update({
                    "outstanding_amount": new_loan_outstanding,
                    "active": new_loan_outstanding > 0,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }).eq("id", selected_loan["id"]).eq("user_id", user_id).execute()

                client.table("credit_card_loan_payments").insert({
                    "loan_id": selected_loan["id"],
                    "user_id": user_id,
                    "amount": amount,
                    "payment_date": datetime.now(APP_TZ).date().isoformat(),
                    "transfer_group": transfer_group,
                }).execute()
                if new_loan_outstanding <= 0:
                    client.table("fixed_expenses").update({"active": False}).eq(
                        "user_id", user_id
                    ).eq("loan_id", selected_loan["id"]).execute()

        except Exception:
            app.logger.exception("Could not record card payment")
            try:
                if selected_loan:
                    client.table("credit_card_loans").update({
                        "outstanding_amount": old_loan_outstanding,
                        "active": old_loan_outstanding > 0,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }).eq("id", selected_loan["id"]).eq("user_id", user_id).execute()
            except Exception:
                pass

            try:
                if entry_ids:
                    client.table("entries").delete().in_("id", entry_ids).eq("user_id", user_id).execute()
            except Exception:
                pass

            flash("Couldn't record the payment. Please try again.")
            return render_form()

        if selected_statement and amount > 0:
            try:
                old_paid = float(selected_statement.get("paid_amount") or 0)
                billed_total = float(selected_statement.get("billed_amount") or 0)
                new_paid = min(round(old_paid + amount, 2), billed_total)
                client.table("credit_card_statements").update({
                    "paid_amount": new_paid,
                }).eq("id", selected_statement["id"]).eq("user_id", user_id).execute()
            except Exception:
                app.logger.exception("Card payment was recorded but billed statement balance could not be updated")

        if ask_previous_bill:
            save_credit_card_setup_completed(client, user_id)

        if payment_type == "loan":
            flash("CC loan / EMI payment recorded. Bank balance, card outstanding and loan balance updated.")
        elif is_previous_card_bill:
            flash("Previous card bill recorded. It lowers your bank and card balances but is not counted as spending.")
        else:
            flash("Payment recorded. Bank and card balances both updated.")

        return redirect(url_for("sources"))

    return render_form()


@app.route("/categories/add", methods=["POST"])
@login_required
def add_category():
    """Adds a custom expense/investment category for this user only, on top
    of the fixed defaults everyone gets (see FIXED_EXPENSE_CATEGORIES /
    FIXED_INVESTMENT_CATEGORIES). Called via fetch() from the Add Entry page
    so a mid-entry category addition doesn't lose whatever else was already
    filled in on that form — hence a small JSON response instead of a
    redirect."""
    client = get_user_client()
    user_id = session["user_id"]
    kind = request.form.get("kind")
    name = (request.form.get("name") or "").strip().lower()

    if kind not in ("expense", "investment") or not name or name == "other":
        return {"ok": False, "error": "That's not a valid category name."}, 400

    try:
        client.table("user_categories").insert({
            "user_id": user_id,
            "kind": kind,
            "name": name,
        }).execute()
    except Exception:
        # Most likely already exists for this user (unique constraint on
        # user_id + kind + name) — not an error from their point of view.
        pass

    return {"ok": True, "name": name}


@app.route("/transactions/<int:entry_id>/delete", methods=["POST"])
@login_required
def delete_transaction(entry_id):
    """Deletes a transaction. If it's one leg of a linked transfer (a Pay CC
    Bill payment or a cash withdrawal), both legs are deleted together —
    removing just one would silently strand the other, leaving a balance
    that no longer reflects a real withdrawal or payment on either side."""
    client = get_user_client()
    user_id = session["user_id"]

    txn = (
        client.table("transactions")
        .select("id, transfer_group")
        .eq("id", entry_id)
        .eq("user_id", user_id)
        .execute()
        .data
    )
    if not txn:
        flash("That transaction wasn't found.")
        return redirect(request.referrer or url_for("dashboard"))

    transfer_group = txn[0].get("transfer_group")
    ids_to_delete = [entry_id]
    if transfer_group:
        paired = (
            client.table("transactions")
            .select("id")
            .eq("user_id", user_id)
            .eq("transfer_group", transfer_group)
            .execute()
            .data
        )
        ids_to_delete = [p["id"] for p in paired]

    for tid in ids_to_delete:
        # If this transaction came from a fixed expense, removing the actual
        # transaction should make the monthly commitment payable again.
        try:
            client.table("fixed_expense_payments").delete().eq("transaction_id", tid).eq("user_id", user_id).execute()
        except Exception:
            # Older databases may not have the fixed-expense tables yet.
            pass
        # Deleting the entries row cascades to its transactions row too.
        client.table("entries").delete().eq("id", tid).eq("user_id", user_id).execute()

    flash("Deleted both linked legs of that transfer." if len(ids_to_delete) > 1 else "Transaction deleted.")
    return redirect(request.referrer or url_for("dashboard"))


# ---------------------------------------------------------------------------
# Trips: a shared-expense splitter, separate from sources/balances on purpose.
# All money math below is done in whole paise (integers) so splits always add
# up to exactly the expense total, with no float drift like 33.33 x 3 = 99.99.
# ---------------------------------------------------------------------------

def _to_paise(value):
    return int(round(float(value) * 100))


def split_equally_paise(total_paise, names):
    """Divides total_paise among names as evenly as whole paise allow. When it
    doesn't divide cleanly, the leftover paise go one each to the first names
    in the list, so the shares always sum to exactly the total."""
    base, remainder = divmod(total_paise, len(names))
    return {name: base + (1 if i < remainder else 0) for i, name in enumerate(names)}


def compute_trip_summary(names, expenses, splits):
    """Per person: what they paid out of pocket, what their share of all the
    expenses came to, and the difference (net). Positive net means the group
    owes them; negative means they owe the group."""
    paid = {n: 0 for n in names}
    owed = {n: 0 for n in names}
    for e in expenses:
        if e["paid_by"] in paid:
            paid[e["paid_by"]] += _to_paise(e["amount"])
    for s in splits:
        if s["participant_name"] in owed:
            owed[s["participant_name"]] += _to_paise(s["share_amount"])
    net = {n: paid[n] - owed[n] for n in names}
    return paid, owed, net


def simplify_settlements(net_paise):
    """Turns each person's net position into the fewest payments that settle
    everyone: the biggest debtor pays the biggest creditor as much as either
    can cover, and so on down the line. For N people that's at most N-1
    payments, instead of everyone paying everyone they individually owe."""
    creditors = sorted(([n, v] for n, v in net_paise.items() if v > 0), key=lambda x: -x[1])
    debtors = sorted(([n, -v] for n, v in net_paise.items() if v < 0), key=lambda x: -x[1])
    payments = []
    i = j = 0
    while i < len(creditors) and j < len(debtors):
        amount = min(creditors[i][1], debtors[j][1])
        payments.append({"from": debtors[j][0], "to": creditors[i][0], "amount": amount / 100})
        creditors[i][1] -= amount
        debtors[j][1] -= amount
        if creditors[i][1] == 0:
            i += 1
        if debtors[j][1] == 0:
            j += 1
    return payments


def parse_friend_names(raw):
    """'Rohan, Priya\\nAman' -> ['Rohan', 'Priya', 'Aman']. Drops blanks and
    duplicates (case-insensitive), and any name that would clash with the
    implicit 'You' member every trip already has."""
    names, seen = [], {"you"}
    for part in raw.replace("\n", ",").split(","):
        name = part.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return names


def get_accessible_trip_rows(client, user_id, columns="id, name, is_group, active, created_at, destination, start_date, end_date, budget, status"):
    """Return only trips owned by the user or explicitly joined through an active Minto membership.

    Keep this authorization check in the application as defense in depth; it must
    not depend solely on RLS being enabled in Supabase.
    """
    owned_rows = (
        client.table("trips")
        .select(columns)
        .eq("user_id", user_id)
        .execute()
        .data
        or []
    )

    membership_rows = (
        client.table("trip_members")
        .select("trip_id")
        .eq("user_id", user_id)
        .eq("active", True)
        .execute()
        .data
        or []
    )
    member_trip_ids = list({row.get("trip_id") for row in membership_rows if row.get("trip_id") is not None})
    owned_ids = {row.get("id") for row in owned_rows}
    additional_ids = [trip_id for trip_id in member_trip_ids if trip_id not in owned_ids]

    shared_rows = []
    if additional_ids:
        shared_rows = (
            client.table("trips")
            .select(columns)
            .in_("id", additional_ids)
            .execute()
            .data
            or []
        )

    # Membership is checked against the authenticated user's ID above, not
    # merely against trip IDs supplied by the browser.
    by_id = {row["id"]: dict(row) for row in [*owned_rows, *shared_rows] if row.get("id") is not None}
    return sorted(
        by_id.values(),
        key=lambda row: row.get("created_at") or "",
        reverse=True,
    )


def get_trip_or_none(client, user_id, trip_id):
    """Return a trip only when the current user owns it or is an active member."""
    try:
        target_id = int(trip_id)
    except (TypeError, ValueError):
        return None
    for trip in get_accessible_trip_rows(client, user_id):
        if trip.get("id") == target_id:
            return trip
    return None


def current_trip_member_id(client, trip_id):
    rows = client.rpc("current_trip_member_id", {"p_trip_id": trip_id}).execute().data
    if isinstance(rows, list):
        return rows[0] if rows else None
    return rows


def is_trip_owner(client, trip_id):
    result = client.rpc("is_trip_owner", {"p_trip_id": trip_id}).execute().data
    return bool(result[0] if isinstance(result, list) and result else result)


def get_trip_expense_permissions(client, trip_id):
    rows = client.rpc("current_trip_expense_permissions", {"p_trip_id": trip_id}).execute().data or []
    return {row["expense_id"]: row for row in rows}


def get_trip_share_links(client, trip_id):
    rows = client.rpc("current_trip_share_links", {"p_trip_id": trip_id}).execute().data or []
    return {row["share_id"]: row for row in rows}


def get_trip_settlement_links(client, trip_id):
    rows = client.rpc("current_trip_settlement_links", {"p_trip_id": trip_id}).execute().data or []
    return {row["settlement_id"]: row for row in rows}


def trip_rpc(client, name, args):
    """Call a trip RPC and return its scalar result where possible."""
    result = client.rpc(name, args).execute().data
    if isinstance(result, list) and len(result) == 1:
        return result[0]
    return result


def trip_action_error(exc, fallback):
    """Return a short public error without exposing PostgREST/SQL internals."""
    message = str(exc).lower()
    known = (
        ("archived trips are read-only", "Archived trips are read-only."),
        ("choose an account for this personal expense", "Choose an expense account in Profile or select one here."),
        ("choose an account to receive the payment", "Choose the account where you received the payment."),
        ("choose the account used to pay", "Choose the account used to pay."),
        ("choose an active account that belongs to you", "Choose one of your active accounts."),
        ("only the person paying can mark this paid", "Only the person paying can mark this settlement paid."),
        ("only the recipient can record this receipt", "Only the recipient can record this receipt."),
        ("that expense share is not yours", "That share is not assigned to your account."),
        ("this share was rejected", "This share was rejected. Ask the payer to reassign it."),
        ("only the payer can reassign", "Only the person who added the expense can reassign this share."),
        ("only the trip owner can add members", "Only the trip owner can add members."),
        ("add this person as a minto friend first", "Add this person as a Minto friend before inviting them to the trip."),
        ("no minto user found", "No Minto user found. Check the username and try again."),
        ("larger than the current balance", "That amount is larger than the current balance between these members."),
    )
    for needle, safe_message in known:
        if needle in message:
            return safe_message
    return fallback


def get_active_sources(client):
    return client.table("user_sources").select("id, name, source_type, account_identifier, account_identifier_position").eq("active", True).order("name").execute().data


def get_trip_payables(client, user_id):
    """Accepted trip shares that are still owed by this account."""
    try:
        result = client.rpc("current_trip_payables").execute().data
        if isinstance(result, list):
            result = result[0] if result else 0
        return float(result or 0)
    except Exception:
        app.logger.exception("Could not load trip payables")
        return 0


@app.route("/mode", methods=["GET", "POST"])
@login_required
def set_mode():
    mode = request.values.get("mode")
    if mode in MODES:
        session["mode"] = mode
        save_mode(get_user_client(), session["user_id"], mode)
    return redirect(home_url())


@app.route("/trip-home")
@login_required
def trip_home():
    """Open a trip directly only when it is active.

    Planned and completed trips stay in the trips list until the user
    deliberately opens one. This keeps switching into Trip mode from
    unexpectedly opening a trip that has not started yet.
    """
    client = get_user_client()
    user_id = session["user_id"]

    active_trip_id = session.get("active_trip")
    if active_trip_id:
        active_trip = get_trip_or_none(client, user_id, active_trip_id)
        if active_trip and active_trip.get("status") == "active":
            return redirect(url_for("trip_detail", trip_id=active_trip_id))
    session.pop("active_trip", None)

    trips = get_accessible_trip_rows(client, user_id, "id, created_at, status")
    active_trips = [trip for trip in trips if trip.get("status") == "active"]
    if active_trips:
        return redirect(url_for("trip_detail", trip_id=active_trips[0]["id"]))
    return redirect(url_for("trips"))


def get_trip_people(client, user_id, trip_id):
    """Return safe member snapshots and stable member-id/name mappings."""
    current_id = current_trip_member_id(client, trip_id)
    members = (
        client.table("trip_members")
        .select("id, trip_id, guest_name, display_name, profile_emoji, role, active, removed_at")
        .eq("trip_id", trip_id)
        .order("id")
        .execute()
        .data
    )
    for member in members:
        member["name"] = "You" if member["id"] == current_id else member.get("display_name") or member.get("guest_name") or "Trip member"
        member["is_you"] = member["id"] == current_id
        member["is_minto"] = member.get("guest_name") is None
    active = [m for m in members if m.get("active")]
    friends = [m for m in active if not m.get("is_you")]
    people = {str(m["id"]): m["name"] for m in active}
    return friends, people, members, current_id


def get_trip_settlement_rows(client, user_id, trip_id):
    rows = (
        client.table("trip_settlements")
        .select("id, trip_id, user_id, from_person, to_person, amount, settlement_date, status, paid_at, created_at, from_member_id, to_member_id, received_at, is_advance, note")
        .eq("trip_id", trip_id)
        .order("settlement_date", desc=True)
        .order("id", desc=True)
        .execute()
        .data
    )
    links = get_trip_settlement_links(client, trip_id)
    for row in rows:
        row.update(links.get(row["id"], {}))
        row["can_delete_advance"] = bool(row.get("is_advance") and row.get("user_id") == user_id)
    return rows


def apply_paid_trip_settlements(net_paise, settlement_rows):
    """Reduce expense-derived balances by settlements that are actually paid.
    Pending settlements remain visible but deliberately do not change the debt."""
    for s in settlement_rows:
        if s.get("status") != "paid":
            continue
        amount = _to_paise(s.get("amount"))
        from_person = s.get("from_person")
        to_person = s.get("to_person")
        if amount <= 0 or from_person not in net_paise or to_person not in net_paise:
            continue
        net_paise[from_person] -= amount
        net_paise[to_person] += amount
    return net_paise


def trip_date_summary(trip, today):
    start = parse_iso_date(trip.get("start_date"))
    end = parse_iso_date(trip.get("end_date"))
    days = None
    days_left = None
    if start and end:
        days = (end - start).days + 1
        days_left = max((end - today).days, 0)
    elif start:
        days_left = max((start - today).days, 0)
    return {
        "start": start,
        "end": end,
        "days": days,
        "days_left": days_left,
    }


def trip_status_label(status):
    return {
        "planned": "Planned",
        "active": "Active",
        "completed": "Completed",
        "archived": "Archived",
    }.get(status, "Active")


def build_trip_expense_form(client, user_id, trip, require_source=True):
    """Validate the add/edit form and return its normalized expense data."""
    description = (request.form.get("description") or "").strip()
    amount = parse_money(request.form.get("amount"))
    category = (request.form.get("category") or "other").strip().lower()
    expense_date = parse_iso_date(request.form.get("expense_date")) or datetime.now(APP_TZ).date()

    if not description:
        return None, None, "An expense needs a description."
    if amount is None:
        return None, None, "Enter a valid amount greater than zero."
    if category not in TRIP_EXPENSE_CATEGORY_KEYS:
        return None, None, "Pick a valid expense category."

    payer_name = "You"
    shares = None
    payer_member_id = None
    source_id = None

    if trip["is_group"]:
        friends, people, members, current_id = get_trip_people(client, user_id, trip["id"])
        active_members = [m for m in members if m.get("active")]
        member_by_id = {str(m["id"]): m for m in active_members}
        payer = member_by_id.get(str(request.form.get("paid_by") or current_id))
        if not payer:
            return None, None, "Pick who paid."
        payer_member_id = payer["id"]
        payer_name = payer["name"]
        if payer.get("is_you"):
            try:
                source_id = int(request.form.get("source_id") or 0)
            except (TypeError, ValueError):
                source_id = 0
            if source_id <= 0 and require_source:
                return None, None, "Choose the account used to pay."
            if source_id <= 0:
                source_id = None
        elif payer.get("is_minto"):
            return None, None, "Only the person who paid can add a Minto member's linked expense."

        split_type = request.form.get("split_type", "equal")
        if split_type == "equal":
            shares = {int(mid): share for mid, share in split_equally_paise(_to_paise(amount), {str(m["id"]): m["name"] for m in active_members}).items()}
        elif split_type == "subset":
            chosen = [member_by_id[k] for k in request.form.getlist("split_with") if k in member_by_id]
            if not chosen:
                return None, None, "Pick at least one person to split this between."
            shares = {int(mid): share for mid, share in split_equally_paise(_to_paise(amount), {str(m["id"]): m["name"] for m in chosen}).items()}
        elif split_type == "custom":
            shares = {}
            for member in active_members:
                key = str(member["id"])
                raw = (request.form.get(f"share_{key}") or "").strip()
                if not raw:
                    continue
                try:
                    paise = _to_paise(raw)
                except (TypeError, ValueError):
                    return None, None, f"'{raw}' isn't a valid amount."
                if paise < 0:
                    return None, None, "Custom amounts can't be negative."
                if paise > 0:
                    shares[int(member["id"])] = paise
            if sum(shares.values()) != _to_paise(amount):
                return (
                    None,
                    None,
                    f"The custom amounts add up to {sum(shares.values()) / 100:.2f}, "
                    f"but the expense is {amount:.2f}. They need to match.",
                )
        else:
            return None, None, "Pick how to split this expense."

    payload = {
        "description": description,
        "amount": amount,
        "paid_by": payer_name,
        "category": category,
        "expense_date": expense_date.isoformat(),
    }
    if trip["is_group"]:
        payload["payer_member_id"] = payer_member_id
        payload["source_id"] = source_id
    return payload, shares, None


def load_trip_financials(client, user_id, trip_id):
    """Load the full trip ledger needed for settlement validation and totals."""
    expenses = (
        client.table("trip_expenses")
        .select("id, trip_id, description, amount, paid_by, expense_date, category, created_at, payer_member_id")
        .eq("trip_id", trip_id)
        .order("expense_date", desc=True)
        .order("id", desc=True)
        .execute()
        .data
    )
    expense_ids = [e["id"] for e in expenses]
    splits = []
    shares = []
    if expense_ids:
        splits = (
            client.table("trip_expense_splits")
            .select("id, trip_expense_id, participant_name, share_amount, trip_member_id")
            .in_("trip_expense_id", expense_ids)
            .execute()
            .data
        )
        shares = client.table("trip_expense_shares").select("id, trip_expense_id, trip_member_id, amount, status, created_at, responded_at").in_("trip_expense_id", expense_ids).execute().data
    settlement_rows = get_trip_settlement_rows(client, user_id, trip_id)
    friends, people, members, current_id = get_trip_people(client, user_id, trip_id)
    paid, owed, net = calculate_trip_balances(members, expenses, shares, settlement_rows, splits)
    return {
        "expenses": expenses,
        "splits": splits,
        "shares": shares,
        "settlements": settlement_rows,
        "friends": friends,
        "people": people,
        "members": members,
        "current_member_id": current_id,
        "paid": paid,
        "owed": owed,
        "net": net,
    }


@app.route("/trips", methods=["GET", "POST"])
@login_required
def trips():
    def log_trips_stage(stage, started_at):
        app.logger.info(
            "trips_stage=%s elapsed_ms=%.1f",
            stage,
            (time.perf_counter() - started_at) * 1000,
        )

    stage_started = time.perf_counter()
    client = get_user_client()
    log_trips_stage("client_setup", stage_started)
    user_id = session["user_id"]
    today = datetime.now(APP_TZ).date()

    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        destination = (request.form.get("destination") or "").strip() or None
        start_date = parse_iso_date(request.form.get("start_date"))
        end_date = parse_iso_date(request.form.get("end_date"))
        budget = parse_money(request.form.get("budget"), allow_zero=True)

        if not name:
            flash("Give the trip a name.")
            return redirect(url_for("trips"))
        if request.form.get("start_date") and start_date is None:
            flash("Use DD-MON-YYYY for the trip start date.")
            return redirect(url_for("trips"))
        if request.form.get("end_date") and end_date is None:
            flash("Use DD-MON-YYYY for the trip end date.")
            return redirect(url_for("trips"))
        if start_date and end_date and end_date < start_date:
            flash("The trip end date cannot be before the start date.")
            return redirect(url_for("trips"))
        if request.form.get("budget") and budget is None:
            flash("Enter a valid trip budget.")
            return redirect(url_for("trips"))

        status = "planned" if start_date and start_date > today else "active"
        created = client.table("trips").insert({
            "user_id": user_id,
            "name": name,
            "destination": destination,
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "budget": budget,
            "is_group": request.form.get("trip_type") == "group",
            "status": status,
            "active": True,
        }).select("id").execute()
        trip_id = created.data[0]["id"]

        if request.form.get("trip_type") == "group":
            friend_names = parse_friend_names(request.form.get("guest_names") or request.form.get("friends") or "")
            if friend_names:
                try:
                    client.table("trip_members").insert([
                        {"trip_id": trip_id, "guest_name": n, "display_name": n, "role": "member"}
                        for n in friend_names
                    ]).select("id").execute()
                except Exception:
                    flash("The trip was created, but the members list couldn't be saved. Add them below.")
            for username in parse_friend_names(request.form.get("friend_usernames") or ""):
                try:
                    trip_rpc(client, "add_trip_minto_member", {"p_trip_id": trip_id, "p_username": username})
                except Exception as e:
                    app.logger.info("Trip friend invite failed: %s", e)
                    flash(f"Could not add @{username}. Confirm the username and that you are Minto friends.")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    stage_started = time.perf_counter()
    trip_rows = get_accessible_trip_rows(
        client,
        user_id,
        "id, user_id, name, is_group, active, created_at, destination, start_date, end_date, budget, status",
    )
    log_trips_stage("trips_query", stage_started)

    # Resolve trip owners in batches. Some older accounts may not have a
    # username yet, so also load their profile display name as a truthful fallback.
    owner_ids = list({str(t.get("user_id")) for t in trip_rows if t.get("user_id")})
    owner_usernames = {}
    owner_display_names = {}
    if owner_ids:
        try:
            owner_profiles = (
                client.table("profiles")
                .select("id, username, display_name")
                .in_("id", owner_ids)
                .execute()
                .data
                or []
            )
            owner_usernames = {
                str(profile["id"]): profile.get("username")
                for profile in owner_profiles
                if profile.get("id") and profile.get("username")
            }
            owner_display_names = {
                str(profile["id"]): profile.get("display_name")
                for profile in owner_profiles
                if profile.get("id") and profile.get("display_name")
            }
            missing_profiles = set(owner_ids) - {
                str(profile["id"]) for profile in owner_profiles if profile.get("id")
            }
            if missing_profiles:
                # Profile visibility is optional for shared trips. Keep the
                # fallback silent at warning level so every Trips page load
                # does not flood Railway logs with the same expected RLS result.
                app.logger.debug(
                    "Trip owner profile details unavailable for %d owner(s)",
                    len(missing_profiles),
                )
        except Exception:
            app.logger.exception("Could not load trip owner profiles")
    for trip in trip_rows:
        owner_id = str(trip.get("user_id"))
        trip["owner_username"] = owner_usernames.get(owner_id)
        trip["owner_display_name"] = owner_display_names.get(owner_id)

    trip_ids = [trip["id"] for trip in trip_rows]
    stage_started = time.perf_counter()
    if trip_ids:
        expense_rows = (
            client.table("trip_expenses")
            .select("trip_id, amount")
            .in_("trip_id", trip_ids)
            .execute()
            .data
            or []
        )
    else:
        expense_rows = []
    log_trips_stage("trip_expenses_query", stage_started)

    stage_started = time.perf_counter()
    if trip_ids:
        member_rows = (
            client.table("trip_members")
            .select("trip_id")
            .in_("trip_id", trip_ids)
            .eq("active", True)
            .execute()
            .data
            or []
        )
    else:
        member_rows = []
    log_trips_stage("trip_members_query", stage_started)
    totals = defaultdict(int)
    for e in expense_rows:
        totals[e["trip_id"]] += _to_paise(e["amount"])
    friend_counts = defaultdict(int)
    for f in member_rows:
        friend_counts[f["trip_id"]] += 1
    stage_started = time.perf_counter()
    for t in trip_rows:
        t["total"] = totals[t["id"]] / 100
        t["friend_count"] = max(friend_counts[t["id"]] - 1, 0)
        t["date_summary"] = trip_date_summary(t, today)
        budget = float(t.get("budget") or 0)
        t["budget_remaining"] = max(budget - t["total"], 0) if budget > 0 else None
        t["budget_pct"] = min(round((t["total"] / budget) * 100, 1), 100) if budget > 0 else None
        t["status_label"] = trip_status_label(t.get("status"))
        # get_accessible_trip_rows returns rows owned by this user or joined
        # through an active membership. The trip owner is trips.user_id, so
        # this avoids one is_trip_owner RPC round-trip for every listed trip.
        t["is_owner"] = str(t.get("user_id")) == str(user_id)
    log_trips_stage("trip_list_calculations_and_owner_checks", stage_started)

    stage_started = time.perf_counter()
    response = render_template("trips.html", trips=trip_rows, today=today.isoformat())
    log_trips_stage("template_render", stage_started)
    return response


@app.route("/trips/<int:trip_id>/update", methods=["POST"])
@login_required
def update_trip(trip_id):
    client = get_user_client()
    user_id = session["user_id"]
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))
    if not is_trip_owner(client, trip_id):
        flash("Only the trip owner can change trip settings.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    name = (request.form.get("name") or "").strip()
    destination = (request.form.get("destination") or "").strip() or None
    start_date = parse_iso_date(request.form.get("start_date"))
    end_date = parse_iso_date(request.form.get("end_date"))
    budget = parse_money(request.form.get("budget"), allow_zero=True)
    status = request.form.get("status")

    if not name:
        flash("Give the trip a name.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    if request.form.get("start_date") and start_date is None:
        flash("Use DD-MON-YYYY for the trip start date.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    if request.form.get("end_date") and end_date is None:
        flash("Use DD-MON-YYYY for the trip end date.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    if start_date and end_date and end_date < start_date:
        flash("The trip end date cannot be before the start date.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    if request.form.get("budget") and budget is None:
        flash("Enter a valid trip budget.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    if status not in ("planned", "active", "completed", "archived"):
        flash("Pick a valid trip status.")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    client.table("trips").update({
        "name": name,
        "destination": destination,
        "start_date": start_date.isoformat() if start_date else None,
        "end_date": end_date.isoformat() if end_date else None,
        "budget": budget,
        "status": status,
        "active": status != "archived",
    }).eq("id", trip_id).select("id").execute()

    flash("Trip details updated.")
    return redirect(url_for("trip_detail", trip_id=trip_id))


@app.route("/trips/<int:trip_id>/friends", methods=["POST"])
@login_required
def add_trip_friends(trip_id):
    client = get_user_client()
    user_id = session["user_id"]
    trip = get_trip_or_none(client, user_id, trip_id)

    if not trip or not trip["is_group"]:
        flash("That trip wasn't found, or it's a solo trip.")
        return redirect(url_for("trips"))
    if not is_trip_owner(client, trip_id):
        flash("Only the trip owner can manage trip members.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    guest_names = parse_friend_names(request.form.get("guest_names") or request.form.get("friends") or "")
    existing = {m.get("guest_name", "").casefold() for m in client.table("trip_members").select("guest_name").eq("trip_id", trip_id).execute().data if m.get("guest_name")}
    new_names = [n for n in guest_names if n.casefold() not in existing]
    if new_names:
        client.table("trip_members").insert([
            {"trip_id": trip_id, "guest_name": n, "display_name": n, "role": "member"} for n in new_names
        ]).select("id").execute()
    usernames = parse_friend_names(request.form.get("friend_usernames") or "")
    for username in usernames:
        try:
            trip_rpc(client, "add_trip_minto_member", {"p_trip_id": trip_id, "p_username": username})
        except Exception as e:
            app.logger.info("Trip friend invite failed: %s", e)
            flash(f"Could not add @{username}. Confirm the username and that you are Minto friends.")
    if not new_names and not usernames:
        flash("Enter a guest name or a Minto friend username.")
    return redirect(url_for("trip_detail", trip_id=trip_id))


@app.route("/trips/<int:trip_id>/friends/<int:friend_id>/delete", methods=["POST"])
@login_required
def remove_trip_friend(trip_id, friend_id):
    client = get_user_client()
    user_id = session["user_id"]
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))
    if not is_trip_owner(client, trip_id):
        flash("Only the trip owner can remove trip members.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    friend_rows = (
        client.table("trip_members")
        .select("id, display_name, guest_name, role, active")
        .eq("id", friend_id)
        .eq("trip_id", trip_id)
        .execute()
        .data
    )
    if not friend_rows or friend_rows[0].get("role") == "owner" or not friend_rows[0].get("active"):
        flash("That member wasn't found.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    name = friend_rows[0].get("display_name") or friend_rows[0].get("guest_name") or "Member"
    client.table("trip_members").update({"active": False, "removed_at": datetime.now(timezone.utc).isoformat()}).eq("id", friend_id).eq("trip_id", trip_id).select("id").execute()
    flash(f"{name} was removed. Their past shares and settlements remain in the trip history.")
    return redirect(url_for("trip_detail", trip_id=trip_id))


@app.route("/trips/<int:trip_id>/expenses", methods=["POST"])
@login_required
def add_trip_expense(trip_id):
    client = get_user_client()
    user_id = session["user_id"]
    back = redirect(url_for("trip_detail", trip_id=trip_id))

    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return back

    payload, shares, error = build_trip_expense_form(client, user_id, trip, require_source=False)
    if error:
        flash(error)
        return back

    try:
        if trip["is_group"]:
            expense_id = trip_rpc(client, "create_shared_trip_expense", {
                "p_trip_id": trip_id,
                "p_description": payload["description"],
                "p_amount": payload["amount"],
                "p_category": payload["category"],
                "p_expense_date": payload["expense_date"],
                "p_payer_member_id": payload["payer_member_id"],
                "p_source_id": payload["source_id"],
                "p_shares": [
                    {"member_id": member_id, "amount": paise / 100}
                    for member_id, paise in shares.items()
                ],
            })
        else:
            created = client.table("trip_expenses").insert({
                "trip_id": trip_id,
                "user_id": user_id,
                **payload,
            }).select("id").execute()
            expense_id = created.data[0]["id"]
    except Exception as e:
        app.logger.info("Trip expense creation failed: %s", e)
        flash(trip_action_error(e, "Couldn't save that expense. Check the payer, account, and share amounts."))
        return back

    flash("Expense added.")
    return back


@app.route("/trips/<int:trip_id>/expenses/<int:expense_id>/personal-link", methods=["POST"])
@login_required
def link_trip_expense_to_personal(trip_id, expense_id):
    client = get_user_client()
    user_id = session["user_id"]
    back = redirect(url_for("trip_detail", trip_id=trip_id))
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return back
    try:
        source_id = int(request.form.get("source_id") or 0)
        if source_id <= 0:
            raise ValueError("Choose an account for the personal transaction.")
        trip_rpc(client, "link_trip_expense_to_personal", {
            "p_expense_id": expense_id,
            "p_source_id": source_id,
        })
        flash("Trip expense added to Personal mode and linked successfully.")
    except Exception as e:
        app.logger.info("Trip expense personal link failed: %s", e)
        flash(trip_action_error(e, "Couldn't add this expense to Personal mode. Choose an active account and try again."))
    return back


@app.route("/trips/<int:trip_id>/expenses/<int:expense_id>/edit", methods=["GET", "POST"])
@login_required
def edit_trip_expense(trip_id, expense_id):
    client = get_user_client()
    user_id = session["user_id"]
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    rows = (
        client.table("trip_expenses")
        .select("id, trip_id, description, amount, paid_by, expense_date, category, created_at, payer_member_id")
        .eq("id", expense_id)
        .eq("trip_id", trip_id)
        .limit(1)
        .execute()
        .data
    )
    if not rows:
        flash("That expense wasn't found.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    expense = rows[0]
    expense_permission = get_trip_expense_permissions(client, trip_id).get(expense_id, {})
    if not expense_permission.get("is_author"):
        flash("Only the person who added this expense can edit it.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    expense["is_author"] = True
    expense["payment_transaction_id"] = expense_permission.get("payment_transaction_id")

    friends, people, members, current_id = get_trip_people(client, user_id, trip_id)
    splits = (
        client.table("trip_expense_splits")
        .select("id, trip_expense_id, participant_name, share_amount, trip_member_id")
        .eq("trip_expense_id", expense_id)
        .execute()
        .data
    )

    if request.method == "POST":
        if expense.get("payment_transaction_id"):
            flash("This linked expense has already affected account records. Add a correcting expense instead of changing its history.")
            return redirect(url_for("trip_detail", trip_id=trip_id))
        payload, shares, error = build_trip_expense_form(client, user_id, trip, require_source=False)
        if error:
            flash(error)
            return render_template(
                "trip_expense_edit.html",
                trip=trip,
                expense=expense,
                friends=friends,
                people=people,
                members=[m for m in members if m.get("active")],
                expense_accounts=get_active_sources(client),
                splits=splits,
                trip_expense_categories=TRIP_EXPENSE_CATEGORIES,
                today=datetime.now(APP_TZ).date().isoformat(),
            )

        payload.pop("source_id", None)
        try:
            if trip["is_group"]:
                trip_rpc(client, "update_unlinked_trip_expense", {
                    "p_expense_id": expense_id,
                    "p_description": payload["description"],
                    "p_amount": payload["amount"],
                    "p_category": payload["category"],
                    "p_expense_date": payload["expense_date"],
                    "p_payer_member_id": payload["payer_member_id"],
                    "p_shares": [{"member_id": member_id, "amount": paise / 100} for member_id, paise in shares.items()],
                })
            else:
                trip_rpc(client, "update_solo_trip_expense", {
                    "p_expense_id": expense_id,
                    "p_description": payload["description"],
                    "p_amount": payload["amount"],
                    "p_category": payload["category"],
                    "p_expense_date": payload["expense_date"],
                })
        except Exception as e:
            app.logger.info("Trip expense update failed: %s", e)
            flash(trip_action_error(e, "Couldn't update that expense. Check the details and try again."))
            return redirect(url_for("trip_detail", trip_id=trip_id))

        flash("Expense updated.")
        return redirect(url_for("trip_detail", trip_id=trip_id))

    return render_template(
        "trip_expense_edit.html",
        trip=trip,
        expense=expense,
        friends=friends,
        people=people,
        members=[m for m in members if m.get("active")],
        expense_accounts=get_active_sources(client),
        splits=splits,
        trip_expense_categories=TRIP_EXPENSE_CATEGORIES,
        today=datetime.now(APP_TZ).date().isoformat(),
    )


@app.route("/trips/<int:trip_id>/expenses/<int:expense_id>/delete", methods=["POST"])
@login_required
def delete_trip_expense(trip_id, expense_id):
    client = get_user_client()
    user_id = session["user_id"]
    trip = get_trip_or_none(client, user_id, trip_id)
    if trip and trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))
    try:
        if trip.get("is_group"):
            trip_rpc(client, "delete_unlinked_trip_expense", {"p_expense_id": expense_id})
        else:
            trip_rpc(client, "delete_unlinked_trip_expense", {"p_expense_id": expense_id})
    except Exception as e:
        app.logger.info("Trip expense deletion failed: %s", e)
        flash(trip_action_error(e, "Couldn't delete that expense. Account-linked expense history is protected."))
        return redirect(url_for("trip_detail", trip_id=trip_id))
    flash("Expense deleted.")
    return redirect(url_for("trip_detail", trip_id=trip_id))


@app.route("/trips/<int:trip_id>/advances", methods=["POST"])
@login_required
def add_trip_advance(trip_id):
    client = get_user_client()
    user_id = session["user_id"]
    back = redirect(url_for("trip_detail", trip_id=trip_id))
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return back
    try:
        from_member_id = int(request.form.get("from_member_id") or 0)
        amount = parse_money(request.form.get("amount"))
        advance_date = parse_iso_date(request.form.get("advance_date")) or datetime.now(APP_TZ).date()
        note = (request.form.get("note") or "").strip()
        if amount is None:
            raise ValueError("Enter a valid advance amount.")
        trip_rpc(client, "record_trip_advance_received", {
            "p_trip_id": trip_id,
            "p_from_member_id": from_member_id,
            "p_amount": amount,
            "p_advance_date": advance_date.isoformat(),
            "p_note": note or None,
        })
        flash("Advance received saved. It will be deducted from the final settlement.")
    except Exception as e:
        app.logger.info("Trip advance recording failed: %s", e)
        flash(trip_action_error(e, "Couldn't save that advance. Check the participant and amount."))
    return back


@app.route("/trips/<int:trip_id>/advances/<int:settlement_id>/delete", methods=["POST"])
@login_required
def delete_trip_advance(trip_id, settlement_id):
    client = get_user_client()
    user_id = session["user_id"]
    back = redirect(url_for("trip_detail", trip_id=trip_id))
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return back
    try:
        trip_rpc(client, "delete_trip_advance_received", {
            "p_trip_id": trip_id,
            "p_settlement_id": settlement_id,
        })
        flash("Advance deleted and participant balances recalculated.")
    except Exception as e:
        app.logger.info("Trip advance deletion failed: %s", e)
        flash(trip_action_error(e, "Couldn't delete this advance. Only the person who recorded it can delete it."))
    return back


@app.route("/trips/<int:trip_id>/settlements", methods=["POST"])
@login_required
def add_trip_settlement(trip_id):
    client = get_user_client()
    user_id = session["user_id"]
    back = redirect(url_for("trip_detail", trip_id=trip_id))
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return back

    data = load_trip_financials(client, user_id, trip_id)
    from_person = (request.form.get("from_person") or "").strip()
    to_person = (request.form.get("to_person") or "").strip()
    amount = parse_money(request.form.get("amount"))
    settlement_date = parse_iso_date(request.form.get("settlement_date")) or datetime.now(APP_TZ).date()
    if from_person not in data["people"] or to_person not in data["people"] or from_person == to_person:
        flash("Pick two different trip members.")
        return back
    if amount is None:
        flash("Enter a valid settlement amount.")
        return back
    try:
        trip_rpc(client, "create_trip_settlement", {
            "p_trip_id": trip_id,
            "p_from_member_id": int(from_person),
            "p_to_member_id": int(to_person),
            "p_amount": amount,
            "p_settlement_date": settlement_date.isoformat(),
        })
        flash("Pending settlement recorded. Mark it paid when the money moves.")
    except Exception as e:
        app.logger.info("Trip settlement creation failed: %s", e)
        flash(trip_action_error(e, "Couldn't record that settlement. Check the members and amount."))
    return back


@app.route("/trips/<int:trip_id>/settlements/<int:settlement_id>/status", methods=["POST"])
@login_required
def update_trip_settlement_status(trip_id, settlement_id):
    client = get_user_client()
    user_id = session["user_id"]
    back = redirect(url_for("trip_detail", trip_id=trip_id))
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))

    rows = (
        client.table("trip_settlements")
        .select("id, trip_id, from_member_id, to_member_id, amount, settlement_date, status, paid_at")
        .eq("id", settlement_id)
        .eq("trip_id", trip_id)
        .limit(1)
        .execute()
        .data
    )
    if not rows:
        flash("That settlement wasn't found.")
        return back

    settlement = rows[0]
    new_status = request.form.get("status")
    if new_status not in ("pending", "paid"):
        flash("Pick Pending or Paid.")
        return back
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return back

    raw_source = (request.form.get("source_id") or "").strip()
    try:
        source_id = int(raw_source) if raw_source else None
        trip_rpc(client, "set_trip_settlement_paid", {
            "p_settlement_id": settlement_id,
            "p_source_id": source_id,
            "p_new_status": new_status,
        })
        flash("Settlement updated. Account records were adjusted with it.")
    except Exception as e:
        app.logger.info("Trip settlement update failed: %s", e)
        flash(trip_action_error(e, "Couldn't update that settlement. Check the account and current status."))
    return back


@app.route("/trips/<int:trip_id>/shares/<int:share_id>/accept", methods=["POST"])
@login_required
def accept_trip_expense_share(trip_id, share_id):
    client = get_user_client()
    try:
        trip_rpc(client, "accept_trip_expense_share", {"p_share_id": share_id})
        flash("Share accepted. It will be added to Personal Expenses when you pay your share during settlement.")
    except Exception as e:
        app.logger.info("Trip share accept failed: %s", e)
        flash(trip_action_error(e, "Couldn't accept that share. Please try again."))
    return redirect(url_for("trip_detail", trip_id=trip_id))


@app.route("/trips/<int:trip_id>/shares/<int:share_id>/reject", methods=["POST"])
@login_required
def reject_trip_expense_share(trip_id, share_id):
    client = get_user_client()
    try:
        trip_rpc(client, "reject_trip_expense_share", {"p_share_id": share_id})
        flash("Share rejected. The trip owner can reassign it to another member.")
    except Exception as e:
        app.logger.info("Trip share rejection failed: %s", e)
        flash(trip_action_error(e, "Couldn't reject that share. Refresh and try again."))
    return redirect(url_for("trip_detail", trip_id=trip_id))


@app.route("/trips/<int:trip_id>/shares/<int:share_id>/reassign", methods=["POST"])
@login_required
def reassign_rejected_trip_share(trip_id, share_id):
    client = get_user_client()
    try:
        replacement_id = int(request.form.get("member_id") or 0)
        trip_rpc(client, "reassign_rejected_trip_share", {
            "p_share_id": share_id,
            "p_replacement_member_id": replacement_id,
        })
        flash("Rejected share reassigned.")
    except Exception as e:
        app.logger.info("Trip share reassignment failed: %s", e)
        flash(trip_action_error(e, "Couldn't reassign that share. Choose an active member."))
    return redirect(url_for("trip_detail", trip_id=trip_id))


@app.route("/trips/<int:trip_id>/settlements/<int:settlement_id>/receipt", methods=["POST"])
@login_required
def record_trip_settlement_receipt(trip_id, settlement_id):
    client = get_user_client()
    try:
        source_id = int(request.form.get("source_id") or 0)
        trip_rpc(client, "record_trip_settlement_receipt", {
            "p_settlement_id": settlement_id,
            "p_source_id": source_id,
        })
        flash("Settlement receipt recorded in your selected account.")
    except Exception as e:
        app.logger.info("Trip settlement receipt failed: %s", e)
        flash(trip_action_error(e, "Couldn't record that receipt. Choose an active account."))
    return redirect(url_for("trip_detail", trip_id=trip_id))


@app.route("/transactions/<int:transaction_id>/linked/delete", methods=["POST"])
@login_required
def delete_linked_trip_expense_transaction(transaction_id):
    client = get_user_client()
    try:
        client.rpc("delete_linked_trip_expense_transaction", {
            "p_transaction_id": transaction_id,
        }).execute()
        flash("Linked Personal transaction and Trip expense deleted.")
    except Exception as e:
        app.logger.info("Linked trip transaction deletion failed: %s", e)
        flash(trip_action_error(e, "Couldn't delete this linked trip expense."))
    return redirect(url_for("trip_home"))


@app.route("/transactions/<int:transaction_id>/linked")
@login_required
def linked_transaction(transaction_id):
    client = get_user_client()
    rows = client.table("transactions").select("id, direction, category, amount, currency, description, transaction_date, source_id, trip_expense_id, trip_expense_share_id, trip_settlement_id").eq("id", transaction_id).eq("user_id", session["user_id"]).limit(1).execute().data
    if not rows:
        flash("That linked transaction wasn't found.")
        return redirect(url_for("trip_home"))
    return render_template("linked_transaction.html", transaction=rows[0])


@app.route("/trips/<int:trip_id>/delete", methods=["POST"])
@login_required
def delete_trip(trip_id):
    client = get_user_client()
    user_id = session["user_id"]
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip or not is_trip_owner(client, trip_id):
        flash("Only the trip owner can delete this trip.")
        return redirect(url_for("trips"))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    client.table("trips").delete().eq("id", trip_id).select("id").execute()
    if session.get("active_trip") == trip_id:
        session.pop("active_trip", None)
    flash("Trip deleted.")
    return redirect(url_for("trips"))


@app.route("/trips/<int:trip_id>/status", methods=["POST"])
@login_required
def update_trip_status(trip_id):
    client = get_user_client()
    user_id = session["user_id"]
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))
    if not is_trip_owner(client, trip_id):
        flash("Only the trip owner can change trip status.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    if trip.get("status") == "archived":
        flash("Archived trips are read-only.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    status = request.form.get("status")
    if status not in ("planned", "active", "completed", "archived"):
        flash("Pick a valid trip status.")
        return redirect(url_for("trip_detail", trip_id=trip_id))
    client.table("trips").update({
        "status": status,
        "active": status != "archived",
    }).eq("id", trip_id).select("id").execute()
    flash("Trip status updated.")
    return redirect(url_for("trip_detail", trip_id=trip_id))


@app.route("/trips/<int:trip_id>/report.pdf")
@login_required
def download_trip_report(trip_id):
    client = get_user_client()
    user_id = session["user_id"]
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip:
        abort(404)

    _, _, members, current_member_id = get_trip_people(client, user_id, trip_id)
    current_member = next((member for member in members if member["id"] == current_member_id), {})
    current_user_name = (current_member.get("display_name") or current_member.get("guest_name") or "").strip()
    you_label = f"You ({current_user_name})" if current_user_name and current_user_name.lower() != "you" else "You"
    expenses = (
        client.table("trip_expenses")
        .select("id, trip_id, description, amount, paid_by, expense_date, category, payer_member_id")
        .eq("trip_id", trip_id)
        .order("expense_date")
        .order("id")
        .execute().data or []
    )
    expense_ids = [row["id"] for row in expenses]
    shares = (
        client.table("trip_expense_shares")
        .select("id, trip_expense_id, trip_member_id, amount, status, created_at, responded_at")
        .in_("trip_expense_id", expense_ids).execute().data or []
    ) if expense_ids else []
    splits = (
        client.table("trip_expense_splits")
        .select("trip_expense_id, trip_member_id, participant_name, share_amount")
        .in_("trip_expense_id", expense_ids).execute().data or []
    ) if expense_ids else []
    settlements = get_trip_settlement_rows(client, user_id, trip_id)
    member_by_id = {member["id"]: member for member in members}
    for expense in expenses:
        payer = member_by_id.get(expense.get("payer_member_id"), {})
        expense["payer_name"] = you_label if payer.get("id") == current_member_id else (payer.get("name") or payer.get("display_name") or expense.get("paid_by") or "Former member")
        if not payer and str(expense.get("paid_by") or "").strip().lower() == "you":
            expense["payer_name"] = you_label

    shares_by_expense = {}
    for share in shares:
        shares_by_expense.setdefault(share.get("trip_expense_id"), []).append(share)
    splits_by_expense = {}
    for split in splits:
        splits_by_expense.setdefault(split.get("trip_expense_id"), []).append(split)
    for expense in expenses:
        expense_id = expense.get("id")
        details = []
        for share in shares_by_expense.get(expense_id, []):
            member = member_by_id.get(share.get("trip_member_id"), {})
            name = you_label if member.get("id") == current_member_id else (
                member.get("name") or member.get("display_name") or share.get("participant_name") or "Participant"
            )
            details.append({"name": name, "amount": share.get("amount") or 0})
        if not details:
            for split in splits_by_expense.get(expense_id, []):
                member = member_by_id.get(split.get("trip_member_id"), {})
                name = you_label if member.get("id") == current_member_id else (
                    member.get("name") or member.get("display_name") or split.get("participant_name") or "Participant"
                )
                details.append({"name": name, "amount": split.get("share_amount") or 0})
        expense["split_details"] = details
    paid, owed, net = calculate_trip_balances(members, expenses, shares, settlements, splits, include_pending=True)
    advances_by_member = defaultdict(int)
    for settlement in settlements:
        if settlement.get("is_advance") and settlement.get("status") == "paid":
            from_member_id = settlement.get("from_member_id")
            if from_member_id is not None:
                advances_by_member[from_member_id] += _to_paise(settlement.get("amount"))
    people_rows = [{
        "name": you_label if member["id"] == current_member_id else (member.get("name") or member.get("display_name") or "Former member"),
        "paid": paid.get(member["id"], 0) / 100,
        "owed": owed.get(member["id"], 0) / 100,
        "advance": advances_by_member.get(member["id"], 0) / 100,
        "net": net.get(member["id"], 0) / 100,
    } for member in members]
    for settlement in settlements:
        from_member = member_by_id.get(settlement.get("from_member_id"), {})
        to_member = member_by_id.get(settlement.get("to_member_id"), {})
        settlement["from_name"] = you_label if from_member.get("id") == current_member_id else (from_member.get("name") or settlement.get("from_person") or "Former member")
        settlement["to_name"] = you_label if to_member.get("id") == current_member_id else (to_member.get("name") or settlement.get("to_person") or "Former member")

    total = sum(_to_paise(row.get("amount") or 0) for row in expenses) / 100
    pdf = build_trip_report_pdf(trip, expenses, people_rows, settlements, total)
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "-", trip.get("name") or "trip").strip("-") or "trip"
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{safe_name}-trip-report.pdf"',
        "Content-Length": str(len(pdf)),
    })


@app.route("/trips/<int:trip_id>")
@login_required
def trip_detail(trip_id):
    def log_trip_detail_stage(stage, started_at):
        app.logger.info(
            "trip_detail_stage=%s elapsed_ms=%.1f",
            stage,
            (time.perf_counter() - started_at) * 1000,
        )

    stage_started = time.perf_counter()
    client = get_user_client()
    log_trip_detail_stage("client_setup", stage_started)
    user_id = session["user_id"]
    today = datetime.now(APP_TZ).date()

    stage_started = time.perf_counter()
    trip = get_trip_or_none(client, user_id, trip_id)
    log_trip_detail_stage("trip_lookup", stage_started)
    if not trip:
        flash("That trip wasn't found.")
        return redirect(url_for("trips"))

    session["active_trip"] = trip_id
    trip["status_label"] = trip_status_label(trip.get("status"))
    stage_started = time.perf_counter()
    trip_owner = is_trip_owner(client, trip_id)
    current_id = current_trip_member_id(client, trip_id)
    friends, people, members, current_id = get_trip_people(client, user_id, trip_id)
    log_trip_detail_stage("owner_and_member_lookups", stage_started)

    stage_started = time.perf_counter()
    expenses = (
        client.table("trip_expenses")
        .select("id, trip_id, description, amount, paid_by, expense_date, category, created_at, payer_member_id")
        .eq("trip_id", trip_id)
        .order("expense_date", desc=True)
        .order("id", desc=True)
        .execute()
        .data
    )
    log_trip_detail_stage("expenses_query", stage_started)

    stage_started = time.perf_counter()
    settlement_rows = get_trip_settlement_rows(client, user_id, trip_id)
    log_trip_detail_stage("settlements_and_links", stage_started)

    expense_ids = [e["id"] for e in expenses]
    stage_started = time.perf_counter()
    shares = client.table("trip_expense_shares").select("id, trip_expense_id, trip_member_id, amount, status, created_at, responded_at").in_("trip_expense_id", expense_ids).execute().data if expense_ids else []
    log_trip_detail_stage("expense_shares_query", stage_started)

    stage_started = time.perf_counter()
    splits = client.table("trip_expense_splits").select("trip_expense_id, trip_member_id, participant_name, share_amount").in_("trip_expense_id", expense_ids).execute().data if expense_ids else []
    log_trip_detail_stage("expense_splits_query", stage_started)

    stage_started = time.perf_counter()
    share_links = get_trip_share_links(client, trip_id)
    log_trip_detail_stage("share_links", stage_started)
    for share in shares:
        share.update(share_links.get(share["id"], {}))
    stage_started = time.perf_counter()
    expense_permissions = get_trip_expense_permissions(client, trip_id)
    log_trip_detail_stage("expense_permissions", stage_started)
    for expense in expenses:
        permission = expense_permissions.get(expense["id"], {})
        expense["is_author"] = bool(permission.get("is_author"))
        if expense["is_author"]:
            expense["payment_transaction_id"] = permission.get("payment_transaction_id")
    linked_share_expense_ids = {s["trip_expense_id"] for s in shares if s.get("personal_transaction_id") or s.get("payer_transaction_id")}

    member_by_id = {m["id"]: m for m in members}
    shares_by_expense = defaultdict(list)
    authored_expense_ids = {e["id"] for e in expenses if e.get("is_author")}
    for share in shares:
        member = member_by_id.get(share["trip_member_id"], {})
        share["member_name"] = member.get("name") or member.get("display_name") or "Former member"
        share["is_you"] = share.get("trip_member_id") == current_id
        share["can_respond"] = share["is_you"] and share.get("status") == "pending"
        # Personal transaction ids are private to that account. The payer's
        # receivable id is visible only to the account that created it.
        if not share["is_you"]:
            share.pop("personal_transaction_id", None)
        if share.get("trip_expense_id") not in authored_expense_ids:
            share.pop("payer_transaction_id", None)
        shares_by_expense[share["trip_expense_id"]].append(share)

    splits_by_expense = defaultdict(list)
    for split in splits:
        splits_by_expense[split["trip_expense_id"]].append(split)
    for expense in expenses:
        expense["shares"] = shares_by_expense[expense["id"]]
        expense["splits"] = splits_by_expense[expense["id"]]
        expense["can_edit"] = expense.get("is_author") and not expense.get("payment_transaction_id") and expense["id"] not in linked_share_expense_ids
        payer_member = member_by_id.get(expense.get("payer_member_id"), {})
        expense["payer_name"] = payer_member.get("name") or expense.get("paid_by") or "Former member"
        if not expense["is_author"]:
            expense.pop("payment_transaction_id", None)

    stage_started = time.perf_counter()
    paid, owed, net = calculate_trip_balances(members, expenses, shares, settlement_rows, splits)
    total_paise = sum(_to_paise(e["amount"]) for e in expenses)
    log_trip_detail_stage("balance_calculation", stage_started)
    # Show advances received from each participant separately. These same
    # paid advance rows are already applied by calculate_trip_balances() to
    # reduce both sides' net balances; this column is informational only.
    advances_by_member = defaultdict(int)
    for settlement in settlement_rows:
        if settlement.get("is_advance") and settlement.get("status") == "paid":
            from_member_id = settlement.get("from_member_id")
            if from_member_id is not None:
                advances_by_member[from_member_id] += _to_paise(settlement.get("amount"))
    people_rows = []
    for member in members:
        member_id = member["id"]
        people_rows.append({
            "member_id": member_id,
            "name": member.get("name") or "Former member",
            "paid": paid.get(member_id, 0) / 100,
            "owed": owed.get(member_id, 0) / 100,
            "advance": advances_by_member.get(member_id, 0) / 100,
            "net": net.get(member_id, 0) / 100,
            "active": member.get("active", False),
        })
    settlements = []
    for suggestion in suggested_settlements(net):
        settlements.append({
            "from": member_by_id.get(suggestion["from_member_id"], {}).get("name", "Former member"),
            "to": member_by_id.get(suggestion["to_member_id"], {}).get("name", "Former member"),
            "from_member_id": suggestion["from_member_id"],
            "to_member_id": suggestion["to_member_id"],
            "amount": suggestion["amount"],
        })
    # UPI details are opt-in and are shown only to the person who needs to
    # pay that participant. Profiles are private under normal user RLS, so the
    # server-only client reads only opted-in profiles linked to this trip.
    upi_profiles_by_user = {}
    user_id_by_member = {}
    service_client = get_service_client()
    if service_client is not None:
        try:
            trip_member_users = (
                client.table("trip_members")
                .select("id, user_id")
                .eq("trip_id", trip_id)
                .eq("active", True)
                .execute()
                .data
            )
            user_id_by_member = {
                row["id"]: row.get("user_id")
                for row in trip_member_users
                if row.get("user_id")
            }
            linked_user_ids = list(set(user_id_by_member.values()))
            if linked_user_ids:
                upi_profiles = (
                    service_client.table("profiles")
                    .select("id, upi_id")
                    .eq("share_upi_with_trip_members", True)
                    .in_("id", linked_user_ids)
                    .execute()
                    .data
                )
                upi_profiles_by_user = {
                    row["id"]: row["upi_id"]
                    for row in upi_profiles
                    if row.get("upi_id")
                }
        except Exception:
            app.logger.exception("Could not load opt-in trip UPI details")
    for suggestion in settlements:
        if suggestion["from_member_id"] != current_id:
            continue
        recipient_user_id = user_id_by_member.get(suggestion["to_member_id"]) if service_client is not None else None
        upi_id = upi_profiles_by_user.get(recipient_user_id)
        if not upi_id:
            continue
        suggestion["upi_id"] = upi_id
        # Dynamic UPI payment intents require a transaction reference (tr).
        # Use a short unique reference for each generated settlement intent.
        upi_params = urlencode({
            "pa": upi_id,
            "pn": suggestion["to"],
            "tr": uuid.uuid4().hex,
            "am": f'{suggestion["amount"]:.2f}',
            "cu": "INR",
            "tn": "Minto trip settlement",
        })
        suggestion["upi_pay_url"] = "upi://pay?" + upi_params
        suggestion["upi_gpay_url"] = "gpay://upi/pay?" + upi_params

    for row in settlement_rows:
        from_member = member_by_id.get(row.get("from_member_id"), {})
        to_member = member_by_id.get(row.get("to_member_id"), {})
        row["from_name"] = from_member.get("name") or row.get("from_person") or "Former member"
        row["to_name"] = to_member.get("name") or row.get("to_person") or "Former member"
        row["is_your_payment"] = row.get("from_member_id") == current_id
        row["is_your_receipt"] = row.get("to_member_id") == current_id
        row["can_mark_paid"] = row["is_your_payment"] or (trip_owner and not from_member.get("is_minto", True))
        row["can_undo_paid"] = row["is_your_payment"] or (trip_owner and not from_member.get("is_minto", True))
        if not row["is_your_payment"]:
            row.pop("from_transaction_id", None)
        if not row["is_your_receipt"]:
            row.pop("to_transaction_id", None)
    pending_settlements = [s for s in settlement_rows if s.get("status") == "pending"]
    paid_settlements = [s for s in settlement_rows if s.get("status") == "paid"]

    filter_category = request.args.get("category", "").strip().lower()
    filter_payer = request.args.get("payer", "").strip()
    filter_q = request.args.get("q", "").strip()
    filter_from = parse_iso_date(request.args.get("from"))
    filter_to = parse_iso_date(request.args.get("to"))

    filtered_expenses = []
    for e in expenses:
        if filter_category and e.get("category", "other") != filter_category:
            continue
        if filter_payer and str(e.get("payer_member_id")) != filter_payer and e.get("paid_by") != filter_payer:
            continue
        if filter_q and filter_q.lower() not in (e.get("description") or "").lower():
            continue
        d = parse_iso_date(e.get("expense_date"))
        if filter_from and (not d or d < filter_from):
            continue
        if filter_to and (not d or d > filter_to):
            continue
        filtered_expenses.append(e)

    date_summary = trip_date_summary(trip, today)
    budget = float(trip.get("budget") or 0)
    budget_remaining = max(budget - total_paise / 100, 0) if budget > 0 else None
    budget_over = max(total_paise / 100 - budget, 0) if budget > 0 else 0
    budget_pct = min(round((total_paise / 100 / budget) * 100, 1), 100) if budget > 0 else None

    minto_friend_suggestions = []
    if trip_owner and trip.get("is_group") and trip.get("status") != "archived":
        try:
            minto_friend_suggestions = client.rpc(
                "list_trip_friend_suggestions",
                {"p_trip_id": trip["id"]},
            ).execute().data or []
        except Exception:
            app.logger.exception("Could not load friend suggestions for trip members")

    stage_started = time.perf_counter()
    response = render_template(
        "trip_detail.html",
        trip=trip,
        friends=friends,
        minto_friend_suggestions=minto_friend_suggestions,
        people=people,
        members=members,
        current_member_id=current_id,
        trip_owner=trip_owner,
        expense_accounts=get_active_sources(client),
        expenses=filtered_expenses,
        all_expense_count=len(expenses),
        filtered_expense_count=len(filtered_expenses),
        total=total_paise / 100,
        people_rows=people_rows,
        settlements=settlements,
        pending_settlements=pending_settlements,
        paid_settlements=paid_settlements,
        trip_settlements=settlement_rows,
        your_share=owed.get(current_id, 0) / 100,
        your_paid=paid.get(current_id, 0) / 100,
        date_summary=date_summary,
        budget=budget,
        budget_remaining=budget_remaining,
        budget_over=budget_over,
        budget_pct=budget_pct,
        filter_category=filter_category,
        filter_payer=filter_payer,
        filter_q=filter_q,
        filter_from=filter_from,
        filter_to=filter_to,
        trip_expense_categories=TRIP_EXPENSE_CATEGORIES,
        today=today.isoformat(),
    )
    log_trip_detail_stage("template_render", stage_started)
    return response



@app.route("/chats")
@login_required
def chat_hub():
    """Show every trip conversation the signed-in user is allowed to access."""
    client = get_user_client()
    user_id = session["user_id"]
    accessible_trips = get_accessible_trip_rows(
        client, user_id, "id, name, status, created_at"
    )
    # Load latest activity in one query; unread counts use one aggregate RPC
    # when the migration is installed and a batched Python fallback otherwise.
    trip_ids = [int(trip["id"]) for trip in accessible_trips if trip.get("id") is not None]
    latest_trip_activity = {}
    if trip_ids:
        try:
            latest_rows = (
                client.table("trip_chat_messages")
                .select("trip_id,created_at,id")
                .in_("trip_id", trip_ids)
                .order("created_at", desc=True)
                .order("id", desc=True)
                .limit(max(500, len(trip_ids) * 50))
                .execute().data or []
            )
            for row in latest_rows:
                latest_trip_activity.setdefault(int(row["trip_id"]), row["created_at"])
        except Exception:
            app.logger.exception("Could not load chat hub activity in bulk")
    trip_chat_counts = _load_trip_chat_unread_counts(client, user_id, trip_ids)
    conversations = []
    for trip in accessible_trips:
        trip_id = int(trip["id"])
        conversations.append({
            "trip": trip,
            "latest_activity": latest_trip_activity.get(trip_id) or "",
            "unread_count": trip_chat_counts.get(str(trip_id), 0),
            "archived": str(trip.get("status") or "").strip().casefold() in {"completed", "complete"},
        })
    active_conversations = sorted(
        (item for item in conversations if not item["archived"]),
        key=lambda item: item["latest_activity"], reverse=True,
    )
    archived_conversations = sorted(
        (item for item in conversations if item["archived"]),
        key=lambda item: item["latest_activity"], reverse=True,
    )

    friend_data = load_friend_center(client)
    friends = friend_data.get("friends", [])
    # A single recent-message query supplies latest activity for every DM.
    # Resolve usernames to UUIDs server-side; never expose UUIDs to the template.
    try:
        friend_usernames = [p.get("username") for p in friends if p.get("username")]
        profile_rows = (
            admin.table("profiles").select("id,username")
            .in_("username", friend_usernames).execute().data or []
        ) if friend_usernames else []
        username_by_id = {str(row["id"]): row["username"] for row in profile_rows}
        friend_ids = set(username_by_id)
        latest_dm = {}
        if friend_ids:
            dm_rows = (
                admin.table("direct_messages")
                .select("sender_user_id,recipient_user_id,created_at")
                .or_(f"sender_user_id.eq.{user_id},recipient_user_id.eq.{user_id}")
                .order("created_at", desc=True).limit(500).execute().data or []
            )
            for row in dm_rows:
                other_id = str(row["recipient_user_id"] if str(row["sender_user_id"]) == str(user_id) else row["sender_user_id"])
                if other_id in friend_ids:
                    latest_dm.setdefault(username_by_id[other_id], row["created_at"])
        for person in friends:
            person["latest_activity"] = latest_dm.get(person.get("username"), "")
        friends.sort(key=lambda person: person.get("latest_activity") or "", reverse=True)
    except Exception:
        app.logger.exception("Could not sort friends by latest chat activity")

    return render_template(
        "chat_hub.html",
        conversations=active_conversations,
        archived_conversations=archived_conversations,
        friends=friends,
        profile_avatars=PROFILE_AVATARS,
    )


_DIRECT_CHAT_FRIEND_RESOLVER_RPC_AVAILABLE = None


def _get_direct_chat_friend(username, current_user_id, client=None):
    """Resolve a username and verify friendship with one RPC when installed."""
    global _DIRECT_CHAT_FRIEND_RESOLVER_RPC_AVAILABLE

    normalized = (username or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{3,24}", normalized):
        return None
    user_client = client or get_user_client()
    if _DIRECT_CHAT_FRIEND_RESOLVER_RPC_AVAILABLE is not False:
        try:
            rows = user_client.rpc(
                "resolve_minto_direct_chat_friend",
                {"p_username": normalized},
            ).execute().data or []
            _DIRECT_CHAT_FRIEND_RESOLVER_RPC_AVAILABLE = True
            return rows[0] if rows else None
        except Exception as exc:
            error_text = str(exc).lower()
            missing_rpc = (
                getattr(exc, "code", None) == "PGRST202"
                or (
                    "resolve_minto_direct_chat_friend" in error_text
                    and ("schema cache" in error_text or "could not find the function" in error_text)
                )
            )
            if not missing_rpc:
                app.logger.exception("Could not resolve direct chat friend")
                return None
            _DIRECT_CHAT_FRIEND_RESOLVER_RPC_AVAILABLE = False
            app.logger.info("Direct chat resolver RPC unavailable; using compatibility lookup")

    admin = _admin_client()
    profiles = (
        admin.table("profiles").select("id,username,display_name,profile_emoji")
        .eq("username", normalized).limit(1).execute().data or []
    )
    if not profiles:
        return None
    friend = profiles[0]
    friend_id = str(friend["id"])
    if friend_id == str(current_user_id):
        return None
    user_a, user_b = sorted((str(current_user_id), friend_id))
    friendship = (
        admin.table("friends").select("user_a")
        .eq("user_a", user_a).eq("user_b", user_b).limit(1).execute().data or []
    )
    return friend if friendship else None


@app.route("/chats/friends/<username>")
@login_required
def direct_friend_chat(username):
    friend = _get_direct_chat_friend(username, session["user_id"])
    if not friend:
        abort(404)
    avatar = friend.get("profile_emoji")
    if avatar in LEGACY_PROFILE_EMOJI_MAP:
        avatar = LEGACY_PROFILE_EMOJI_MAP[avatar]
    avatar = avatar if avatar in PROFILE_AVATARS else "avatar-01"
    return render_template(
        "direct_friend_chat.html",
        friend_name=(friend.get("display_name") or friend.get("username") or "Friend"),
        friend_username=friend.get("username"),
        friend_avatar=avatar,
        profile_avatars=PROFILE_AVATARS,
    )


@app.route("/api/chats/friends/<username>/messages", methods=["GET", "POST"])
@login_required
def direct_friend_chat_api(username):
    user_id = str(session["user_id"])
    client = get_user_client()
    friend = _get_direct_chat_friend(username, user_id, client)
    if not friend:
        return jsonify({"error": "This person is not an accepted Minto friend."}), 404
    friend_id = str(friend["id"])

    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        if payload.get("action") == "mark_read":
            try:
                client.table("direct_messages").update({"read_at": datetime.now(timezone.utc).isoformat()}) \
                    .eq("sender_user_id", friend_id).eq("recipient_user_id", user_id).is_("read_at", "null").execute()
                return jsonify({"ok": True})
            except Exception:
                app.logger.exception("Could not mark direct messages read")
                return jsonify({"error": "Read status could not be updated."}), 503
        body = payload.get("body")
        if not isinstance(body, str):
            return jsonify({"error": "Enter a message."}), 400
        body = body.strip()
        if not body:
            return jsonify({"error": "Enter a message before sending."}), 400
        if len(body) > 4000:
            return jsonify({"error": "Messages must be 4,000 characters or fewer."}), 400
        try:
            saved = client.table("direct_messages").insert({
                "sender_user_id": user_id,
                "recipient_user_id": friend_id,
                "body": body,
            }).execute().data or []
            if not saved:
                return jsonify({"error": "The message could not be confirmed as saved."}), 503
            row = saved[0]
            row["sender_name"] = (session.get("display_name") or "").strip() or "You"
            return jsonify({"message": row}), 201
        except Exception:
            app.logger.exception("Could not persist direct friend message")
            return jsonify({"error": "Message could not be saved. Check the direct-messaging migration and try again."}), 503

    try:
        try:
            limit = max(5, min(int(request.args.get("limit") or 5), 25))
        except (TypeError, ValueError):
            limit = 5
        before = (request.args.get("before") or "").strip()
        before_id = (request.args.get("before_id") or "").strip()
        after = (request.args.get("after") or "").strip()
        after_id = (request.args.get("after_id") or "").strip()
        is_delta = bool(after and after_id.isdigit() and not before)
        query = (
            client.table("direct_messages").select(
                "id,sender_user_id,recipient_user_id,body,created_at,read_at"
            )
            .or_(f"and(sender_user_id.eq.{user_id},recipient_user_id.eq.{friend_id}),and(sender_user_id.eq.{friend_id},recipient_user_id.eq.{user_id})")
        )
        if is_delta:
            query = query.or_(
                f"created_at.gt.{after},and(created_at.eq.{after},id.gt.{int(after_id)})"
            ).order("created_at").order("id").limit(100)
        else:
            query = query.order("created_at", desc=True).order("id", desc=True).limit(limit + 1)
            if before and before_id.isdigit():
                query = query.or_(
                    f"created_at.lt.{before},and(created_at.eq.{before},id.lt.{int(before_id)})"
                )
        rows = query.execute().data or []
        has_more = False if is_delta else len(rows) > limit
        if not is_delta:
            rows = rows[:limit]
            rows.reverse()
        names = {
            user_id: (session.get("display_name") or "").strip() or "You",
            friend_id: friend.get("display_name") or friend.get("username") or "Friend",
        }
        for row in rows:
            row["sender_name"] = names.get(str(row.get("sender_user_id")), "Friend")
        if not before and not is_delta:
            # Mark incoming messages read during the initial recent-history fetch.
            try:
                client.table("direct_messages").update({
                    "read_at": datetime.now(timezone.utc).isoformat()
                }).eq("sender_user_id", friend_id).eq("recipient_user_id", user_id).is_("read_at", "null").execute()
            except Exception:
                app.logger.exception("Could not mark direct messages read during history load")
        oldest = rows[0] if rows and not is_delta else None
        return jsonify({
            "messages": rows,
            "has_more": has_more,
            "next_before": oldest.get("created_at") if has_more and oldest else None,
            "next_before_id": oldest.get("id") if has_more and oldest else None,
            "delta": is_delta,
        })
    except Exception:
        app.logger.exception("Could not load direct friend messages")
        return jsonify({"error": "Messages could not be loaded. Apply the direct-messaging migration and retry."}), 503


_TRIP_CHAT_UNREAD_COUNTS_RPC_AVAILABLE = None


def _load_trip_chat_unread_counts(client, user_id, trip_ids=None):
    """Load unread counts with one RPC, with a batched compatibility fallback."""
    global _TRIP_CHAT_UNREAD_COUNTS_RPC_AVAILABLE

    if trip_ids is not None:
        trip_ids = sorted({int(trip_id) for trip_id in trip_ids})
        if not trip_ids:
            return {}

    if _TRIP_CHAT_UNREAD_COUNTS_RPC_AVAILABLE is not False:
        try:
            rows = client.rpc("current_trip_chat_unread_counts").execute().data or []
            _TRIP_CHAT_UNREAD_COUNTS_RPC_AVAILABLE = True
            return {
                str(int(row["trip_id"])): int(row.get("unread_count") or 0)
                for row in rows
                if row.get("trip_id") is not None
            }
        except Exception as exc:
            error_text = str(exc).lower()
            missing_rpc = (
                getattr(exc, "code", None) == "PGRST202"
                or (
                    "current_trip_chat_unread_counts" in error_text
                    and ("schema cache" in error_text or "could not find the function" in error_text)
                )
            )
            if missing_rpc:
                _TRIP_CHAT_UNREAD_COUNTS_RPC_AVAILABLE = False
                app.logger.info("Trip unread-count RPC unavailable; using batched compatibility lookup")
            else:
                app.logger.exception("Could not load trip unread counts through the aggregate RPC")

    if trip_ids is None:
        accessible_trips = get_accessible_trip_rows(client, user_id, "id")
        trip_ids = sorted(
            int(row["id"]) for row in accessible_trips if row.get("id") is not None
        )
    if not trip_ids:
        return {}

    last_read_by_trip = {}
    read_marker_loaded = False
    try:
        read_rows = (
            client.table("trip_chat_reads")
            .select("trip_id,last_read_at")
            .eq("user_id", user_id)
            .in_("trip_id", trip_ids)
            .execute()
            .data
            or []
        )
        last_read_by_trip = {
            int(row["trip_id"]): row.get("last_read_at")
            for row in read_rows
            if row.get("trip_id") is not None
        }
        read_marker_loaded = True
    except Exception:
        app.logger.exception("Could not load trip chat read markers in bulk")

    counts = {}
    for trip_id in trip_ids:
        counts[str(trip_id)] = _trip_chat_unread_count(
            client,
            trip_id,
            user_id,
            last_read_by_trip.get(trip_id),
            read_marker_loaded=read_marker_loaded,
        )
    return counts


@app.route("/api/trip-chat/unread-counts")
@login_required
def trip_chat_unread_counts():
    """Return per-conversation unread totals only; never return message bodies."""
    user_id = session["user_id"]
    counts = _load_trip_chat_unread_counts(get_user_client(), user_id)
    return jsonify(counts=counts, total=sum(counts.values()))


@app.route("/trips/<int:trip_id>/chat")
@login_required
def trip_chat(trip_id):
    """Render a trip chat only for a current, authorized trip member."""
    client = get_user_client()
    user_id = session["user_id"]
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip or not _can_access_trip_chat(client, trip, user_id):
        abort(404)
    return render_template("trip_chat.html", trip=trip)


def _can_access_trip_chat(client, trip, user_id):
    owner_rows = (
        client.table("trips")
        .select("user_id")
        .eq("id", trip["id"])
        .limit(1)
        .execute()
        .data
        or []
    )
    if owner_rows and str(owner_rows[0].get("user_id")) == str(user_id):
        return True
    rows = (
        client.table("trip_members")
        .select("id")
        .eq("trip_id", trip["id"])
        .eq("user_id", user_id)
        .eq("active", True)
        .limit(1)
        .execute()
        .data
        or []
    )
    return bool(rows)


def _trip_chat_unread_count(
    client, trip_id, user_id, last_read_at=None, *, read_marker_loaded=False
):
    """Return the current user's unread count without loading chat history."""
    try:
        if not read_marker_loaded:
            read_rows = (
                client.table("trip_chat_reads")
                .select("last_read_at")
                .eq("trip_id", trip_id)
                .eq("user_id", user_id)
                .limit(1)
                .execute()
                .data
                or []
            )
            last_read_at = read_rows[0].get("last_read_at") if read_rows else None
        unread_query = (
            client.table("trip_chat_messages")
            .select("id", count="exact")
            .eq("trip_id", trip_id)
            .neq("sender_user_id", user_id)
        )
        if last_read_at:
            unread_query = unread_query.gt("created_at", last_read_at)
        result = unread_query.limit(1).execute()
        return int(getattr(result, "count", 0) or 0)
    except Exception:
        # Keep the trip/chat usable if the read-marker migration is pending.
        app.logger.exception("Could not calculate trip chat unread count")
        return 0


def _send_trip_chat_push(trip_id, sender_user_id, trip, sender_name, body):
    """Send a private push to other active members of this trip."""
    if not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY:
        return
    admin = _admin_client()
    members = admin.table("trip_members").select("user_id").eq("trip_id", trip_id).eq("active", True).execute().data or []
    recipients = {str(row.get("user_id")) for row in members if row.get("user_id")}
    if trip.get("user_id"):
        recipients.add(str(trip["user_id"]))
    recipients.discard(str(sender_user_id))
    if not recipients:
        return
    profiles = admin.table("profiles").select(
        "id,trip_chat_notifications_enabled,daily_expense_notifications_enabled"
    ).in_("id", list(recipients)).execute().data or []
    chat_enabled_ids = {
        str(row["id"]) for row in profiles
        if row.get("trip_chat_notifications_enabled") is not False
    }
    all_push_enabled_ids = {
        str(row["id"]) for row in profiles
        if row.get("daily_expense_notifications_enabled") is True
        and row.get("trip_chat_notifications_enabled") is not False
    }

    # Existing browser opt-ins are stored in two feature-era tables. Merge
    # both sources and deduplicate by endpoint so a device registered for both
    # daily/admin alerts and chat receives exactly one chat push.
    subscriptions_by_endpoint = {}
    if chat_enabled_ids:
        for row in admin.table("trip_chat_push_subscriptions").select(
            "id,user_id,endpoint,p256dh,auth"
        ).in_("user_id", list(chat_enabled_ids)).execute().data or []:
            subscriptions_by_endpoint[row["endpoint"]] = {
                **row, "_source_table": "trip_chat_push_subscriptions"
            }
    if all_push_enabled_ids:
        for row in admin.table("daily_expense_push_subscriptions").select(
            "id,user_id,endpoint,p256dh,auth"
        ).in_("user_id", list(all_push_enabled_ids)).execute().data or []:
            subscriptions_by_endpoint[row["endpoint"]] = {
                **row, "_source_table": "daily_expense_push_subscriptions"
            }

    subscriptions = list(subscriptions_by_endpoint.values())
    if not subscriptions:
        return
    payload = json.dumps({
        "title": f"{sender_name} · {trip.get('name') or 'Trip chat'}",
        "body": body[:180],
        "url": url_for("trip_chat", trip_id=trip_id),
        "tag": f"trip-chat-{trip_id}",
    })
    for subscription in subscriptions:
        try:
            webpush(
                subscription_info={
                    "endpoint": subscription["endpoint"],
                    "keys": {"p256dh": subscription["p256dh"], "auth": subscription["auth"]},
                },
                data=payload,
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims=dict(VAPID_CLAIMS),
                ttl=86400,
            )
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                admin.table(subscription["_source_table"]).delete().eq(
                    "id", subscription["id"]
                ).execute()
            else:
                app.logger.warning(
                    "Trip chat push failed for recipient %s status %s",
                    subscription["user_id"], status or "unknown"
                )


# Push delivery must never hold the sender's HTTP response open. Web Push can
# involve several external network requests and is deliberately best-effort.
_trip_chat_push_executor = ThreadPoolExecutor(max_workers=2)


def _send_trip_chat_push_background(trip_id, sender_user_id, trip, sender_name, body):
    try:
        _send_trip_chat_push(trip_id, sender_user_id, trip, sender_name, body)
    except Exception:
        app.logger.exception("Background trip chat push failed for trip %s", trip_id)


@app.route("/api/trips/<int:trip_id>/chat", methods=["GET", "POST"])
@login_required
def trip_chat_api(trip_id):
    request_started = time.perf_counter()
    client = get_user_client()
    user_id = session["user_id"]
    trip = get_trip_or_none(client, user_id, trip_id)
    if not trip or not _can_access_trip_chat(client, trip, user_id):
        return jsonify({"error": "You no longer have access to this trip chat."}), 403

    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
        if payload.get("action") == "mark_read":
            try:
                latest = (
                    client.table("trip_chat_messages")
                    .select("created_at")
                    .eq("trip_id", trip_id)
                    .order("created_at", desc=True)
                    .order("id", desc=True)
                    .limit(1)
                    .execute()
                    .data
                    or []
                )
                if latest:
                    client.table("trip_chat_reads").upsert({
                        "trip_id": trip_id,
                        "user_id": user_id,
                        "last_read_at": latest[0]["created_at"],
                    }, on_conflict="trip_id,user_id").execute()
                return jsonify({"ok": True})
            except Exception:
                app.logger.exception("Could not update trip chat read marker")
                return jsonify({"error": "Read status could not be updated."}), 503
        body = payload.get("body")
        if not isinstance(body, str):
            return jsonify({"error": "Enter a message."}), 400
        body = body.strip()
        if not body:
            return jsonify({"error": "Enter a message before sending."}), 400
        if len(body) > 4000:
            return jsonify({"error": "Messages must be 4,000 characters or fewer."}), 400
        try:
            insert_started = time.perf_counter()
            saved = (
                client.table("trip_chat_messages")
                .insert({"trip_id": trip_id, "sender_user_id": user_id, "body": body})
                .execute()
                .data
                or []
            )
            insert_ms = (time.perf_counter() - insert_started) * 1000
            if not saved:
                return jsonify({"error": "The message could not be confirmed as saved. Please retry."}), 503
            message = saved[0]
            # The signed-in user's display identity is already in the session.
            # Avoid a second Supabase round trip just to decorate the response.
            sender_name = (
                (session.get("display_name") or "").strip()
                or (session.get("email") or "").split("@")[0]
                or "Member"
            )
            message["sender_name"] = sender_name
            _trip_chat_push_executor.submit(
                _send_trip_chat_push_background,
                trip_id, user_id, trip, sender_name, body
            )
            app.logger.info(
                "Trip chat send timings: trip_id=%s access_ms=%.1f insert_ms=%.1f total_ms=%.1f",
                trip_id,
                max(0, (insert_started - request_started) * 1000),
                insert_ms,
                (time.perf_counter() - request_started) * 1000,
            )
            return jsonify({"message": message}), 201
        except Exception as exc:
            app.logger.exception("Could not persist trip chat message")
            error_text = str(exc).lower()
            if "trip_chat_messages" in error_text and (
                "does not exist" in error_text
                or "could not find the table" in error_text
                or "schema cache" in error_text
            ):
                return jsonify({
                    "error": "Trip chat is not enabled in the database yet. Apply trip_chat_migration.sql, then retry."
                }), 503
            if "row-level security" in error_text or "permission denied" in error_text or "42501" in error_text:
                return jsonify({
                    "error": "The database rejected this message. Check the trip-chat RLS policies and current trip membership."
                }), 403
            return jsonify({"error": "Message could not be saved. Please retry. If it keeps failing, share the time of this attempt with support."}), 503

    try:
        # The chat history endpoint should not wait on exact unread-count queries.
        # The trip page requests unread_only=1 separately for its badge.
        if request.args.get("unread_only") == "1":
            return jsonify({"unread_count": _trip_chat_unread_count(client, trip_id, user_id)})

        if request.args.get("sender_names") == "1":
            requested_ids = list(dict.fromkeys(
                value.strip()
                for value in request.args.get("user_ids", "").split(",")
                if value.strip()
            ))[:100]
            if not requested_ids:
                return jsonify({"names": {}})
            # Use the server-side client for this narrowly scoped public-name
            # lookup; profile RLS may otherwise hide other trip members.
            profile_rows = (
                _admin_client().table("profiles")
                .select("id, display_name, username")
                .in_("id", requested_ids)
                .execute()
                .data
                or []
            )
            return jsonify({
                "names": {
                    str(row["id"]): (row.get("display_name") or "").strip() or (row.get("username") or "").strip() or "Member"
                    for row in profile_rows
                }
            })

        unread_count = 0
        if request.args.get("messages_only") != "1":
            unread_count = _trip_chat_unread_count(client, trip_id, user_id)
        try:
            limit = max(5, min(int(request.args.get("limit") or 5), 25))
        except (TypeError, ValueError):
            limit = 5
        before = (request.args.get("before") or "").strip()
        before_id = (request.args.get("before_id") or "").strip()
        after = (request.args.get("after") or "").strip()
        after_id = (request.args.get("after_id") or "").strip()
        is_delta = bool(after and after_id.isdigit() and not before)
        query = (
            client.table("trip_chat_messages")
            .select("id, trip_id, sender_user_id, body, created_at")
            .eq("trip_id", trip_id)
        )
        if is_delta:
            # Poll only messages newer than the latest one already rendered.
            query = query.or_(
                f"created_at.gt.{after},and(created_at.eq.{after},id.gt.{int(after_id)})"
            )
            query = query.order("created_at").order("id").limit(100)
        else:
            query = query.order("created_at", desc=True).order("id", desc=True).limit(limit + 1)
            if before and before_id.isdigit():
                query = query.or_(
                    f"created_at.lt.{before},and(created_at.eq.{before},id.lt.{int(before_id)})"
                )
            elif before:
                query = query.lt("created_at", before)
        rows = query.execute().data or []
        has_more = False if is_delta else len(rows) > limit
        if not is_delta:
            rows = rows[:limit]
        # Return message rows immediately; sender names are resolved in a
        # separate request so profile lookup latency does not block first paint.
        for row in rows:
            row["sender_name"] = "Trip member"
        if not is_delta:
            rows.reverse()
        oldest = rows[0] if rows else None
        return jsonify({
            "messages": rows,
            "has_more": has_more,
            "next_before": oldest.get("created_at") if has_more and oldest else None,
            "next_before_id": oldest.get("id") if has_more and oldest else None,
            "unread_count": unread_count,
            "delta": is_delta,
        })
    except Exception:
        app.logger.exception("Could not load trip chat history")
        return jsonify({"error": "Chat history could not be loaded. Please retry."}), 503


@app.route("/withdraw-cash", methods=["GET", "POST"])
@login_required
def withdraw_cash():
    """Record cash withdrawn from a bank account as a linked pair of transfer
    legs: money OUT of a savings source and the same amount IN to a cash
    source — the only way cash is meant to increase in this app. (Being
    handed cash directly by someone is different — that's just an ordinary
    income or lending-repayment entry with Cash as the source; no pairing
    needed there since no bank balance is meant to drop alongside it.)

    Without this route, someone would have to create both legs by hand and
    could easily create only one — inflating cash on hand with no matching
    drop in the bank balance it actually came from.
    """
    client = get_user_client()
    user_id = session["user_id"]

    sources = (
        client.table("user_sources")
        .select("*")
        .eq("active", True)
        .order("name")
        .execute()
        .data
    )
    bank_sources = [s for s in sources if s["source_type"] == "savings"]
    cash_sources = [s for s in sources if s["source_type"] == "cash"]

    def render_form():
        return render_template(
            "withdraw_cash.html",
            bank_sources=bank_sources,
            cash_sources=cash_sources,
            form=request.form,
        )

    if request.method == "POST":
        amount = parse_money(request.form.get("amount"))
        from_source_id = request.form.get("from_source_id")
        to_source_id = request.form.get("to_source_id")
        notes = (request.form.get("notes") or "").strip() or None

        if amount is None:
            flash("Enter an amount greater than zero.")
            return render_form()
        if (from_source_id not in {str(s["id"]) for s in bank_sources}
                or to_source_id not in {str(s["id"]) for s in cash_sources}):
            flash("Pick a bank account to take it from and the cash account it goes into.")
            return render_form()

        transfer_group = str(uuid.uuid4())
        description = notes or "Cash withdrawal"

        def leg(direction, source_id):
            return insert_entry_and_transaction(client, user_id, description, {
                "direction": direction,
                "category": "transfer",
                "source_id": int(source_id),
                "amount": amount,
                "description": description,
                "raw_text": description,
                "transfer_group": transfer_group,
            })

        out_entry_id = None
        try:
            out_entry_id = leg("out", from_source_id)
            leg("in", to_source_id)
        except Exception:
            if out_entry_id is not None:
                try:
                    client.table("entries").delete().eq("id", out_entry_id).eq("user_id", user_id).execute()
                except Exception:
                    pass
            flash("Couldn't record the cash out. Please try again.")
            return render_form()

        flash("Cash out recorded. Bank and cash balances both updated.")
        return redirect(url_for("sources"))

    return render_form()



@app.route("/bank-transfer", methods=["GET", "POST"])
@login_required
def bank_transfer():
    """Move money between two of your own bank accounts. Recorded as two linked
    transfer entries (out of one, into the other), so both balances update and
    it never shows up as spending or income."""
    client = get_user_client()
    user_id = session["user_id"]

    sources = (
        client.table("user_sources")
        .select("*")
        .eq("active", True)
        .eq("source_type", "savings")
        .order("name")
        .execute()
        .data
    )

    def render_form():
        return render_template("bank_transfer.html", bank_sources=sources, form=request.form)

    if request.method == "POST":
        amount = parse_money(request.form.get("amount"))
        from_source_id = request.form.get("from_source_id")
        to_source_id = request.form.get("to_source_id")
        notes = (request.form.get("notes") or "").strip() or None
        bank_ids = {str(s["id"]) for s in sources}

        if amount is None:
            flash("Enter an amount greater than zero.")
            return render_form()
        if from_source_id not in bank_ids or to_source_id not in bank_ids:
            flash("Pick the bank account to send from and the one to send to.")
            return render_form()
        if from_source_id == to_source_id:
            flash("Choose two different bank accounts.")
            return render_form()

        transfer_group = str(uuid.uuid4())
        description = notes or "Bank transfer"

        def leg(direction, source_id):
            return insert_entry_and_transaction(client, user_id, description, {
                "direction": direction,
                "category": "transfer",
                "source_id": int(source_id),
                "amount": amount,
                "description": description,
                "raw_text": description,
                "transfer_group": transfer_group,
            })

        out_entry_id = None
        try:
            out_entry_id = leg("out", from_source_id)
            leg("in", to_source_id)
        except Exception:
            # Without the second leg, don't leave a dangling half-transfer.
            if out_entry_id is not None:
                try:
                    client.table("entries").delete().eq("id", out_entry_id).eq("user_id", user_id).execute()
                except Exception:
                    pass
            flash("Couldn't record the bank transfer. Please try again.")
            return render_form()

        flash("Bank transfer recorded. Both account balances updated.")
        return redirect(url_for("sources"))

    return render_form()


def compute_source_balances(client, user_id):
    """All-time balances/outstanding per source. Not period-scoped —
    these are running totals since the source was created, not tied to
    whatever date range the dashboard's period filter is showing."""
    all_sources = (
        client.table("user_sources")
        .select("*")
        .eq("active", True)
        .order("name")
        .execute()
        .data
    )

    all_txns = (
        client.table("transactions")
        .select("source_id, amount, direction, category, counterparty, transaction_date, is_previous_card_bill, affects_source_balance, trip_expense_share_id, trip_share_status")
        .eq("user_id", user_id)
        .execute()
        .data
    )

    flows = defaultdict(lambda: {"in": 0.0, "out": 0.0})
    for t in all_txns:
        sid = t.get("source_id")
        if sid is None or not t.get("amount") or t.get("affects_source_balance") is False:
            continue
        flows[sid][t["direction"]] += float(t["amount"])

    savings, credit_cards = [], []
    for s in all_sources:
        f = flows[s["id"]]
        opening = float(s.get("opening_balance") or 0)

        # Cash behaves exactly like a savings account for balance math — an
        # opening amount plus whatever's flowed in or out — it's only kept
        # visually separate (see sources.html) because it isn't a bank.
        if s["source_type"] in ("savings", "cash"):
            s["balance"] = opening + f["in"] - f["out"]
            s["minimum_balance"] = float(s.get("minimum_balance") or 0)
            s["below_minimum"] = (
                s["minimum_balance"] > 0 and s["balance"] < s["minimum_balance"]
            )
            savings.append(s)
        else:
            limit = float(s["credit_limit"]) if s.get("credit_limit") else 0
            outstanding = max(opening + f["out"] - f["in"], 0)
            s["outstanding"] = outstanding
            s["limit"] = limit
            s["limit_left"] = max(limit - outstanding, 0) if limit else None
            s["limit_pct"] = round((outstanding / limit) * 100, 1) if limit else None
            credit_cards.append(s)

    return savings, credit_cards, all_txns


def compute_net_worth(all_txns, savings, credit_cards, manual_items=None, trip_payables=0):
    total_savings = sum(s["balance"] for s in savings)
    total_cc_debt = sum(s["outstanding"] for s in credit_cards)
    total_cc_limit = sum(s["limit"] for s in credit_cards if s.get("limit"))
    overall_utilization_pct = (
        round((total_cc_debt / total_cc_limit) * 100, 1) if total_cc_limit else None
    )

    invested_out = sum(
        float(t["amount"]) for t in all_txns
        if t.get("category") == "investment" and t.get("direction") == "out" and t.get("amount")
    )
    invested_in = sum(
        float(t["amount"]) for t in all_txns
        if t.get("category") == "investment" and t.get("direction") == "in" and t.get("amount")
    )
    total_invested = invested_out - invested_in

    def counts_as_lending_asset(transaction):
        if transaction.get("trip_expense_share_id") is not None:
            return transaction.get("trip_share_status") in ("accepted", "settled")
        return True

    lent_out = sum(
        float(t["amount"]) for t in all_txns
        if t.get("category") == "lending" and t.get("direction") == "out" and t.get("amount") and counts_as_lending_asset(t)
    )
    lent_in = sum(
        float(t["amount"]) for t in all_txns
        if t.get("category") == "lending" and t.get("direction") == "in" and t.get("amount") and counts_as_lending_asset(t)
    )
    total_lent = lent_out - lent_in

    manual_items = manual_items or []
    manual_assets, manual_liabilities = compute_net_worth_manual_totals(manual_items)

    return {
        "total_savings": total_savings,
        "total_invested": total_invested,
        "total_lent": total_lent,
        "trip_payables": float(trip_payables or 0),
        "total_cc_debt": total_cc_debt,
        "manual_assets": manual_assets,
        "manual_liabilities": manual_liabilities,
        "overall_utilization_pct": overall_utilization_pct,
        "net_worth": (
            total_savings
            + total_invested
            + total_lent
            + manual_assets
            - total_cc_debt
            - manual_liabilities
            - float(trip_payables or 0)
        ),
    }


def get_salary_cycle(profile_data, today=None):
    """Return the user's current salary-cycle dates without treating future
    salary as money already available."""
    today = today or datetime.now(APP_TZ).date()
    salary = float(profile_data.get("monthly_salary") or 0)
    salary_day = profile_data.get("salary_day")
    if not salary or not salary_day:
        return None

    salary_day = int(salary_day)

    def salary_date(year, month):
        return date(
            year,
            month,
            min(salary_day, calendar.monthrange(year, month)[1]),
        )

    current_salary = salary_date(today.year, today.month)
    if today >= current_salary:
        cycle_start = current_salary
        if today.month == 12:
            next_salary = salary_date(today.year + 1, 1)
        else:
            next_salary = salary_date(today.year, today.month + 1)
    else:
        if today.month == 1:
            cycle_start = salary_date(today.year - 1, 12)
        else:
            cycle_start = salary_date(today.year, today.month - 1)
        next_salary = current_salary

    return {
        "monthly_salary": salary,
        "salary_day": salary_day,
        "cycle_start": cycle_start,
        "next_salary": next_salary,
        "days_to_salary": max((next_salary - today).days, 0),
    }


def get_category_budget_status(client, user_id, all_txns, today=None):
    """Current-month budget status. Missing budgets are simply omitted."""
    today = today or datetime.now(APP_TZ).date()
    month_start = today.replace(day=1)
    try:
        budgets = (
            client.table("category_budgets")
            .select("*")
            .eq("user_id", user_id)
            .eq("month_start", month_start.isoformat())
            .order("category")
            .execute()
            .data
        )
    except Exception:
        app.logger.exception("Category budgets unavailable")
        return []

    spent = defaultdict(float)
    for txn in all_txns:
        d = parse_iso_date(txn.get("transaction_date"))
        if (
            d
            and d.year == today.year
            and d.month == today.month
            and txn.get("category") == "expense"
            and txn.get("amount")
        ):
            spent[txn.get("expense_category") or "other"] += float(txn["amount"])

    status = []
    for budget in budgets:
        limit = float(budget.get("amount") or 0)
        used = spent.get(budget.get("category"), 0.0)
        status.append({
            **budget,
            "spent": round(used, 2),
            "remaining": round(limit - used, 2),
            "percent": round((used / limit) * 100, 1) if limit else 0,
        })
    return status


def get_due_soon_commitments(commitments, today=None, days_before=5):
    today = today or datetime.now(APP_TZ).date()
    horizon = today + timedelta(days=max(int(days_before or 5), 1))
    return [
        item for item in commitments
        if item.get("due_date") and today <= item["due_date"] <= horizon
    ]


def get_dashboard_alerts(savings, credit_cards, txns):
    """Plain, threshold-based notices for the top of Overview."""
    alerts = []

    for source in savings:
        if source.get("source_type") == "savings" and source.get("below_minimum"):
            alerts.append({
                "kind": "warning",
                "title": f"{source['name']} is below its minimum balance",
                "message": (
                    f"Current balance is {inr_filter(source['balance'])}. "
                    f"Keep at least {inr_filter(source['minimum_balance'])} in this account."
                ),
            })

    # A card near its limit is worth a warning even if nothing new was spent
    # on it this period.
    near_limit = [
        c for c in credit_cards
        if c.get("limit_pct") is not None and c["limit_pct"] >= CC_UTILIZATION_WARNING
    ]
    if near_limit:
        detail = ", ".join(f"{c['name']} ({c['limit_pct']:.0f}% used)" for c in near_limit[:3])
        alerts.append({
            "kind": "warning",
            "title": "Credit card close to its limit",
            "message": f"{detail}. Consider paying the bill down soon.",
        })

    period_expenses = sum(
        float(t.get("amount") or 0) for t in txns
        if t.get("category") == "expense" and t.get("amount")
    )
    card_spend = sum(
        float(t["amount"]) for t in txns
        if t.get("category") == "expense" and t.get("amount")
        and (t.get("user_sources") or {}).get("source_type") == "credit_card"
    )
    share = (card_spend / period_expenses * 100) if period_expenses else 0
    if card_spend and share >= CC_SPEND_SHARE_WARNING:
        alerts.append({
            "kind": "warning",
            "title": "High credit-card spending",
            "message": (
                f"Credit-card purchases are {share:.0f}% of your expenses in this period. "
                "Review them and make sure the balance stays manageable."
            ),
        })

    return alerts


def fixed_expense_due_date(year, month, due_day):
    """Return this month's due date, clamping 29-31 to the month's last day."""
    return date(year, month, min(int(due_day), calendar.monthrange(year, month)[1]))


def get_fixed_expenses_for_month(client, user_id, year=None, month=None):
    try:
        return _get_fixed_expenses_for_month(client, user_id, year, month)
    except Exception:
        app.logger.exception("Fixed expenses unavailable (has the database update been run?)")
        return []


def get_fixed_incomes_for_month(client, user_id, year=None, month=None):
    """Return this month's recurring income items and whether each was received."""
    today = datetime.now(APP_TZ).date()
    year = year or today.year
    month = month or today.month
    month_start = date(year, month, 1)
    try:
        rows = (
            client.table("fixed_incomes")
            .select("*, user_sources(name, source_type, account_identifier, account_identifier_position)")
            .eq("user_id", user_id)
            .eq("active", True)
            .order("due_day")
            .execute()
            .data
        )
        payments = (
            client.table("fixed_income_payments")
            .select("fixed_income_id, transaction_id, received_at")
            .eq("user_id", user_id)
            .eq("due_month", month_start.isoformat())
            .execute()
            .data
        )
    except Exception:
        app.logger.exception("Fixed income unavailable (has the database update been run?)")
        return []
    paid_by_id = {p["fixed_income_id"]: p for p in payments}
    result = []
    for row in rows:
        item = dict(row)
        item["due_date"] = fixed_expense_due_date(year, month, row["due_day"])
        item["payment"] = paid_by_id.get(row["id"])
        item["paid"] = bool(item["payment"])
        result.append(item)
    return result


def _get_fixed_expenses_for_month(client, user_id, year=None, month=None):
    today = datetime.now(APP_TZ).date()
    year = year or today.year
    month = month or today.month
    month_start = date(year, month, 1)
    rows = (
        client.table("fixed_expenses")
        .select("*, user_sources(name, source_type, account_identifier, account_identifier_position)")
        .eq("user_id", user_id)
        .eq("active", True)
        .order("due_day")
        .execute()
        .data
    )
    payments = (
        client.table("fixed_expense_payments")
        .select("fixed_expense_id, transaction_id, paid_at")
        .eq("user_id", user_id)
        .eq("due_month", month_start.isoformat())
        .execute()
        .data
    )
    paid_by_id = {p["fixed_expense_id"]: p for p in payments}
    result = []
    for row in rows:
        due = fixed_expense_due_date(year, month, row["due_day"])
        expiry = parse_iso_date(row.get("expiry_date")) or date(2099, 1, 1)
        if today > expiry or due > expiry:
            continue
        paid = paid_by_id.get(row["id"])
        item = dict(row)
        item["expiry_date"] = expiry
        item["due_date"] = due
        item["paid"] = bool(paid)
        item["payment"] = paid
        result.append(item)
    return result


@app.route("/budgets", methods=["GET", "POST"])
@login_required
def budgets():
    client = get_user_client()
    user_id = session["user_id"]
    today = datetime.now(APP_TZ).date()
    month_start = today.replace(day=1)

    expense_categories = get_categories(client, user_id, "expense", FIXED_EXPENSE_CATEGORIES)

    if request.method == "POST":
        category = (request.form.get("category") or "").strip()
        amount = parse_money(request.form.get("amount"))

        if category not in expense_categories:
            flash("Pick a valid expense category.")
            return redirect(url_for("budgets"))
        if amount is None:
            flash("Enter a budget amount greater than zero.")
            return redirect(url_for("budgets"))

        try:
            client.table("category_budgets").upsert({
                "user_id": user_id,
                "month_start": month_start.isoformat(),
                "category": category,
                "amount": amount,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }, on_conflict="user_id,month_start,category").execute()
            flash(f"{category.replace('_', ' ').title()} budget saved for {today.strftime('%B %Y')}.")
        except Exception:
            app.logger.exception("Could not save category budget")
            flash("Couldn't save the budget. Please run the latest database update first.")
        return redirect(url_for("budgets"))

    savings, credit_cards, all_txns = compute_source_balances(client, user_id)
    status = get_category_budget_status(client, user_id, all_txns, today)
    return render_template(
        "budgets.html",
        today=today,
        month_label=today.strftime("%B %Y"),
        categories=expense_categories,
        budgets=status,
    )


@app.route("/budgets/<int:budget_id>/delete", methods=["POST"])
@login_required
def delete_budget(budget_id):
    client = get_user_client()
    user_id = session["user_id"]
    try:
        client.table("category_budgets").delete().eq("id", budget_id).eq("user_id", user_id).execute()
        flash("Budget removed.")
    except Exception:
        flash("Couldn't remove that budget.")
    return redirect(url_for("budgets"))


@app.route("/fixed-expenses", methods=["GET", "POST"])
@login_required
def fixed_expenses():
    client = get_user_client()
    user_id = session["user_id"]

    expense_categories = get_categories(client, user_id, "expense", FIXED_EXPENSE_CATEGORIES)
    investment_categories = get_categories(client, user_id, "investment", FIXED_INVESTMENT_CATEGORIES)
    categories = expense_categories + [c for c in investment_categories if c not in expense_categories]

    if request.method == "POST":
        name = request.form.get("name", "").strip()[:60]
        amount = parse_money(request.form.get("amount"))
        category = (request.form.get("category") or "other").strip()
        # The form posts "kind:category" (for example "investment:sip"), so a
        # name like "Other" that exists in both lists can never be mistaken
        # for the wrong one. A plain value (older page) counts as an expense.
        kind, _, picked = category.partition(":")
        if not picked:
            kind, picked = "expense", category
        if kind not in ("expense", "investment"):
            kind, picked = "expense", category
        category = picked
        source_id = request.form.get("source_id") or None
        expiry_date = parse_iso_date(request.form.get("expiry_date")) or date(2099, 1, 1)
        try:
            due_day = int(request.form.get("due_day", "").strip())
        except ValueError:
            due_day = 0
        pay_ids = {r["id"] for r in client.table("user_sources").select("id, source_type")
                   .eq("user_id", user_id).eq("active", True)
                   .in_("source_type", ["savings", "cash", "credit_card"]).execute().data}
        if not name or amount is None or not 1 <= due_day <= 31 or expiry_date < datetime.now(APP_TZ).date():
            flash("Couldn't add that fixed expense. Check the name, amount, due day and expiry date.")
        elif category not in (investment_categories if kind == "investment" else expense_categories):
            flash("Pick one of the listed categories.")
        elif source_id and (not source_id.isdigit() or int(source_id) not in pay_ids):
            flash("Pick one of your bank, cash or credit card accounts.")
        else:
            row = {
                "user_id": user_id,
                "name": name,
                "amount": amount,
                "due_day": due_day,
                "category": category,
                "kind": kind,
                "source_id": int(source_id) if source_id else None,
                "expiry_date": expiry_date.isoformat(),
            }
            try:
                try:
                    client.table("fixed_expenses").insert(row).execute()
                except Exception:
                    if kind != "expense":
                        raise
                    # Database not updated with the "kind" column yet: plain
                    # expenses still save without it.
                    row.pop("kind")
                    client.table("fixed_expenses").insert(row).execute()
                flash(f"Added {name} as a monthly {'SIP / investment' if kind == 'investment' else 'fixed expense'}.")
            except Exception:
                flash("Couldn't add that. Please try again."
                      + (" Run the latest database update first." if kind == "investment" else ""))
        return redirect(url_for("fixed_expenses"))

    today = datetime.now(APP_TZ).date()
    expenses = get_fixed_expenses_for_month(client, user_id, today.year, today.month)
    fixed_incomes = get_fixed_incomes_for_month(client, user_id, today.year, today.month)
    all_sources = (
        client.table("user_sources")
        .select("id, name, source_type, account_identifier, account_identifier_position")
        .eq("user_id", user_id)
        .eq("active", True)
        .in_("source_type", ["savings", "cash", "credit_card"])
        .order("name")
        .execute()
        .data
    )
    sources = [s for s in all_sources if s.get("source_type") in ("savings", "cash")]
    pay_sources = all_sources
    return render_template(
        "fixed_expenses.html",
        expenses=expenses,
        fixed_incomes=fixed_incomes,
        sources=sources,
        pay_sources=pay_sources,
        categories=categories,
        expense_categories=expense_categories,
        investment_categories=investment_categories,
        month_label=today.strftime("%B %Y"),
        today=today,
    )


@app.route("/fixed-expenses/<int:fixed_expense_id>/edit", methods=["POST"])
@login_required
def edit_fixed_expense(fixed_expense_id):
    client = get_user_client()
    user_id = session["user_id"]
    rows = (
        client.table("fixed_expenses").select("id, name, loan_id")
        .eq("id", fixed_expense_id).eq("user_id", user_id).eq("active", True)
        .limit(1).execute().data
    )
    if not rows:
        flash("That fixed transaction could not be found.")
        return redirect(url_for("fixed_expenses"))

    amount = parse_money(request.form.get("amount"))
    try:
        due_day = int(request.form.get("due_day", "").strip())
    except (TypeError, ValueError):
        due_day = 0
    expiry_date = parse_iso_date(request.form.get("expiry_date"))

    if amount is None or amount <= 0 or not 1 <= due_day <= 31 or expiry_date is None or expiry_date < datetime.now(APP_TZ).date():
        flash("Enter a valid amount, due day and expiry date.")
        return redirect(url_for("fixed_expenses"))

    try:
        update_row = {"amount": amount, "due_day": due_day}
        if not rows[0].get("loan_id"):
            update_row["expiry_date"] = expiry_date.isoformat()
        client.table("fixed_expenses").update(update_row).eq("id", fixed_expense_id).eq("user_id", user_id).execute()
        flash("Updated amount, due date and expiry. Changes apply to future payments; past records are unchanged.")
    except Exception:
        app.logger.exception("Could not edit fixed transaction")
        flash("Couldn't update that fixed transaction. Please try again.")
    return redirect(url_for("fixed_expenses"))


@app.route("/fixed-expenses/<int:fixed_expense_id>/pay", methods=["POST"])
@login_required
def pay_fixed_expense(fixed_expense_id):
    client = get_user_client()
    user_id = session["user_id"]
    today = datetime.now(APP_TZ).date()
    month_start = today.replace(day=1)
    return_to = (request.form.get("return_to") or "").strip()
    if not return_to.startswith("/") or return_to.startswith("//") or "\\\\" in return_to:
        return_to = url_for("dashboard")

    rows = (
        client.table("fixed_expenses")
        .select("*")
        .eq("id", fixed_expense_id)
        .eq("user_id", user_id)
        .eq("active", True)
        .limit(1)
        .execute()
        .data
    )
    if not rows:
        flash("That fixed expense could not be found.")
        return redirect(return_to)
    expense = rows[0]
    actual_amount = parse_money(
        request.form.get("actual_amount"),
        default=float(expense["amount"]),
    )
    if actual_amount is None:
        flash("Enter a valid amount greater than zero.")
        return redirect(return_to)
    source_id = request.form.get("source_id") or expense.get("source_id")
    if not source_id:
        flash("Choose the account used to pay this expense.")
        return redirect(return_to)
    if expense.get("loan_id"):
        loan_rows = client.table("credit_card_loans").select("*").eq(
            "id", expense["loan_id"]
        ).eq("user_id", user_id).eq("active", True).limit(1).execute().data
        loan = loan_rows[0] if loan_rows else None
        if not loan:
            flash("This loan is already settled or inactive.")
            return redirect(return_to)
        card_rows = client.table("user_sources").select("id, source_type").eq(
            "id", loan["source_id"]
        ).eq("user_id", user_id).eq("active", True).limit(1).execute().data
        if not card_rows or card_rows[0].get("source_type") != "credit_card":
            flash("The credit card linked to this loan is unavailable.")
            return redirect(return_to)
        pay_ids = {str(r["id"]) for r in client.table("user_sources").select("id")
                   .eq("user_id", user_id).eq("active", True).in_("source_type", ["savings", "cash"]).execute().data}
        if str(source_id) not in pay_ids:
            flash("Pick one of your bank or cash accounts.")
            return redirect(return_to)
        already_paid = client.table("fixed_expense_payments").select("id").eq(
            "fixed_expense_id", fixed_expense_id
        ).eq("due_month", month_start.isoformat()).limit(1).execute().data
        if already_paid:
            flash("This fixed expense is already marked paid for this month.")
            return redirect(return_to)
        outstanding_amount = float(loan.get("outstanding_amount") or 0)
        if outstanding_amount <= 0:
            flash("There is no remaining loan balance to pay.")
            return redirect(return_to)
        if actual_amount > outstanding_amount:
            flash(f"The amount cannot exceed the remaining loan balance of ₹{outstanding_amount:,.2f}.")
            return redirect(return_to)
        amount = actual_amount
        transfer_group = str(uuid.uuid4())
        description = f"CC loan / EMI: {loan.get('name') or expense['name']}"
        created_ids = []
        old_outstanding = float(loan["outstanding_amount"])
        new_outstanding = max(round(old_outstanding - amount, 2), 0.0)
        try:
            for direction, sid in (("out", int(source_id)), ("in", int(loan["source_id"]))):
                created_ids.append(insert_entry_and_transaction(client, user_id, description, {
                    "direction": direction,
                    "category": "transfer",
                    "source_id": sid,
                    "amount": amount,
                    "description": description,
                    "raw_text": description,
                    "transaction_date": today.isoformat(),
                    "transfer_group": transfer_group,
                }))
            client.table("credit_card_loans").update({
                "outstanding_amount": new_outstanding,
                "active": new_outstanding > 0,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", loan["id"]).eq("user_id", user_id).execute()
            client.table("credit_card_loan_payments").insert({
                "loan_id": loan["id"],
                "user_id": user_id,
                "amount": amount,
                "payment_date": today.isoformat(),
                "transfer_group": transfer_group,
            }).execute()
            client.table("fixed_expense_payments").insert({
                "fixed_expense_id": fixed_expense_id,
                "user_id": user_id,
                "due_month": month_start.isoformat(),
                "transaction_id": created_ids[0],
            }).execute()
            if new_outstanding <= 0:
                client.table("fixed_expenses").update({"active": False}).eq(
                    "id", fixed_expense_id
                ).eq("user_id", user_id).execute()
            flash("EMI recorded as a bank-to-card transfer. Bank balance, card outstanding and loan balance updated.")
        except Exception:
            app.logger.exception("Could not record fixed expense loan EMI")
            try:
                client.table("credit_card_loans").update({
                    "outstanding_amount": old_outstanding,
                    "active": old_outstanding > 0,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }).eq("id", loan["id"]).eq("user_id", user_id).execute()
            except Exception:
                pass
            try:
                client.table("credit_card_loan_payments").delete().eq(
                    "transfer_group", transfer_group
                ).eq("user_id", user_id).execute()
            except Exception:
                pass
            try:
                if created_ids:
                    client.table("entries").delete().in_("id", created_ids).eq("user_id", user_id).execute()
            except Exception:
                pass
            flash("Couldn't record the EMI. Please try again.")
        return redirect(return_to)
    pay_ids = {str(r["id"]) for r in client.table("user_sources").select("id")
               .eq("user_id", user_id).eq("active", True)
               .in_("source_type", ["savings", "cash", "credit_card"]).execute().data}
    if str(source_id) not in pay_ids:
        flash("Pick one of your bank, cash or credit card accounts.")
        return redirect(return_to)

    existing = (
        client.table("fixed_expense_payments")
        .select("id")
        .eq("fixed_expense_id", fixed_expense_id)
        .eq("due_month", month_start.isoformat())
        .limit(1)
        .execute()
        .data
    )
    if existing:
        flash("This fixed expense is already marked paid for this month.")
        return redirect(return_to)

    entry_id = None
    try:
        is_investment = (expense.get("kind") or "expense") == "investment"
        entry_label = "Fixed investment" if is_investment else "Fixed expense"
        entry_id = insert_entry_and_transaction(
            client, user_id, f"{entry_label}: {expense['name']}", {
                "direction": "out",
                "category": expense.get("kind") or "expense",
                "expense_category": None if is_investment else (expense.get("category") or "other"),
                "investment_category": (expense.get("category") or "other") if is_investment else None,
                "source_id": int(source_id),
                "amount": actual_amount,
                "description": expense["name"],
                "raw_text": f"{entry_label}: {expense['name']}",
                "transaction_date": today.isoformat(),
            },
        )
        client.table("fixed_expense_payments").insert({
            "fixed_expense_id": fixed_expense_id,
            "user_id": user_id,
            "due_month": month_start.isoformat(),
            "transaction_id": entry_id,
        }).execute()
        destination = "investments" if is_investment else "expenses"
        flash(f"Marked {expense['name']} as paid and added it to your {destination}.")
    except Exception as e:
        # Undo the expense if the payment row could not be saved (for example
        # a double tap that lost the race against the unique rule), so the
        # same bill is never counted twice.
        if entry_id is not None:
            try:
                client.table("entries").delete().eq("id", entry_id).eq("user_id", user_id).execute()
            except Exception:
                pass
        if "duplicate" in str(e).lower() or "unique" in str(e).lower():
            flash("This fixed expense is already marked paid for this month.")
        else:
            flash("Couldn't mark that fixed expense as paid. Please try again.")
    return redirect(return_to)


@app.route("/fixed-expenses/<int:fixed_expense_id>/delete", methods=["POST"])
@login_required
def delete_fixed_expense(fixed_expense_id):
    client = get_user_client()
    user_id = session["user_id"]
    client.table("fixed_expenses").delete().eq("id", fixed_expense_id).eq("user_id", user_id).execute()
    flash("Fixed expense removed.")
    return redirect(url_for("fixed_expenses"))


@app.route("/fixed-income/add", methods=["POST"])
@login_required
def add_fixed_income():
    client = get_user_client()
    user_id = session["user_id"]
    is_salary = request.form.get("is_salary") == "1"
    name = "Salary" if is_salary else request.form.get("name", "").strip()[:60]
    amount = parse_money(request.form.get("amount"))
    source_id = request.form.get("source_id") or None
    try:
        due_day = int(request.form.get("due_day", "").strip())
    except (TypeError, ValueError):
        due_day = 0

    valid_destinations = {
        str(r["id"]) for r in client.table("user_sources").select("id")
        .eq("user_id", user_id).eq("active", True).in_("source_type", ["savings", "cash"]).execute().data
    }
    if not name or amount is None or not 1 <= due_day <= 31:
        flash("Enter an income name, a valid amount, and a due day from 1 to 31.")
    elif source_id and str(source_id) not in valid_destinations:
        flash("Choose a valid bank or cash account where this income arrives.")
    elif not is_salary and not source_id:
        flash("Choose the bank or cash account where this income arrives.")
    else:
        try:
            if is_salary:
                existing_salary = client.table("fixed_incomes").select("id").eq("user_id", user_id).eq("is_salary", True).eq("active", True).limit(1).execute().data
                if existing_salary:
                    flash("You already have a salary entry. Remove it before adding another.")
                    return redirect(url_for("fixed_expenses"))
            client.table("fixed_incomes").insert({
                "user_id": user_id, "name": name, "amount": amount,
                "due_day": due_day, "source_id": int(source_id) if source_id else None,
                "is_salary": is_salary,
            }).execute()
            flash("Added your salary as recurring income." if is_salary else f"Added {name} as recurring monthly income.")
        except Exception:
            app.logger.exception("Could not add fixed income")
            flash("Couldn't add recurring income. Check that the latest database update has been run.")
    return redirect(url_for("fixed_expenses"))


@app.route("/fixed-income/<int:fixed_income_id>/receive", methods=["POST"])
@login_required
def receive_fixed_income(fixed_income_id):
    client = get_user_client()
    user_id = session["user_id"]
    today = datetime.now(APP_TZ).date()
    month_start = today.replace(day=1)
    rows = (
        client.table("fixed_incomes").select("*")
        .eq("id", fixed_income_id).eq("user_id", user_id).eq("active", True)
        .limit(1).execute().data
    )
    if not rows:
        flash("That recurring income could not be found.")
        return redirect(url_for("fixed_expenses"))
    income = rows[0]
    actual_amount = parse_money(
        request.form.get("actual_amount"),
        default=float(income["amount"]),
    )
    if actual_amount is None:
        flash("Enter a valid amount greater than zero.")
        return redirect(url_for("fixed_expenses"))
    source_id = request.form.get("source_id") or income.get("source_id")
    valid_destinations = {
        str(r["id"]) for r in client.table("user_sources").select("id")
        .eq("active", True).in_("source_type", ["savings", "cash"]).execute().data
    }
    if not source_id or str(source_id) not in valid_destinations:
        flash("Choose the bank or cash account where the income arrived.")
        return redirect(url_for("fixed_expenses"))
    existing = (
        client.table("fixed_income_payments").select("id")
        .eq("fixed_income_id", fixed_income_id).eq("due_month", month_start.isoformat())
        .limit(1).execute().data
    )
    if existing:
        flash("This recurring income is already recorded for this month.")
        return redirect(url_for("fixed_expenses"))

    entry_id = None
    try:
        entry_id = insert_entry_and_transaction(client, user_id, f"Fixed income: {income['name']}", {
            "direction": "in", "category": "income", "expense_category": None,
            "source_id": int(source_id), "amount": actual_amount,
            "description": income["name"], "raw_text": f"Fixed income: {income['name']}",
            "transaction_date": today.isoformat(),
        })
        client.table("fixed_income_payments").insert({
            "fixed_income_id": fixed_income_id, "user_id": user_id,
            "due_month": month_start.isoformat(), "transaction_id": entry_id,
        }).execute()
        flash(f"Recorded {income['name']} as received and added it to your income.")
    except Exception as e:
        if entry_id is not None:
            try:
                client.table("entries").delete().eq("id", entry_id).eq("user_id", user_id).execute()
            except Exception:
                pass
        if "duplicate" in str(e).lower() or "unique" in str(e).lower():
            flash("This recurring income is already recorded for this month.")
        else:
            app.logger.exception("Could not record recurring income")
            flash("Couldn't record that income. Please try again.")
    return redirect(url_for("fixed_expenses"))


@app.route("/fixed-income/<int:fixed_income_id>/delete", methods=["POST"])
@login_required
def delete_fixed_income(fixed_income_id):
    client = get_user_client()
    client.table("fixed_incomes").delete().eq("id", fixed_income_id).eq("user_id", session["user_id"]).execute()
    flash("Recurring income removed.")
    return redirect(url_for("fixed_expenses"))


@app.route("/api/notifications", methods=["GET", "DELETE"])
@login_required
def user_notifications():
    """Persistent inbox scoped to the signed-in recipient; items remain until cleared."""
    service = get_service_client()
    if service is None:
        return jsonify(ok=False, error="Notifications are temporarily unavailable."), 503

    user_id = str(session["user_id"])
    try:
        if request.method == "GET":
            rows = (
                service.table("user_notifications")
                .select("id,title,message,created_at")
                .eq("user_id", user_id)
                .is_("cleared_at", "null")
                .order("created_at", desc=True)
                .limit(100)
                .execute()
                .data or []
            )
            return jsonify(ok=True, items=rows, count=len(rows))

        # DELETE without an id clears all active notifications for this user.
        now = datetime.now(timezone.utc).isoformat()
        notification_id = (request.args.get("id") or "").strip()
        query = (
            service.table("user_notifications")
            .update({"cleared_at": now})
            .eq("user_id", user_id)
            .is_("cleared_at", "null")
        )
        if notification_id:
            try:
                query = query.eq("id", int(notification_id))
            except ValueError:
                return jsonify(ok=False, error="Invalid notification."), 400
        query.execute()
        return jsonify(ok=True)
    except Exception as exc:
        app.logger.warning("Notification inbox request failed (%s)", type(exc).__name__)
        return jsonify(ok=False, error="Could not load or update notifications. Please try again."), 500


@app.route("/api/realtime-token", methods=["GET"])
@login_required
def realtime_token():
    """Return the current user's short-lived Supabase access token for RLS realtime subscriptions.

    The refresh token and service-role key are never exposed. The response is
    deliberately non-cacheable; clients keep the access token in memory only.
    """
    client = get_user_client()
    access_token = session.get("access_token")
    if not access_token:
        return jsonify(ok=False, error="Please sign in again."), 401
    response = jsonify(ok=True, access_token=access_token, user_id=str(session["user_id"]))
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/api/fixed-reminders", methods=["GET"])
@login_required
def fixed_reminders():
    """Due/overdue monthly commitments for the persistent on-open reminder."""
    if session.get("mode") == "trip":
        return jsonify({"items": []})
    client = get_user_client()
    user_id = session["user_id"]
    today = datetime.now(APP_TZ).date()
    # Show commitments one day before they are due, and keep showing them
    # while overdue until their payment/receipt is recorded.
    reminder_through = today + timedelta(days=1)
    expenses = get_fixed_expenses_for_month(client, user_id, today.year, today.month)
    incomes = get_fixed_incomes_for_month(client, user_id, today.year, today.month)
    all_account_rows = (
        client.table("user_sources")
        .select("id, name, source_type, active, account_identifier, account_identifier_position")
        .eq("user_id", user_id)
        .execute().data or []
    )
    account_name_counts = defaultdict(int)
    for account in all_account_rows:
        normalized_name = (account.get("name") or "").strip().casefold()
        if normalized_name:
            account_name_counts[normalized_name] += 1
    duplicate_names = {name for name, count in account_name_counts.items() if count > 1}
    # Query eligible destinations in the same way as the fixed-expenses page.
    # Keep filtering in Supabase so the reminder does not depend on a client-side
    # interpretation of the active flag.
    sources = (
        client.table("user_sources")
        .select("id, name, source_type, account_identifier, account_identifier_position")
        .eq("user_id", user_id)
        .eq("active", True)
        .in_("source_type", ["savings", "cash"])
        .order("name")
        .execute()
        .data or []
    )
    sources.sort(key=lambda account: (account.get("name") or "").casefold())
    accounts = []
    for source in sources:
        name = source.get("name") or ""
        identifier = str(source.get("account_identifier") or "")
        label = name
        if name.strip().casefold() in duplicate_names and len(identifier) == 4 and identifier.isdigit():
            masked = identifier + "••••" if source.get("account_identifier_position") == "first" else "••••" + identifier
            label = f"{name} · {masked}"
        accounts.append({"id": str(source["id"]), "name": name, "label": label})
    items = []
    for item in expenses:
        if item.get("paid") or item["due_date"] > reminder_through:
            continue
        items.append({
            "id": int(item["id"]), "name": item["name"], "amount": float(item["amount"]),
            "kind": item.get("kind") or "expense", "due_date": item["due_date"].isoformat(),
            "source_id": str(item.get("source_id") or ""), "accounts": accounts,
        })
    for item in incomes:
        if item.get("paid") or item["due_date"] > reminder_through:
            continue
        items.append({
            "id": int(item["id"]), "name": item["name"], "amount": float(item["amount"]),
            "kind": "income", "due_date": item["due_date"].isoformat(),
            "source_id": str(item.get("source_id") or ""), "accounts": accounts,
        })
    # Credit-card forecasts are read live so a changed statement/payment cycle
    # is reflected when the notification opens the modal.
    try:
        active_sources = client.table("user_sources").select("*").eq(
            "user_id", user_id
        ).eq("active", True).execute().data or []
        card_sources = [source for source in active_sources if source.get("source_type") == "credit_card"]
        transactions = client.table("transactions").select(
            "source_id,amount,direction,category,transaction_date,is_previous_card_bill,affects_source_balance"
        ).eq("user_id", user_id).execute().data or []
        loans = get_active_cc_loans(client, user_id)
        forecasts = get_credit_card_forecasts(card_sources, transactions, today=today, cc_loans=loans)
        for card in forecasts:
            due = card.get("due_date")
            amount = float(card.get("expected_bill") or 0)
            if due and today <= due <= reminder_through and amount > 0:
                items.append({
                    "id": int(card["id"]), "name": f"{card['name']} card bill",
                    "amount": amount, "kind": "credit_card", "due_date": due.isoformat(),
                    "source_id": "", "accounts": [],
                })
    except Exception:
        app.logger.exception("Could not load credit-card reminder details for user %s", user_id)
    items.sort(key=lambda item: (item["due_date"], item["kind"], item["name"].lower()))
    return jsonify({"items": items, "today": today.isoformat()})


@app.route("/sources/<int:source_id>/cc-loan", methods=["POST"])
@login_required
def update_cc_loan(source_id):
    client = get_user_client()
    user_id = session["user_id"]
    action = request.form.get("loan_action", "save")

    card = (
        client.table("user_sources")
        .select("id, source_type")
        .eq("id", source_id)
        .eq("user_id", user_id)
        .eq("active", True)
        .limit(1)
        .execute()
        .data
    )
    if not card or card[0]["source_type"] != "credit_card":
        flash("That credit card could not be found.")
        return redirect(url_for("sources"))

    try:
        if action == "remove":
            loans = client.table("credit_card_loans").select("id").eq("source_id", source_id).eq("user_id", user_id).eq("active", True).execute().data
            client.table("credit_card_loans").update({
                "active": False,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }).eq("source_id", source_id).eq("user_id", user_id).eq("active", True).execute()
            for loan in loans:
                client.table("fixed_expenses").update({"active": False}).eq(
                    "user_id", user_id
                ).eq("loan_id", loan["id"]).execute()
            flash("CC loan / EMI removed.")
            return redirect(url_for("sources"))

        original_amount = parse_money(request.form.get("original_amount"))
        outstanding_amount = parse_money(request.form.get("outstanding_amount"), allow_zero=True)
        monthly_emi = parse_money(request.form.get("monthly_emi"))
        start_date = parse_iso_date(request.form.get("start_date"))
        if start_date is None:
            start_date = datetime.now(APP_TZ).date()
        end_date = parse_iso_date(request.form.get("end_date"))

        if original_amount is None or outstanding_amount is None or monthly_emi is None or end_date is None or end_date < start_date:
            flash("Enter valid loan amounts, monthly EMI, start date and an end date on or after the start date.")
            return redirect(url_for("sources"))

        if outstanding_amount > original_amount:
            flash("Current loan outstanding cannot be greater than the original amount.")
            return redirect(url_for("sources"))

        name = " ".join((request.form.get("loan_name") or "Credit card loan").split())[:80]
        row = {
            "user_id": user_id,
            "source_id": source_id,
            "name": name or "Credit card loan",
            "original_amount": original_amount,
            "outstanding_amount": outstanding_amount,
            "monthly_emi": monthly_emi,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "active": outstanding_amount > 0,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

        existing = (
            client.table("credit_card_loans")
            .select("id")
            .eq("source_id", source_id)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
            .data
        )

        if existing:
            loan_id = int(existing[0]["id"])
            client.table("credit_card_loans").update(row).eq(
                "id", loan_id
            ).eq("user_id", user_id).execute()
        else:
            saved_loan = client.table("credit_card_loans").insert(row).execute().data
            loan_id = int(saved_loan[0]["id"])

        linked = (
            client.table("fixed_expenses").select("id")
            .eq("user_id", user_id).eq("loan_id", loan_id).limit(1).execute().data
        )
        emi_row = {
            "user_id": user_id,
            "name": name or "Credit card loan",
            "amount": monthly_emi,
            "due_day": min(start_date.day, 28),
            "category": "bills",
            "kind": "expense",
            "source_id": None,
            "active": outstanding_amount > 0 and datetime.now(APP_TZ).date() <= end_date,
            "expiry_date": end_date.isoformat(),
            "loan_id": loan_id,
        }
        if linked:
            client.table("fixed_expenses").update(emi_row).eq(
                "id", linked[0]["id"]
            ).eq("user_id", user_id).execute()
        else:
            client.table("fixed_expenses").insert(emi_row).execute()

        flash("CC loan / EMI details saved and linked to Fixed Expenses.")
    except Exception:
        app.logger.exception("Could not save CC loan")
        flash("Couldn't save the CC loan details. Please run the database update first.")

    return redirect(url_for("sources"))


@app.route("/sources/<int:source_id>/card-cycle", methods=["POST"])
@login_required
def update_card_cycle(source_id):
    client = get_user_client()
    user_id = session["user_id"]
    try:
        statement_day = int(request.form.get("statement_day", "").strip())
        payment_due_days = int(request.form.get("payment_due_days", "").strip())
    except (TypeError, ValueError):
        flash("Enter a valid statement day and days until payment.")
        return redirect(url_for("sources"))

    if not 1 <= statement_day <= 31 or not 0 <= payment_due_days <= 60:
        flash("Statement day must be 1–31 and payment due days must be 0–60.")
        return redirect(url_for("sources"))

    try:
        client.table("user_sources").update({
            "statement_day": statement_day,
            "payment_due_days": payment_due_days,
            "billing_cycle_enabled": True,
        }).eq("id", source_id).eq("user_id", user_id).eq("source_type", "credit_card").execute()
        flash("Credit-card billing cycle updated.")
    except Exception:
        flash("Couldn't save the card cycle. Run the latest database update first.")
    return redirect(url_for("sources"))


@app.route("/sources/<int:source_id>/statement", methods=["POST"])
@login_required
def save_credit_card_statement(source_id):
    client = get_user_client()
    user_id = session["user_id"]
    statement_date = parse_iso_date(request.form.get("statement_date"))
    billed_amount = parse_money(request.form.get("billed_amount"), allow_zero=True)
    if statement_date is None or billed_amount is None:
        flash("Enter a valid statement date and billed amount.")
        return redirect(url_for("sources"))
    try:
        owned = client.table("user_sources").select("id").eq(
            "id", source_id
        ).eq("user_id", user_id).eq("source_type", "credit_card").eq(
            "active", True
        ).limit(1).execute().data or []
        if not owned:
            flash("That credit card wasn't found.")
            return redirect(url_for("sources"))
        existing_statement = client.table("credit_card_statements").select(
            "id,paid_amount"
        ).eq("user_id", user_id).eq("source_id", source_id).eq(
            "statement_date", statement_date.isoformat()
        ).limit(1).execute().data or []
        already_paid = float(existing_statement[0].get("paid_amount") or 0) if existing_statement else 0.0
        if billed_amount < already_paid:
            flash("Billed amount cannot be lower than the amount already paid against this statement.")
            return redirect(url_for("sources"))
        client.table("credit_card_statements").upsert({
            "user_id": user_id,
            "source_id": source_id,
            "statement_date": statement_date.isoformat(),
            "billed_amount": billed_amount,
        }, on_conflict="source_id,statement_date").execute()
        flash("Credit-card statement saved.")
    except Exception:
        app.logger.exception("Could not save credit-card statement for source %s", source_id)
        flash("Couldn't save the billed amount. Apply the Credit Card Statements SQL migration and try again.")
    return redirect(url_for("sources"))


@app.route("/sources/<int:source_id>/identifier", methods=["POST"])
@login_required
def update_source_identifier(source_id):
    client = get_user_client()
    user_id = session["user_id"]
    identifier = (request.form.get("account_identifier") or "").strip()
    identifier_position = request.form.get("account_identifier_position", "last")
    if identifier and not re.fullmatch(r"\d{4}", identifier):
        flash("Enter exactly four digits, or leave the identifier blank.")
        return redirect(url_for("sources"))
    if identifier_position not in ("first", "last"):
        flash("Choose whether the identifier uses the first or last four digits.")
        return redirect(url_for("sources"))
    try:
        client.table("user_sources").update({
            "account_identifier": identifier or None,
            "account_identifier_position": identifier_position,
        }).eq("id", source_id).eq("user_id", user_id).execute()
        flash("Account identifier updated.")
    except Exception:
        app.logger.exception("Could not update account identifier for source %s", source_id)
        flash("Couldn't save the identifier. Apply the account-identifier database update and retry.")
    return redirect(url_for("sources"))


@app.route("/sources/<int:source_id>/upi", methods=["POST"])
@login_required
def update_source_upi(source_id):
    upi_id = (request.form.get("upi_id") or "").strip().lower()
    return_to = "profile" if request.form.get("return_to") == "profile" else "sources"
    if upi_id and not re.fullmatch(r"[a-zA-Z0-9._-]{2,64}@[a-zA-Z0-9.-]{2,64}", upi_id):
        flash("Enter a valid UPI ID or leave it blank.")
        return redirect(url_for(return_to))
    try:
        result = (
            get_user_client().table("user_sources")
            .update({"upi_id": upi_id or None})
            .eq("id", source_id).eq("user_id", session["user_id"])
            .eq("source_type", "savings").select("id").execute()
        )
        if not result.data:
            flash("Bank account not found.")
        else:
            flash("Account UPI ID updated." if upi_id else "Account UPI ID cleared.")
    except Exception:
        app.logger.exception("Could not update UPI ID for account %s", source_id)
        flash("Couldn't save the UPI ID. Apply the account UPI migration and try again.")
    return redirect(url_for(return_to))


@app.route("/sources", methods=["GET", "POST"])
@login_required
def sources():
    def log_sources_stage(stage, started_at):
        app.logger.info(
            "sources_stage=%s elapsed_ms=%.1f",
            stage,
            (time.perf_counter() - started_at) * 1000,
        )

    stage_started = time.perf_counter()
    client = get_user_client()
    log_sources_stage("client_setup", stage_started)
    user_id = session["user_id"]

    if request.method == "POST":
        name = request.form.get("name", "").strip()[:60]
        source_type = request.form.get("source_type")
        if not name or source_type not in ("savings", "cash", "credit_card"):
            flash("Add a name and choose an account type.")
            return redirect(url_for("sources"))

        identifier = (request.form.get("account_identifier") or "").strip()
        identifier_position = request.form.get("account_identifier_position", "last")
        upi_id = (request.form.get("upi_id") or "").strip().lower()
        if upi_id and not re.fullmatch(r"[a-zA-Z0-9._-]{2,64}@[a-zA-Z0-9.-]{2,64}", upi_id):
            flash("Enter a valid UPI ID or leave it blank.")
            return redirect(url_for("sources"))
        if identifier and not re.fullmatch(r"\d{4}", identifier):
            flash("Enter exactly four digits, or leave the identifier blank.")
            return redirect(url_for("sources"))
        if identifier_position not in ("first", "last"):
            flash("Choose whether the identifier uses the first or last four digits.")
            return redirect(url_for("sources"))

        row = {
            "user_id": user_id,
            "name": name,
            "source_type": source_type,
            "account_identifier": identifier or None,
            "account_identifier_position": identifier_position,
            "upi_id": upi_id or None,
        }
        bad = False
        if source_type == "savings":
            opening = parse_money(request.form.get("opening_balance"), allow_zero=True, default=0.0)
            minimum = parse_money(request.form.get("minimum_balance"), allow_zero=True, default=0.0)
            bad = opening is None or minimum is None
            row["opening_balance"], row["minimum_balance"] = opening, minimum
        elif source_type == "cash":
            opening = parse_money(request.form.get("cash_opening_balance"), allow_zero=True, default=0.0)
            bad = opening is None
            row["opening_balance"] = opening
        else:
            limit = parse_money(request.form.get("credit_limit"))
            outstanding = parse_money(request.form.get("outstanding"), allow_zero=True, default=0.0)
            billed_amount_raw = (request.form.get("initial_billed_amount") or "").strip()
            statement_date_raw = (request.form.get("initial_statement_date") or "").strip()
            initial_billed_amount = (
                parse_money(billed_amount_raw, allow_zero=True) if billed_amount_raw else None
            )
            try:
                initial_statement_date = date.fromisoformat(statement_date_raw) if statement_date_raw else None
                statement_day = int(request.form.get("statement_day", "").strip()) if request.form.get("statement_day", "").strip() else None
                payment_due_days = int(request.form.get("payment_due_days", "").strip()) if request.form.get("payment_due_days", "").strip() else None
            except ValueError:
                initial_statement_date = None
                statement_day, payment_due_days = None, None
            bad = (
                outstanding is None
                or (request.form.get("credit_limit") and limit is None)
                or (billed_amount_raw and initial_billed_amount is None)
                or (bool(billed_amount_raw) != bool(statement_date_raw))
                or (statement_date_raw and initial_statement_date is None)
                or (statement_day is not None and not 1 <= statement_day <= 31)
                or (payment_due_days is not None and not 0 <= payment_due_days <= 60)
            )
            row["credit_limit"] = limit
            row["opening_balance"] = outstanding
            row["statement_day"] = statement_day
            row["payment_due_days"] = payment_due_days
            row["billing_cycle_enabled"] = bool(statement_day is not None)
        if bad:
            flash("Check the amounts and dates. Enter both the billed amount and statement date, or leave both blank.")
            return redirect(url_for("sources"))
        try:
            inserted = client.table("user_sources").insert(row).execute().data or []
            if source_type == "credit_card" and initial_billed_amount is not None:
                if not inserted or not inserted[0].get("id"):
                    raise RuntimeError("The new credit-card account ID was not returned.")
                client.table("credit_card_statements").insert({
                    "user_id": user_id,
                    "source_id": inserted[0]["id"],
                    "statement_date": initial_statement_date.isoformat(),
                    "billed_amount": initial_billed_amount,
                    "paid_amount": 0,
                }).execute()
        except Exception as e:
            app.logger.exception("Could not add account and its initial statement")
            if "duplicate key" in str(e).lower():
                flash("An account with this name and identifier already exists.")
            else:
                flash("Couldn't add that account. Please try again.")
        return redirect(url_for("sources"))

    stage_started = time.perf_counter()
    savings, credit_cards, _ = compute_source_balances(client, user_id)
    log_sources_stage("source_balances", stage_started)

    stage_started = time.perf_counter()
    cash = [s for s in savings if s["source_type"] == "cash"]
    savings = [s for s in savings if s["source_type"] == "savings"]
    log_sources_stage("account_list_processing", stage_started)

    stage_started = time.perf_counter()
    try:
        statement_rows = client.table("credit_card_statements").select(
            "id,source_id,statement_date,billed_amount,paid_amount"
        ).eq("user_id", user_id).order("statement_date", desc=True).execute().data or []
        latest_statements = {}
        for statement in statement_rows:
            latest_statements.setdefault(statement["source_id"], statement)
        for card in credit_cards:
            card["latest_statement"] = latest_statements.get(card["id"])
    except Exception:
        app.logger.info("Credit-card statement history is not available yet; apply its SQL migration.")
        for card in credit_cards:
            card["latest_statement"] = None

    stage_started = time.perf_counter()
    cc_loans = get_active_cc_loans(client, user_id)
    log_sources_stage("active_credit_card_loans", stage_started)

    stage_started = time.perf_counter()
    response = render_template(
        "sources.html",
        savings=savings,
        cash=cash,
        credit_cards=credit_cards,
        cc_loans=cc_loans,
        today=datetime.now(APP_TZ).date().isoformat(),
        expense_accounts=client.table("user_sources").select("id,name,source_type,account_identifier,account_identifier_position,upi_id").eq("user_id", user_id).eq("active", True).in_("source_type", ["savings", "cash"]).order("name").execute().data,
        default_expense_source_id=(client.table("profiles").select("default_expense_source_id").eq("id", user_id).limit(1).execute().data or [{}])[0].get("default_expense_source_id"),
    )
    log_sources_stage("template_render", stage_started)
    return response


@app.template_filter("inr")
def inr_filter(value):
    """12345.6 -> ₹12,345.60 (Indian digit grouping, sign in front)."""
    try:
        x = round(float(value), 2)
    except (TypeError, ValueError):
        x = 0.0
    whole, frac = f"{abs(x):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return ("-" if x < 0 else "") + "₹" + whole + "." + frac


@app.template_filter("nice_date")
def nice_date(value):
    """Format ISO date strings and Python date/datetime values for UI."""
    if not value:
        return ""
    if isinstance(value, datetime):
        d = value.date()
    elif isinstance(value, date):
        d = value
    else:
        try:
            d = datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return str(value)
    return d.strftime("%d-%b-%Y").upper()


def get_period_start(period):
    return get_dashboard_period_start(period, datetime.now(APP_TZ))


@app.route("/transactions")
@login_required
def transactions():
    """Show the signed-in user's transactions in a paginated grid."""
    client = get_user_client()
    user_id = session["user_id"]
    page_size = 20
    try:
        page = max(int(request.args.get("page", "1")), 1)
    except (TypeError, ValueError):
        page = 1

    try:
        count_result = (
            client.table("transactions")
            .select("id", count="exact")
            .eq("user_id", user_id)
            .execute()
        )
        total_count = count_result.count or 0
        total_pages = max((total_count + page_size - 1) // page_size, 1)
        page = min(page, total_pages)
        offset = (page - 1) * page_size
        result = (
            client.table("transactions")
            .select("*, user_sources(name, source_type, account_identifier, account_identifier_position)")
            .eq("user_id", user_id)
            .order("transaction_date", desc=True)
            .order("created_at", desc=True)
            .range(offset, offset + page_size - 1)
            .execute()
        )
        rows = result.data or []
        error = None
    except Exception:
        app.logger.exception("Could not load paginated transactions")
        rows = []
        total_count = 0
        total_pages = 1
        page = 1
        error = "Transactions could not be loaded right now. Please refresh and try again."

    return render_template(
        "transactions.html",
        transactions=rows,
        page=page,
        page_size=page_size,
        total_count=total_count,
        total_pages=total_pages,
        first_record=((page - 1) * page_size + 1) if total_count else 0,
        last_record=min(page * page_size, total_count),
        error=error,
    )


def _wrapped_period(kind, period_key):
    if kind == "monthly":
        try:
            year, month = (int(part) for part in period_key.split("-"))
            start = date(year, month, 1)
            end = date(year, month, calendar.monthrange(year, month)[1])
        except (TypeError, ValueError):
            abort(404)
    elif kind == "yearly":
        try:
            year = int(period_key)
            start, end = date(year, 1, 1), date(year, 12, 31)
        except (TypeError, ValueError):
            abort(404)
    else:
        abort(404)
    if start > datetime.now(APP_TZ).date():
        abort(404)
    return start, end


@app.before_request
def auto_open_wrapped_on_release_day():
    # Open completed-period Wrapped automatically on the first Personal
    # landing-page visit after a month/year ends. Never add a manual nav link.
    # Do not interrupt Trip mode, API calls, forms, or other sections.
    if request.method != "GET" or request.endpoint not in ("entry", "dashboard"):
        return None
    user_id = session.get("user_id")
    if not user_id or session.get("mode") == "trip":
        return None
    today = datetime.now(APP_TZ).date()
    try:
        client = get_user_client()
        rows = client.table("profiles").select(
            "monthly_wrapped_seen, yearly_wrapped_seen"
        ).eq("id", user_id).limit(1).execute().data
        seen = rows[0] if rows else {}
        if today.month == 1 and today.day == 1:
            year_key = today.year - 1
            if seen.get("yearly_wrapped_seen") != year_key:
                client.table("profiles").upsert({
                    "id": user_id, "yearly_wrapped_seen": year_key
                }).execute()
                return redirect(url_for("wrapped", kind="yearly", period_key=str(year_key)))
        if today.day == 1:
            prior_month = today.replace(day=1) - timedelta(days=1)
            month_key = prior_month.strftime("%Y-%m")
            if seen.get("monthly_wrapped_seen") != month_key:
                client.table("profiles").upsert({
                    "id": user_id, "monthly_wrapped_seen": month_key
                }).execute()
                return redirect(url_for("wrapped", kind="monthly", period_key=month_key))
    except SessionExpired:
        # This optional before-request feature must not emit a traceback or
        # swallow the login redirect when the user's Supabase session expired.
        session.clear()
        flash("Your session has expired. Please log in again.")
        return redirect(url_for("login"))
    except SessionRefreshUnavailable:
        app.logger.info("Wrapped auto-open skipped because auth refresh is temporarily unavailable")
        return None
    except Exception:
        app.logger.exception("Wrapped auto-open check failed")
    return None


@app.route("/wrapped/<kind>/<period_key>")
@login_required
def wrapped(kind, period_key):
    start, end = _wrapped_period(kind, period_key)
    client = get_user_client()
    rows = _fetch_transactions(client, session["user_id"], start, end,
        "id, direction, category, expense_category, amount, transaction_date, description")
    expenses = [r for r in rows if r.get("direction") == "out" and r.get("category") == "expense"]
    incomes = [r for r in rows if r.get("direction") == "in" and r.get("category") == "income"]
    investments = [r for r in rows if r.get("direction") == "out" and r.get("category") == "investment"]
    total_expense = round(sum(float(r.get("amount") or 0) for r in expenses), 2)
    total_income = round(sum(float(r.get("amount") or 0) for r in incomes), 2)
    total_investment = round(sum(float(r.get("amount") or 0) for r in investments), 2)
    categories = defaultdict(float)
    monthly = defaultdict(lambda: {"income": 0.0, "expense": 0.0})
    for row in expenses:
        categories[row.get("expense_category") or "Other"] += float(row.get("amount") or 0)
    for row in rows:
        key = str(row.get("transaction_date") or "")[:7]
        amount = float(row.get("amount") or 0)
        if row.get("direction") == "in" and row.get("category") == "income":
            monthly[key]["income"] += amount
        elif row.get("direction") == "out" and row.get("category") == "expense":
            monthly[key]["expense"] += amount
    top_categories = sorted([{"name": k, "amount": round(v, 2)} for k, v in categories.items()],
        key=lambda item: item["amount"], reverse=True)[:5]
    largest = max(expenses, key=lambda r: float(r.get("amount") or 0), default=None)
    month_labels = []
    cursor = start.replace(day=1)
    while cursor <= end:
        item = monthly[cursor.strftime("%Y-%m")]
        month_labels.append({"label": cursor.strftime("%b"), "income": round(item["income"], 2), "expense": round(item["expense"], 2)})
        cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
    return render_template("wrapped.html", kind=kind,
        title=start.strftime("%B %Y") if kind == "monthly" else str(start.year),
        start=start, end=end, total_income=total_income, total_expense=total_expense,
        total_investment=total_investment, net=round(total_income-total_expense-total_investment, 2),
        transaction_count=len(rows), expense_count=len(expenses), top_categories=top_categories,
        largest=largest, month_labels=month_labels,
        max_category=max([x["amount"] for x in top_categories], default=1) or 1,
        max_income=max([x["income"] for x in month_labels], default=1) or 1,
        max_expense=max([x["expense"] for x in month_labels], default=1) or 1)


@app.route("/dashboard")
@login_required
def dashboard():
    def log_dashboard_stage(stage, started_at):
        app.logger.info(
            "dashboard_stage=%s elapsed_ms=%.1f",
            stage,
            (time.perf_counter() - started_at) * 1000,
        )

    stage_started = time.perf_counter()
    client = get_user_client()
    log_dashboard_stage("client_setup", stage_started)
    user_id = session["user_id"]
    period = request.args.get("period", "month")
    if period not in ("today", "week", "month", "year", "all"):
        period = "month"

    query = (
        client.table("transactions")
        .select("*, user_sources(name, source_type, account_identifier, account_identifier_position)")
        .eq("user_id", user_id)
    )
    start = get_period_start(period)
    if start:
        query = query.gte("transaction_date", start.date().isoformat())
    stage_started = time.perf_counter()
    txns = query.order("transaction_date", desc=True).order("created_at", desc=True).execute().data
    log_dashboard_stage("transactions_query", stage_started)

    stage_started = time.perf_counter()
    flow_summary = calculate_dashboard_flow(txns)
    log_dashboard_stage("transaction_flow_calculation", stage_started)
    total_in = flow_summary["total_in"]
    total_out = flow_summary["total_out"]
    net = flow_summary["net"]
    expense_by_category = flow_summary["expense_by_category"]
    outgoing_by_category = flow_summary["outgoing_by_category"]
    spend_by_source = flow_summary["spend_by_source"]

    recent = txns[:5]

    stage_started = time.perf_counter()
    savings, credit_cards, all_txns = compute_source_balances(client, user_id)
    log_dashboard_stage("source_balances", stage_started)
    stage_started = time.perf_counter()
    manual_items = get_net_worth_manual_items() if net_worth_is_unlocked() else []
    log_dashboard_stage("manual_net_worth_items", stage_started)
    stage_started = time.perf_counter()
    try:
        profile_settings_rows = client.table("profiles").select("reminder_days_before").eq("id", user_id).limit(1).execute().data
        profile_settings = profile_settings_rows[0] if profile_settings_rows else {}
        salary_rows = client.table("fixed_incomes").select("amount, due_day").eq("user_id", user_id).eq("active", True).eq("is_salary", True).limit(1).execute().data
        if salary_rows:
            profile_settings["monthly_salary"] = salary_rows[0].get("amount")
            profile_settings["salary_day"] = salary_rows[0].get("due_day")
    except Exception:
        profile_settings = {}
    log_dashboard_stage("profile_settings_query", stage_started)
    stage_started = time.perf_counter()
    trip_payables = get_trip_payables(client, user_id)
    log_dashboard_stage("trip_payables", stage_started)

    stage_started = time.perf_counter()
    wealth = compute_net_worth(all_txns, savings, credit_cards, manual_items, trip_payables)
    log_dashboard_stage("net_worth_calculation", stage_started)

    # Fixed monthly commitments plus expected CC statements form the dashboard's
    # future obligations. They are independent of the period tabs.
    today = datetime.now(APP_TZ).date()
    stage_started = time.perf_counter()
    cc_loans = get_active_cc_loans(client, user_id)
    log_dashboard_stage("active_credit_card_loans", stage_started)

    stage_started = time.perf_counter()
    card_forecasts = get_credit_card_forecasts(credit_cards, all_txns, today, cc_loans)
    log_dashboard_stage("credit_card_forecasts", stage_started)

    stage_started = time.perf_counter()
    try:
        fixed_expenses = get_fixed_expenses_for_month(client, user_id, today.year, today.month)
    except Exception:
        # An extra on this page: if its tables are missing or unreachable, the
        # Overview should still open instead of showing an error page.
        app.logger.exception("Fixed expenses could not be loaded for the Overview")
        fixed_expenses = []
    log_dashboard_stage("fixed_expenses_query", stage_started)

    stage_started = time.perf_counter()
    try:
        upcoming_commitments = get_upcoming_commitments(
            client,
            user_id,
            card_forecasts,
            fixed_items_by_month={(today.year, today.month): fixed_expenses},
        )
    except Exception:
        app.logger.exception("Upcoming commitments could not be loaded")
        upcoming_commitments = []
    log_dashboard_stage("upcoming_commitments", stage_started)

    stage_started = time.perf_counter()
    salary_cycle = get_salary_cycle(profile_settings, today)
    log_dashboard_stage("salary_cycle_calculation", stage_started)

    stage_started = time.perf_counter()
    category_budgets = get_category_budget_status(client, user_id, all_txns, today)
    log_dashboard_stage("category_budget_status", stage_started)
    reminder_days_before = int(profile_settings.get("reminder_days_before") or 5)
    due_soon_commitments = get_due_soon_commitments(
        upcoming_commitments,
        today,
        reminder_days_before,
    )

    # Safe to Spend covers commitments due in the next 31 days, including
    # items that fall just over a calendar-month boundary.
    safe_spend_commitments = filter_commitments_through_date(
        upcoming_commitments, today + timedelta(days=31)
    )

    fixed_total = sum(
        float(x["amount"] or 0) for x in fixed_expenses
        if not x["paid"] and (x.get("kind") or "expense") == "expense"
    )
    fixed_investment_total = sum(
        float(x["amount"] or 0) for x in fixed_expenses
        if not x["paid"] and (x.get("kind") or "expense") == "investment"
    )
    fixed_paid_total = sum(float(x["amount"] or 0) for x in fixed_expenses if x["paid"])
    fixed_commitments_total = fixed_total + fixed_investment_total
    fixed_bank_cash = float(wealth["total_savings"])
    fixed_remaining = max(round(fixed_bank_cash - fixed_commitments_total, 2), 0.0)
    fixed_shortfall = max(round(fixed_commitments_total - fixed_bank_cash, 2), 0.0)
    safe_spend_calculation = calculate_safe_to_spend(savings, safe_spend_commitments)
    safe_to_spend = safe_spend_calculation["safe_to_spend"]
    safe_spend_bank_cash = safe_spend_calculation["total_cash"]
    safe_spend_committed = safe_spend_calculation["committed"]
    safe_spend_shortfall = safe_spend_calculation["commitment_shortfall"]
    safe_spend_minimum_reserve = safe_spend_calculation["minimum_reserve"]
    safe_spend_minimum_shortfall = safe_spend_calculation["minimum_balance_shortfall"]
    safe_spend_minimum_accounts = safe_spend_calculation["minimum_balance_accounts"]
    safe_spend_before_commitments = safe_spend_calculation["spendable_before_commitments"]
    safe_to_spend_after_salary = (
        round(safe_to_spend + salary_cycle["monthly_salary"], 2)
        if salary_cycle else None
    )
    safe_spend_fixed = sum(
        float(x.get("amount") or 0)
        for x in safe_spend_commitments
        if x.get("kind") == "fixed"
    )
    safe_spend_investments = sum(
        float(x.get("amount") or 0)
        for x in safe_spend_commitments
        if x.get("kind") == "investment"
    )
    safe_spend_cc = sum(
        float(x.get("amount") or 0)
        for x in safe_spend_commitments
        if x.get("kind") == "credit_card"
    )
    stage_started = time.perf_counter()
    alerts = get_dashboard_alerts(savings, credit_cards, txns)
    log_dashboard_stage("alerts_calculation", stage_started)

    expected_cc_total = sum(
        float(c.get("expected_bill") or 0) for c in card_forecasts
    )

    # Credit-card overview. Utilization is based only on recorded card balances;
    # loan principal/EMIs are never added to outstanding a second time.
    total_cc_limit = sum(float(c.get("limit") or 0) for c in credit_cards)
    total_cc_used = sum(float(c.get("outstanding") or 0) for c in credit_cards)
    credit_card_overview = {
        "total_limit": total_cc_limit,
        "total_used": total_cc_used,
        "available_credit": max(total_cc_limit - total_cc_used, 0.0),
        "utilization_pct": round(total_cc_used / total_cc_limit * 100, 1) if total_cc_limit else None,
        "cards_count": len(credit_cards),
    }

    # Build due-month forecasts for this month and the next two months.
    # The first statement uses current-cycle spending + one EMI. Later
    # statements forecast only the EMI; future card purchases are unknown.
    current_month = today.replace(day=1)
    credit_card_due_periods = []
    month_anchors = []
    anchor = current_month
    for _ in range(3):
        month_anchors.append(anchor)
        anchor = (anchor.replace(day=28) + timedelta(days=4)).replace(day=1)

    def _add_months(day_value, months):
        month_index = day_value.month - 1 + months
        year_value = day_value.year + month_index // 12
        month_value = month_index % 12 + 1
        return date(year_value, month_value, min(day_value.day, calendar.monthrange(year_value, month_value)[1]))

    period_cards_by_month = {m: [] for m in month_anchors}
    period_end = (month_anchors[-1].replace(day=28) + timedelta(days=4)).replace(day=1)
    for forecast in card_forecasts:
        card_id = int(forecast["id"])
        cycle = get_card_cycle_dates(forecast.get("statement_day"), today)
        if not cycle or not forecast.get("cycle_configured"):
            continue

        loan = cc_loans.get(card_id)
        loan_remaining = max(float(loan.get("outstanding_amount") or 0), 0.0) if loan else 0.0
        monthly_emi = max(float(loan.get("monthly_emi") or 0), 0.0) if loan else 0.0
        statement_date = cycle["next_statement_date"]
        due_days = int(forecast.get("payment_due_days") or 0)

        for cycle_index in range(6):
            due_date = statement_date + timedelta(days=due_days)
            if due_date >= period_end:
                break

            is_next_statement = due_date == forecast.get("due_date")
            if is_next_statement:
                amount = max(float(forecast.get("expected_bill") or 0), 0.0)
            else:
                amount = min(monthly_emi, loan_remaining) if monthly_emi > 0 else 0.0

            if loan and monthly_emi > 0 and amount > 0:
                loan_remaining = max(loan_remaining - min(monthly_emi, loan_remaining), 0.0)

            month_key = due_date.replace(day=1)
            if month_key in period_cards_by_month and amount > 0:
                period_cards_by_month[month_key].append({
                    **forecast,
                    "expected_bill": round(amount, 2),
                    "due_date": due_date,
                    "forecast_type": "next_statement" if is_next_statement else "emi_projection",
                })

            statement_date = _add_months(statement_date, 1)

    for month_anchor in month_anchors:
        period_cards = period_cards_by_month[month_anchor]
        credit_card_due_periods.append({
            "label": month_anchor.strftime("%B %Y"),
            "total": round(sum(float(c.get("expected_bill") or 0) for c in period_cards), 2),
            "cards": period_cards,
        })
    if expected_cc_total > 0:
        alerts.append({
            "kind": "info",
            "title": "Expected credit-card bills",
            "message": f"Upcoming statement bills are {inr_filter(expected_cc_total)} based on current billing-cycle spending.",
        })

    # Outstanding loans by person — all-time, like net worth, not scoped to
    # the period tabs. Only people with a nonzero balance are shown; fully
    # repaid loans (out - in == 0) drop off automatically.
    stage_started = time.perf_counter()
    _, outstanding_loans = get_lending_summary(client, user_id, all_txns)
    log_dashboard_stage("lending_summary", stage_started)

    stage_started = time.perf_counter()
    response = render_template(
        "dashboard.html",
        period=period,
        total_in=total_in,
        total_out=total_out,
        net=net,
        txn_count=len(txns),
        expense_labels=list(expense_by_category.keys()),
        expense_values=list(expense_by_category.values()),
        flow_labels=[item[0] for item in sorted(outgoing_by_category.items(), key=lambda item: item[1], reverse=True)],
        flow_values=[item[1] for item in sorted(outgoing_by_category.items(), key=lambda item: item[1], reverse=True)],
        source_labels=list(spend_by_source.keys()),
        source_values=list(spend_by_source.values()),
        recent=recent,
        wealth=wealth,
        wealth_unlocked=net_worth_is_unlocked(),
        outstanding_loans=outstanding_loans,
        fixed_expenses=fixed_expenses,
        fixed_total=fixed_total,
        fixed_investment_total=fixed_investment_total,
        fixed_paid_total=fixed_paid_total,
        card_forecasts=card_forecasts,
        expected_cc_total=expected_cc_total,
        credit_card_overview=credit_card_overview,
        credit_card_due_periods=credit_card_due_periods,
        upcoming_commitments=upcoming_commitments,
        safe_to_spend=safe_to_spend,
        fixed_commitments_total=fixed_commitments_total,
        fixed_remaining=fixed_remaining,
        fixed_shortfall=fixed_shortfall,
        safe_spend_bank_cash=safe_spend_bank_cash,
        safe_spend_shortfall=safe_spend_shortfall,
        safe_spend_minimum_reserve=safe_spend_minimum_reserve,
        safe_spend_minimum_shortfall=safe_spend_minimum_shortfall,
        safe_spend_minimum_accounts=safe_spend_minimum_accounts,
        safe_spend_before_commitments=safe_spend_before_commitments,
        safe_spend_fixed=safe_spend_fixed,
        safe_spend_investments=safe_spend_investments,
        safe_spend_cc=safe_spend_cc,
        salary_cycle=salary_cycle,
        safe_to_spend_after_salary=safe_to_spend_after_salary,
        category_budgets=category_budgets,
        due_soon_commitments=due_soon_commitments,
        reminder_days_before=reminder_days_before,
        alerts=alerts,
        report_from=datetime.now(APP_TZ).date().replace(day=1).isoformat(),
        report_to=datetime.now(APP_TZ).date().isoformat(),
    )
    log_dashboard_stage("template_render", stage_started)
    return response


@app.route("/sw.js")
def service_worker():
    # Served from the site root (not /static/) so the service worker's scope
    # covers the whole app, which installing to a home screen requires.
    response = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/manifest.json")
def web_manifest():
    response = send_from_directory(app.static_folder, "manifest.json", mimetype="application/manifest+json")
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/favicon.ico")
def favicon():
    # Some browsers request /favicon.ico by convention no matter what the
    # <head> <link> tags say — this is what was showing up as harmless but
    # noisy 404s in the deploy logs before.
    return redirect(url_for("static", filename="favicon.svg"))


@app.route("/health")
def health():
    return "OK"


@app.route("/version")
def version():
    """Expose non-sensitive release metadata for deployment verification."""
    return jsonify({
        "version": MINTO_VERSION,
        "commit": os.environ.get("RAILWAY_GIT_COMMIT_SHA", os.environ.get("GIT_COMMIT_SHA", "unknown")),
        "pull_request": os.environ.get("MINTO_RELEASE_PR_NUMBER") or None,
    })


from admin_panel import register_admin_routes
register_admin_routes(app, login_required, admin_required, _admin_client)

if __name__ == "__main__":
    app.run(debug=True)
