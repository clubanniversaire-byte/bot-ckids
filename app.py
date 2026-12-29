import os
import re
import json
import time
import base64
import requests
import threading  # ספריה לתהליכי רקע
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask import Flask, request, make_response, send_from_directory

app = Flask(__name__)

MEDIA_DIR = "stored_media"
if not os.path.exists(MEDIA_DIR):
    os.makedirs(MEDIA_DIR)

# ==========================================
# CONFIGURATION DES VARIABLES
# ==========================================
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "MY_SECRET_TOKEN_123")
ADMIN_PHONE = os.environ.get("ADMIN_PHONE")
CLEAN_ADMIN_PHONE = "".join(filter(str.isdigit, str(ADMIN_PHONE or "")))
GOOGLE_SHEET_URL = (os.environ.get("GOOGLE_SHEET_URL") or "").strip()
# כתובת לסנכרון קבוע של מצב השיחות ותמונות (אם לא הוגדר, ייעשה שימוש ב-GOOGLE_SHEET_URL רק לאחר אימות שהוא תומך ב-load_state)
CHAT_STATE_SYNC_URL = os.environ.get("CHAT_STATE_SYNC_URL", "").strip()
SYNC_URL = CHAT_STATE_SYNC_URL or GOOGLE_SHEET_URL
CHAT_STATE_FILE = os.environ.get("CHAT_STATE_FILE", os.path.join(MEDIA_DIR, "chat_state.json"))
GRAPH_API_VERSION = os.environ.get("GRAPH_API_VERSION", "v25.0")
WATCH_VIDEO_URL = os.environ.get("WATCH_VIDEO_URL", "").strip()

try:
    LOCAL_TZ = ZoneInfo("Europe/Paris")
except Exception:
    LOCAL_TZ = None

# Connexion WooCommerce
WC_STORE_URL = os.environ.get("WC_STORE_URL")
WC_CONSUMER_KEY = os.environ.get("WC_CONSUMER_KEY")
WC_CONSUMER_SECRET = os.environ.get("WC_CONSUMER_SECRET")

FINAL_THANK_YOU_MSG = "Merci pour votre message ! Nous vous recontacterons très prochainement. 💙"

USER_STATES = {}
PROCESSED_MESSAGE_IDS = set()
# מיפוי בין מזהה הודעת וואטסאפ שנשלחה לאדמין (wamid) למספר הטלפון של הלקוח
ADMIN_TICKET_MAP = {}
ADMIN_TEMPLATE_IDS = {}     # מזהי הודעות תבנית שנשלחו לאדמין (למניעת כפילות בגיבוי)
RECENT_CLIENTS = []         # רשימת מספרי הלקוחות האחרונים שפנו
ADMIN_ACTIVE_TARGET = None  # הלקוח שנבחר כרגע לשליחה מהאדמין
CONVERSATION_HISTORY = {}   # היסטוריית שיחה לכל לקוח לצורך תקציר בכל תשובה

STATE_LOCK = threading.RLock()
_FILE_WRITE_LOCK = threading.Lock()
_LOCAL_STATE_LOADED = False
_STATE_LOADED = False
_REMOTE_STATE_VERIFIED = False
_LAST_LOAD_ATTEMPT = 0.0
LOAD_RETRY_COOLDOWN_SEC = 60
_SAVE_SEQ = 0

MAX_HISTORY_PER_CLIENT = 30
MAX_HISTORY_CLIENTS = 40
MAX_TICKET_MAP_SIZE = 150

TRACKING_REGEX = re.compile(r"(?<![A-Za-z0-9])([A-Z]{2}\d{9}[A-Z]{2})(?![A-Za-z0-9])", re.IGNORECASE)
TRACKING_URL_REGEX = re.compile(r"listeNumerosLT=([A-Za-z0-9]+)", re.IGNORECASE)
TRACKING_KEY_HINTS = (
    "tracking", "suivi", "chrono", "parcel", "skybill",
    "expedition", "expédition", "colis", "lt_num", "numero_lt", "shipment"
)
EXACT_TRACKING_KEYS = {
    "_tracking_number", "tracking_number", "tracking_code",
    "numero_suivi", "num_suivi", "_chronopost_tracking_number",
    "skybillnumber", "skybill_number", "parcel_number", "_parcel_number"
}


def normalize_public_host(host_url):
    base = (host_url or "").rstrip("/")
    if base.startswith("http://") and "onrender.com" in base:
        base = "https://" + base[len("http://"):]
    return base


def get_watch_video_url(host_url):
    if WATCH_VIDEO_URL:
        return WATCH_VIDEO_URL
    local_path = os.path.join(MEDIA_DIR, "tsivot_watch.mp4")
    if os.path.exists(local_path):
        return f"{normalize_public_host(host_url)}/media/tsivot_watch.mp4"
    return ""


def parse_wc_datetime(dt_str):
    if not dt_str:
        return None
    try:
        cleaned = str(dt_str).strip().replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned)
    except Exception:
        try:
            return datetime.strptime(str(dt_str)[:10], "%Y-%m-%d")
        except Exception:
            return None


def _find_tracking_in_value(val, allow_plain_code=False):
    if val is None:
        return None
    if isinstance(val, str):
        url_match = TRACKING_URL_REGEX.search(val)
        if url_match:
            return url_match.group(1).upper()
        match = TRACKING_REGEX.search(val)
        if match:
            return match.group(1).upper()
        cleaned = val.strip().upper()
        if allow_plain_code and re.fullmatch(r"[A-Z0-9]{8,25}", cleaned):
            return cleaned
        return None
    if isinstance(val, list):
        for item in val:
            found = _find_tracking_in_value(item, allow_plain_code=False)
            if found:
                return found
        return None
    if isinstance(val, dict):
        for k, v in val.items():
            kl = str(k).lower()
            is_exact = kl in EXACT_TRACKING_KEYS or "tracking_number" in kl or "skybill" in kl
            found = _find_tracking_in_value(v, allow_plain_code=is_exact)
            if found:
                return found
        return None
    return None


def get_woocommerce_order(order_id):
    if not WC_STORE_URL or not WC_CONSUMER_KEY or not WC_CONSUMER_SECRET:
        print("WooCommerce Error: Missing WC environment variables", flush=True)
        return None
    base_url = f"{WC_STORE_URL.rstrip('/')}/wp-json/wc/v3/orders/{order_id}"
    params = {"consumer_key": WC_CONSUMER_KEY, "consumer_secret": WC_CONSUMER_SECRET}
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        response = requests.get(base_url, params=params, headers=headers, timeout=10)
        if response.status_code == 200:
            response.encoding = "utf-8-sig"
            return response.json()
        if response.status_code == 404:
            return "NOT_FOUND"
        print(f"WooCommerce API Error ({response.status_code}): {response.text[:300]}", flush=True)
        return None
    except Exception as e:
        print(f"WooCommerce Exception: {e}", flush=True)
        return None


def get_woocommerce_order_notes(order_id):
    if not WC_STORE_URL or not WC_CONSUMER_KEY or not WC_CONSUMER_SECRET:
        return []
    base_url = f"{WC_STORE_URL.rstrip('/')}/wp-json/wc/v3/orders/{order_id}/notes"
    params = {"consumer_key": WC_CONSUMER_KEY, "consumer_secret": WC_CONSUMER_SECRET}
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        response = requests.get(base_url, params=params, headers=headers, timeout=10)
        if response.status_code == 200:
            response.encoding = "utf-8-sig"
            notes = response.json()
            return notes if isinstance(notes, list) else []
        print(f"WooCommerce Notes Error ({response.status_code}): {response.text[:200]}", flush=True)
        return []
    except Exception as e:
        print(f"WooCommerce Notes Exception: {e}", flush=True)
        return []


def extract_tracking_number(order_id, order_info, notes=None):
    # 1. חיפוש ב-meta_data של ההזמנה לפי מפתחות מוכרים
    meta_data = order_info.get("meta_data", []) or []
    for meta in meta_data:
        key = str(meta.get("key", "")).lower()
        val = meta.get("value")
        is_exact = key in EXACT_TRACKING_KEYS
        if is_exact or any(h in key for h in TRACKING_KEY_HINTS):
            found = _find_tracking_in_value(val, allow_plain_code=is_exact)
            if found:
                return found

    # 2. גיבוי: חיפוש תבנית של מספר מעקב בכל שדות ה-meta_data
    for meta in meta_data:
        found = _find_tracking_in_value(meta.get("value"), allow_plain_code=False)
        if found:
            return found

    # 3. חיפוש ב-customer_note
    customer_note = str(order_info.get("customer_note", "") or "")
    found = _find_tracking_in_value(customer_note, allow_plain_code=False)
    if found:
        return found

    # 4. חיפוש בהערות ההזמנה (Order Notes)
    if notes is None:
        notes = get_woocommerce_order_notes(order_id)
    for note in notes:
        note_text = str(note.get("note", "") or "")
        found = _find_tracking_in_value(note_text, allow_plain_code=False)
        if found:
            return found

    return None


def is_bovini_shipping_method(order_info):
    for line in order_info.get("shipping_lines", []) or []:
        title = str(line.get("method_title", "") or "").lower()
        method_id = str(line.get("method_id", "") or "").lower()
        if "bovini" in title or "bovini" in method_id:
            return True
    return False


def get_bovini_dates(order_id, order_info, notes=None):
    if notes is None:
        notes = get_woocommerce_order_notes(order_id)

    status_change_words = ("status", "statut", "état", "etat", "modifié", "changed")
    arrival_dt = None

    sorted_notes = sorted(
        notes,
        key=lambda n: str(n.get("date_created", "")),
        reverse=True
    )

    for note in sorted_notes:
        text_l = str(note.get("note", "") or "").lower()
        if "bovini" in text_l and any(w in text_l for w in status_change_words):
            arrival_dt = parse_wc_datetime(note.get("date_created"))
            if arrival_dt:
                break

    if not arrival_dt:
        for note in sorted_notes:
            text_l = str(note.get("note", "") or "").lower()
            if "bovini" in text_l:
                arrival_dt = parse_wc_datetime(note.get("date_created"))
                if arrival_dt:
                    break

    if not arrival_dt:
        arrival_dt = parse_wc_datetime(order_info.get("date_modified")) or parse_wc_datetime(order_info.get("date_created"))

    if not arrival_dt:
        return None, None

    arrival_str = arrival_dt.strftime("%d/%m/%Y")
    deadline_str = (arrival_dt + timedelta(days=7)).strftime("%d/%m/%Y")
    return arrival_str, deadline_str


def is_tsivot_watch(product_name):
    name_l = (product_name or "").lower()
    if "tsivot watch" in name_l or "tsivot-watch" in name_l:
        return True
    if ("tsivot" in name_l or "8.0" in name_l) and ("watch" in name_l or "montre" in name_l):
        return True
    if "watch" in name_l and ("bleu" in name_l or "rose" in name_l):
        return True
    return False


def upload_media_to_drive(content_bytes, filename, mime_type):
    """מעלה תמונה לתיקיית BotPhotos ב-Google Drive דרך ה-Apps Script ומחזיר קישור קבוע."""
    if not SYNC_URL:
        return None
    try:
        encoded_b64 = base64.b64encode(content_bytes).decode("ascii")
        res = requests.post(
            SYNC_URL,
            json={
                "action": "upload_media",
                "filename": filename,
                "mime_type": mime_type or "image/jpeg",
                "base64_data": encoded_b64,
            },
            headers={"Content-Type": "application/json"},
            timeout=25,
            allow_redirects=True
        )
        body = (res.text or "").strip()
        if res.status_code != 200:
            print(f"Drive upload HTTP {res.status_code}: {body[:250]}", flush=True)
            return None
        lower_head = body[:300].lower()
        final_url = str(getattr(res, "url", "") or "").lower()
        if "<html" in lower_head or "accounts.google.com" in final_url or "servicelogin" in lower_head:
            print(
                "Drive upload ERROR: Received Google login/HTML page instead of JSON. "
                "Set Apps Script Web App access to 'Anyone' (or move to a personal Gmail account).",
                flush=True
            )
            return None
        if not body.startswith("{"):
            print(f"Drive upload ERROR: Unexpected non-JSON response: {body[:200]}", flush=True)
            return None
        data = json.loads(body)
        if data.get("status") == "success" and data.get("url"):
            if data.get("sharing_warning"):
                print(f"Drive upload WARNING: {data['sharing_warning']}", flush=True)
            print(f"Uploaded media to Google Drive: {data['url']}", flush=True)
            return data["url"]
        print(f"Drive upload ERROR: {data}", flush=True)
        return None
    except Exception as e:
        print(f"Drive upload Exception: {e}", flush=True)
        return None


def download_whatsapp_media(media_id, host_url):
    if not ACCESS_TOKEN:
        return "Aucun token configuré"
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{media_id}"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}"}
    try:
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code != 200:
            print(f"Media URL API Error ({res.status_code}): {res.text}", flush=True)
            return f"Erreur FB API: {res.status_code}"
        fb_url = res.json().get("url")
        if not fb_url:
            return "URL média introuvable"

        media_res = requests.get(fb_url, headers=headers, timeout=15)
        if media_res.status_code == 200:
            mime_type = (media_res.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
            ext_map = {
                "image/jpeg": ".jpg",
                "image/jpg": ".jpg",
                "image/png": ".png",
                "image/webp": ".webp",
                "image/gif": ".gif",
            }
            ext = ext_map.get(mime_type, ".jpg")
            filename = f"photo_{media_id}_{int(time.time())}{ext}"

            # 1. ניסיון ראשון: שמירה קבועה ב-Google Drive (שורדת כיבוי ו-Deploy ב-Render)
            drive_url = upload_media_to_drive(media_res.content, filename, mime_type)
            if drive_url:
                return drive_url

            # 2. גיבוי בלבד: שמירה זמנית בדיסק של Render אם ההעלאה ל-Drive נכשלה
            os.makedirs(MEDIA_DIR, exist_ok=True)
            filepath = os.path.join(MEDIA_DIR, filename)
            with open(filepath, "wb") as f:
                f.write(media_res.content)

            render_host = normalize_public_host(host_url)
            print(f"Falling back to temporary local media storage: {filepath}", flush=True)
            return f"{render_host}/media/{filename}"
        print(f"Media Download Error ({media_res.status_code}): {media_res.text}", flush=True)
        return f"Erreur téléch.: {media_res.status_code}"
    except Exception as e:
        print(f"Media Exception: {e}", flush=True)
        return f"Exception: {e}"


def send_whatsapp_btn(to, text, buttons):
    if not ACCESS_TOKEN or not PHONE_NUMBER_ID:
        print("WhatsApp Config Error: Missing ACCESS_TOKEN or PHONE_NUMBER_ID", flush=True)
        return False
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}
    formatted_buttons = []
    for i, btn in enumerate(buttons[:3]):
        if isinstance(btn, tuple):
            btn_id, btn_title = btn
        else:
            btn_id, btn_title = f"btn_{i+1}", btn
        formatted_buttons.append({
            "type": "reply",
            "reply": {"id": btn_id, "title": btn_title[:20]}
        })
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": text},
            "action": {"buttons": formatted_buttons}
        }
    }
    try:
        res = requests.post(url, json=payload, headers=headers, timeout=10)
        if res.status_code >= 400:
            print(f"WhatsApp Btn API Error ({res.status_code}): {res.text}", flush=True)
            return False
        return True
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (btn): {e}", flush=True)
        return False


def send_whatsapp_list(to, body_text, button_text, section_title, rows):
    if not ACCESS_TOKEN or not PHONE_NUMBER_ID:
        print("WhatsApp Config Error: Missing ACCESS_TOKEN or PHONE_NUMBER_ID", flush=True)
        return False
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": body_text[:1024]},
            "action": {
                "button": button_text[:20],
                "sections": [
                    {
                        "title": section_title[:24],
                        "rows": rows[:10]
                    }
                ]
            }
        }
    }
    try:
        res = requests.post(url, json=payload, headers=headers, timeout=10)
        if res.status_code >= 400:
            print(f"WhatsApp List API Error ({res.status_code}): {res.text}", flush=True)
            return False
        return True
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (list): {e}", flush=True)
        return False


def send_whatsapp_message(to, text):
    clean_to = "".join(filter(str.isdigit, str(to or "")))
    if not ACCESS_TOKEN or not PHONE_NUMBER_ID or not clean_to:
        print("WhatsApp Config Error: Missing ACCESS_TOKEN, PHONE_NUMBER_ID or to", flush=True)
        return None
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "to": clean_to,
        "type": "text",
        "text": {"body": text}
    }
    try:
        res = requests.post(url, json=payload, headers=headers, timeout=10)
        if res.status_code >= 400:
            print(f"WhatsApp Text API Error ({res.status_code}): {res.text}", flush=True)
            return None
        return res.json().get("messages", [{}])[0].get("id")
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (text): {e}", flush=True)
        return None


def send_whatsapp_video(to, video_url, caption=""):
    if not ACCESS_TOKEN or not PHONE_NUMBER_ID:
        print("WhatsApp Config Error: Missing ACCESS_TOKEN or PHONE_NUMBER_ID", flush=True)
        return False
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}
    video_obj = {"link": video_url}
    if caption:
        video_obj["caption"] = caption[:1024]
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "video",
        "video": video_obj
    }
    try:
        res = requests.post(url, json=payload, headers=headers, timeout=20)
        if res.status_code >= 400:
            print(f"WhatsApp Video API Error ({res.status_code}): {res.text}", flush=True)
            return False
        return True
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (video): {e}", flush=True)
        return False


def send_whatsapp_template(to, template_name, variables):
    clean_to = "".join(filter(str.isdigit, str(to or "")))
    if not ACCESS_TOKEN or not PHONE_NUMBER_ID or not clean_to:
        print(
            f"WhatsApp Template Config Error: token={bool(ACCESS_TOKEN)}, "
            f"phone_id={bool(PHONE_NUMBER_ID)}, to='{clean_to}'",
            flush=True
        )
        return None
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}

    cleaned_parameters = []
    for var in variables:
        cleaned_val = re.sub(r"\s+", " ", str(var or "")).strip()
        if not cleaned_val:
            cleaned_val = "-"
        cleaned_parameters.append({"type": "text", "text": cleaned_val[:1000]})

    payload = {
        "messaging_product": "whatsapp",
        "to": clean_to,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": "he"},
            "components": [
                {
                    "type": "body",
                    "parameters": cleaned_parameters
                }
            ]
        }
    }

    try:
        res = requests.post(url, json=payload, headers=headers, timeout=10)
        print(f"Template send [{template_name}] to {clean_to} -> HTTP {res.status_code}: {res.text[:400]}", flush=True)
        if res.status_code == 200:
            return res.json().get("messages", [{}])[0].get("id")
        return None
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (template): {e}", flush=True)
        return None


def now_local():
    if LOCAL_TZ:
        return datetime.now(LOCAL_TZ)
    return datetime.now()


def _trim_state_snapshot():
    """בונה JSON מוקטן של מצב השיחות (עד 45,000 תווים כדי להתאים למגבלת תא ב-Google Sheets)."""
    with STATE_LOCK:
        admin_chat_states = {}
        for phone, state_obj in USER_STATES.items():
            if isinstance(state_obj, dict) and state_obj.get("state") == "ADMIN_CHAT":
                data = state_obj.get("data", {}) or {}
                slim_data = {
                    k: data[k]
                    for k in ("order_id", "customer_name", "customer_email", "raw_info", "defective_product")
                    if k in data
                }
                admin_chat_states[phone] = {"state": "ADMIN_CHAT", "data": slim_data}

        recent_clients = list(RECENT_CLIENTS[:10])
        ticket_map = dict(list(ADMIN_TICKET_MAP.items())[-MAX_TICKET_MAP_SIZE:])
        hist_keys = list(CONVERSATION_HISTORY.keys())[-MAX_HISTORY_CLIENTS:]
        history = {
            k: list(CONVERSATION_HISTORY[k][-MAX_HISTORY_PER_CLIENT:])
            for k in hist_keys
        }

        payload = {
            "version": 1,
            "updated_at": now_local().strftime("%Y-%m-%d %H:%M:%S"),
            "admin_active_target": ADMIN_ACTIVE_TARGET,
            "recent_clients": recent_clients,
            "admin_ticket_map": ticket_map,
            "admin_chat_states": admin_chat_states,
            "conversation_history": history,
        }

    encoded = json.dumps(payload, ensure_ascii=False)
    while len(encoded) > 45000 and payload["conversation_history"]:
        oldest_client = next(iter(payload["conversation_history"]))
        payload["conversation_history"].pop(oldest_client, None)
        encoded = json.dumps(payload, ensure_ascii=False)
    while len(encoded) > 45000 and len(payload["admin_ticket_map"]) > 30:
        oldest_key = next(iter(payload["admin_ticket_map"]))
        payload["admin_ticket_map"].pop(oldest_key, None)
        encoded = json.dumps(payload, ensure_ascii=False)
    return encoded


def _apply_loaded_state(payload):
    global ADMIN_ACTIVE_TARGET
    if not isinstance(payload, dict):
        return
    with STATE_LOCK:
        if payload.get("admin_active_target") and not ADMIN_ACTIVE_TARGET:
            ADMIN_ACTIVE_TARGET = str(payload["admin_active_target"])

        loaded_recent = payload.get("recent_clients") or []
        if isinstance(loaded_recent, list):
            for c in reversed(loaded_recent):
                cs = str(c)
                if cs and cs not in RECENT_CLIENTS:
                    RECENT_CLIENTS.insert(0, cs)
            del RECENT_CLIENTS[10:]

        loaded_map = payload.get("admin_ticket_map") or {}
        if isinstance(loaded_map, dict):
            for mid, phone in loaded_map.items():
                if str(mid) not in ADMIN_TICKET_MAP:
                    ADMIN_TICKET_MAP[str(mid)] = str(phone)

        loaded_states = payload.get("admin_chat_states") or {}
        if isinstance(loaded_states, dict):
            for phone, state_obj in loaded_states.items():
                ps = str(phone)
                if ps not in USER_STATES and isinstance(state_obj, dict) and state_obj.get("state") == "ADMIN_CHAT":
                    USER_STATES[ps] = {
                        "state": "ADMIN_CHAT",
                        "data": dict(state_obj.get("data") or {})
                    }

        loaded_history = payload.get("conversation_history") or {}
        if isinstance(loaded_history, dict):
            for phone, entries in loaded_history.items():
                ps = str(phone)
                if ps not in CONVERSATION_HISTORY and isinstance(entries, list):
                    CONVERSATION_HISTORY[ps] = list(entries[-MAX_HISTORY_PER_CLIENT:])


def ensure_state_loaded():
    global _LOCAL_STATE_LOADED, _STATE_LOADED, _REMOTE_STATE_VERIFIED, _LAST_LOAD_ATTEMPT
    load_local = False
    load_remote = False
    now_ts = time.time()

    with STATE_LOCK:
        if not _LOCAL_STATE_LOADED:
            _LOCAL_STATE_LOADED = True
            load_local = True
        if SYNC_URL and not _STATE_LOADED and (now_ts - _LAST_LOAD_ATTEMPT >= LOAD_RETRY_COOLDOWN_SEC):
            _LAST_LOAD_ATTEMPT = now_ts
            load_remote = True

    if load_local:
        try:
            if os.path.exists(CHAT_STATE_FILE):
                with open(CHAT_STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                _apply_loaded_state(data)
                print("Loaded local chat state.", flush=True)
        except Exception as e:
            print(f"Local chat state load error: {e}", flush=True)

    if load_remote:
        try:
            res = requests.get(
                SYNC_URL,
                params={"action": "load_state"},
                timeout=12,
                allow_redirects=True
            )
            remote_text = (res.text or "").strip()
            if res.status_code != 200:
                print(f"Remote state load HTTP {res.status_code}: {remote_text[:200]}", flush=True)
                return

            lower_head = remote_text[:300].lower()
            final_url = str(getattr(res, "url", "") or "").lower()
            if "<html" in lower_head or "accounts.google.com" in final_url or "servicelogin" in lower_head:
                print(
                    "Remote state load ERROR: Received Google login/HTML page instead of JSON. "
                    "Set Apps Script Web App access to 'Anyone' (or move to a personal Gmail account).",
                    flush=True
                )
                return

            if remote_text.startswith("{"):
                remote_data = json.loads(remote_text)
                if (
                    "state_json" in remote_data
                    and isinstance(remote_data["state_json"], str)
                    and remote_data["state_json"].strip().startswith("{")
                ):
                    remote_data = json.loads(remote_data["state_json"])
                if isinstance(remote_data, dict):
                    _apply_loaded_state(remote_data)
                    with STATE_LOCK:
                        _STATE_LOADED = True
                        _REMOTE_STATE_VERIFIED = True
                    print(
                        f"Loaded remote chat state from Google Sheets "
                        f"(recent={len(RECENT_CLIENTS)}, map={len(ADMIN_TICKET_MAP)}).",
                        flush=True
                    )
            else:
                print(
                    f"Remote state load ERROR: Unexpected non-JSON response: {remote_text[:200]}",
                    flush=True
                )
        except Exception as e:
            print(f"Remote chat state load error: {e}", flush=True)


def _save_state_worker(seq, encoded):
    with _FILE_WRITE_LOCK:
        with STATE_LOCK:
            if seq != _SAVE_SEQ:
                return
            verified = _REMOTE_STATE_VERIFIED
        try:
            os.makedirs(MEDIA_DIR, exist_ok=True)
            tmp_path = f"{CHAT_STATE_FILE}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.write(encoded)
            os.replace(tmp_path, CHAT_STATE_FILE)
        except Exception as e:
            print(f"Local chat state save error: {e}", flush=True)

        target_sync_url = CHAT_STATE_SYNC_URL or (GOOGLE_SHEET_URL if verified else "")
        if target_sync_url:
            try:
                res = requests.post(
                    target_sync_url,
                    json={"action": "save_state", "state_json": encoded},
                    headers={"Content-Type": "application/json"},
                    timeout=12,
                    allow_redirects=True
                )
                body = (res.text or "").strip()
                if res.status_code >= 400:
                    print(f"Remote state save HTTP ({res.status_code}): {body[:200]}", flush=True)
                elif "<html" in body[:300].lower() or "accounts.google.com" in str(getattr(res, "url", "") or "").lower():
                    print("Remote state save ERROR: Received Google login/HTML page instead of JSON.", flush=True)
                elif body.startswith("{"):
                    parsed = json.loads(body)
                    if parsed.get("status") == "error":
                        print(f"Remote state save ERROR: {parsed}", flush=True)
            except Exception as e:
                print(f"Remote chat state save error: {e}", flush=True)
        elif GOOGLE_SHEET_URL and not verified:
            print(
                "Remote state save SKIPPED: load_state has not been verified yet "
                "(check Apps Script deployment and 'Anyone' access).",
                flush=True
            )


def schedule_save_state():
    global _SAVE_SEQ
    with STATE_LOCK:
        _SAVE_SEQ += 1
        seq = _SAVE_SEQ
    encoded = _trim_state_snapshot()
    threading.Thread(target=_save_state_worker, args=(seq, encoded), daemon=True).start()


def register_admin_template_id(msg_id):
    if not msg_id:
        return
    with STATE_LOCK:
        ADMIN_TEMPLATE_IDS[msg_id] = True
        if len(ADMIN_TEMPLATE_IDS) > 500:
            oldest_key = next(iter(ADMIN_TEMPLATE_IDS))
            ADMIN_TEMPLATE_IDS.pop(oldest_key, None)


def register_admin_map(msg_id, client_phone):
    with STATE_LOCK:
        if client_phone:
            if client_phone in RECENT_CLIENTS:
                RECENT_CLIENTS.remove(client_phone)
            RECENT_CLIENTS.insert(0, client_phone)
            del RECENT_CLIENTS[10:]  # שומר עד 10 לקוחות אחרונים

        if msg_id and client_phone:
            ADMIN_TICKET_MAP[msg_id] = client_phone
            if len(ADMIN_TICKET_MAP) > MAX_TICKET_MAP_SIZE:
                oldest_key = next(iter(ADMIN_TICKET_MAP))
                ADMIN_TICKET_MAP.pop(oldest_key, None)


def append_conversation_message(client_phone, role, text):
    if not client_phone:
        return
    clean_text = (text or "").strip()
    if not clean_text:
        return
    if len(clean_text) > 800:
        clean_text = clean_text[:797] + "..."
    entry = {
        "role": role,  # "client" | "admin" | "system"
        "text": clean_text,
        "ts": now_local().strftime("%d/%m %H:%M")
    }
    with STATE_LOCK:
        history = CONVERSATION_HISTORY.pop(client_phone, [])
        history.append(entry)
        if len(history) > MAX_HISTORY_PER_CLIENT:
            history = history[-MAX_HISTORY_PER_CLIENT:]
        CONVERSATION_HISTORY[client_phone] = history
        if len(CONVERSATION_HISTORY) > MAX_HISTORY_CLIENTS:
            oldest = next(iter(CONVERSATION_HISTORY))
            CONVERSATION_HISTORY.pop(oldest, None)


def _format_history_line(idx, entry):
    role = entry.get("role", "client")
    ts = entry.get("ts", "")
    text = entry.get("text", "")
    if role == "admin":
        label = "🏪 אתה"
    elif role == "system":
        return f"ℹ️ ({ts}) {text}" if ts else f"ℹ️ {text}"
    else:
        label = "👤 לקוח"
    ts_part = f" ({ts})" if ts else ""
    return f"{idx}. {label}{ts_part}: {text}"


def format_conversation_summary(client_phone, max_chars=3600):
    with STATE_LOCK:
        history = list(CONVERSATION_HISTORY.get(client_phone, []))
        user_data = dict(USER_STATES.get(client_phone, {}).get("data", {}) or {})

    header_parts = [f"💬 *תשובה חדשה מהלקוח ({client_phone})*"]
    meta_bits = []
    if user_data.get("customer_name"):
        meta_bits.append(f"שם: {user_data['customer_name']}")
    if user_data.get("order_id") and str(user_data["order_id"]) not in ("Lien Général", "N/A"):
        meta_bits.append(f"הזמנה: #{user_data['order_id']}")
    if meta_bits:
        header_parts.append(" | ".join(meta_bits))
    header_parts.append("━━━━━━━━━━━━━━")
    header_parts.append("📝 *תקציר השיחה המלא:*")

    header = "\n".join(header_parts)
    footer = "\n━━━━━━━━━━━━━━\n↩️ עשה *Reply* כדי לענות ללקוח (או כתוב 'סגור' לסיום)."

    if not history:
        return f"{header}\n(אין הודעות קודמות){footer}"

    formatted_lines = [_format_history_line(i + 1, item) for i, item in enumerate(history)]

    budget = max_chars - len(header) - len(footer) - 60
    selected = []
    used = 0
    for line in reversed(formatted_lines):
        needed = len(line) + 1
        if selected and used + needed > budget:
            break
        selected.append(line)
        used += needed
    selected.reverse()

    omitted = len(formatted_lines) - len(selected)
    body_lines = []
    if omitted > 0:
        body_lines.append(f"... ({omitted} הודעות ישנות יותר הושמטו מפאת אורך)")
    body_lines.extend(selected)

    return f"{header}\n" + "\n".join(body_lines) + footer


def format_conversation_summary_compact(client_phone, max_chars=950):
    """גרסה בשורה אחת לגיבוי דרך תבנית admin_alert_ticket (עד 1000 תווים, שומרת את ההודעות האחרונות)."""
    with STATE_LOCK:
        history = list(CONVERSATION_HISTORY.get(client_phone, []))
    if not history:
        return "-"

    parts = []
    for item in history:
        role = item.get("role", "client")
        label = "אתה" if role == "admin" else ("מערכת" if role == "system" else "לקוח")
        txt = re.sub(r"\s+", " ", str(item.get("text", ""))).strip()
        parts.append(f"{label}: {txt}")

    selected = []
    used = 0
    for part in reversed(parts):
        needed = len(part) + 3
        if selected and used + needed > max_chars - 20:
            break
        selected.append(part)
        used += needed
    selected.reverse()

    prefix = "... | " if len(selected) < len(parts) else ""
    result = prefix + " | ".join(selected)
    if len(result) > max_chars:
        result = "..." + result[-(max_chars - 3):]
    return result


def send_admin_template_fallback(client_phone, user_data=None):
    if not CLEAN_ADMIN_PHONE:
        return None
    with STATE_LOCK:
        stored_data = dict(USER_STATES.get(client_phone, {}).get("data", {}) or {})
    merged_data = {**stored_data, **(user_data or {})}
    compact_summary = format_conversation_summary_compact(client_phone, max_chars=950)
    variables = [
        "תשובה מהלקוח (צ'אט ישיר)",
        client_phone,
        str(merged_data.get("order_id") or "שיחה פעילה"),
        compact_summary
    ]
    tmpl_id = send_whatsapp_template(CLEAN_ADMIN_PHONE, "admin_alert_ticket", variables)
    if tmpl_id:
        register_admin_template_id(tmpl_id)
    return tmpl_id


def set_client_admin_chat(target_client):
    with STATE_LOCK:
        existing_data = USER_STATES.get(target_client, {}).get("data", {}) or {}
        USER_STATES[target_client] = {"state": "ADMIN_CHAT", "data": dict(existing_data)}


def close_admin_chat(target_client):
    global ADMIN_ACTIVE_TARGET
    with STATE_LOCK:
        USER_STATES[target_client] = {"state": "MAIN_MENU", "data": {}}
        if ADMIN_ACTIVE_TARGET == target_client:
            ADMIN_ACTIVE_TARGET = None
    append_conversation_message(target_client, "system", "השיחה הישירה נסגרה")
    schedule_save_state()


def send_admin_reply_to_client(target_client, text_body):
    global ADMIN_ACTIVE_TARGET
    sent_id = send_whatsapp_message(target_client, text_body)
    if sent_id:
        set_client_admin_chat(target_client)
        with STATE_LOCK:
            ADMIN_ACTIVE_TARGET = target_client
        register_admin_map(None, target_client)
        append_conversation_message(target_client, "admin", text_body)
        schedule_save_state()
        send_whatsapp_message(CLEAN_ADMIN_PHONE, f"✅ נשלח ללקוח ({target_client}).")
    else:
        send_whatsapp_message(
            CLEAN_ADMIN_PHONE,
            f"❌ שגיאה בשליחה ללקוח ({target_client}).\n"
            "ייתכן שחלון 24 השעות נסגר (Meta חוסמת הודעת טקסט רגילה למי שלא פנה לבוט ב-24 השעות האחרונות) — בדוק את הלוגים ב-Render."
        )


def process_completed_ticket(from_number, ticket):
    """עיבוד הפנייה: שליחת JSON שטוח ונקי לגוגל שיטס, שמירה בהיסטוריית השיחה והתראת תבנית למנהל"""
    ticket["timestamp"] = now_local().strftime("%Y-%m-%d %H:%M:%S")
    ticket["user_phone"] = from_number

    if GOOGLE_SHEET_URL:
        try:
            headers = {"Content-Type": "application/json"}
            res = requests.post(GOOGLE_SHEET_URL, json=ticket, headers=headers, timeout=7)
            if res.status_code >= 400:
                print(f"Sheet HTTP Error ({res.status_code}): {res.text[:200]}", flush=True)
        except Exception as e:
            print(f"Sheet Error: {e}", flush=True)

    msg_content = ticket.get("user_message", "N/A")
    photo_url = ticket.get("photo_url", "")
    if photo_url and photo_url not in ["Pas d'image", "Aucune image"]:
        msg_content += f" | 📸 קישור לתמונה: {photo_url}"

    order_ref = ticket.get("order_id")
    if order_ref and str(order_ref) not in ("Lien Général", "N/A", "None"):
        history_entry = f"[הזמנה #{order_ref}] {msg_content}"
    else:
        history_entry = f"[{ticket.get('topic', 'פנייה')}] {msg_content}"
    append_conversation_message(from_number, "client", history_entry)

    variables = [
        ticket.get("topic", "N/A"),
        ticket.get("user_phone", "N/A"),
        ticket.get("order_id", "N/A"),
        msg_content
    ]

    time.sleep(1)

    print(f"Ticket completed. ADMIN_PHONE={ADMIN_PHONE!r}", flush=True)
    if CLEAN_ADMIN_PHONE:
        alert_msg_id = send_whatsapp_template(CLEAN_ADMIN_PHONE, "admin_alert_ticket", variables)
        register_admin_template_id(alert_msg_id)
        register_admin_map(alert_msg_id, from_number)
    schedule_save_state()


def forward_admin_chat_image_bg(from_number, media_id, caption, host_url, user_data):
    media_url = download_whatsapp_media(media_id, host_url)
    msg_display = f"[תמונה: {media_url}]"
    if caption:
        msg_display += f" - כיתוב: {caption}"
    append_conversation_message(from_number, "client", msg_display)

    if CLEAN_ADMIN_PHONE:
        fwd_text = format_conversation_summary(from_number)
        fwd_msg_id = send_whatsapp_message(CLEAN_ADMIN_PHONE, fwd_text)
        if not fwd_msg_id:
            fwd_msg_id = send_admin_template_fallback(from_number, user_data)
        register_admin_map(fwd_msg_id, from_number)

    schedule_save_state()


def submit_defect_ticket_bg(phone, usr_data, media_id, host_url, description):
    photo_url = "Aucune image"
    if media_id:
        photo_url = download_whatsapp_media(media_id, host_url)

    product_name = usr_data.get("defective_product", "Produit non précisé")
    desc_clean = (description or "").strip() or "Non précisée"
    txt_body = f"[מוצר: {product_name}] - תיאור התקלה: {desc_clean}"

    ticket = {
        "topic": "הזמנה קיימת - מוצר פגום (צרפתית)",
        "order_id": usr_data.get("order_id"),
        "customer_email": usr_data.get("customer_email"),
        "site_info": usr_data.get("raw_info", "N/A"),
        "product_name": product_name,
        "user_message": txt_body,
        "photo_url": photo_url
    }
    process_completed_ticket(phone, ticket)
    send_whatsapp_message(phone, FINAL_THANK_YOU_MSG)


def send_watch_tutorial_bg(phone, product_name, host_url):
    video_url = get_watch_video_url(host_url)
    if not video_url:
        print("WARNING: WATCH_VIDEO_URL not configured and stored_media/tsivot_watch.mp4 not found!", flush=True)
        USER_STATES[phone] = {
            "state": "WAITING_FOR_PHOTO_AND_DESC",
            "data": USER_STATES.get(phone, {}).get("data", {})
        }
        send_whatsapp_message(
            phone,
            f"Merci. Pour le produit *{product_name}*, veuillez envoyer une *photo* accompagnée d'une *description précise* de ce qui ne fonctionne pas 📸✍️ :"
        )
        return

    caption = (
        f"Voici un guide rapide (1 min) pour régler votre *{product_name}* (heure et aiguilles). ⌚\n"
        "⚠️ Ne pas utiliser pendant le Chabbat et les fêtes juives."
    )
    sent = send_whatsapp_video(phone, video_url, caption=caption)
    if sent:
        time.sleep(0.8)
        send_whatsapp_btn(
            phone,
            "Cette vidéo vous a-t-elle permis de régler votre montre ?",
            [("watch_resolved", "C'est résolu ! ✅"), ("watch_still_broken", "Toujours un souci")]
        )
    else:
        USER_STATES[phone] = {
            "state": "WAITING_FOR_PHOTO_AND_DESC",
            "data": USER_STATES.get(phone, {}).get("data", {})
        }
        send_whatsapp_message(
            phone,
            f"Veuillez envoyer une *photo* du produit (*{product_name}*) accompagnée d'une *description précise* de ce qui ne fonctionne pas 📸✍️ :"
        )


def send_main_menu(to):
    USER_STATES[to] = {"state": "MAIN_MENU", "data": {}}
    send_whatsapp_btn(
        to,
        "👋 *Bonjour ! Bienvenue sur notre service client* ✨\nComment puis-je vous aider aujourd'hui ?",
        [("menu_order", "Ma commande 📦"), ("menu_general", "Question générale ❓")]
    )


@app.route("/", methods=["GET"])
def home():
    return "Bot Français Google Sheets Flat JSON Actif !", 200


@app.route("/media/<filename>", methods=["GET"])
def serve_media(filename):
    return send_from_directory(MEDIA_DIR, filename)


@app.route("/webhook", methods=["GET"])
def verify():
    if request.args.get("hub.mode") == "subscribe" and request.args.get("hub.verify_token") == VERIFY_TOKEN:
        return make_response(request.args.get("hub.challenge"), 200)
    return "Failed", 403


@app.route("/webhook", methods=["POST"])
def message_received():
    global ADMIN_ACTIVE_TARGET

    ensure_state_loaded()

    data = request.get_json(silent=True) or {}
    entry = data.get("entry") or []
    changes = entry[0].get("changes") if entry else []
    value = changes[0].get("value", {}) if changes else {}

    if not value.get("messages"):
        statuses = value.get("statuses") or []
        for st in statuses:
            if st.get("status") == "failed" or st.get("errors"):
                errors = st.get("errors") or []
                recipient_id = str(st.get("recipient_id") or "")
                st_id = st.get("id")
                print(
                    f"WhatsApp DELIVERY FAILED: id={st_id}, to={recipient_id}, "
                    f"errors={errors}",
                    flush=True
                )
                # גיבוי אוטומטי לתבנית אם Meta חסמה את הודעת הטקסט לאדמין בגלל חלון 24 השעות (131047)
                is_24h_error = any(
                    str(err.get("code")) == "131047" or "24 hours" in str(err.get("message", "")).lower()
                    for err in errors if isinstance(err, dict)
                )
                if CLEAN_ADMIN_PHONE and recipient_id == CLEAN_ADMIN_PHONE and is_24h_error and st_id:
                    with STATE_LOCK:
                        already_template = st_id in ADMIN_TEMPLATE_IDS
                        target_client = ADMIN_TICKET_MAP.get(st_id)
                    if target_client and not already_template:
                        tmpl_id = send_admin_template_fallback(target_client)
                        if tmpl_id:
                            register_admin_map(tmpl_id, target_client)
                            schedule_save_state()
        return make_response("EVENT_RECEIVED", 200)

    message = value["messages"][0]
    from_number = message["from"]
    msg_id = message.get("id")

    if msg_id in PROCESSED_MESSAGE_IDS:
        return make_response("EVENT_RECEIVED", 200)

    PROCESSED_MESSAGE_IDS.add(msg_id)
    if len(PROCESSED_MESSAGE_IDS) > 1000:
        PROCESSED_MESSAGE_IDS.clear()

    text_body = ""
    reply_id = ""
    if message.get("type") == "interactive":
        interactive = message.get("interactive", {})
        if interactive.get("button_reply"):
            text_body = interactive["button_reply"]["title"].strip()
            reply_id = interactive["button_reply"].get("id", "")
        elif interactive.get("list_reply"):
            text_body = interactive["list_reply"]["title"].strip()
            reply_id = interactive["list_reply"].get("id", "")
    elif message.get("type") == "text":
        text_body = message["text"]["body"].strip()

    text_lower = text_body.lower()

    # ==========================================
    # מצב אדמין בלבד — הבוט הרגיל לעולם לא ירוץ למספר שלך
    # ==========================================
    if CLEAN_ADMIN_PHONE and from_number == CLEAN_ADMIN_PHONE:
        context_id = message.get("context", {}).get("id")

        # א. בחירת לקוח מרשימה אינטראקטיבית
        if reply_id.startswith("pick_client_"):
            ADMIN_ACTIVE_TARGET = reply_id.replace("pick_client_", "")
            schedule_save_state()
            send_whatsapp_message(
                CLEAN_ADMIN_PHONE,
                f"🎯 נבחר הלקוח: {ADMIN_ACTIVE_TARGET}\nכתוב עכשיו את ההודעה לשליחה (או כתוב 'סגור' לסיום)."
            )
            return make_response("EVENT_RECEIVED", 200)

        # ב. Reply ישיר על התראה או על הודעת לקוח
        with STATE_LOCK:
            reply_target = ADMIN_TICKET_MAP.get(context_id) if context_id else None
        if reply_target:
            if text_lower in ["/close", "close", "סגור"]:
                close_admin_chat(reply_target)
                send_whatsapp_message(CLEAN_ADMIN_PHONE, f"🔒 השיחה עם {reply_target} נסגרה.")
            elif text_body:
                send_admin_reply_to_client(reply_target, text_body)
            return make_response("EVENT_RECEIVED", 200)

        # ג. פקודת סגירה ללקוח הפעיל
        if text_lower in ["/close", "close", "סגור"]:
            if ADMIN_ACTIVE_TARGET:
                closed_num = ADMIN_ACTIVE_TARGET
                close_admin_chat(closed_num)
                send_whatsapp_message(CLEAN_ADMIN_PHONE, f"🔒 השיחה עם {closed_num} נסגרה.")
            else:
                send_whatsapp_message(CLEAN_ADMIN_PHONE, "אין כרגע לקוח פעיל נבחר.")
            return make_response("EVENT_RECEIVED", 200)

        # ד. כתיבת מספר טלפון (עם או בלי הודעה באותה שורה)
        phone_match = re.match(r"^\+?(\d{9,15})(?:\s+(.+))?$", text_body, re.DOTALL)
        if phone_match:
            target_client = phone_match.group(1)
            msg_to_send = (phone_match.group(2) or "").strip()

            if msg_to_send:
                send_admin_reply_to_client(target_client, msg_to_send)
            else:
                with STATE_LOCK:
                    ADMIN_ACTIVE_TARGET = target_client
                register_admin_map(None, target_client)
                schedule_save_state()
                send_whatsapp_message(
                    CLEAN_ADMIN_PHONE,
                    f"🎯 נבחר הלקוח: {target_client}\nכתוב עכשיו את ההודעה לשליחה."
                )
            return make_response("EVENT_RECEIVED", 200)

        # ה. אם כבר יש לקוח פעיל נבחר -> שולח אליו את ההודעה (אלא אם ביקשת רשימה)
        if ADMIN_ACTIVE_TARGET and text_body and text_lower not in ["רשימה", "list", "menu", "החלף"]:
            send_admin_reply_to_client(ADMIN_ACTIVE_TARGET, text_body)
            return make_response("EVENT_RECEIVED", 200)

        # ו. הצגת רשימת לקוחות אחרונים לבחירה או בקשה להקלדת מספר
        with STATE_LOCK:
            recent_snapshot = list(RECENT_CLIENTS[:10])
        if recent_snapshot:
            rows = [{"id": f"pick_client_{c}", "title": c} for c in recent_snapshot]
            send_whatsapp_list(
                CLEAN_ADMIN_PHONE,
                "👤 *מצב אדמין*\nבחר לקוח מהרשימה, או שלח מספר טלפון (עם קידומת מדינה, למשל 336...):",
                "בחר לקוח",
                "לקוחות אחרונים",
                rows
            )
        else:
            send_whatsapp_message(
                CLEAN_ADMIN_PHONE,
                "👤 *מצב אדמין*\nאין עדיין לקוחות אחרונים בזיכרון.\nשלח מספר טלפון עם קידומת מדינה (למשל `33612345678`) כדי לבחור יעד לשליחה."
            )
        return make_response("EVENT_RECEIVED", 200)

    # ==========================================
    # שיחה ישירה: נבדקת לפני מילות התפריט כדי ש-"Bonjour" / "start" / "debut" לא יאפסו את השיחה!
    # ==========================================
    with STATE_LOCK:
        existing_state = USER_STATES.get(from_number)
    if isinstance(existing_state, dict) and existing_state.get("state") == "ADMIN_CHAT":
        user_data = existing_state.get("data", {}) or {}

        # יציאה מהשיחה הישירה רק על לחיצה על כפתור תפריט או המילה המדויקת menu / menu principal
        if reply_id == "go_main_menu" or text_lower in ["menu", "menu principal"]:
            close_admin_chat(from_number)
            if CLEAN_ADMIN_PHONE:
                send_whatsapp_message(
                    CLEAN_ADMIN_PHONE,
                    f"ℹ️ הלקוח ({from_number}) חזר לתפריט הראשי (כתב: '{text_body or reply_id}')."
                )
            send_main_menu(from_number)
            return make_response("EVENT_RECEIVED", 200)

        if message.get("type") == "image":
            caption = (message["image"].get("caption") or "").strip()
            media_id = message["image"]["id"]
            current_host_url = normalize_public_host(request.host_url)
            threading.Thread(
                target=forward_admin_chat_image_bg,
                args=(from_number, media_id, caption, current_host_url, dict(user_data)),
                daemon=True
            ).start()
            return make_response("EVENT_RECEIVED", 200)
        elif text_body:
            msg_display = text_body
        else:
            msg_display = f"[הודעה מסוג {message.get('type')}]"

        append_conversation_message(from_number, "client", msg_display)

        if CLEAN_ADMIN_PHONE:
            fwd_text = format_conversation_summary(from_number)
            fwd_msg_id = send_whatsapp_message(CLEAN_ADMIN_PHONE, fwd_text)
            if not fwd_msg_id:
                fwd_msg_id = send_admin_template_fallback(from_number, user_data)
            register_admin_map(fwd_msg_id, from_number)

        schedule_save_state()
        return make_response("EVENT_RECEIVED", 200)

    if text_lower in ["debut", "début", "start", "menu", "menu principal", "bonjour"] or reply_id == "go_main_menu":
        send_main_menu(from_number)
        return make_response("EVENT_RECEIVED", 200)

    if from_number not in USER_STATES:
        send_main_menu(from_number)
        return make_response("EVENT_RECEIVED", 200)

    current_state = USER_STATES[from_number]["state"]
    user_data = USER_STATES[from_number]["data"]

    # 1. Menu Principal
    if current_state == "MAIN_MENU":
        if message.get("type") not in ["text", "interactive"]:
            return make_response("EVENT_RECEIVED", 200)

        if reply_id == "menu_order" or "commande" in text_lower:
            USER_STATES[from_number]["state"] = "WAITING_FOR_ORDER_ID"
            send_whatsapp_message(from_number, "Parfait. Veuillez saisir votre *numéro de commande* :")
        elif reply_id == "menu_general" or "générale" in text_lower or "generale" in text_lower:
            USER_STATES[from_number]["state"] = "GENERAL_QA"
            send_whatsapp_message(from_number, "Avec plaisir ! Veuillez écrire votre question en détail ici 👇")
        else:
            send_whatsapp_btn(
                from_number,
                "Veuillez choisir une option :",
                [("menu_order", "Ma commande 📦"), ("menu_general", "Question générale ❓")]
            )

    # 2. Numéro de commande
    elif current_state == "WAITING_FOR_ORDER_ID":
        order_id = "".join(filter(str.isdigit, text_body))
        if not order_id:
            send_whatsapp_message(from_number, "Veuillez envoyer uniquement les chiffres de votre commande :")
            return make_response("EVENT_RECEIVED", 200)

        send_whatsapp_message(from_number, "Je vérifie cela sur le site... Un instant ⏳")
        order_info = get_woocommerce_order(order_id)

        if order_info == "NOT_FOUND":
            send_whatsapp_message(from_number, f"❌ Aucune commande trouvée avec le numéro {order_id}. Veuillez réessayer :")
        elif order_info is None:
            user_data["order_id"] = order_id
            user_data["customer_email"] = "Inconnu (Erreur)"
            user_data["raw_info"] = "Erreur connexion site"
            USER_STATES[from_number]["state"] = "REPORT_ORDER_ISSUE"
            send_whatsapp_message(from_number, "Commande reçue. Veuillez détailler votre demande ici :")
        else:
            status_translations = {
                "pending": "En attente de paiement 💳",
                "processing": "En cours de préparation 📦",
                "on-hold": "En attente ⏳",
                "completed": "Expédiée ! 🚀",
                "cancelled": "Annulée ❌",
                "refunded": "Remboursée 💰",
                "failed": "Échouée ❌"
            }

            raw_status = (order_info.get("status") or "unknown").strip()
            raw_status_lower = raw_status.lower()
            is_bovini_status = "bovini" in raw_status_lower
            is_bovini_shipping = is_bovini_shipping_method(order_info)
            is_bovini_order = is_bovini_status or is_bovini_shipping

            if is_bovini_status:
                translated_status = "Disponible chez Bovini 📍"
            else:
                translated_status = status_translations.get(raw_status_lower, raw_status)

            total_price = order_info.get("total", "0")
            currency = order_info.get("currency", "€")

            billing = order_info.get("billing", {}) or {}
            first_name = (billing.get("first_name") or "").strip()
            last_name = (billing.get("last_name") or "").strip()
            customer_full_name = f"{first_name} {last_name}".strip() or "Client"
            customer_email = billing.get("email", "Non spécifié")

            line_items = order_info.get("line_items", []) or []
            products = [str(item.get("name", "")).strip() for item in line_items if item.get("name")]

            notes = None
            tracking_number = None
            arrival_str, deadline_str = None, None

            if is_bovini_status:
                notes = get_woocommerce_order_notes(order_id)
                arrival_str, deadline_str = get_bovini_dates(order_id, order_info, notes=notes)

            if raw_status_lower in ("completed", "shipped", "expediee", "expédiée") or not is_bovini_order:
                notes = notes if notes is not None else get_woocommerce_order_notes(order_id)
                tracking_number = extract_tracking_number(order_id, order_info, notes=notes)

            user_data["order_id"] = order_id
            user_data["customer_email"] = customer_email
            user_data["customer_name"] = customer_full_name
            user_data["raw_status"] = raw_status_lower
            user_data["translated_status"] = translated_status
            user_data["is_bovini_status"] = is_bovini_status
            user_data["is_bovini_order"] = is_bovini_order
            user_data["bovini_arrival"] = arrival_str
            user_data["bovini_deadline"] = deadline_str
            user_data["tracking_number"] = tracking_number
            user_data["products"] = products
            user_data["raw_info"] = f"Status: {translated_status}, Total: {total_price}"
            if tracking_number:
                user_data["raw_info"] += f", Tracking: {tracking_number}"

            success_msg = (
                f"Bonjour {customer_full_name},\n"
                f"Voici les informations de votre commande *#{order_id}* :\n"
                f"🔹 *Statut :* {translated_status}\n"
                f"🔹 *Montant :* {total_price} {currency}\n"
            )

            if tracking_number:
                tracking_url = (
                    f"https://www.chronopost.fr/tracking-no-cms/suivi-page"
                    f"?listeNumerosLT={tracking_number}&langue=fr_FR"
                )
                success_msg += (
                    f"\n🚚 *Numéro de suivi :* {tracking_number}\n"
                    f"🔗 Suivre mon colis :\n{tracking_url}\n"
                )
            elif raw_status_lower == "completed" and not is_bovini_order:
                success_msg += (
                    "\n🚚 Votre colis a été expédié. Vous trouverez le lien de suivi dans l'email envoyé par Chronopost ou dans votre espace *Mon compte*.\n"
                )

            if is_bovini_status:
                if arrival_str and deadline_str:
                    success_msg += (
                        f"\n📍 Arrivée chez Bovini le *{arrival_str}* "
                        f"(retrait possible pendant 1 semaine, jusqu'au *{deadline_str}*).\n"
                    )
                else:
                    success_msg += (
                        "\n📍 Cliquez sur *Dispo chez Bovini ?* ci-dessous pour les informations de retrait.\n"
                    )

            success_msg += "\nChoisissez une option pour continuer :"

            USER_STATES[from_number]["state"] = "ORDER_MENU_OPTIONS"
            if is_bovini_order:
                buttons = [
                    ("opt_bovini", "Dispo chez Bovini ?"),
                    ("opt_remarque", "Remarque spéciale"),
                    ("opt_defect", "Produit défectueux")
                ]
            else:
                buttons = [
                    ("opt_remarque", "Remarque spéciale"),
                    ("opt_livraison", "Livraison 🚚"),
                    ("opt_defect", "Produit défectueux")
                ]
            send_whatsapp_btn(from_number, success_msg, buttons)

    # 2b. דיווח במקרה שחיבור ה-WooCommerce נכשל
    elif current_state == "REPORT_ORDER_ISSUE":
        if not text_body:
            send_whatsapp_message(from_number, "Veuillez écrire votre demande en texte ici :")
            return make_response("EVENT_RECEIVED", 200)

        ticket = {
            "topic": "הזמנה קיימת - בדיקת אתר נכשלה (צרפתית)",
            "order_id": user_data.get("order_id", "N/A"),
            "customer_email": user_data.get("customer_email", "Inconnu (Erreur)"),
            "site_info": user_data.get("raw_info", "Erreur connexion site"),
            "user_message": text_body,
            "photo_url": "Pas d'image"
        }
        process_completed_ticket(from_number, ticket)
        send_whatsapp_message(from_number, FINAL_THANK_YOU_MSG)
        USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}

    # 3. Options commande
    elif current_state == "ORDER_MENU_OPTIONS":
        if reply_id == "opt_bovini" or "bovini" in text_lower:
            order_id = user_data.get("order_id", "")
            raw_status_lower = user_data.get("raw_status", "")
            if user_data.get("is_bovini_status"):
                arrival_str = user_data.get("bovini_arrival")
                deadline_str = user_data.get("bovini_deadline")
                if arrival_str and deadline_str:
                    bovini_msg = (
                        f"📍 *Oui ! Votre commande #{order_id} est disponible chez Bovini.*\n\n"
                        f"📅 Elle est arrivée le : *{arrival_str}*\n"
                        f"⏳ Attention : vous avez *une semaine (7 jours)* à compter de cette date pour venir la récupérer (jusqu'au *{deadline_str}*)."
                    )
                else:
                    bovini_msg = (
                        f"📍 *Oui ! Votre commande #{order_id} est disponible chez Bovini.*\n\n"
                        "⏳ Attention : vous avez *une semaine (7 jours)* à compter de son arrivée pour venir la récupérer."
                    )
            elif raw_status_lower == "processing":
                bovini_msg = (
                    f"⏳ *Pas encore.* Votre commande #{order_id} est toujours en cours de préparation.\n\n"
                    "Vous recevrez un email dès qu'elle sera arrivée chez Bovini. 💙"
                )
            else:
                translated = user_data.get("translated_status", raw_status_lower)
                bovini_msg = (
                    f"ℹ️ Votre commande #{order_id} n'est pas encore chez Bovini.\n"
                    f"Statut actuel : *{translated}*\n\n"
                    "Vous recevrez un email dès qu'elle sera disponible au point de retrait."
                )

            send_whatsapp_btn(
                from_number,
                bovini_msg,
                [
                    ("opt_remarque", "Remarque spéciale"),
                    ("opt_defect", "Produit défectueux"),
                    ("go_main_menu", "Menu principal")
                ]
            )

        elif reply_id == "opt_remarque" or "remarque" in text_lower:
            user_data["sub_topic"] = "הערה מיוחדת לגבי ההזמנה"
            USER_STATES[from_number]["state"] = "COLLECTING_ORDER_TEXT"
            send_whatsapp_message(from_number, "Veuillez écrire votre remarque ou modification demandée :")

        elif reply_id == "opt_livraison" or "livraison" in text_lower:
            user_data["sub_topic"] = "בעיה או שאלה לגבי המשלוח"
            USER_STATES[from_number]["state"] = "COLLECTING_ORDER_TEXT"
            send_whatsapp_message(from_number, "Veuillez détailler votre problème de livraison :")

        elif reply_id == "opt_defect" or "défectueux" in text_lower or "defectueux" in text_lower:
            user_data["sub_topic"] = "מוצר פגום / בעיה במוצר"
            products = user_data.get("products", [])
            USER_STATES[from_number]["state"] = "WAITING_FOR_DEFECTIVE_PRODUCT"

            if products:
                rows = []
                for idx, prod_name in enumerate(products[:10]):
                    row = {"id": f"prod_{idx}", "title": prod_name[:24]}
                    if len(prod_name) > 24:
                        row["description"] = prod_name[:72]
                    rows.append(row)

                sent = send_whatsapp_list(
                    from_number,
                    "Quel produit de votre commande pose problème ?",
                    "Choisir un produit",
                    "Vos produits",
                    rows
                )
                if not sent:
                    numbered = "\n".join([f"{i+1}. {p}" for i, p in enumerate(products[:10])])
                    send_whatsapp_message(
                        from_number,
                        f"Quel produit de votre commande pose problème ?\n\n{numbered}"
                    )
            else:
                send_whatsapp_message(from_number, "Quel produit de votre commande pose problème ?")

        else:
            if user_data.get("is_bovini_order"):
                buttons = [
                    ("opt_bovini", "Dispo chez Bovini ?"),
                    ("opt_remarque", "Remarque spéciale"),
                    ("opt_defect", "Produit défectueux")
                ]
            else:
                buttons = [
                    ("opt_remarque", "Remarque spéciale"),
                    ("opt_livraison", "Livraison 🚚"),
                    ("opt_defect", "Produit défectueux")
                ]
            send_whatsapp_btn(from_number, "Veuillez cliquer sur un bouton :", buttons)

    # 3b. בחירת המוצר הפגום + שליחת סרטון אם זה Tsivot Watch 8.0
    elif current_state == "WAITING_FOR_DEFECTIVE_PRODUCT":
        products = user_data.get("products", [])
        selected_product = None

        if reply_id.startswith("prod_"):
            try:
                idx = int(reply_id.split("_")[1])
                if 0 <= idx < len(products):
                    selected_product = products[idx]
            except Exception:
                pass

        if not selected_product and text_body:
            if text_body.isdigit() and 1 <= int(text_body) <= len(products):
                selected_product = products[int(text_body) - 1]
            else:
                for p in products:
                    if text_lower in p.lower() or p.lower() in text_lower:
                        selected_product = p
                        break
                if not selected_product:
                    selected_product = text_body

        if not selected_product:
            send_whatsapp_message(from_number, "Veuillez sélectionner ou écrire le nom du produit concerné :")
            return make_response("EVENT_RECEIVED", 200)

        user_data["defective_product"] = selected_product

        if is_tsivot_watch(selected_product):
            USER_STATES[from_number]["state"] = "WATCH_VIDEO_CHECK"
            current_host_url = normalize_public_host(request.host_url)
            threading.Thread(
                target=send_watch_tutorial_bg,
                args=(from_number, selected_product, current_host_url)
            ).start()
        else:
            USER_STATES[from_number]["state"] = "WAITING_FOR_PHOTO_AND_DESC"
            send_whatsapp_message(
                from_number,
                f"Merci. Pour le produit *{selected_product}*, veuillez envoyer une *photo* accompagnée d'une *description précise* de ce qui ne fonctionne pas 📸✍️ :"
            )

    # 3c. בדיקה אחרי שליחת סרטון ההדרכה לשעון
    elif current_state == "WATCH_VIDEO_CHECK":
        product_name = user_data.get("defective_product", "Tsivot Watch 8.0")
        if reply_id == "watch_resolved" or "résolu" in text_lower or "resolu" in text_lower:
            send_whatsapp_message(from_number, "Parfait, ravi d'avoir pu vous aider ! 💙 N'hésitez pas à nous écrire si besoin.")
            USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}
        elif message.get("type") == "image":
            caption = (message["image"].get("caption") or "").strip()
            media_id = message["image"]["id"]
            current_host_url = normalize_public_host(request.host_url)
            if caption:
                USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}
                threading.Thread(
                    target=submit_defect_ticket_bg,
                    args=(from_number, user_data.copy(), media_id, current_host_url, caption)
                ).start()
            else:
                user_data["pending_image_id"] = media_id
                user_data["pending_host_url"] = current_host_url
                USER_STATES[from_number]["state"] = "WAITING_FOR_DEFECT_DESC"
                send_whatsapp_message(
                    from_number,
                    "Merci pour la photo ! Veuillez maintenant décrire précisément ce qui ne fonctionne pas ✍️ :"
                )
        elif reply_id == "watch_still_broken" or "souci" in text_lower or "problème" in text_lower or "probleme" in text_lower:
            USER_STATES[from_number]["state"] = "WAITING_FOR_PHOTO_AND_DESC"
            send_whatsapp_message(
                from_number,
                f"Désolé que cela persiste. Veuillez envoyer une *photo* de votre *{product_name}* accompagnée d'une *description précise* de ce qui ne fonctionne pas 📸✍️ :"
            )
        else:
            send_whatsapp_btn(
                from_number,
                "Cette vidéo vous a-t-elle permis de régler votre montre ?",
                [("watch_resolved", "C'est résolu ! ✅"), ("watch_still_broken", "Toujours un souci")]
            )

    # 4. Collecte texte (הערה / משלוח)
    elif current_state == "COLLECTING_ORDER_TEXT":
        if not text_body:
            send_whatsapp_message(from_number, "Veuillez écrire votre message en texte :")
            return make_response("EVENT_RECEIVED", 200)

        ticket = {
            "topic": f"הזמנה קיימת - {user_data.get('sub_topic')}",
            "order_id": user_data.get("order_id"),
            "customer_email": user_data.get("customer_email"),
            "site_info": user_data.get("raw_info", "N/A"),
            "user_message": text_body,
            "photo_url": "Pas d'image"
        }
        process_completed_ticket(from_number, ticket)
        send_whatsapp_message(from_number, FINAL_THANK_YOU_MSG)
        USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}

    # 5a. קבלת תמונה + תיאור של מוצר פגום
    elif current_state == "WAITING_FOR_PHOTO_AND_DESC":
        current_host_url = normalize_public_host(request.host_url)
        if message.get("type") == "image":
            media_id = message["image"]["id"]
            caption = (message["image"].get("caption") or "").strip()
            if caption:
                USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}
                threading.Thread(
                    target=submit_defect_ticket_bg,
                    args=(from_number, user_data.copy(), media_id, current_host_url, caption)
                ).start()
            else:
                user_data["pending_image_id"] = media_id
                user_data["pending_host_url"] = current_host_url
                USER_STATES[from_number]["state"] = "WAITING_FOR_DEFECT_DESC"
                send_whatsapp_message(
                    from_number,
                    "Merci pour la photo ! Veuillez maintenant décrire précisément ce qui ne fonctionne pas ✍️ :"
                )
        elif text_body:
            user_data["defect_desc"] = text_body
            USER_STATES[from_number]["state"] = "WAITING_FOR_DEFECT_PHOTO"
            send_whatsapp_btn(
                from_number,
                "Merci pour ces précisions ! Veuillez maintenant envoyer une *photo* du produit 📸 :",
                [("skip_photo", "Envoyer sans photo")]
            )
        else:
            send_whatsapp_message(
                from_number,
                "Veuillez envoyer une *photo* et une *description* de ce qui ne fonctionne pas 📸✍️ :"
            )

    # 5b. התקבלה תמונה בלי כיתוב -> ממתינים לתיאור
    elif current_state == "WAITING_FOR_DEFECT_DESC":
        if text_body:
            media_id = user_data.get("pending_image_id")
            host_url = user_data.get("pending_host_url", normalize_public_host(request.host_url))
            USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}
            threading.Thread(
                target=submit_defect_ticket_bg,
                args=(from_number, user_data.copy(), media_id, host_url, text_body)
            ).start()
        elif message.get("type") == "image" and (message["image"].get("caption") or "").strip():
            media_id = message["image"]["id"]
            caption = message["image"]["caption"].strip()
            host_url = normalize_public_host(request.host_url)
            USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}
            threading.Thread(
                target=submit_defect_ticket_bg,
                args=(from_number, user_data.copy(), media_id, host_url, caption)
            ).start()
        else:
            send_whatsapp_message(from_number, "Veuillez écrire une courte description de ce qui ne fonctionne pas :")

    # 5c. התקבל תיאור בלי תמונה -> ממתינים לתמונה (או דילוג)
    elif current_state == "WAITING_FOR_DEFECT_PHOTO":
        current_host_url = normalize_public_host(request.host_url)
        if message.get("type") == "image":
            media_id = message["image"]["id"]
            caption = (message["image"].get("caption") or "").strip()
            desc = user_data.get("defect_desc", "")
            if caption:
                desc = f"{desc} | {caption}" if desc else caption
            USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}
            threading.Thread(
                target=submit_defect_ticket_bg,
                args=(from_number, user_data.copy(), media_id, current_host_url, desc)
            ).start()
        elif reply_id == "skip_photo" or "sans photo" in text_lower:
            desc = user_data.get("defect_desc", "")
            USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}
            threading.Thread(
                target=submit_defect_ticket_bg,
                args=(from_number, user_data.copy(), None, current_host_url, desc)
            ).start()
        else:
            send_whatsapp_btn(
                from_number,
                "Veuillez envoyer une *photo* du produit 📸 (ou cliquer ci-dessous) :",
                [("skip_photo", "Envoyer sans photo")]
            )

    # 6. Question générale
    elif current_state == "GENERAL_QA":
        if not text_body:
            send_whatsapp_message(from_number, "Veuillez écrire votre question en texte :")
            return make_response("EVENT_RECEIVED", 200)

        ticket = {
            "topic": "שאלה כללית מהאתר (צרפתית)",
            "order_id": "Lien Général",
            "customer_email": "Non spécifié",
            "site_info": "N/A",
            "user_message": text_body,
            "photo_url": "Pas d'image"
        }
        process_completed_ticket(from_number, ticket)
        send_whatsapp_message(from_number, FINAL_THANK_YOU_MSG)
        USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}

    return make_response("EVENT_RECEIVED", 200)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
