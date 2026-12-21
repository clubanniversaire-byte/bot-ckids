import os
import time
import requests
import threading
from datetime import datetime
from flask import Flask, request, make_response, send_from_directory

app = Flask(__name__)

MEDIA_DIR = "stored_media"
if not os.path.exists(MEDIA_DIR):
    os.makedirs(MEDIA_DIR)

# ==========================================
# CONFIGURATION DES VARIABLES
# ==========================================
GRAPH_API_VERSION = "v25.0"
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID")
VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "MY_SECRET_TOKEN_123")
ADMIN_PHONE = os.environ.get("ADMIN_PHONE")
GOOGLE_SHEET_URL = os.environ.get("GOOGLE_SHEET_URL")

# Connexion WooCommerce
WC_STORE_URL = os.environ.get("WC_STORE_URL")
WC_CONSUMER_KEY = os.environ.get("WC_CONSUMER_KEY")
WC_CONSUMER_SECRET = os.environ.get("WC_CONSUMER_SECRET")

USER_STATES = {}
PROCESSED_MESSAGE_IDS = set()


def download_whatsapp_media(media_id, host_url):
    if not ACCESS_TOKEN:
        return "Aucun token configuré"
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{media_id}"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}"}
    try:
        res = requests.get(url, headers=headers, timeout=15)
        if res.status_code != 200:
            print(f"FB Media Meta Error ({res.status_code}): {res.text}", flush=True)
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

            render_host = host_url.rstrip("/")
            return f"{render_host}/media/{filename}"
        return f"Erreur téléch.: {media_res.status_code}"
    except Exception as e:
        print(f"Media Exception: {e}", flush=True)
        return f"Exception: {e}"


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
            return response.json()
        if response.status_code == 404:
            return "NOT_FOUND"
        print(f"WooCommerce Error ({response.status_code}): {response.text[:300]}", flush=True)
        return None
    except Exception as e:
        print(f"WooCommerce Exception: {e}", flush=True)
        return None


def send_whatsapp_btn(to, text, buttons):
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}
    formatted_buttons = []
    for i, btn_text in enumerate(buttons):
        formatted_buttons.append({
            "type": "reply",
            "reply": {"id": f"btn_{i+1}", "title": btn_text[:20]}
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
        if res.status_code != 200:
            print(f"WhatsApp Btn Error ({res.status_code}): {res.text}", flush=True)
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (Btn): {e}", flush=True)


def send_whatsapp_message(to, text):
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}
    payload = {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}}

    try:
        res = requests.post(url, json=payload, headers=headers, timeout=10)
        if res.status_code != 200:
            print(f"WhatsApp Msg Error ({res.status_code}): {res.text}", flush=True)
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (Msg): {e}", flush=True)


def send_whatsapp_template(to, template_name, variables):
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}

    cleaned_parameters = []
    for var in variables:
        cleaned_val = str(var or "").replace("\n", " ").replace("\r", " ").strip()
        if not cleaned_val:
            cleaned_val = "N/A"
        cleaned_parameters.append({"type": "text", "text": cleaned_val[:1000]})

    payload = {
        "messaging_product": "whatsapp",
        "to": to,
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
        if res.status_code != 200:
            print(f"WhatsApp Template Error ({res.status_code}): {res.text}", flush=True)
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (Template): {e}", flush=True)


@app.route("/", methods=["GET"])
def home():
    return "Bot Français Google Sheets Flat JSON Actif !", 200


@app.route("/media/<filename>", methods=["GET"])
def serve_media(filename):
    return send_from_directory(MEDIA_DIR, filename)


@app.
