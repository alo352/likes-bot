import os
import re
import io
import time
import json
import asyncio
import logging
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, Tuple

import aiohttp
from PIL import Image, ImageDraw, ImageFont
from fastapi import FastAPI, Request, HTTPException, Header
from fastapi.responses import JSONResponse

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# =====================================================================
# ТАНЗИМОТИ АСОСӢ ВА СЕРВЕРИ ЯГОНА (firstsmmpanel.shop)
# =====================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("parnetka_like_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

# Сервери ягонаи асосӣ (ба ҷои сервери 1 гузошта шуд)
PRIMARY_API_URL = os.getenv("PRIMARY_API_URL", "https://firstsmmpanel.shop/ffapi/like").strip()
PRIMARY_API_KEY = os.getenv("PRIMARY_API_KEY", "FSB955196CE5F51F80").strip()
DEFAULT_SERVER_NAME = os.getenv("DEFAULT_SERVER_NAME", "bd").strip()

# Лимити ҳифзшудаи дархостҳои муваффақ барои сервери асосӣ
PRIMARY_MAX_REQUESTS = int(os.getenv("PRIMARY_MAX_REQUESTS", "10"))
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", str(24 * 3600)))

# Firebase Realtime Database барои нигоҳдории ҳолат, кэш ва ҳисобкунак
FIREBASE_DB_URL = os.getenv("FIREBASE_DB_URL", "").strip().rstrip("/")

# Админҳо ва гурӯҳ/каналҳои иҷозатдодашуда
raw_admins = os.getenv("ADMIN_IDS", "")
ADMIN_IDS = set()
for part in raw_admins.split(","):
    part = part.strip()
    if part.isdigit():
        ADMIN_IDS.add(int(part))

raw_chats = os.getenv("ALLOWED_CHAT_IDS", "")
ALLOWED_CHAT_IDS = set()
for part in raw_chats.split(","):
    part = part.strip()
    if part.lstrip("-").isdigit():
        ALLOWED_CHAT_IDS.add(int(part))

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "@parnetka").strip()
if ADMIN_USERNAME and not ADMIN_USERNAME.startswith("@"):
    ADMIN_USERNAME = "@" + ADMIN_USERNAME

# =====================================================================
# НИГОҲДОРИИ ҲОЛАТ (Firebase + Меҳвари дохилии хотира)
# =====================================================================
_MEMORY_STATE: Dict[str, Any] = {
    "uid_cooldowns": {},      # {uid: timestamp_when_unlocked}
    "primary_usage": {
        "success_count": 0,
        "total_calls": 0,
        "failed_calls": 0,
        "last_reset": time.time(),
    },
    "stats": {
        "total_commands": 0,
        "successful_likes": 0,
        "failed_requests": 0,
    },
}


def _fb_url(path: str) -> str:
    clean_path = path.strip("/")
    return f"{FIREBASE_DB_URL}/{clean_path}.json"


def _fb_get(path: str) -> Any:
    if not FIREBASE_DB_URL:
        return None
    try:
        req = urllib.request.Request(_fb_url(path), method="GET")
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw and raw != "null" else None
    except Exception as exc:
        logger.warning("Firebase GET хатогӣ (%s): %s", path, exc)
        return None


def _fb_put(path: str, data: Any) -> bool:
    if not FIREBASE_DB_URL:
        return False
    try:
        payload = json.dumps(data).encode("utf-8")
        req = urllib.request.Request(
            _fb_url(path),
            data=payload,
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        logger.warning("Firebase PUT хатогӣ (%s): %s", path, exc)
        return False


def get_uid_cooldown(uid: str) -> Optional[float]:
    now = time.time()
    fb_val = _fb_get(f"uid_cooldowns/{uid}")
    if isinstance(fb_val, (int, float)):
        if fb_val > now:
            _MEMORY_STATE["uid_cooldowns"][uid] = float(fb_val)
            return float(fb_val)
        return None

    mem_val = _MEMORY_STATE["uid_cooldowns"].get(uid)
    if isinstance(mem_val, (int, float)) and mem_val > now:
        return float(mem_val)
    return None


def set_uid_cooldown(uid: str, seconds: int = COOLDOWN_SECONDS) -> float:
    unlock_at = time.time() + seconds
    _MEMORY_STATE["uid_cooldowns"][uid] = unlock_at
    _fb_put(f"uid_cooldowns/{uid}", unlock_at)
    return unlock_at


def get_primary_usage() -> Dict[str, Any]:
    default_usage = {
        "success_count": 0,
        "total_calls": 0,
        "failed_calls": 0,
        "last_reset": time.time(),
    }
    fb_data = _fb_get("primary_usage")
    if isinstance(fb_data, dict):
        merged = {**default_usage, **fb_data}
        _MEMORY_STATE["primary_usage"] = merged
        return merged
    return {**_MEMORY_STATE["primary_usage"]}


def save_primary_usage(usage: Dict[str, Any]) -> None:
    _MEMORY_STATE["primary_usage"] = usage
    _fb_put("primary_usage", usage)


def reset_primary_usage() -> Dict[str, Any]:
    fresh = {
        "success_count": 0,
        "total_calls": 0,
        "failed_calls": 0,
        "last_reset": time.time(),
    }
    save_primary_usage(fresh)
    return fresh


def get_global_stats() -> Dict[str, int]:
    default_stats = {
        "total_commands": 0,
        "successful_likes": 0,
        "failed_requests": 0,
    }
    fb_stats = _fb_get("stats")
    if isinstance(fb_stats, dict):
        merged = {
            "total_commands": int(fb_stats.get("total_commands", 0)),
            "successful_likes": int(fb_stats.get("successful_likes", 0)),
            "failed_requests": int(fb_stats.get("failed_requests", 0)),
        }
        _MEMORY_STATE["stats"] = merged
        return merged
    return {**_MEMORY_STATE["stats"]}


def update_global_stats(
    command_inc: int = 0,
    success_inc: int = 0,
    failed_inc: int = 0,
) -> Dict[str, int]:
    current = get_global_stats()
    current["total_commands"] += command_inc
    current["successful_likes"] += success_inc
    current["failed_requests"] += failed_inc
    _MEMORY_STATE["stats"] = current
    _fb_put("stats", current)
    return current


# =====================================================================
# ЁРИРАСОНҲОИ ВАҚТ, ДАСТРАСӢ ВА ФОРМАТКУНОНӢ
# =====================================================================
def is_admin(user_id: Optional[int]) -> bool:
    if user_id is None:
        return False
    return user_id in ADMIN_IDS


def is_chat_allowed(chat_id: Optional[int], chat_type: Optional[str], user_id: Optional[int]) -> bool:
    if is_admin(user_id):
        return True
    if chat_type == "private":
        return False
    if ALLOWED_CHAT_IDS:
        return chat_id in ALLOWED_CHAT_IDS
    return True


def format_duration(seconds_left: float) -> str:
    total_sec = max(0, int(seconds_left))
    hours = total_sec // 3600
    minutes = (total_sec % 3600) // 60
    seconds = total_sec % 60
    return f"{hours:02d}ч : {minutes:02d}м : {seconds:02d}с"


def format_unlock_time(unlock_ts: float) -> str:
    # Вақти маҳаллии Душанбе (UTC+5)
    dt = datetime.utcfromtimestamp(unlock_ts) + timedelta(hours=5)
    return dt.strftime("%H:%M:%S (%d.%m.%Y)")


def parse_like_command(text: str) -> Tuple[Optional[str], str]:
    """
    Намунаҳо:
      /like 16129636998
      /like 16129636998 bd
    """
    if not text:
        return None, DEFAULT_SERVER_NAME
    parts = text.strip().split()
    if len(parts) < 2:
        return None, DEFAULT_SERVER_NAME
    uid = re.sub(r"\D", "", parts[1])
    if len(uid) < 5 or len(uid) > 15:
        return None, DEFAULT_SERVER_NAME
    server_name = parts[2].strip().lower() if len(parts) >= 3 and parts[2].strip() else DEFAULT_SERVER_NAME
    return uid, server_name


def build_like_card_image(
    nickname: str,
    uid: str,
    server_name: str,
    likes_before: Any,
    likes_after: Any,
    likes_added: Any,
    remaining_limit: Any,
) -> io.BytesIO:
    """Сохтани корти графикии натиҷаи лайкзанӣ."""
    width, height = 820, 420
    img = Image.new("RGB", (width, height), color=(18, 22, 34))
    draw = ImageDraw.Draw(img)

    # Чорчӯба ва рахҳои ороишӣ
    draw.rectangle([16, 16, width - 16, height - 16], outline=(56, 189, 248), width=3)
    draw.rectangle([28, 28, width - 28, 92], fill=(30, 41, 59))

    font_title = ImageFont.load_default()
    draw.text((48, 50), "FREE FIRE AUTO LIKE — FIRSTSMMPANEL", fill=(125, 211, 252), font=font_title)

    rows = [
        f"Бозингар (Nickname): {nickname}",
        f"UID: {uid}   |   Сервер: {server_name.upper()}",
        f"Лайк пеш аз фармоиш: {likes_before}",
        f"Лайк баъд аз фармоиш: {likes_after}",
        f"Лайкҳои иловашуда: +{likes_added}",
        f"Лимити боқимондаи API: {remaining_limit}",
    ]

    y = 122
    for idx, line in enumerate(rows):
        color = (74, 222, 128) if idx == 4 else (241, 245, 249)
        draw.text((48, y), line, fill=color, font=font_title)
        y += 42

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


# =====================================================================
# ДАРХОСТ БА СЕРВЕРИ ЯГОНАИ АСОСӢ (firstsmmpanel.shop)
# =====================================================================
async def call_primary_like_api(uid: str, server_name: str) -> Dict[str, Any]:
    params = {
        "uid": uid,
        "server_name": server_name,
        "key": PRIMARY_API_KEY,
    }
    query_str = urllib.parse.urlencode(params)
    full_url = f"{PRIMARY_API_URL}?{query_str}"

    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(full_url) as resp:
            text_body = await resp.text()
            try:
                data = json.loads(text_body)
            except Exception:
                data = {"raw": text_body, "http_status": resp.status}
            if isinstance(data, dict):
                data["_http_status"] = resp.status
                return data
            return {"data": data, "_http_status": resp.status}


def extract_likes_added(api_resp: Dict[str, Any]) -> int:
    for key in ("LikesGivenByAPI", "likes_added", "added", "likes"):
        val = api_resp.get(key)
        if isinstance(val, int) and val > 0:
            return val
        if isinstance(val, str) and val.isdigit() and int(val) > 0:
            return int(val)

    before_val = api_resp.get("LikesbeforeCommand")
    after_val = api_resp.get("LikesafterCommand")
    if isinstance(before_val, (int, float)) and isinstance(after_val, (int, float)):
        diff = int(after_val - before_val)
        if diff > 0:
            return diff

    if api_resp.get("success") is True or str(api_resp.get("status", "")).lower() == "success":
        return 1
    return 0


async def notify_admins_usage(
    context: ContextTypes.DEFAULT_TYPE,
    uid: str,
    server_name: str,
    status_text: str,
    likes_added: int,
    usage_data: Dict[str, Any],
    api_remaining: Any,
) -> None:
    if not ADMIN_IDS:
        return
    msg = (
        "📊 <b>Ҳисоботи сервери асосӣ (firstsmmpanel.shop)</b>
"
        f"🆔 <b>UID:</b> <code>{uid}</code> ({server_name.upper()})
"
        f"📌 <b>Ҳолат:</b> {status_text}
"
        f"❤️ <b>Лайки задашуда:</b> +{likes_added}
"
        f"🔢 <b>Дархостҳои муваффақи ҳифзшуда:</b> <code>{usage_data.get('success_count', 0)}/{PRIMARY_MAX_REQUESTS}</code>
"
        f"📉 <b>Лимити боқимондаи провайдер:</b> <code>{api_remaining}</code>"
    )
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(chat_id=admin_id, text=msg, parse_mode="HTML")
        except Exception as exc:
            logger.warning("Натавонистам ба админ %s паём фиристам: %s", admin_id, exc)


# =====================================================================
# КЛАВИАТУРАҲО ВА ФАРМОНҲОИ БОТ
# =====================================================================
def get_main_reply_keyboard() -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton("/like 15853201485 bd"), KeyboardButton("/stats")],
        [KeyboardButton("👤 Админ / Хариди VIP")],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def get_vip_inline_keyboard() -> InlineKeyboardMarkup:
    clean_admin = ADMIN_USERNAME.lstrip("@")
    url = f"https://t.me/{clean_admin}" if clean_admin else "https://t.me/parnetka"
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("💎 Админ / Хариди VIP", url=url)]]
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user or not chat:
        return

    if not is_chat_allowed(chat.id, chat.type, user.id):
        await msg.reply_text(
            "⛔ Ин бот танҳо дар гурӯҳ/каналҳои иҷозатдодашуда кор мекунад.
"
            f"Барои дастрасӣ ё хариди VIP ба {ADMIN_USERNAME} муроҷиат кунед.",
            reply_markup=get_vip_inline_keyboard(),
        )
        return

    update_global_stats(command_inc=1)
    usage = get_primary_usage()
    text = (
        "⚡ <b>Хуш омадед ба боти Auto Like!</b>

"
        "🔹 Сервери фаъол: <code>firstsmmpanel.shop</code> (сервери асосӣ)
"
        f"🔹 Лимити ҳифзшуда дар бот: <code>{usage.get('success_count', 0)}/{PRIMARY_MAX_REQUESTS}</code> дархости муваффақ

"
        "📌 <b>Тарзи истифода:</b>
"
        "<code>/like UID</code> ё <code>/like UID server_name</code>
"
        "Мисол: <code>/like 15853201485 bd</code>"
    )
    await msg.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=get_vip_inline_keyboard(),
    )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return

    update_global_stats(command_inc=1)
    stats = get_global_stats()
    usage = get_primary_usage()

    text = (
        "📈 <b>Омори умумии бот</b>

"
        f"• Фармонҳои иҷрошуда: <code>{stats['total_commands']}</code>
"
        f"• Лайкҳои муваффақ: <code>{stats['successful_likes']}</code>
"
        f"• Дархостҳои номуваффақ: <code>{stats['failed_requests']}</code>

"
        "🖥 <b>Сервери асосӣ (firstsmmpanel.shop):</b>
"
        f"• Дархостҳои муваффақи сабтшуда: <code>{usage.get('success_count', 0)} / {PRIMARY_MAX_REQUESTS}</code>
"
        f"• Ҳамаи дархостҳои фиристодашуда: <code>{usage.get('total_calls', 0)}</code>"
    )
    await msg.reply_text(text, parse_mode="HTML")


async def cmd_reset_limit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    if not msg or not user:
        return

    if not is_admin(user.id):
        await msg.reply_text("⛔ Ин фармон танҳо барои админ дастрас аст.")
        return

    reset_primary_usage()
    await msg.reply_text(
        f"✅ Ҳисобкунаки сервери асосӣ (<code>firstsmmpanel.shop</code>) аз нав ба <code>0/{PRIMARY_MAX_REQUESTS}</code> танзим шуд.",
        parse_mode="HTML",
    )


async def cmd_like(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user or not chat:
        return

    if not is_chat_allowed(chat.id, chat.type, user.id):
        await msg.reply_text(
            "⛔ Дар чати шахсӣ истифодаи фармон маҳдуд аст.
"
            f"Барои гирифтани дастрасӣ ё хариди VIP ба {ADMIN_USERNAME} нависед.",
            reply_markup=get_vip_inline_keyboard(),
        )
        return

    update_global_stats(command_inc=1)

    uid, server_name = parse_like_command(msg.text or "")
    if not uid:
        await msg.reply_text(
            "⚠️ <b>Формати нодурусти фармон!</b>
"
            "Намунаи дуруст: <code>/like 15853201485 bd</code>",
            parse_mode="HTML",
        )
        return

    # 1. Санҷиши кэши 24-соатаи UID (барои сарфаи лимити воқеии API)
    cooldown_until = get_uid_cooldown(uid)
    if cooldown_until and not is_admin(user.id):
        rem_text = format_duration(cooldown_until - time.time())
        unlock_str = format_unlock_time(cooldown_until)
        await msg.reply_text(
            f"🎮 <b>Бозингар:</b> UID <code>{uid}</code>
"
            f"ℹ️ <b>Сабаб:</b> Ин UID аллакай дар 24 соати охир лайк гирифтааст (лимити рӯзона пур аст).

"
            f"⏳ <b>Боқимонда:</b> <code>{rem_text}</code>
"
            f"🔒 <b>Вақти кушодашавӣ:</b> <code>{unlock_str}</code>

"
            f"💎 Мехоҳед 200+ VIP LIKE харед? Муроҷиат кунед: {ADMIN_USERNAME}",
            parse_mode="HTML",
            reply_markup=get_vip_inline_keyboard(),
        )
        return

    # 2. Санҷиши лимити ҳифзшудаи 10 дархост барои сервери асосӣ
    usage = get_primary_usage()
    success_count = int(usage.get("success_count", 0))
    if success_count >= PRIMARY_MAX_REQUESTS:
        update_global_stats(failed_inc=1)
        await msg.reply_text(
            f"⛔ <b>Лимити муҳофизатии сервери асосӣ (<code>{PRIMARY_MAX_REQUESTS}</code> дархост) пур шуд!</b>
"
            f"Барои навсозии лимит ба админ {ADMIN_USERNAME} муроҷиат кунед.",
            parse_mode="HTML",
            reply_markup=get_vip_inline_keyboard(),
        )
        return

    wait_msg = await msg.reply_text(
        f"⏳ Дархост ба сервери асосӣ (<code>firstsmmpanel.shop</code>) барои UID <code>{uid}</code> фиристода шуд...",
        parse_mode="HTML",
    )

    try:
        api_resp = await call_primary_like_api(uid, server_name)
    except Exception as exc:
        update_global_stats(failed_inc=1)
        usage["total_calls"] = int(usage.get("total_calls", 0)) + 1
        usage["failed_calls"] = int(usage.get("failed_calls", 0)) + 1
        save_primary_usage(usage)
        await wait_msg.edit_text(
            f"❌ <b>Хатогӣ ҳангоми пайвастшавӣ ба сервер:</b>
<code>{exc}</code>",
            parse_mode="HTML",
        )
        return

    usage["total_calls"] = int(usage.get("total_calls", 0)) + 1
    likes_added = extract_likes_added(api_resp)
    api_remaining = api_resp.get("remaining_limit", "N/A")
    nickname = str(api_resp.get("PlayerNickname") or "Player")
    likes_before = api_resp.get("LikesbeforeCommand", "N/A")
    likes_after = api_resp.get("LikesafterCommand", "N/A")
    api_message = str(api_resp.get("message") or "Дархост иҷро нашуд.")

    if likes_added > 0:
        success_count += 1
        usage["success_count"] = success_count
        save_primary_usage(usage)
        set_uid_cooldown(uid, COOLDOWN_SECONDS)
        update_global_stats(success_inc=1)

        try:
            await wait_msg.delete()
        except Exception:
            pass

        card_buf = build_like_card_image(
            nickname=nickname,
            uid=uid,
            server_name=server_name,
            likes_before=likes_before,
            likes_after=likes_after,
            likes_added=likes_added,
            remaining_limit=api_remaining,
        )
        caption = (
            "✅ <b>Лайкҳо бомуваффақият ирсол шуданд!</b>

"
            f"🎮 <b>Бозингар:</b> <code>{nickname}</code>
"
            f"🆔 <b>UID:</b> <code>{uid}</code> ({server_name.upper()})
"
            f"❤️ <b>Лайки задашуда:</b> <code>+{likes_added}</code>
"
            f"📊 <b>Лайкҳо:</b> <code>{likes_before}</code> → <code>{likes_after}</code>
"
            f"🔢 <b>Лимити боти мо:</b> <code>{success_count}/{PRIMARY_MAX_REQUESTS}</code>"
        )
        await msg.reply_photo(photo=card_buf, caption=caption, parse_mode="HTML")
        await notify_admins_usage(
            context=context,
            uid=uid,
            server_name=server_name,
            status_text="Муваффақ ✅",
            likes_added=likes_added,
            usage_data=usage,
            api_remaining=api_remaining,
        )
    else:
        usage["failed_calls"] = int(usage.get("failed_calls", 0)) + 1
        save_primary_usage(usage)
        update_global_stats(failed_inc=1)

        # Агар сервер хабар диҳад, ки имрӯз аллакай гирифтааст, дар кэши худ низ 24 соат сабт мекунем
        if "already claimed" in api_message.lower():
            set_uid_cooldown(uid, COOLDOWN_SECONDS)

        await wait_msg.edit_text(
            "⚠️ <b>Лайк зада нашуд!</b>

"
            f"🎮 <b>Бозингар:</b> <code>{nickname}</code>
"
            f"🆔 <b>UID:</b> <code>{uid}</code> ({server_name.upper()})
"
            f"ℹ️ <b>Сабаб:</b> <code>{api_message}</code>
"
            f"📉 <b>Лимити боқимондаи API:</b> <code>{api_remaining}</code>",
            parse_mode="HTML",
            reply_markup=get_vip_inline_keyboard(),
        )
        await notify_admins_usage(
            context=context,
            uid=uid,
            server_name=server_name,
            status_text=f"Нашуд ({api_message})",
            likes_added=0,
            usage_data=usage,
            api_remaining=api_remaining,
        )


async def handle_text_or_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg or not msg.text:
        return
    txt = msg.text.strip()
    if txt == "👤 Админ / Хариди VIP":
        await msg.reply_text(
            f"💎 Барои хариди 200+ VIP LIKE ё гирифтани кӯмак ба {ADMIN_USERNAME} муроҷиат кунед.",
            reply_markup=get_vip_inline_keyboard(),
        )
    elif txt.lower().startswith("/like"):
        await cmd_like(update, context)


# =====================================================================
# FASTAPI + TELEGRAM WEBHOOK (БАРОИ VERCEL)
# =====================================================================
app = FastAPI(title="Parnetka Free Fire Like Bot", docs_url=None, redoc_url=None)

ptb_app: Optional[Application] = None
_ptb_initialized = False


async def get_initialized_ptb_app() -> Application:
    global ptb_app, _ptb_initialized
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN дар Environment Variables насб нашудааст.")

    if ptb_app is None:
        ptb_app = Application.builder().token(BOT_TOKEN).updater(None).build()
        ptb_app.add_handler(CommandHandler("start", cmd_start))
        ptb_app.add_handler(CommandHandler("stats", cmd_stats))
        ptb_app.add_handler(CommandHandler("reset_limit", cmd_reset_limit))
        ptb_app.add_handler(CommandHandler("like", cmd_like))
        ptb_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_or_buttons))

    if not _ptb_initialized:
        await ptb_app.initialize()
        _ptb_initialized = True

    return ptb_app


@app.get("/")
@app.get("/api/webhook")
async def webhook_health_check():
    return JSONResponse(
        content={
            "status": "Bot is alive!",
            "primary_server": PRIMARY_API_URL,
            "primary_max_requests": PRIMARY_MAX_REQUESTS,
            "default_server_name": DEFAULT_SERVER_NAME,
        }
    )


@app.post("/")
@app.post("/api/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
):
    if WEBHOOK_SECRET and x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Invalid webhook secret token")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    application = await get_initialized_ptb_app()
    update = Update.de_json(payload, application.bot)
    if update:
        await application.process_update(update)

    return JSONResponse(content={"ok": True})


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("parnetka_like_bot:app", host="0.0.0.0", port=port, reload=False
