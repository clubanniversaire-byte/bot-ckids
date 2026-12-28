import os
import re
import time
import requests
import threading  # ספריה לתהליכי רקע
from datetime import datetime, timedelta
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
GOOGLE_SHEET_URL = os.environ.get("GOOGLE_SHEET_URL")
GRAPH_API_VERSION = os.environ.get("GRAPH_API_VERSION", "v25.0")
WATCH_VIDEO_URL = os.environ.get("WATCH_VIDEO_URL", "").strip()

# Connexion WooCommerce
WC_STORE_URL = os.environ.get("WC_STORE_URL")
WC_CONSUMER_KEY = os.environ.get("WC_CONSUMER_KEY")
WC_CONSUMER_SECRET = os.environ.get("WC_CONSUMER_SECRET")

FINAL_THANK_YOU_MSG = "Merci pour votre message ! Nous vous recontacterons très prochainement. 💙"

USER_STATES = {}
PROCESSED_MESSAGE_IDS = set()
# מיפוי בין מזהה הודעת וואטסאפ שנשלחה לאדמין (wamid) למספר הטלפון של הלקוח
ADMIN_TICKET_MAP = {}
RECENT_CLIENTS = []         # רשימת מספרי הלקוחות האחרונים שפנו
ADMIN_ACTIVE_TARGET = None  # הלקוח שנבחר כרגע לשליחה מהאדמין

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
            filename = f"photo_{media_id}_{int(time.time())}.jpg"
            filepath = os.path.join(MEDIA_DIR, filename)
            with open(filepath, "wb") as f:
                f.write(media_res.content)

            render_host = normalize_public_host(host_url)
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


def register_admin_map(msg_id, client_phone):
    if client_phone:
        if client_phone in RECENT_CLIENTS:
            RECENT_CLIENTS.remove(client_phone)
        RECENT_CLIENTS.insert(0, client_phone)
        del RECENT_CLIENTS[10:]  # שומר עד 10 לקוחות אחרונים

    if msg_id and client_phone:
        ADMIN_TICKET_MAP[msg_id] = client_phone
        if len(ADMIN_TICKET_MAP) > 500:
            oldest_key = next(iter(ADMIN_TICKET_MAP))
            ADMIN_TICKET_MAP.pop(oldest_key, None)


def process_completed_ticket(from_number, ticket):
    """עיבוד הפנייה: שליחת JSON שטוח ונקי לגוגל שיטס והתראת תבנית וואטסאפ למנהל"""
    ticket["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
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
        register_admin_map(alert_msg_id, from_number)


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
        "⚠️ Ne pas util