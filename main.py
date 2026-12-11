import logging
import os
import threading
import asyncio
import psycopg2
import json
import re
import random
import ssl
import urllib.request
import urllib.parse
from flask import Flask, request
from datetime import datetime, timedelta

# v20+ অনুযায়ী ইম্পোর্ট স্টেটমেন্ট
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, BotCommandScopeChat, BotCommandScopeDefault, WebAppInfo
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
    ConversationHandler,
    CallbackQueryHandler,
)
from telegram.error import Forbidden, RetryAfter, TelegramError

# লগিং সিস্টেম সেটআপ
logging.basicConfig(format='%(asctime)s - %(name)s - %(levelname)s - %(message)s', level=logging.INFO)
logger = logging.getLogger(__name__)

# --- Configuration ---
DATABASE_URL = os.getenv("DATABASE_URL")
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_USER_ID = int(os.getenv("ADMIN_USER_ID", 0))

URL_PATTERN = r'https?://[^\s]+'

def get_db_connection():
    if not DATABASE_URL:
        return None
    try:
        url = DATABASE_URL
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        conn = psycopg2.connect(url, sslmode='require', connect_timeout=10)
        return conn
    except Exception as e:
        logger.error(f"DB Error: {e}")
        return None

# কথোপকথনের ধাপ (States)
(
    GET_MEDIA, GET_TITLE, GET_CUSTOM_CODE, GET_BROADCAST_MSG,
    ADD_BTN_NAME, ADD_BTN_URL, ADD_BTN_TYPE, ADD_BTN_MAND_CHOICE, ADD_BTN_CHAT_ID, ADD_BTN_CONF,
    DEL_BTN_CONF,
    EDIT_BTN_CHOOSE, EDIT_BTN_NAME, EDIT_BTN_URL, EDIT_BTN_TYPE, EDIT_BTN_MAND_CHOICE, EDIT_BTN_CHAT_ID, EDIT_BTN_CONF,
    SET_START_VIDEO, GET_URL_TO_SHORTEN
) = range(20)

def save_to_db(user_id, long_url, short_url):
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO shortener_history (user_id, long_url, short_url) VALUES (%s, %s, %s)", (user_id, long_url, short_url))
                cur.execute("DELETE FROM shortener_history WHERE created_at < NOW() - INTERVAL '7 days'")
                conn.commit()
        except: pass
        finally: conn.close()

def ensure_http(url):
    url = url.strip()
    if not url.lower().startswith("http://") and not url.lower().startswith("https://"):
        return "https://" + url
    return url

def shorten_url(long_url):
    try:
        ctx = ssl._create_unverified_context()
    except AttributeError:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    encoded_url = urllib.parse.quote(long_url)
    apis = [
        f"https://da.gd/s?url={encoded_url}",
        f"https://is.gd/create.php?format=simple&url={encoded_url}",
        f"https://tinyurl.com/api-create.php?url={encoded_url}",
        f"https://v.gd/create.php?format=simple&url={encoded_url}",
        f"https://clck.ru/--?url={encoded_url}"
    ]
    for req_url in apis:
        try:
            req = urllib.request.Request(req_url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=5, context=ctx) as res:
                if res.getcode() == 200:
                    return res.read().decode('utf-8').strip()
        except: continue
    return None

def extract_urls(text, post):
    urls = []
    raw_matches = re.findall(r'(https?://[^\s<>"]+|[a-zA-Z0-9.-]+\.[a-zA-Z]{2,6}(?:/[^\s<>"]*)?)', text)
    for match in raw_matches:
        cleaned = match.strip('.,;:!?()"\' ')
        if cleaned: urls.append(cleaned)
    entities = post.entities or post.caption_entities
    if entities:
        for ent in entities:
            if ent.type == 'text_link' and ent.url:
                urls.append(ent.url.strip())
            elif ent.type == 'url':
                offset = ent.offset; length = ent.length
                url_text = text[offset:offset+length].strip('.,;:!?()"\' ')
                if url_text: urls.append(url_text)
    unique_urls = []
    for url in urls:
        if url not in unique_urls: unique_urls.append(url)
    return unique_urls

def init_db():
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("""CREATE TABLE IF NOT EXISTS users (user_id BIGINT PRIMARY KEY, username TEXT, full_name TEXT, joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
                cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
                cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS full_name TEXT")
                cur.execute("CREATE TABLE IF NOT EXISTS app_logs (user_id BIGINT, last_open TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
                cur.execute("CREATE TABLE IF NOT EXISTS app_hits (user_id BIGINT, hit_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
                cur.execute("CREATE TABLE IF NOT EXISTS files (custom_code TEXT PRIMARY KEY, title TEXT, file_type TEXT, file_id TEXT)")
                cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
                cur.execute("""CREATE TABLE IF NOT EXISTS shortener_history (id SERIAL PRIMARY KEY, user_id BIGINT, long_url TEXT, short_url TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
                conn.commit()
        except: pass
        finally: conn.close()

def get_setting(key, default):
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM settings WHERE key = %s", (key,))
                res = cur.fetchone()
                return res[0] if res else default
        finally: conn.close()
    return default

def set_setting(key, value):
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, value))
                conn.commit()
        finally: conn.close()

async def post_init(application: Application):
    init_db()
    await application.bot.set_my_commands([BotCommand("start", "বট শুরু করুন")], scope=BotCommandScopeDefault())
    
    if ADMIN_USER_ID:
        admin_commands = [
            BotCommand("start", "বট শুরু করুন"),
            BotCommand("shorturl", "লিঙ্ক শর্ট করুন"),
            BotCommand("alllink", "সব মুভি/কন্টেন্ট লিঙ্ক"),
            BotCommand("allshortlink", "সব শর্ট লিঙ্ক"),
            BotCommand("broadcast", "ব্রডকাস্ট"),
            BotCommand("statics", "পরিসংখ্যান"),
            BotCommand("addstartbtn", "বাটন যোগ"),
            BotCommand("editstartbtns", "বাটন এডিট"),
            BotCommand("delstartbtn", "বাটন ডিলিট"),
            BotCommand("setstartvideo", "স্টার্ট ভিডিও সেট"),
            BotCommand("setbtn", "চ্যানেল বাটন নাম"),
            BotCommand("channelbtnon", "চ্যানেল বাটন অন"),
            BotCommand("channelbtnoff", "চ্যানেল বাটন অফ"),
            BotCommand("autotemplateon", "অটো টেমপ্লেট অন"),
            BotCommand("autotemplateoff", "অটো টেমপ্লেট অফ"),
            BotCommand("cancel", "বাতিল")
        ]
        try: 
            await application.bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=ADMIN_USER_ID))
        except: pass

# --- স্টার্ট কমান্ড ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("INSERT INTO users (user_id, username, full_name) VALUES (%s, %s, %s) ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username, full_name = EXCLUDED.full_name", (user.id, user.username, user.full_name))
                conn.commit()
        except: pass
        finally: conn.close()

    btns_json = get_setting("start_btns", "[]")
    btns_list = json.loads(btns_json)
    
    default_welcome = (
        "🎬 **Welcome to Movie Center BD** 🎬\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "🍿 এখানে আপনি আপনার পছন্দের মুভি এবং ওয়েব সিরিজগুলো খুব সহজেই পেয়ে যাবেন।\n\n"
        "📌 **কীভাবে মুভি পাবেন?**\n"
        "আমাদের দেওয়া মুভি লিঙ্কে ক্লিক করে `Start` করলেই মুভি সরাসরি আপনার ইনবক্সে চলে আসবে!\n\n"
        "👇 আমাদের অন্যান্য চ্যানেলগুলো ভিজিট করতে পারেন:"
    )
    welcome_text = get_setting("welcome_text", default_welcome)

    if context.args:
        original_code = context.args[0]
        file_code = context.args[0]
        
        # প্রোটেক্ট কন্টেন্ট চেক (share_ প্রিফিক্স থাকলে প্রোটেক্ট ফলস হবে)
        protect_flag = True
        if file_code.startswith("share_"):
            protect_flag = False
            file_code = file_code[6:] # 'share_' অংশটুকু বাদ দেওয়া হলো
        
        # --- ফোর্স সাবস্ক্রাইব চেক ---
        must_join_channels = []
        for b in btns_list:
            if b.get('mandatory') and b.get('chat_id'):
                try:
                    member = await context.bot.get_chat_member(chat_id=b['chat_id'], user_id=user.id)
                    if member.status in ['left', 'kicked']:
                        must_join_channels.append(b)
                except Exception as e:
                    logger.error(f"Force sub check error: {e}")
                    must_join_channels.append(b)

        if must_join_channels:
            join_kb = []
            for ch in must_join_channels:
                join_kb.append([InlineKeyboardButton(text=f"🔴 Join: {ch['name']}", url=ch['url'])])
            join_kb.append([InlineKeyboardButton(text="✅ জয়েন করেছি (Try Again)", url=f"https://t.me/{(await context.bot.get_me()).username}?start={original_code}")])
            
            await update.message.reply_text(
                "⚠️ **আপনাকে মুভিটি দেখতে হলে অবশ্যই নিচের চ্যানেলগুলোতে জয়েন করতে হবে!**\n\n"
                "সবগুলো চ্যানেলে জয়েন করার পর নিচে থাকা **'✅ জয়েন করেছি'** বাটনে ক্লিক করুন।",
                reply_markup=InlineKeyboardMarkup(join_kb),
                parse_mode='Markdown'
            )
            return

        conn = get_db_connection()
        if not conn: return
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT file_type, file_id, title FROM files WHERE custom_code = %s", (file_code,))
                res = cur.fetchone()
            if res:
                f_types, f_ids, title = res
                await context.bot.send_message(chat_id=user.id, text=f"🍿 **{title}**", parse_mode='Markdown')
                for fid, ftype in zip(f_ids.split('|'), f_types.split('|')):
                    try:
                        if ftype == 'text': await context.bot.send_message(chat_id=user.id, text=fid, protect_content=protect_flag)
                        elif ftype == 'video': await context.bot.send_video(chat_id=user.id, video=fid, protect_content=protect_flag)
                        elif ftype == 'photo': await context.bot.send_photo(chat_id=user.id, photo=fid, protect_content=protect_flag)
                        elif ftype == 'audio': await context.bot.send_audio(chat_id=user.id, audio=fid, protect_content=protect_flag)
                        elif ftype == 'document': await context.bot.send_document(chat_id=user.id, document=fid, protect_content=protect_flag)
                        elif ftype == 'animation': await context.bot.send_animation(chat_id=user.id, animation=fid, protect_content=protect_flag)
                        await asyncio.sleep(0.3)
                    except: continue
                return
        finally: conn.close()

    all_btns = []
    for b in btns_list:
        if b.get('type') == 'webapp':
            all_btns.append(InlineKeyboardButton(text=b['name'], web_app=WebAppInfo(url=b['url'])))
        else:
            all_btns.append(InlineKeyboardButton(text=b['name'], url=b['url']))
    keyboard = [all_btns[i:i+2] for i in range(0, len(all_btns), 2)]

    video_id = get_setting("start_video_id", None)
    if video_id:
        try: await context.bot.send_video(chat_id=user.id, video=video_id, caption=welcome_text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='Markdown')
        except: await update.message.reply_text(welcome_text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='Markdown')
    else: await update.message.reply_text(welcome_text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='Markdown')


# --- ম্যানুয়াল ইউআরএল শর্টনার কনভার্সেশন (/shorturl) ---
async def shorturl_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "🔗 **ইউআরএল শর্টনার**\n\n"
        "দয়া করে যে লিঙ্কটি শর্ট করতে চান সেটি সেন্ড করুন।\n"
        "*(প্রক্রিয়াটি বাতিল করতে /cancel লিখুন)*", 
        parse_mode='Markdown'
    )
    return GET_URL_TO_SHORTEN

async def process_short_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text
    urls = extract_urls(text, update.message)
    if not urls:
        await update.message.reply_text("❌ কোনো সঠিক লিঙ্ক পাওয়া যায়নি। দয়া করে সঠিক লিঙ্ক দিন অথবা বাতিল করতে /cancel লিখুন।")
        return GET_URL_TO_SHORTEN

    msg = await update.message.reply_text("⏳ **Generating Direct Link...**", parse_mode='Markdown')
    
    results = []
    for url in urls:
        url_formatted = ensure_http(url)
        short = await asyncio.to_thread(shorten_url, url_formatted)
        if short:
            await asyncio.to_thread(save_to_db, update.effective_user.id, url_formatted, short)
            res_template = (
                "✨ **Link Shortened Successfully!**\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🔗 **Original:** {url_formatted}\n"
                f"✂️ **Short Link:** `{short}`\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "_💡 Tap the link above to copy_"
            )
            results.append(res_template)

    if results:
        final_msg = "\n\n".join(results)
        await msg.edit_text(final_msg, parse_mode='Markdown', disable_web_page_preview=True)
    else:
        await msg.edit_text("❌ **Error:** Failed to shorten the link. Try again!", parse_mode='Markdown')
    
    return ConversationHandler.END


# --- বাটন ম্যানেজমেন্ট ---
async def add_btn_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.effective_user.id != ADMIN_USER_ID: return ConversationHandler.END
    await update.message.reply_text("✍️ বাটনের নাম দিন:")
    return ADD_BTN_NAME
async def add_btn_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['tmp_btn_name'] = update.message.text.strip()
    await update.message.reply_text("🔗 বাটনের লিঙ্ক দিন:")
    return ADD_BTN_URL
async def add_btn_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['tmp_btn_url'] = update.message.text.strip()
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Standard 🔗", callback_data="type_url"), InlineKeyboardButton("Mini App 📱", callback_data="type_webapp")]])
    await update.message.reply_text("⚙️ ধরন বেছে নিন:", reply_markup=keyboard)
    return ADD_BTN_TYPE
async def add_btn_type_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query; await query.answer()
    context.user_data['tmp_btn_type'] = query.data.split('_')[1]
    
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("হ্যাঁ, বাধ্যতামূলক (Mandatory)", callback_data="mand_yes")],
        [InlineKeyboardButton("না, অপশনাল (Optional)", callback_data="mand_no")]
    ])
    await query.edit_message_text("🔒 এই চ্যানেলে জয়েন করা কি ইউজারদের জন্য বাধ্যতামূলক রাখবেন?", reply_markup=keyboard)
    return ADD_BTN_MAND_CHOICE
async def add_btn_mand_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query; await query.answer()
    if query.data == "mand_yes":
        context.user_data['tmp_btn_mandatory'] = True
        await query.edit_message_text("দয়া করে চ্যানেলের Username (যেমন: @mychannel) অথবা চ্যানেল ID (যেমন: -10012345) দিন।\n\n⚠️ **অবশ্যই বটকে ওই চ্যানেলে অ্যাডমিন বানাতে হবে!**")
        return ADD_BTN_CHAT_ID
    else:
        context.user_data['tmp_btn_mandatory'] = False
        context.user_data['tmp_btn_chat_id'] = None
        return await show_add_preview(query, context)

async def add_btn_chat_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['tmp_btn_chat_id'] = update.message.text.strip()
    class DummyQuery:
        def __init__(self, msg): self.message = msg
        async def edit_message_text(self, text, reply_markup=None): await self.message.reply_text(text, reply_markup=reply_markup)
    return await show_add_preview(DummyQuery(update.message), context)

async def show_add_preview(query, context):
    mand_text = "হ্যাঁ" if context.user_data['tmp_btn_mandatory'] else "না"
    preview = f"📝 প্রিভিউ:\nনাম: {context.user_data['tmp_btn_name']}\nলিঙ্ক: {context.user_data['tmp_btn_url']}\nবাধ্যতামূলক: {mand_text}"
    if context.user_data.get('tmp_btn_chat_id'):
        preview += f"\nচ্যাট আইডি: {context.user_data['tmp_btn_chat_id']}"
    
    await query.edit_message_text(preview, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Confirm", callback_data="conf_add"), InlineKeyboardButton("Cancel", callback_data="cancel")]]))
    return ADD_BTN_CONF

async def add_btn_final(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query; await query.answer()
    if query.data == "conf_add":
        current = json.loads(get_setting("start_btns", "[]"))
        current.append({
            "name": context.user_data['tmp_btn_name'], 
            "url": context.user_data['tmp_btn_url'], 
            "type": context.user_data['tmp_btn_type'],
            "mandatory": context.user_data['tmp_btn_mandatory'],
            "chat_id": context.user_data.get('tmp_btn_chat_id')
        })
        set_setting("start_btns", json.dumps(current))
        await query.edit_message_text("✅ বাটন যোগ হয়েছে।")
    else: await query.edit_message_text("❌ বাতিল করা হয়েছে।")
    return ConversationHandler.END

async def del_start_btn_init(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.effective_user.id != ADMIN_USER_ID: return ConversationHandler.END
    btns = json.loads(get_setting("start_btns", "[]"))
    if not btns:
        await update.message.reply_text("কোনো বাটন নেই।")
        return ConversationHandler.END
    keyboard = [[InlineKeyboardButton(text=b['name'], callback_data=f"del_{i}")] for i, b in enumerate(btns)]
    await update.message.reply_text("🗑️ কোনটি ডিলিট করবেন?", reply_markup=InlineKeyboardMarkup(keyboard))
    return DEL_BTN_CONF
async def del_btn_conf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query; await query.answer()
    idx = int(query.data.split("_")[1])
    context.user_data['del_index'] = idx
    await query.edit_message_text("⚠️ নিশ্চিত ডিলিট করবেন?", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Yes", callback_data="conf_del"), InlineKeyboardButton("No", callback_data="cancel")]]))
    return DEL_BTN_CONF
async def del_btn_final(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query; await query.answer()
    if query.data == "conf_del":
        btns = json.loads(get_setting("start_btns", "[]"))
        btns.pop(context.user_data['del_index'])
        set_setting("start_btns", json.dumps(btns))
        await query.edit_message_text("✅ ডিলিট সম্পন্ন।")
    else: await query.edit_message_text("❌ বাতিল।")
    return ConversationHandler.END

async def edit_start_btn_init(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.effective_user.id != ADMIN_USER_ID: return ConversationHandler.END
    btns = json.loads(get_setting("start_btns", "[]"))
    if not btns:
        await update.message.reply_text("কোনো বাটন নেই।")
        return ConversationHandler.END
    keyboard = [[InlineKeyboardButton(text=b['name'], callback_data=f"edit_{i}")] for i, b in enumerate(btns)]
    await update.message.reply_text("✏️ কোনটি এডিট করবেন?", reply_markup=InlineKeyboardMarkup(keyboard))
    return EDIT_BTN_CHOOSE
async def edit_btn_get_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query; await query.answer()
    context.user_data['edit_idx'] = int(query.data.split("_")[1])
    await query.edit_message_text("✍️ নতুন নাম দিন:")
    return EDIT_BTN_NAME
async def edit_btn_get_url(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['edit_name'] = update.message.text.strip()
    await update.message.reply_text("🔗 নতুন লিঙ্ক:")
    return EDIT_BTN_URL
async def edit_btn_get_type(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['edit_url'] = update.message.text.strip()
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Standard 🔗", callback_data="etype_url"), InlineKeyboardButton("Mini App 📱", callback_data="etype_webapp")]])
    await update.message.reply_text("⚙️ নতুন ধরন বেছে নিন:", reply_markup=keyboard)
    return EDIT_BTN_TYPE
async def edit_btn_mand_choice_init(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query; await query.answer()
    context.user_data['edit_type'] = query.data.split('_')[1]
    
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("হ্যাঁ, বাধ্যতামূলক (Mandatory)", callback_data="emand_yes")],
        [InlineKeyboardButton("না, অপশনাল (Optional)", callback_data="emand_no")]
    ])
    await query.edit_message_text("🔒 এটি কি বাধ্যতামূলক রাখবেন?", reply_markup=keyboard)
    return EDIT_BTN_MAND_CHOICE
async def edit_btn_mand_choice_process(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query; await query.answer()
    if query.data == "emand_yes":
        context.user_data['edit_mandatory'] = True
        await query.edit_message_text("নতুন চ্যানেলের Username বা ID দিন:")
        return EDIT_BTN_CHAT_ID
    else:
        context.user_data['edit_mandatory'] = False
        context.user_data['edit_chat_id'] = None
        return await show_edit_preview(query, context)
async def edit_btn_chat_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['edit_chat_id'] = update.message.text.strip()
    class DummyQuery:
        def __init__(self, msg): self.message = msg
        async def edit_message_text(self, text, reply_markup=None): await self.message.reply_text(text, reply_markup=reply_markup)
    return await show_edit_preview(DummyQuery(update.message), context)
async def show_edit_preview(query, context):
    mand_text = "হ্যাঁ" if context.user_data['edit_mandatory'] else "না"
    preview = f"সেভ করবেন?\nনাম: {context.user_data['edit_name']}\nলিঙ্ক: {context.user_data['edit_url']}\nবাধ্যতামূলক: {mand_text}"
    await query.edit_message_text(preview, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Save", callback_data="conf_edit"), InlineKeyboardButton("Cancel", callback_data="cancel")]]))
    return EDIT_BTN_CONF
async def edit_btn_final(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query; await query.answer()
    if query.data == "conf_edit":
        btns = json.loads(get_setting("start_btns", "[]"))
        btns[context.user_data['edit_idx']] = {
            "name": context.user_data['edit_name'], 
            "url": context.user_data['edit_url'], 
            "type": context.user_data['edit_type'],
            "mandatory": context.user_data.get('edit_mandatory', False),
            "chat_id": context.user_data.get('edit_chat_id')
        }
        set_setting("start_btns", json.dumps(btns))
        await query.edit_message_text("✅ আপডেট সম্পন্ন।")
    else: await query.edit_message_text("❌ বাতিল।")
    return ConversationHandler.END

# --- স্ট্যাটিক্স ও ব্রডকাস্ট ---
async def statics_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_USER_ID: return
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM users"); total_users = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM users WHERE joined_at >= CURRENT_DATE"); today_users = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM app_logs"); life_unique = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM app_logs WHERE last_open >= CURRENT_DATE"); today_unique = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM app_hits"); life_total = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM app_hits WHERE hit_time >= CURRENT_DATE"); today_total = cur.fetchone()[0]
            stats = (
                "📊 **বট ব্যবহারের পরিসংখ্যান**\n━━━━━━━━━━━━━━\n"
                f"👤 **ইউজার রিপোর্ট**\n├ আজকের নতুন: `{today_users}`\n└ মোট ইউজার: `{total_users}`\n\n"
                f"📱 **মিনি অ্যাপ ইউনিক**\n├ আজ (১২টা হতে): `{today_unique}`\n└ লাইফটাইম: `{life_unique}`\n\n"
                f"📱 **মিনি অ্যাপ টোটাল ক্লিক**\n├ আজ (১২টা হতে): `{today_total}`\n└ লাইফটাইম: `{life_total}`\n━━━━━━━━━━━━━━"
            )
            await update.message.reply_text(stats, parse_mode='Markdown')
    finally: conn.close()

async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.effective_user.id != ADMIN_USER_ID: return ConversationHandler.END
    await update.message.reply_text("📢 **ব্রডকাস্ট শুরু করুন**\n\nযে কন্টেন্টটি সবার ইনবক্সে পাঠাতে চান সেটি দিন। বাতিল করতে /cancel লিখুন।")
    return GET_BROADCAST_MSG

async def send_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    admin_msg = update.message
    conn = get_db_connection()
    if not conn: return ConversationHandler.END
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM users")
            users = cur.fetchall()
        total = len(users); success, blocked, failed = 0, 0, 0
        status_msg = await update.message.reply_text(f"🚀 শুরু... (০/{total})")
        for index, (u_id,) in enumerate(users, 1):
            try:
                await context.bot.copy_message(chat_id=u_id, from_chat_id=admin_msg.chat_id, message_id=admin_msg.message_id, protect_content=True)
                success += 1
            except Forbidden: blocked += 1
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after)
                await context.bot.copy_message(chat_id=u_id, from_chat_id=admin_msg.chat_id, message_id=admin_msg.message_id, protect_content=True)
                success += 1
            except Exception: failed += 1
            if index % 25 == 0: await status_msg.edit_text(f"⏳ চলছে... ({index}/{total})\n✅ সফল: {success}")
            await asyncio.sleep(0.05)
        await status_msg.edit_text(f"✅ সম্পন্ন!\n├ সফল: {success}\n├ ব্লকড: {blocked}\n└ ব্যর্থ: {failed}")
    finally: conn.close()
    return ConversationHandler.END

# --- অল কনটেন্ট লিঙ্ক কমান্ড (Title Copy System with Protected/Open Option) ---
async def all_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_USER_ID: return
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT custom_code, title FROM files")
            res = cur.fetchall()
        if not res:
            await update.message.reply_text("❌ কোনো কন্টেন্ট লিঙ্ক পাওয়া যায়নি।")
            return
            
        bot_info = await context.bot.get_me()
        msg = "📂 **সব কন্টেন্ট লিঙ্কের তালিকা:**\n━━━━━━━━━━━━━━━━━━━━\n\n"
        for code, title in res:
            link_p = f"https://t.me/{bot_info.username}?start={code}"
            link_u = f"https://t.me/{bot_info.username}?start=share_{code}"
            
            chunk = f"🎬 **{title or 'No Title'}**\n🔒 প্রোটেক্টেড: `{link_p}`\n🔓 ওপেন: `{link_u}`\n\n"
            
            if len(msg) + len(chunk) > 4000:
                await update.message.reply_text(msg, parse_mode='Markdown', disable_web_page_preview=True)
                msg = ""
            msg += chunk
            
        if msg:
            await update.message.reply_text(msg, parse_mode='Markdown', disable_web_page_preview=True)
            
    finally: conn.close()

# --- 올 শর্ট লিঙ্ক কমান্ড (URL Shortener List) ---
async def all_short_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_USER_ID: return
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT long_url, short_url FROM shortener_history ORDER BY created_at DESC")
            res = cur.fetchall()
        if not res:
            await update.message.reply_text("❌ কোনো শর্ট করা লিঙ্ক পাওয়া যায়নি।")
            return
        
        msg = "📂 **শর্ট করা লিঙ্কগুলোর তালিকা:**\n━━━━━━━━━━━━━━━━━━━━\n\n"
        for long_url, short_url in res:
            chunk = f"🔗 **Original:** {long_url}\n✂️ **Short:** `{short_url}`\n\n"
            if len(msg) + len(chunk) > 4000:
                await update.message.reply_text(msg, parse_mode='Markdown', disable_web_page_preview=True)
                msg = ""
            msg += chunk
            
        if msg:
            await update.message.reply_text(msg, parse_mode='Markdown', disable_web_page_preview=True)
            
    finally: conn.close()

# --- চ্যানেল পোস্ট হ্যান্ডলার ---
async def channel_post_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    post = update.channel_post
    if not post: return
    text = post.caption or post.text or ""
    if not text and not post.reply_markup: return
    unique_urls = extract_urls(text, post)
    if not unique_urls: return

    auto_template_status = get_setting("auto_template_status", "on")
    t_me_link = None
    other_link = None
    for url in unique_urls:
        url_lower = url.lower()
        if "t.me" in url_lower or "telegram.me" in url_lower:
            if "+olfmnpzyweawytfl" in url_lower: continue
            t_me_link = url
        else:
            if any(domain in url_lower for domain in ["da.gd", "is.gd", "tinyurl.com", "v.gd", "clck.ru"]): continue
            other_link = url

    if auto_template_status == "on" and t_me_link and other_link:
        t_me_link = ensure_http(t_me_link)
        other_link = ensure_http(other_link)
        short = await asyncio.to_thread(shorten_url, other_link)
        if short:
            t0 = (
                "💥💥🔥🔥🔥✅🤍💦\n\n"
                "🎬 ভিডিও লিংক:\n"
                f"👉 {short}\n\n"
                "🚀 মিনি অ্যাপ থেকে দেখুন:\n"
                f"👉 {t_me_link}\n\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "✨ সুবিধাসমূহ\n"
                "✅ আজীবন অ্যাক্সেস\n"
                "✅ কোনো এক্সপায়ার নেই\n"
                "✅ সরাসরি ভিডিও প্লে\n"
                "✅ সম্পূর্ণ ফ্রি\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                "🎁 প্রিমিয়াম কনটেন্ট সম্পূর্ণ বিনামূল্যে!\n\n"
                "📢 ভিডিও আনলক করতে মাত্র ২–৩টি সহজ স্টেপ সম্পন্ন করুন।\n\n"
                "💯 কোনো ফেক নয়, যতটুকু বাস্তব।\n\n"
                "👇 ভিডিও দেখার নিয়ম 👇\n"
                "https://t.me/+oLmfNpzyweAwYTFl"
            )
            t1 = (
                "💥💥💥🔥🔥🔥\n\n"
                "🎬 ভিডিও লিংক:\n"
                f"👉 {short}\n\n"
                "📲 মিনি অ্যাপে দেখুন:\n"
                f"👉 {t_me_link}\n\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "✅ কোনো মেয়াদ নেই\n"
                "✅ সরাসরি ভিডিও দেখুন\n"
                "✅ সম্পূর্ণ ফ্রি\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                "🎁 প্রিমিয়াম ভিডিও সম্পূর্ণ বিনামূল্যে।\n\n"
                "📌 ভিডিও দেখতে মাত্র ২–৩টি সহজ স্টেপ সম্পন্ন করুন।\n\n"
                "💯 কোনো ফেক নয়।\n\n"
                "👇 ভিডিও দেখার নিয়ম 👇\n"
                "https://t.me/+oLmfNpzyweAwYTFl"
            )
            t2 = (
                "🥶🥶🥶🥵🥵🥵\n\n"
                "🎥 ভিডিও লিংক:\n"
                f"👉 {short}\n\n"
                "🚀 মিনি অ্যাপ:\n"
                f"👉 {t_me_link}\n\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "✨ সম্পূর্ণ ফ্রি\n"
                "✨ কোনো এক্সপায়ার নেই\n"
                "✨ সরাসরি প্লে\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                "🎁 আজকের প্রিমিয়াম ভিডিও বিনামূল্যে দেখুন।\n\n"
                "📌 ভিডিও চালু করতে ২–৩টি সহজ স্টেপ সম্পন্ন করুন।\n\n"
                "💯 ১০০% আসল।\n\n"
                "👇 নিয়ম দেখুন 👇\n"
                "https://t.me/+oLmfNpzyweAwYTFl"
            )
            t3 = (
                "🥰🥵🥵🤪🔥💥\n\n"
                "🎬 ভিডিও লিংক:\n"
                f"👉 {short}\n\n"
                "📱 মিনি অ্যাপ:\n"
                f"👉 {t_me_link}\n\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "🎁 সম্পূর্ণ ফ্রি\n"
                "♾️ কোনো এক্সপায়ার নেই\n"
                "▶️ সরাসরি ভিডিও দেখুন\n"
                "━━━━━━━━━━━━━━━━━━\n\n"
                "📌 ভিডিও দেখতে ২–৩টি সহজ স্টেপ সম্পন্ন করুন।\n\n"
                "💯 কোনো ফেক নয়, নিশ্চিন্তে ব্যবহার করুন।\n\n"
                "👇 ভিডিও দেখার নিয়ম 👇\n"
                "https://t.me/+oLmfNpzyweAwYTFl"
            )
            templates = [t0, t1, t2, t3]
            new_text = random.choice(templates)
            try:
                if post.caption: await context.bot.edit_message_caption(chat_id=post.chat_id, message_id=post.message_id, caption=new_text)
                elif post.text: await context.bot.edit_message_text(chat_id=post.chat_id, message_id=post.message_id, text=new_text, disable_web_page_preview=True)
                return
            except Exception as e:
                logger.error(f"Error template edit: {e}")
                pass

    status = get_setting("channel_btn_status", "on")
    if status != "on": return
    bot_info = await context.bot.get_me()
    found_url = None
    raw_url = ensure_http(unique_urls[0])
    file_match = re.search(r'[?&]file=([^&\s]+)', raw_url)
    if file_match:
        card_id = file_match.group(1)
        found_url = f"https://t.me/{bot_info.username}?startapp={card_id}"
    else:
        found_url = raw_url

    clean_text = re.sub(URL_PATTERN, '', text).strip()
    btn_name = get_setting("channel_btn_name", "🎥 ভিডিও দেখুন")
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(text=btn_name, url=found_url)]])
    try:
        if post.caption: await context.bot.edit_message_caption(chat_id=post.chat_id, message_id=post.message_id, caption=clean_text if clean_text else None, reply_markup=keyboard)
        elif post.text: await context.bot.edit_message_text(chat_id=post.chat_id, message_id=post.message_id, text=clean_text if clean_text else ".", reply_markup=keyboard)
    except:
        try: await context.bot.edit_message_reply_markup(chat_id=post.chat_id, message_id=post.message_id, reply_markup=keyboard)
        except: pass

async def channel_btn_on(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_USER_ID: return
    set_setting("channel_btn_status", "on")
    await update.message.reply_text("✅ চ্যানেল পোস্টের বাটন জেনারেশন অন করা হয়েছে।")
async def channel_btn_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_USER_ID: return
    set_setting("channel_btn_status", "off")
    await update.message.reply_text("❌ চ্যানেল পোস্টের বাটন জেনারেশন অফ করা হয়েছে।")
async def auto_template_on(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_USER_ID: return
    set_setting("auto_template_status", "on")
    await update.message.reply_text("✅ অটো টেমপ্লেট সিস্টেম অন করা হয়েছে।")
async def auto_template_off(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_USER_ID: return
    set_setting("auto_template_status", "off")
    await update.message.reply_text("❌ অটো টেমপ্লেট সিস্টেম অফ করা হয়েছে।")
async def set_video_init(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.effective_user.id != ADMIN_USER_ID: return ConversationHandler.END
    await update.message.reply_text("📹 ভিডিও বা GIF পাঠান।")
    return SET_START_VIDEO
async def save_start_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    video = update.message.video or update.message.animation
    if not video: return SET_START_VIDEO
    set_setting("start_video_id", video.file_id)
    await update.message.reply_text("✅ আপডেট সম্পন্ন।")
    return ConversationHandler.END

# --- কন্টেন্ট জেনারেটর (Two Options Template) ---
async def handle_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.effective_user.id != ADMIN_USER_ID or update.message.chat.type != "private": return ConversationHandler.END
    context.user_data['multi_files'] = []
    return await add_to_media_list(update, context)

async def add_to_media_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message; f_id, f_type = None, None
    if msg.video: f_id, f_type = msg.video.file_id, 'video'
    elif msg.document: f_id, f_type = msg.document.file_id, 'document'
    elif msg.audio: f_id, f_type = msg.audio.file_id, 'audio'
    elif msg.photo: f_id, f_type = msg.photo[-1].file_id, 'photo'
    elif msg.animation: f_id, f_type = msg.animation.file_id, 'animation'
    elif msg.text and not msg.text.startswith('/'): f_id, f_type = msg.text, 'text'
    
    if f_id:
        context.user_data['multi_files'].append({'id': f_id, 'type': f_type})
        await msg.reply_text(f"📦 কন্টেন্ট `{len(context.user_data['multi_files'])}` যোগ হয়েছে।", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Done ✅", callback_data="done_media")]]))
    return GET_MEDIA

async def media_done_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query; await query.answer()
    await query.message.reply_text("✍️ শিরোনাম দিন।")
    return GET_TITLE

async def get_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data['tmp_title'] = update.message.text.strip()
    await update.message.reply_text("🔑 ইউনিক কোড দিন।")
    return GET_CUSTOM_CODE

async def get_custom_code(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    code = update.message.text.strip(); conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            files = context.user_data.get('multi_files')
            cur.execute("INSERT INTO files (custom_code, title, file_type, file_id) VALUES (%s, %s, %s, %s)", (code, context.user_data['tmp_title'], "|".join([f['type'] for f in files]), "|".join([f['id'] for f in files])))
            conn.commit()
            
            link = f"https://t.me/{(await context.bot.get_me()).username}?start={code}"
            link_unp = f"https://t.me/{(await context.bot.get_me()).username}?start=share_{code}"
            
            template = (
                "🎉 **কন্টেন্ট সফলভাবে সেভ হয়েছে!**\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"📌 **শিরোনাম:** {context.user_data['tmp_title']}\n"
                f"🔑 **কোড:** `{code}`\n\n"
                "🔒 **প্রোটেক্টেড লিঙ্ক (ডাউনলোড/ফরোয়ার্ড অফ):**\n"
                f"`{link}`\n\n"
                "🔓 **ওপেন লিঙ্ক (ডাউনলোড/ফরোয়ার্ড অন):**\n"
                f"`{link_unp}`\n\n"
                "_💡 (এক ক্লিকে কপি করতে লিঙ্কের উপর ট্যাপ করুন)_"
            )
            await update.message.reply_text(template, parse_mode='Markdown', disable_web_page_preview=True)
            
    finally: conn.close()
    return ConversationHandler.END

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("❌ বাতিল।"); return ConversationHandler.END

# --- Flask Server ---
app = Flask('')
@app.route('/')
def home(): return "Bot is Online"
@app.route('/webapp-open/<int:user_id>')
def webapp_open(user_id):
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor() as cur:
                now = datetime.now()
                cur.execute("INSERT INTO app_hits (user_id, hit_time) VALUES (%s, %s)", (user_id, now))
                cur.execute("SELECT MAX(last_open) FROM app_logs WHERE user_id = %s", (user_id,))
                res = cur.fetchone()
                if res[0] is None or (now.date() > res[0].date()): 
                    cur.execute("INSERT INTO app_logs (user_id, last_open) VALUES (%s, %s)", (user_id, now))
                conn.commit()
        finally: conn.close()
    return {"status": "success"}

def run_flask(): 
    port = int(os.environ.get("PORT", 8080))
    app.run(host='0.0.0.0', port=port)

def main():
    threading.Thread(target=run_flask).start()
    application = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("statics", statics_command))
    application.add_handler(CommandHandler("alllink", all_links))
    application.add_handler(CommandHandler("allshortlink", all_short_links))
    application.add_handler(CommandHandler("setbtn", lambda u, c: set_setting("channel_btn_name", " ".join(c.args)) or u.message.reply_text("✅ সেট হয়েছে।")))
    
    application.add_handler(CommandHandler("channelbtnon", channel_btn_on))
    application.add_handler(CommandHandler("channelbtnoff", channel_btn_off))
    application.add_handler(CommandHandler("autotemplateon", auto_template_on))
    application.add_handler(CommandHandler("autotemplateoff", auto_template_off))
    
    # URL Shortener Conversation
    application.add_handler(ConversationHandler(
        entry_points=[CommandHandler("shorturl", shorturl_start)],
        states={GET_URL_TO_SHORTEN: [MessageHandler(filters.TEXT & ~filters.COMMAND, process_short_url)]},
        fallbacks=[CommandHandler("cancel", cancel)]
    ))
    
    # Add Start Button
    application.add_handler(ConversationHandler(
        entry_points=[CommandHandler("addstartbtn", add_btn_start)], 
        states={
            ADD_BTN_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_btn_name)], 
            ADD_BTN_URL: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_btn_url)], 
            ADD_BTN_TYPE: [CallbackQueryHandler(add_btn_type_callback, pattern="^type_")],
            ADD_BTN_MAND_CHOICE: [CallbackQueryHandler(add_btn_mand_choice, pattern="^mand_")],
            ADD_BTN_CHAT_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_btn_chat_id)],
            ADD_BTN_CONF: [CallbackQueryHandler(add_btn_final, pattern="^conf_add|^cancel")]
        }, 
        fallbacks=[CommandHandler("cancel", cancel)]
    ))
    
    # Edit Start Button
    application.add_handler(ConversationHandler(
        entry_points=[CommandHandler("editstartbtns", edit_start_btn_init)], 
        states={
            EDIT_BTN_CHOOSE: [CallbackQueryHandler(edit_btn_get_name, pattern="^edit_"), CallbackQueryHandler(cancel, pattern="^cancel")], 
            EDIT_BTN_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_btn_get_url)], 
            EDIT_BTN_URL: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_btn_get_type)], 
            EDIT_BTN_TYPE: [CallbackQueryHandler(edit_btn_mand_choice_init, pattern="^etype_")], 
            EDIT_BTN_MAND_CHOICE: [CallbackQueryHandler(edit_btn_mand_choice_process, pattern="^emand_")],
            EDIT_BTN_CHAT_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_btn_chat_id)],
            EDIT_BTN_CONF: [CallbackQueryHandler(edit_btn_final, pattern="^conf_edit|^cancel")]
        }, 
        fallbacks=[CommandHandler("cancel", cancel)]
    ))
    
    application.add_handler(ConversationHandler(entry_points=[CommandHandler("delstartbtn", del_start_btn_init)], states={DEL_BTN_CONF: [CallbackQueryHandler(del_btn_conf, pattern="^del_"), CallbackQueryHandler(del_btn_final, pattern="^conf_del|^cancel")]}, fallbacks=[CommandHandler("cancel", cancel)]))
    application.add_handler(ConversationHandler(entry_points=[CommandHandler("setstartvideo", set_video_init)], states={SET_START_VIDEO: [MessageHandler(filters.VIDEO | filters.ANIMATION, save_start_video)]}, fallbacks=[CommandHandler("cancel", cancel)]))
    application.add_handler(ConversationHandler(entry_points=[CommandHandler("broadcast", broadcast_command)], states={GET_BROADCAST_MSG: [MessageHandler(filters.ALL & ~filters.COMMAND, send_broadcast)]}, fallbacks=[CommandHandler("cancel", cancel)]))
    
    # Content Generator for Admin
    application.add_handler(ConversationHandler(
        entry_points=[MessageHandler((filters.VIDEO | filters.Document.ALL | filters.AUDIO | filters.PHOTO | filters.TEXT | filters.ANIMATION) & ~filters.COMMAND & filters.ChatType.PRIVATE, handle_admin_input)], 
        states={
            GET_MEDIA: [MessageHandler((filters.VIDEO | filters.Document.ALL | filters.AUDIO | filters.PHOTO | filters.TEXT | filters.ANIMATION) & ~filters.COMMAND, add_to_media_list), CallbackQueryHandler(media_done_callback, pattern="^done_media$")], 
            GET_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_title)], 
            GET_CUSTOM_CODE: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_custom_code)]
        }, 
        fallbacks=[CommandHandler("cancel", cancel)]
    ))
    
    application.add_handler(MessageHandler(filters.ChatType.CHANNEL, channel_post_handler))
    
    application.run_polling()

if __name__ == '__main__':
    main()
