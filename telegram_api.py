import requests
import time

from config import BASE_URL, FILE_URL, TOKEN
from emojis import GLOBAL_BODY_EMOJIS
import re

from requests.adapters import HTTPAdapter

# বড় connection pool + keep-alive: একসাথে অনেক ক্লিক এলেও কেউ লাইনে দাঁড়িয়ে থাকবে না
tg_session = requests.Session()
_adapter = HTTPAdapter(pool_connections=20, pool_maxsize=200, max_retries=0)
tg_session.mount("https://", _adapter)
tg_session.mount("http://", _adapter)

# long-poll (getUpdates) এর জন্য আলাদা session, যাতে অন্য কলের পথ আটকে না যায়
poll_session = requests.Session()
poll_session.mount("https://", HTTPAdapter(pool_connections=2, pool_maxsize=2, max_retries=0))

_answered = set()


def api_call(method, payload=None):
    url = f"{BASE_URL}/{method}"
    try:
        sess = poll_session if method == "getUpdates" else tg_session
        res = sess.post(url, json=payload, timeout=(5, 40 if method == "getUpdates" else 15))
        data = res.json()
        if not data.get("ok") and method != "getUpdates":
            desc = data.get("description", "")
            print(f"⚠️ Telegram API {method} FAILED: {data.get('error_code')} {desc}")
            # HTML entity/parse এরর হলে ঠিক কোন লেখা ভাঙছে তা এখনই দেখিয়ে দিই,
            # পরে একই ভুল হলে আর অনুমান করতে হবে না
            if "ENTITY_" in desc or "can't parse entities" in desc.lower():
                raw_text = (payload or {}).get("text") or (
                    (payload or {}).get("rich_message", {}) or {}).get("html", "")
                cid = (payload or {}).get("chat_id")
                print(f"   ↳ chat_id={cid}  text(first 300 chars)={raw_text[:300]!r}")
        return data
    except Exception as e:
        if not method.startswith("getUpdates"):
            print(f"⚠️ Telegram API {method} ERROR: {repr(e)[:200]}")
        return {}


def get_display_name(user_id):
    """ইউজারের বর্তমান নাম আনে (getChat দিয়ে); ব্যর্থ হলে 'User'।"""
    try:
        res = api_call("getChat", {"chat_id": user_id})
        if res.get("ok"):
            r = res["result"]
            name = f'{r.get("first_name", "")} {r.get("last_name", "")}'.strip()
            return name or r.get("username") or "User"
    except Exception:
        pass
    return "User"


def send_message(chat_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode, "disable_web_page_preview": True}
    if reply_markup: payload["reply_markup"] = reply_markup
    return api_call("sendMessage", payload)


def send_photo(chat_id, photo_url_or_file_id, caption="", reply_markup=None, parse_mode="HTML"):
    payload = {"chat_id": chat_id, "photo": photo_url_or_file_id, "caption": caption, "parse_mode": parse_mode}
    if reply_markup: payload["reply_markup"] = reply_markup
    return api_call("sendPhoto", payload)


def edit_message(chat_id, message_id, text, reply_markup=None, parse_mode="HTML"):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": parse_mode, "disable_web_page_preview": True}
    if reply_markup: payload["reply_markup"] = reply_markup
    return api_call("editMessageText", payload)


def edit_reply_markup(chat_id, message_id, reply_markup):
    payload = {"chat_id": chat_id, "message_id": message_id}
    if reply_markup: payload["reply_markup"] = reply_markup
    return api_call("editMessageReplyMarkup", payload)


def delete_message(chat_id, message_id):
    return api_call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


def answer_callback(callback_id, text="", show_alert=False):
    # প্রতিটি callback একবারই answer করা যায়; আগেই করা হলে আবার করব না
    if callback_id in _answered:
        return
    _answered.add(callback_id)
    if len(_answered) > 5000:
        _answered.clear()
    api_call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text, "show_alert": show_alert})


def callback_answered(callback_id):
    return callback_id in _answered


def send_document(chat_id, filename, text_content):
    url = f"{BASE_URL}/sendDocument"
    files = {'document': (filename, text_content)}
    data = {'chat_id': chat_id}
    try:
        requests.post(url, data=data, files=files)
    except:
        pass


def render_body_text(text):
    if not text: return str(text)
    parts = re.split(r'(<tg-emoji.*?</tg-emoji>)', str(text))
    for i in range(len(parts)):
        if not parts[i].startswith('<tg-emoji'):
            for normal_emj, prem_id in GLOBAL_BODY_EMOJIS.items():
                if normal_emj in parts[i]:
                    parts[i] = parts[i].replace(normal_emj, f'<tg-emoji emoji-id="{prem_id}">{normal_emj}</tg-emoji>')
    return "".join(parts)


def extract_premium_html(msg):
    text = msg.get("text", msg.get("caption", ""))
    entities = msg.get("entities", msg.get("caption_entities", []))
    if not entities: return text
    try:
        b_text = text.encode('utf-16-le')
        c_entities = [e for e in entities if e.get("type") == "custom_emoji"]
        c_entities.sort(key=lambda x: x["offset"], reverse=True)
        for ent in c_entities:
            offset = ent["offset"] * 2
            length = ent["length"] * 2
            eid = ent["custom_emoji_id"]
            emoji_char = b_text[offset:offset + length].decode('utf-16-le')
            html_tag = f'<tg-emoji emoji-id="{eid}">{emoji_char}</tg-emoji>'
            replacement = html_tag.encode('utf-16-le')
            b_text = b_text[:offset] + replacement + b_text[offset + length:]
        return b_text.decode('utf-16-le')
    except:
        return text


def broadcast_copymessage(from_chat_id, msg_id):
    from settings import all_known_users
    from telegram_api import send_message as _sm

    success = 0
    failed = 0
    users = list(all_known_users)

    b_session = requests.Session()
    url = f"{BASE_URL}/copyMessage"

    for user_id in users:
        payload = {"chat_id": user_id, "from_chat_id": from_chat_id, "message_id": msg_id}
        try:
            res = b_session.post(url, json=payload, timeout=5).json()
            if res.get("ok"): success += 1
            else: failed += 1
        except:
            failed += 1
        time.sleep(0.035)

    _sm(from_chat_id, render_body_text(f"📢 <b>Broadcast Completed!</b>\n✅ Success: {success}\n❌ Failed: {failed}\n👥 Total Sent: {len(users)}"))


# =========================================================
# OTP গ্রুপ মেসেজের নিচের ব্র্যান্ড বাটন (IMS BOT + CHANNEL)
# প্রিমিয়াম ইমোজির আইডি বদলাতে চাইলে নিচের দুটি লাইন বদলান
# =========================================================
IMS_BOT_URL = "https://t.me/MUSTAFIZUR_OTP_3BOT"
CHANNEL_URL = "https://t.me/TECH_BD_BY_MUSTAFIZUR0"
IMS_BOT_EMOJI_ID = "5352552689983067014"   # IMS BOT বাটনের প্রিমিয়াম ইমোজি
CHANNEL_EMOJI_ID = "5352552689983067014"   # CHANNEL বাটনের প্রিমিয়াম ইমোজি


def add_brand_buttons(kb):
    """kb এর শেষে [IMS BOT (লাল)] [CHANNEL (সবুজ)] সারি যোগ করে; আগে থেকে থাকলে আবার দেয় না।"""
    existing = {b.get("url") for row in kb for b in row if isinstance(b, dict)}
    row = []
    if IMS_BOT_URL not in existing:
        row.append({"text": "IMS BOT", "icon_custom_emoji_id": IMS_BOT_EMOJI_ID, "url": IMS_BOT_URL, "style": "danger"})
    if CHANNEL_URL not in existing:
        row.append({"text": "CHANNEL", "icon_custom_emoji_id": CHANNEL_EMOJI_ID, "url": CHANNEL_URL, "style": "success"})
    if row:
        kb.append(row)
    return kb
