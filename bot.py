"""Arabic educational Telegram bot for PIDEA Academy and Modern Programming."""

import asyncio
import logging
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv
from telegram import BotCommand, BotCommandScopeAllPrivateChats, InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard, LinkPreviewOptions, Update
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, filters

from auto_news import AutoNews, FEED_VARS, https_url
from channel_videos import CHANNEL_URL, VideoDirectory
from store import Store, load_lessons

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger(__name__)
BRAND = "أكاديمية بيديا (PIDEA) × البرمجة الحديثة"
PREVIEWS_OFF = LinkPreviewOptions(is_disabled=True)


def markup(*rows):
    return Keyboard(rows)


def channel_id_from_env(raw):
    if not raw:
        return None
    if not re.fullmatch(r"-[0-9]{13,16}", raw):
        raise ValueError("PIDEA_NEWS_CHANNEL_ID must be a verified numeric Telegram channel ID")
    chat_id = int(raw)
    if not -(2**52) < chat_id < -1_000_000_000_000:
        raise ValueError("PIDEA_NEWS_CHANNEL_ID must be a verified numeric Telegram channel ID")
    return chat_id


class BotUI:
    def __init__(self, store, lessons, admin_id=None, auto=None, news_channel_id=None):
        self.store = store
        self.lessons = lessons
        self.admin_id = admin_id
        self.auto = auto
        self.news_channel_id = news_channel_id
        self.video_directory = VideoDirectory()
        self.worker = None
        self.manual_job = None
        self.broadcast_lock = asyncio.Lock()
        self.draft = None
        self.delete_drafts = {}

    def home_buttons(self, user_id):
        rows = [[Button("📚 الدروس", callback_data="lessons"), Button("📰 آخر الأخبار", callback_data="news")]]
        if not self.store.subscribed(user_id):
            rows.append([Button("🔔 اشترك في إشعارات الأخبار", callback_data="sub")])
        rows.append([Button("▶️ فيديوهات البرمجة الحديثة", callback_data="videos")])
        return Keyboard(rows)

    async def start(self, update, context):
        await update.effective_message.reply_text(
            f"أهلاً بك في {BRAND}!\n\n"
            "تعلّم البرمجة خطوة بخطوة، وأجب عن أسئلة قصيرة واحصل على نتيجتك. "
            "يمكنك قراءة الأخبار في أي وقت. اضغط اشتراك إذا أردت وصولها إلى هذه المحادثة "
            "(حتى خبر واحد كل ساعة آلياً عند تفعيل النشر، بالإضافة إلى الأخبار اليدوية). "
            "لإيقاف الإشعارات: /stop. لإزالة بياناتك من البوت: /delete_my_data.",
            reply_markup=self.home_buttons(update.effective_user.id),
        )
        LOG.info("Telegram welcome sent successfully.")

    async def whoami(self, update, context):
        await update.effective_message.reply_text(f"رقم حسابك على تيليجرام:\n{update.effective_user.id}")

    async def subscribe(self, update, context):
        self.store.subscribe(update.effective_user.id)
        await update.effective_message.reply_text("تم اشتراكك في إشعارات الأخبار. لإيقافها في أي وقت: /stop.")

    async def stop(self, update, context):
        self.store.unsubscribe(update.effective_user.id)
        await update.effective_message.reply_text("تم إيقاف إشعارات الأخبار. تقدّمك في الدروس محفوظ. لإعادة الاشتراك: /subscribe.")

    async def delete_prompt(self, update, context):
        now = time.monotonic()
        self.delete_drafts = {k: v for k, v in self.delete_drafts.items() if v[1] > now}
        nonce = secrets.token_hex(6)
        self.delete_drafts[update.effective_user.id] = (nonce, now + 300)
        await update.effective_message.reply_text(
            "حذف بياناتك يزيل تقدّم الدروس ويلغي اشتراك الأخبار. لا يمكن التراجع عن الحذف. هل تريد المتابعة؟",
            reply_markup=markup([Button("احذف بياناتي", callback_data=f"erase:{nonce}"),
                                 Button("إلغاء", callback_data=f"keep:{nonce}")]),
        )

    def lessons_view(self, user_id):
        rows = []
        for key, lesson in self.lessons.items():
            state = self.store.progress(user_id, key, lesson["version"])
            label = "◻️" if not state else "✅" if state["phase"] == "done" else "▶️"
            rows.append([Button(f"{label} {lesson['title']}", callback_data=f"open:{key}")])
        rows.append([Button("▶️ فيديوهات البرمجة الحديثة", callback_data="videos")])
        rows.append([Button("القائمة الرئيسية", callback_data="home")])
        return "📚 اختر درساً جديداً أو تابع درساً سابقاً.\n\n▶️ قيد التعلّم   ✅ مكتمل", Keyboard(rows)

    async def lesson_menu(self, update, context):
        text, keyboard = self.lessons_view(update.effective_user.id)
        await update.effective_message.reply_text(text, reply_markup=keyboard)

    async def videos_view(self):
        videos, cached = await self.video_directory.get()
        lines = ["▶️ أحدث فيديوهات قناة البرمجة الحديثة"]
        rows = []
        if videos:
            if cached:
                lines.append("تعذّر التحديث الآن. هذه آخر قائمة محفوظة.")
            lines.append("")
            for number, video in enumerate(videos, 1):
                lines.append(f"{number}. {video.title}")
                rows.append([Button(f"▶️ مشاهدة الفيديو {number}", url=video.url)])
        else:
            lines.append("تعذّر تحميل قائمة الفيديوهات الآن. يمكنك فتح القناة مباشرة.")
        rows.append([Button("افتح القناة على يوتيوب", url=CHANNEL_URL)])
        rows.append([Button("القائمة الرئيسية", callback_data="home")])
        return "\n".join(lines), Keyboard(rows)

    async def videos(self, update, context):
        text, buttons = await self.videos_view()
        await update.effective_message.reply_text(text, reply_markup=buttons, link_preview_options=PREVIEWS_OFF)
        LOG.info("Telegram video directory reply sent.")

    async def progress(self, update, context):
        lines = ["تقدّمك في الدروس:", ""]
        for key, lesson in self.lessons.items():
            state = self.store.progress(update.effective_user.id, key, lesson["version"])
            status = "لم يبدأ" if not state else "قيد التعلّم"
            if state and state["phase"] == "done":
                status = f"{state['score']}/{len(lesson['quiz'])}"
            lines.append(f"• {lesson['title']}: {status}")
        await update.effective_message.reply_text("\n".join(lines))

    def news_view(self):
        items = self.store.recent_news()
        text = ["📰 آخر الأخبار", ""]
        rows = []
        for i, r in enumerate(items, 1):
            headline = r["body"].splitlines()[0]
            text.append(f"{i}. {headline[:120]}{'…' if len(headline) > 120 else ''}")
            rows.append([Button(f"اقرأ الخبر {i}", callback_data=f"story:{r['id']}")])
        if not items:
            text.append("لا توجد أخبار منشورة بعد.")
        rows.append([Button("القائمة الرئيسية", callback_data="home")])
        return "\n".join(text), Keyboard(rows)

    async def news(self, update, context):
        text, buttons = self.news_view()
        await update.effective_message.reply_text(text, reply_markup=buttons, link_preview_options=PREVIEWS_OFF)

    def lesson_view(self, key, lesson, state):
        nonce, pos = state["nonce"], state["pos"]
        title = lesson["title"]
        feedback = state["feedback"] + "\n\n" if state["feedback"] else ""
        steps, quiz = lesson["steps"], lesson["quiz"]
        if state["phase"] == "step":
            text = f"📚 {title}\nخطوة {pos+1} من {len(steps)}\n\n{steps[pos]}"
            label = "الخطوة التالية" if pos < len(steps) - 1 else "ابدأ الاختبار"
            rows = [[Button(label, callback_data=f"next:{key}:{nonce}")]]
        elif state["phase"] == "quiz":
            item = quiz[pos]
            text = f"🧩 {title}\nالسؤال {pos+1} من {len(quiz)}\n\n{feedback}{item['question']}"
            rows = [[Button(option, callback_data=f"answer:{key}:{nonce}:{i}")] for i, option in enumerate(item["options"])]
        else:
            text = f"{feedback}🏁 أتممت درس «{title}».\nنتيجتك: {state['score']} من {len(quiz)}."
            rows = [[Button("أعد الدرس", callback_data=f"again:{key}:{nonce}")]]
        rows.append([Button("كل الدروس", callback_data="lessons")])
        return text, Keyboard(rows)

    async def callback(self, update, context):
        q = update.callback_query
        if not q.message or q.message.chat.type != "private" or q.message.chat.id != q.from_user.id:
            await q.answer()
            return
        user_id = q.from_user.id
        data = q.data or ""
        if data == "home":
            await q.answer()
            await q.edit_message_text(BRAND, reply_markup=self.home_buttons(user_id))
            return
        if data == "lessons":
            await q.answer()
            text, buttons = self.lessons_view(user_id)
            await q.edit_message_text(text, reply_markup=buttons)
            return
        if data == "videos":
            await q.answer()
            text, buttons = await self.videos_view()
            await q.edit_message_text(text, reply_markup=buttons, link_preview_options=PREVIEWS_OFF)
            LOG.info("Telegram video directory reply sent.")
            return
        if data == "news" or data.startswith("story:"):
            await q.answer()
            if data == "news":
                text, buttons = self.news_view()
            else:
                value = data.split(":", 1)[1]
                story = self.store.news_item(int(value)) if re.fullmatch(r"[1-9][0-9]{0,17}", value) else None
                text = f"{story['published_at'][:10]}\n\n{story['body']}" if story else "هذا الخبر غير متاح."
                buttons = markup([Button("آخر الأخبار", callback_data="news")])
            await q.edit_message_text(text, reply_markup=buttons, link_preview_options=PREVIEWS_OFF)
            return
        if data == "sub":
            await q.answer()
            self.store.subscribe(user_id)
            await q.edit_message_text("تم اشتراكك في إشعارات الأخبار. لإيقافها: /stop.")
            return
        if data.startswith(("erase:", "keep:")):
            draft = self.delete_drafts.get(user_id)
            if not draft or draft[0] != data.split(":", 1)[1] or draft[1] < time.monotonic():
                await q.answer("انتهت صلاحية طلب الحذف. ابدأ من جديد إذا أردت.", show_alert=True)
                return
            del self.delete_drafts[user_id]
            await q.answer()
            if data.startswith("erase:"):
                self.store.delete_user(user_id)
                await q.edit_message_text("تم حذف تقدّمك وإيقاف اشتراك الأخبار.")
            else:
                await q.edit_message_text("أُلغي طلب الحذف.")
            return
        if data.startswith(("post:", "cancel:")):
            await self.news_confirm(q, data, context.application)
            return

        action, _, rest = data.partition(":")
        key, *args = rest.split(":")
        lesson = self.lessons.get(key)
        if not lesson:
            await q.answer("الدرس غير متاح. افتح /lessons من جديد.", show_alert=True)
            return
        version = lesson["version"]
        state = self.store.progress(user_id, key, version)
        if action == "open":
            if state is None:
                state = self.store.save_progress(user_id, key, version)
        elif not state or not args or state["nonce"] != args[0]:
            await q.answer("هذا الزر قديم. تابع من قائمة الدروس.", show_alert=True)
            return
        elif action == "next" and state["phase"] == "step":
            pos = state["pos"] + 1
            phase, pos = ("quiz", 0) if pos == len(lesson["steps"]) else ("step", pos)
            state = self.store.save_progress(user_id, key, version, phase, pos)
        elif action == "answer" and state["phase"] == "quiz" and len(args) == 2 and args[1] in "01234" and len(args[1]) == 1:
            item = lesson["quiz"][state["pos"]]
            chosen = int(args[1])
            if chosen >= len(item["options"]):
                await q.answer("الخيار غير متاح.", show_alert=True)
                return
            right = chosen == item["correct"]
            feedback = ("✅ إجابة صحيحة!" if right else f"❌ الإجابة الصحيحة: {item['options'][item['correct']]}") + f"\n{item['explanation']}"
            pos = state["pos"] + 1
            phase = "done" if pos == len(lesson["quiz"]) else "quiz"
            state = self.store.save_progress(user_id, key, version, phase, pos, state["score"] + int(right), feedback)
        elif action == "again" and state["phase"] == "done":
            state = self.store.save_progress(user_id, key, version)
        else:
            await q.answer("خيار غير متاح.")
            return
        await q.answer()
        text, buttons = self.lesson_view(key, lesson, state)
        await q.edit_message_text(text, reply_markup=buttons)

    async def post_news(self, update, context):
        msg = update.effective_message
        if update.effective_user.id != self.admin_id:
            await msg.reply_text("هذا الأمر متاح للمشرف فقط.")
            return
        body = msg.text.split(maxsplit=1)
        if len(body) != 2 or not body[1].strip():
            await msg.reply_text("الاستخدام: /postnews نص الخبر، ويمكن وضع رابط المصدر في سطر منفصل.")
            return
        body = body[1].strip()
        if len(body.encode("utf-16-le")) // 2 > 850:
            await msg.reply_text("اختصر الخبر إلى 850 حرفاً أو أقل. الرموز التعبيرية قد تُحسب كأكثر من حرف.")
            return
        nonce = secrets.token_hex(6)
        self.draft = (nonce, body, time.monotonic() + 900)
        await msg.reply_text(f"معاينة الخبر قبل نشره للمشتركين:\n\n{body}", link_preview_options=PREVIEWS_OFF,
                             reply_markup=markup([Button("انشر الخبر", callback_data=f"post:{nonce}"),
                                                  Button("إلغاء", callback_data=f"cancel:{nonce}")]))

    async def news_confirm(self, q, data, app):
        nonce = data.split(":", 1)[1]
        if q.from_user.id != self.admin_id or not self.draft or self.draft[0] != nonce or self.draft[2] < time.monotonic():
            await q.answer("المعاينة غير متاحة أو انتهت صلاحيتها.", show_alert=True)
            return
        if self.manual_job and not self.manual_job.done() and data.startswith("post:"):
            await q.answer("انتظر انتهاء إرسال الخبر السابق.", show_alert=True)
            return
        _, text, _ = self.draft
        self.draft = None
        if data.startswith("cancel:"):
            await q.answer()
            await q.edit_message_text("أُلغيت المعاينة ولم يُنشر الخبر.")
            return
        self.store.add_news(text)
        self.manual_job = asyncio.create_task(self.finish_manual(app.bot, text))
        await q.answer()
        await q.edit_message_text("أضيف الخبر إلى /news ويجري إرساله للمشتركين.")

    async def finish_manual(self, bot, text):
        try:
            sent, failed = await self.broadcast(bot, text)
            await bot.send_message(self.admin_id, f"انتهى الإرسال. أُرسل إلى {sent}، وتعذّر الإرسال إلى {failed}.")
        except Exception as exc:
            LOG.warning("Manual broadcast status unavailable (%s)", type(exc).__name__)

    async def broadcast(self, bot, text):
        sent = failed = 0
        async with self.broadcast_lock:
            for user_id in self.store.subscribers():
                if not self.store.subscribed(user_id):
                    continue
                for attempt in range(2):
                    try:
                        await bot.send_message(user_id, text, link_preview_options=PREVIEWS_OFF)
                        sent += 1
                        break
                    except RetryAfter as exc:
                        if attempt:
                            failed += 1
                            break
                        delay = exc.retry_after
                        seconds = delay.total_seconds() if hasattr(delay, "total_seconds") else delay
                        await asyncio.sleep(seconds + 0.5)
                        if not self.store.subscribed(user_id):
                            break
                    except Forbidden:
                        self.store.unsubscribe(user_id)
                        failed += 1
                        break
                    except TelegramError as exc:
                        LOG.warning("Broadcast delivery skipped (%s)", type(exc).__name__)
                        failed += 1
                        break
                await asyncio.sleep(0.085)
        LOG.info("Broadcast done: %s sent, %s skipped by Telegram", sent, failed)
        return sent, failed

    async def channel_ready(self, bot):
        if self.news_channel_id is None:
            return False
        try:
            chat = await bot.get_chat(self.news_channel_id)
            if chat.id != self.news_channel_id or chat.type != 'channel':
                LOG.warning("Configured news destination is not the verified channel.")
                return False
            membership = await bot.get_chat_member(self.news_channel_id, bot.id)
            if membership.status != 'administrator' or not getattr(membership, 'can_post_messages', False):
                LOG.warning("No permission to post in the configured news channel.")
                return False
            return True
        except TelegramError as exc:
            LOG.warning("Configured news channel check failed (%s).", type(exc).__name__)
            return False

    async def post_channel_news(self, bot, body):
        if not await self.channel_ready(bot):
            return
        try:
            await bot.send_message(self.news_channel_id, body, link_preview_options=PREVIEWS_OFF)
            LOG.info("Scheduled Arabic news posted to the configured channel.")
        except TelegramError as exc:
            # Do not retry after an ambiguous outcome and risk a duplicate post.
            LOG.warning("Scheduled news channel send not confirmed (%s).", type(exc).__name__)

    async def deliver_scheduled(self, bot, body):
        if self.news_channel_id is not None:
            await self.post_channel_news(bot, body)
        await self.broadcast(bot, body)

    async def auto_loop(self, bot):
        schedule_logged = False
        async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
            while True:
                try:
                    body = await self.auto.tick(client)
                    if not schedule_logged and (next_at := self.store.next_auto_at()):
                        LOG.info("Auto-news active every %s minutes; next eligible check at %s", self.auto.interval // 60,
                                 datetime.fromtimestamp(next_at, timezone.utc).isoformat())
                        schedule_logged = True
                    if body:
                        await self.deliver_scheduled(bot, body)
                except Exception as exc:
                    LOG.error("Auto-news check failed (%s)", type(exc).__name__)
                await asyncio.sleep(15)

    async def on_init(self, app):
        commands = [BotCommand(name, label) for name, label in (
            ("start", "القائمة الرئيسية"), ("lessons", "الدروس التفاعلية"), ("videos", "أحدث فيديوهات البرمجة الحديثة"), ("progress", "تقدّمك ونتائجك"),
            ("news", "آخر الأخبار"), ("subscribe", "اشترك في الأخبار"), ("stop", "أوقف إشعارات الأخبار"),
            ("delete_my_data", "حذف تقدّمك واشتراكك"), ("id", "عرض رقم حسابك"),
        )]
        await app.bot.set_my_commands(commands, scope=BotCommandScopeAllPrivateChats())
        LOG.info("Telegram connection ready; bot commands installed.")
        if self.auto:
            LOG.info("Arabic fact-based news format active.")
            if self.news_channel_id is not None and await self.channel_ready(app.bot):
                LOG.info("Scheduled news channel is verified and ready.")
            self.worker = asyncio.create_task(self.auto_loop(app.bot))

    async def on_stop(self, app):
        jobs = [job for job in (self.worker, self.manual_job) if job is not None]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    @staticmethod
    async def error(update, context):
        LOG.error("Telegram handler failed (%s)", type(context.error).__name__)


def build_application(token, ui, request=None):
    builder = (Application.builder().token(token).concurrent_updates(False)
               .post_init(ui.on_init).post_stop(ui.on_stop))
    if request is not None:
        builder = builder.request(request)
    app = builder.build()
    commands = {"start": ui.start, "id": ui.whoami, "subscribe": ui.subscribe, "stop": ui.stop,
                "delete_my_data": ui.delete_prompt, "lessons": ui.lesson_menu, "videos": ui.videos, "progress": ui.progress,
                "news": ui.news, "postnews": ui.post_news}
    for name, method in commands.items():
        app.add_handler(CommandHandler(name, method, filters=filters.ChatType.PRIVATE & ~filters.UpdateType.EDITED_MESSAGE))
    app.add_handler(CallbackQueryHandler(ui.callback))
    app.add_error_handler(ui.error)
    return app


def main():
    load_dotenv(ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # HTTP client logs may include the token-bearing Bot API URL. Do not emit them.
    for name in ("telegram", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("BOT_TOKEN is missing. Set it in .env; do not share it in chat.")
    admin = os.getenv("ADMIN_ID", "").strip()
    if admin and not re.fullmatch(r"[1-9][0-9]{0,17}", admin):
        raise SystemExit("ADMIN_ID must be the positive numeric ID returned by /id.")
    auto_flag = os.getenv("AUTO_NEWS", "false").strip().lower()
    if auto_flag not in {"true", "false"}:
        raise SystemExit("AUTO_NEWS must be true or false.")
    interval, feeds, model = 3600, [], ""
    if auto_flag == "true":
        mins = os.getenv("NEWS_INTERVAL_MINUTES", "60").strip()
        if not re.fullmatch(r"[0-9]{1,4}", mins) or not 5 <= int(mins) <= 1440:
            raise SystemExit("NEWS_INTERVAL_MINUTES must be 5 to 1440.")
        interval = int(mins) * 60
        feeds = [tuple(dict.fromkeys(x.strip() for x in os.getenv(var, "").split(",") if x.strip())) for var in FEED_VARS]
        if not any(feeds) or any(len(xs) > 5 or not all(https_url(x) for x in xs) for xs in feeds):
            raise SystemExit("Set at least one valid HTTPS feed; up to five per category.")
        model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
        if not re.fullmatch(r"[a-zA-Z0-9._-]{1,100}", model):
            raise SystemExit("GEMINI_MODEL must be a Gemini model ID, without a URL.")
    try:
        news_channel_id = channel_id_from_env(os.getenv('PIDEA_NEWS_CHANNEL_ID', '').strip())
        lessons = load_lessons(ROOT / "lessons.json")
    except ValueError as exc:
        raise SystemExit(f"Check bot configuration: {exc}") from None
    except OSError:
        raise SystemExit("Could not read lessons.json.") from None
    db = Path(os.getenv("DB_PATH", "bot.sqlite3"))
    store = Store(str(ROOT / db))
    try:
        auto = AutoNews(store, feeds, interval, os.getenv("GEMINI_API_KEY", "").strip(), model) if feeds else None
        ui = BotUI(store, lessons, int(admin) if admin else None, auto, news_channel_id)
        app = build_application(token, ui)
        LOG.info("Starting PIDEA bot; auto-news: %s; admin configured: %s", bool(auto), bool(admin))
        app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY], drop_pending_updates=False)
    except Exception as exc:
        raise SystemExit(f"Bot stopped ({type(exc).__name__}). Verify the Telegram token and configuration locally.") from None
    finally:
        store.close()


if __name__ == "__main__":
    main()
