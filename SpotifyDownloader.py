import asyncio
import json
import logging
import os
import re
import shutil
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise SystemExit("متغیر محیطی BOT_TOKEN تنظیم نشده است.")

# شناسه عددی تلگرام ادمین‌ها با کاما جدا می‌شود: ADMIN_IDS="123456,789012"
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x
}

# مسیر پوشه داده‌ها؛ روی Railway باید به مسیر Volume اشاره کند (مثلاً /data)
DATA_DIR = os.environ.get("DATA_DIR", ".")
DOWNLOAD_DIR = os.path.join(DATA_DIR, "downloads")
STORE_FILE = os.path.join(DATA_DIR, "store.json")
MAX_TELEGRAM_FILE_SIZE = 50 * 1024 * 1024  # محدودیت ارسال فایل توسط ربات تلگرام
DOWNLOAD_TIMEOUT = 30 * 60                 # برای پلی‌لیست‌های بزرگ
MAX_PARALLEL_DOWNLOADS = 2
DEFAULT_MAX_TRACKS = 30                    # مقدار اولیه؛ ادمین می‌تواند از پنل تغییرش دهد

SPOTIFY_URL_RE = re.compile(r"https?://open\.spotify\.com/\S+")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

PROMPTS = {
    "broadcast": "متن پیام همگانی را بفرستید:",
    "ban": "شناسه عددی کاربری که باید مسدود شود را بفرستید:",
    "unban": "شناسه عددی کاربری که باید آزاد شود را بفرستید:",
    "limit": "حد جدید تعداد آهنگ در هر درخواست (عددی بین ۱ تا ۱۰۰) را بفرستید:",
}
BANNED_TEXT = "🚫 دسترسی شما به این ربات مسدود شده است."
BACK_TEXT = "🛠 پنل ادمین"


class Store:
    """ذخیره‌سازی ساده در فایل JSON برای کاربران، مسدودی‌ها، آمار و تنظیمات."""

    def __init__(self, path):
        self.path = path
        self.data = {
            "users": [],
            "banned": [],
            "total_downloads": 0,
            "total_tracks": 0,
            "max_tracks": DEFAULT_MAX_TRACKS,
        }
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                self.data.update(json.load(f))

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def add_user(self, user_id):
        if user_id not in self.data["users"]:
            self.data["users"].append(user_id)
            self.save()

    def is_banned(self, user_id):
        return user_id in self.data["banned"]

    def set_banned(self, user_id, banned):
        if banned and user_id not in self.data["banned"]:
            self.data["banned"].append(user_id)
        elif not banned and user_id in self.data["banned"]:
            self.data["banned"].remove(user_id)
        self.save()

    def record_download(self, tracks):
        self.data["total_downloads"] += 1
        self.data["total_tracks"] += tracks
        self.save()

    @property
    def max_tracks(self):
        return self.data["max_tracks"]

    def set_max_tracks(self, n):
        self.data["max_tracks"] = n
        self.save()


def get_store(context: ContextTypes.DEFAULT_TYPE) -> Store:
    return context.bot_data["store"]


def is_admin(user_id):
    return user_id in ADMIN_IDS


def admin_menu_markup():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 آمار", callback_data="adm:stats")],
        [InlineKeyboardButton("📢 پیام همگانی", callback_data="adm:broadcast")],
        [
            InlineKeyboardButton("🚫 مسدود کردن کاربر", callback_data="adm:ban"),
            InlineKeyboardButton("✅ آزاد کردن کاربر", callback_data="adm:unban"),
        ],
        [InlineKeyboardButton("🔢 تغییر حد آهنگ", callback_data="adm:limit")],
        [InlineKeyboardButton("🗑 پاک‌سازی پوشه‌های قدیمی", callback_data="adm:cleanup")],
    ])


def back_markup():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔙 بازگشت", callback_data="adm:back")]
    ])


def stats_text(context: ContextTypes.DEFAULT_TYPE):
    store = get_store(context)
    return (
        "📊 آمار ربات\n"
        f"👥 کاربران: {len(store.data['users'])}\n"
        f"🚫 مسدود: {len(store.data['banned'])}\n"
        f"⬇️ درخواست‌های موفق: {store.data['total_downloads']}\n"
        f"🎵 کل فایل‌های ارسال‌شده: {store.data['total_tracks']}\n"
        f"⏳ دانلود فعال: {len(context.bot_data['active_jobs'])}\n"
        f"🔢 حد آهنگ در هر درخواست: {store.max_tracks}"
    )


def cleanup_orphans(context: ContextTypes.DEFAULT_TYPE):
    """پوشه‌هایی را حذف می‌کند که مربوط به دانلودهای فعال نیستند."""
    active = context.bot_data["active_jobs"]
    removed = 0
    for name in os.listdir(DOWNLOAD_DIR):
        path = os.path.join(DOWNLOAD_DIR, name)
        if name in active or not os.path.isdir(path):
            continue
        shutil.rmtree(path, ignore_errors=True)
        removed += 1
    return removed


async def safe_edit(query, text, markup=None):
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except TelegramError as e:
        log.info("edit_message_text skipped: %s", e)


async def broadcast(context: ContextTypes.DEFAULT_TYPE, text):
    if not text:
        return "❌ پیام خالی است."
    store = get_store(context)
    sent = failed = 0
    for uid in list(store.data["users"]):
        if store.is_banned(uid):
            continue
        try:
            await context.bot.send_message(chat_id=uid, text=text)
            sent += 1
        except TelegramError:
            failed += 1
        await asyncio.sleep(0.05)  # جلوگیری از رسیدن به محدودیت نرخ تلگرام
    return f"📢 ارسال شد: {sent}\n❌ ناموفق: {failed}"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    store = get_store(context)
    store.add_user(user_id)
    if store.is_banned(user_id):
        await update.message.reply_text(BANNED_TEXT)
        return
    await update.message.reply_text(
        "سلام! لینک آهنگ، آلبوم یا پلی‌لیست اسپاتیفای را برای من بفرستید تا دانلود کنم."
    )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_admin(user_id):
        return  # برای کاربران عادی هیچ پاسخی نمی‌دهد
    context.bot_data["awaiting"].pop(user_id, None)
    await update.message.reply_text(BACK_TEXT, reply_markup=admin_menu_markup())


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    admin_id = query.from_user.id
    if not is_admin(admin_id):
        await query.answer("دسترسی ندارید.", show_alert=True)
        return
    await query.answer()

    action = query.data.split(":", 1)[1]
    awaiting = context.bot_data["awaiting"]

    if action == "back":
        awaiting.pop(admin_id, None)
        await safe_edit(query, BACK_TEXT, admin_menu_markup())
    elif action == "stats":
        await safe_edit(query, stats_text(context), back_markup())
    elif action == "cleanup":
        removed = cleanup_orphans(context)
        await safe_edit(query, f"🗑 {removed} پوشه قدیمی حذف شد.", back_markup())
    elif action in PROMPTS:
        awaiting[admin_id] = action
        await safe_edit(query, PROMPTS[action], back_markup())


async def admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    admin_id = update.effective_user.id
    awaiting = context.bot_data["awaiting"]
    if not is_admin(admin_id) or admin_id not in awaiting:
        return  # اجازه می‌دهد پیام به هندلر دانلود برسد

    action = awaiting.pop(admin_id)
    store = get_store(context)
    text = (update.message.text or "").strip()

    if action == "broadcast":
        reply = await broadcast(context, text)
    elif action in ("ban", "unban"):
        if not text.isdigit():
            reply = "❌ شناسه نامعتبر است."
        else:
            target = int(text)
            if target in ADMIN_IDS:
                reply = "❌ ادمین را نمی‌توان مسدود کرد."
            else:
                store.set_banned(target, banned=(action == "ban"))
                state = "مسدود" if action == "ban" else "آزاد"
                reply = f"✅ کاربر {target} {state} شد."
    elif action == "limit":
        if text.isdigit() and 1 <= int(text) <= 100:
            store.set_max_tracks(int(text))
            reply = f"✅ حد جدید: {text} آهنگ در هر درخواست."
        else:
            reply = "❌ عدد باید بین ۱ تا ۱۰۰ باشد."
    else:
        reply = "❌ عملیات نامشخص."

    await update.message.reply_text(reply, reply_markup=admin_menu_markup())
    raise ApplicationHandlerStop  # پیام ادمین دیگر به هندلر دانلود نمی‌رسد


async def run_spotdl(url: str, output_dir: str):
    proc = await asyncio.create_subprocess_exec(
        "spotdl", url, "--output", output_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=DOWNLOAD_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")


async def download_spotify(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    store = get_store(context)
    store.add_user(user_id)
    if store.is_banned(user_id):
        await update.message.reply_text(BANNED_TEXT)
        return

    match = SPOTIFY_URL_RE.search(update.message.text or "")
    if not match:
        await update.message.reply_text("لطفاً یک لینک معتبر از اسپاتیفای ارسال کنید.")
        return

    active_users = context.bot_data["active_users"]
    if user_id in active_users:
        await update.message.reply_text("یک دانلود دیگر از شما در حال انجام است. لطفاً صبر کنید.")
        return

    url = match.group(0)
    job_name = uuid.uuid4().hex
    job_dir = os.path.join(DOWNLOAD_DIR, job_name)
    os.makedirs(job_dir)
    active_users.add(user_id)
    context.bot_data["active_jobs"].add(job_name)
    status = await update.message.reply_text("⏳ در حال دانلود... لطفاً صبر کنید.")

    try:
        async with context.bot_data["slots"]:
            returncode, out, err = await run_spotdl(url, job_dir)

        files = sorted(
            os.path.join(job_dir, name)
            for name in os.listdir(job_dir)
            if os.path.isfile(os.path.join(job_dir, name))
        )

        if returncode != 0 or not files:
            details = (err or out).strip()[-500:] or "خروجی خالی"
            await status.edit_text(f"❌ خطا در دانلود:\n{details}")
            return

        total = len(files)
        limit = store.max_tracks
        if total > limit:
            files = files[:limit]
            await update.message.reply_text(
                f"⚠️ {total} فایل دانلود شد ولی فقط {limit} فایل اول ارسال می‌شود."
            )

        await status.edit_text(f"✅ {len(files)} فایل دانلود شد. در حال ارسال...")

        sent = 0
        for path in files:
            name = os.path.basename(path)
            if os.path.getsize(path) > MAX_TELEGRAM_FILE_SIZE:
                await update.message.reply_text(f"⚠️ فایل «{name}» از حد مجاز تلگرام بزرگ‌تر است.")
                continue
            with open(path, "rb") as f:
                await update.message.reply_audio(audio=f, filename=name, write_timeout=120)
            sent += 1

        if sent:
            store.record_download(sent)

    except asyncio.TimeoutError:
        await status.edit_text("⌛ دانلود زمان زیادی برد و متوقف شد.")
    except FileNotFoundError:
        await status.edit_text("⚠️ ابزار spotdl روی سرور نصب نیست.")
    except Exception:
        log.exception("Download failed for url=%s", url)
        await status.edit_text("⚠️ یک خطای غیرمنتظره رخ داد.")
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)
        active_users.discard(user_id)
        context.bot_data["active_jobs"].discard(job_name)


async def post_init(app: Application):
    # ساخت Semaphore و سایر ساختارهای asyncio داخل event loop انجام می‌شود
    app.bot_data["slots"] = asyncio.Semaphore(MAX_PARALLEL_DOWNLOADS)
    app.bot_data["active_users"] = set()
    app.bot_data["active_jobs"] = set()
    app.bot_data["awaiting"] = {}


def main():
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS تنظیم نشده است؛ پنل ادمین در دسترس نخواهد بود.")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)  # بدون این، پیام‌ها یکی‌یکی پردازش می‌شوند و ربات قفل می‌شود
        .post_init(post_init)
        .build()
    )
    app.bot_data["store"] = Store(STORE_FILE)

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^adm:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, admin_input), group=-1)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, download_spotify))
    app.run_polling()


if __name__ == "__main__":
    main()
