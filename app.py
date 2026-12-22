import os
import time
import requests
import threading  # ספריה לתהליכי רקע
from datetime import datetime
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
GOOGLE_SHEET_URL = os.environ.get("GOOGLE_SHEET_URL")
GRAPH_API_VERSION = os.environ.get("GRAPH_API_VERSION", "v25.0")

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

            render_host = host_url.rstrip("/")
            return f"{render_host}/media/{filename}"
        print(f"Media Download Error ({media_res.status_code}): {media_res.text}", flush=True)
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
            response.encoding = "utf-8-sig"
            return response.json()
        if response.status_code == 404:
            return "NOT_FOUND"
        print(f"WooCommerce API Error ({response.status_code}): {response.text[:300]}", flush=True)
        return None
    except Exception as e:
        print(f"WooCommerce Exception: {e}", flush=True)
        return None


def send_whatsapp_btn(to, text, buttons):
    if not ACCESS_TOKEN or not PHONE_NUMBER_ID:
        print("WhatsApp Config Error: Missing ACCESS_TOKEN or PHONE_NUMBER_ID", flush=True)
        return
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
        if res.status_code >= 400:
            print(f"WhatsApp Btn API Error ({res.status_code}): {res.text}", flush=True)
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (btn): {e}", flush=True)


def send_whatsapp_message(to, text):
    if not ACCESS_TOKEN or not PHONE_NUMBER_ID:
        print("WhatsApp Config Error: Missing ACCESS_TOKEN or PHONE_NUMBER_ID", flush=True)
        return
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": text}
    }
    try:
        res = requests.post(url, json=payload, headers=headers, timeout=10)
        if res.status_code >= 400:
            print(f"WhatsApp Text API Error ({res.status_code}): {res.text}", flush=True)
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (text): {e}", flush=True)


def send_whatsapp_template(to, template_name, variables):
    if not ACCESS_TOKEN or not PHONE_NUMBER_ID:
        print("WhatsApp Config Error: Missing ACCESS_TOKEN or PHONE_NUMBER_ID", flush=True)
        return
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {ACCESS_TOKEN}", "Content-Type": "application/json"}

    cleaned_parameters = []
    for var in variables:
        cleaned_val = str(var).replace("\n", " ").replace("\r", " ").strip()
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
        if res.status_code >= 400:
            print(f"WhatsApp Template API Error ({res.status_code}): {res.text}", flush=True)
    except Exception as e:
        print(f"Erreur de connexion WhatsApp (template): {e}", flush=True)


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

    if ADMIN_PHONE:
        send_whatsapp_template(ADMIN_PHONE, "admin_alert_ticket", variables)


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
    data = request.get_json(silent=True) or {}
    if not (
        data.get("entry")
        and data["entry"][0].get("changes")
        and data["entry"][0]["changes"][0].get("value", {}).get("messages")
    ):
        return make_response("EVENT_RECEIVED", 200)

    message = data["entry"][0]["changes"][0]["value"]["messages"][0]
    from_number = message["from"]
    msg_id = message.get("id")

    if msg_id in PROCESSED_MESSAGE_IDS:
        return make_response("EVENT_RECEIVED", 200)

    PROCESSED_MESSAGE_IDS.add(msg_id)
    if len(PROCESSED_MESSAGE_IDS) > 1000:
        PROCESSED_MESSAGE_IDS.clear()

    text_body = ""
    if message.get("type") == "interactive" and message["interactive"].get("button_reply"):
        text_body = message["interactive"]["button_reply"]["title"].strip()
    elif message.get("type") == "text":
        text_body = message["text"]["body"].strip()

    text_lower = text_body.lower()

    if text_lower in ["debut", "début", "start", "menu", "bonjour"]:
        USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}
        send_whatsapp_btn(
            from_number,
            "👋 *Bonjour ! Bienvenue sur notre service client* ✨\nComment puis-je vous aider aujourd'hui ?",
            ["Ma commande 📦", "Question générale ❓"]
        )
        return make_response("EVENT_RECEIVED", 200)

    if from_number not in USER_STATES:
        USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}
        send_whatsapp_btn(
            from_number,
            "👋 *Bonjour ! Bienvenue sur notre service client* ✨\nComment puis-je vous aider aujourd'hui ?",
            ["Ma commande 📦", "Question générale ❓"]
        )
        return make_response("EVENT_RECEIVED", 200)

    current_state = USER_STATES[from_number]["state"]
    user_data = USER_STATES[from_number]["data"]

    # 1. Menu Principal
    if current_state == "MAIN_MENU":
        # הגנה: אם בטעות נשלחה תמונה או אודיו בתפריט הראשי, נתעלם כדי למנוע קפיצת תפריט
        if message.get("type") not in ["text", "interactive"]:
            return make_response("EVENT_RECEIVED", 200)

        if "commande" in text_lower:
            USER_STATES[from_number]["state"] = "WAITING_FOR_ORDER_ID"
            send_whatsapp_message(from_number, "Parfait. Veuillez saisir votre *numéro de commande* :")
        elif "générale" in text_lower or "generale" in text_lower:
            USER_STATES[from_number]["state"] = "GENERAL_QA"
            send_whatsapp_message(from_number, "Avec plaisir ! Veuillez écrire votre question en détail ici 👇")
        else:
            send_whatsapp_btn(from_number, "Veuillez choisir une option :", ["Ma commande 📦", "Question générale ❓"])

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
                "pending": "En attente 💳",
                "processing": "En préparation 📦",
                "on-hold": "En attente ⏳",
                "completed": "Expédiée ! 🚀",
                "cancelled": "Annulée ❌",
                "refunded": "Remboursée 💰",
                "failed": "Échouée ❌"
            }
            raw_status = order_info.get("status", "unknown")
            translated_status = status_translations.get(raw_status, raw_status)
            total_price = order_info.get("total", "0")
            currency = order_info.get("currency", "€")
            customer_name = order_info.get("billing", {}).get("first_name", "Client")
            customer_email = order_info.get("billing", {}).get("email", "Non spécifié")

            user_data["order_id"] = order_id
            user_data["customer_email"] = customer_email
            user_data["raw_info"] = f"Status: {translated_status}, Total: {total_price}"

            success_msg = (
                f"Bonjour {customer_name}, commande #{order_id} trouvée !\n"
                f"🔹 *Statut :* {translated_status}\n"
                f"🔹 *Montant :* {total_price} {currency}\n"
                f"🔹 *Email :* {customer_email}\n\n"
                "Choisissez une option pour continuer :"
            )

            USER_STATES[from_number]["state"] = "ORDER_MENU_OPTIONS"
            send_whatsapp_btn(
                from_number,
                success_msg,
                ["Remarque spéciale 📝", "Livraison 🚚", "Produit défectueux"]
            )

    # 2b. Demande sur commande quand la vérification WooCommerce a échoué (התיקון למבוי הסתום)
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
        send_whatsapp_message(from_number, "Votre demande a bien été enregistrée ! 💙")
        USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}

    # 3. Options commande
    elif current_state == "ORDER_MENU_OPTIONS":
        if "remarque" in text_lower:
            user_data["sub_topic"] = "הערה מיוחדת לגבי ההזמנה"
            USER_STATES[from_number]["state"] = "COLLECTING_ORDER_TEXT"
            send_whatsapp_message(from_number, "Veuillez écrire votre remarque ou modification demandée :")
        elif "livraison" in text_lower:
            user_data["sub_topic"] = "בעיה או שאלה לגבי המשלוח"
            USER_STATES[from_number]["state"] = "COLLECTING_ORDER_TEXT"
            send_whatsapp_message(from_number, "Veuillez détailler votre problème de livraison :")
        elif "défectueux" in text_lower or "defectueux" in text_lower:
            user_data["sub_topic"] = "מוצר פגום / בעיה במוצר"
            USER_STATES[from_number]["state"] = "WAITING_FOR_PHOTO"
            send_whatsapp_message(from_number, "Veuillez envoyer une photo du produit endommagé ici 📸 :")
        else:
            send_whatsapp_btn(
                from_number,
                "Veuillez cliquer sur un bouton :",
                ["Remarque spéciale 📝", "Livraison 🚚", "Produit défectueux"]
            )

    # 4. Collecte texte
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
        send_whatsapp_message(from_number, "Votre demande a bien été enregistrée ! 💙")
        USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}

    # 5. Collecte Photo - תהליך רקע
    elif current_state == "WAITING_FOR_PHOTO":
        USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}
        current_host_url = request.host_url

        def process_photo_in_background(msg, usr_data, phone, host_url):
            photo_url = "Aucune image"
            if msg.get("type") == "image":
                media_id = msg["image"]["id"]
                photo_url = download_whatsapp_media(media_id, host_url)
                caption = msg["image"].get("caption", "Sans texte")
                txt_body = f"[תמונה מצורפת] - כיתוב: {caption}"
            else:
                fallback_text = msg.get("text", {}).get("body", "").strip()
                txt_body = f"[טקסט במקום תמונה]: {fallback_text}" if fallback_text else "[טקסט במקום תמונה]"

            ticket = {
                "topic": "הזמנה קיימת - מוצר פגום (צרפתית)",
                "order_id": usr_data.get("order_id"),
                "customer_email": usr_data.get("customer_email"),
                "site_info": usr_data.get("raw_info", "N/A"),
                "user_message": txt_body,
                "photo_url": photo_url
            }
            process_completed_ticket(phone, ticket)
            send_whatsapp_message(phone, "Merci pour la photo. Votre dossier a été transmis ! 💙")

        threading.Thread(
            target=process_photo_in_background,
            args=(message, user_data.copy(), from_number, current_host_url)
        ).start()

        return make_response("EVENT_RECEIVED", 200)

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
        send_whatsapp_message(from_number, "Merci ! Nous avons bien reçu votre question. 💙")
        USER_STATES[from_number] = {"state": "MAIN_MENU", "data": {}}

    return make_response("EVENT_RECEIVED", 200)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
