import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock
from types import SimpleNamespace
import os
import tempfile
import time
import unittest
from pathlib import Path

import httpx
from telegram import Update
from telegram.error import NetworkError
from telegram.request import BaseRequest

from auto_news import AutoNews, Item, gemini_summary, parse_feed
from bot import ROOT, BotUI, build_application, channel_id_from_env
from channel_videos import Video
from store import Store, load_lessons

BOT = {"id": 123456, "is_bot": True, "first_name": "Test", "username": "test_pidea_bot"}
ADMIN = 135
STUDENT = 246


class FakeTelegram(BaseRequest):
    def __init__(self):
        self.calls = []

    @property
    def read_timeout(self):
        return None

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        op = url.rsplit("/", 1)[-1]
        data = request_data.parameters if request_data else {}
        self.calls.append((op, data))
        if op == "getMe":
            result = BOT
        elif op == "sendMessage":
            result = {"message_id": 9, "date": 1780000000, "chat": {"id": data["chat_id"], "type": "private"},
                      "from": BOT, "text": data["text"]}
        elif op in {"editMessageText", "answerCallbackQuery", "setMyCommands"}:
            result = True
        else:
            raise AssertionError(op)
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def last(self, name):
        return next(data for op, data in reversed(self.calls) if op == name)


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(":memory:")
        self.ui = BotUI(self.store, load_lessons(ROOT / "lessons.json"), ADMIN)
        self.req = FakeTelegram()
        self.app = build_application("123456:fake-local-token", self.ui, request=self.req)
        await self.app.initialize()
        await self.ui.on_init(self.app)
        self.seq = 0
        self.errors = []
        self.app.remove_error_handler(self.ui.error)

        async def capture(update, context):
            self.errors.append(context.error)

        self.app.add_error_handler(capture)

    async def asyncTearDown(self):
        await self.ui.on_stop(self.app)
        await self.app.shutdown()
        self.store.close()
        self.assertEqual(self.errors, [])

    async def update(self, text=None, data=None, uid=STUDENT, chat_type="private", edited=False):
        self.seq += 1
        user = {"id": uid, "is_bot": False, "first_name": "Student"}
        chat = {"id": uid if chat_type == "private" else -100123, "type": chat_type}
        message = {"chat": chat, "date": 1780000000, "message_id": self.seq}
        if text is not None:
            payload = {("edited_message" if edited else "message"): {**message, "from": user, "text": text,
                        "entities": [{"offset": 0, "length": len(text.split()[0]), "type": "bot_command"}]}}
        else:
            payload = {"callback_query": {"id": str(self.seq), "from": user, "chat_instance": "test",
                                          "message": {**message, "from": BOT, "text": "test"}, "data": data}}
        await self.app.process_update(Update.de_json({"update_id": self.seq, **payload}, self.app.bot))

    def button(self, row=0, col=0, op="editMessageText"):
        return self.req.last(op)["reply_markup"]["inline_keyboard"][row][col]["callback_data"]

    async def test_lessons_opt_in_and_delete(self):
        await self.update(text="/start")
        self.assertIn("بيديا", self.req.last("sendMessage")["text"])
        self.assertFalse(self.store.subscribed(STUDENT))
        await self.update(data=self.button(1, op="sendMessage"))
        self.assertTrue(self.store.subscribed(STUDENT))
        await self.update(text="/lessons")
        await self.update(data=self.button(op="sendMessage"))
        self.assertIn("خطوة 1", self.req.last("editMessageText")["text"])
        await self.update(data=self.button())
        self.assertIn("خطوة 2", self.req.last("editMessageText")["text"])
        await self.update(data=self.button())
        first = self.button(col=0, row=1)
        await self.update(data=first)
        self.assertIn("إجابة صحيحة", self.req.last("editMessageText")["text"])
        await self.update(data=first)
        self.assertTrue(self.req.last("answerCallbackQuery")["show_alert"])
        await self.update(data=self.button())
        self.assertIn("نتيجتك: 1 من 2", self.req.last("editMessageText")["text"])
        await self.update(text="/stop")
        self.assertFalse(self.store.subscribed(STUDENT))
        await self.update(text="/progress")
        self.assertIn("1/2", self.req.last("sendMessage")["text"])
        await self.update(text="/delete_my_data")
        await self.update(data=self.button(op="sendMessage"))
        await self.update(text="/progress")
        self.assertNotIn("1/2", self.req.last("sendMessage")["text"])

    async def test_video_directory_private_and_keeps_lessons(self):
        directory = self.ui.video_directory
        directory.fetch = AsyncMock(return_value=(Video("abcDEFGh123", "درس تجريبي", datetime.now(timezone.utc)),))
        before = len(self.req.calls)
        await self.update(text="/videos", chat_type="group")
        self.assertEqual(len(self.req.calls), before)
        await self.update(text="/videos")
        msg = self.req.last("sendMessage")
        self.assertIn("درس تجريبي", msg["text"])
        self.assertEqual(msg["reply_markup"]["inline_keyboard"][0][0]["url"], "https://www.youtube.com/watch?v=abcDEFGh123")
        await self.update(text="/lessons")
        menu = self.req.last("sendMessage")["reply_markup"]["inline_keyboard"]
        self.assertEqual(sum(row[0].get("callback_data", "").startswith("open:") for row in menu), 2)
        await self.update(data="videos")
        self.assertIn("درس تجريبي", self.req.last("editMessageText")["text"])
        self.assertEqual(directory.fetch.await_count, 1)
        self.assertFalse(self.store.subscribed(STUDENT))

    async def test_channel_posts_only_to_verified_destination(self):
        dest = channel_id_from_env('-1001234567890')
        self.assertIsNone(channel_id_from_env(''))
        for invalid in ('@username', '12345', '-1000000000000', '-9900000000000000'):
            with self.assertRaises(ValueError):
                channel_id_from_env(invalid)
        self.ui.news_channel_id = dest
        self.ui.broadcast = AsyncMock()
        chat = SimpleNamespace(id=dest, type='channel')
        member = SimpleNamespace(status='administrator', can_post_messages=True)
        bot = SimpleNamespace(id=123456, get_chat=AsyncMock(return_value=chat),
                              get_chat_member=AsyncMock(return_value=member), send_message=AsyncMock())
        await self.ui.deliver_scheduled(bot, 'معلومة عربية')
        self.assertEqual(bot.send_message.await_args.args, (dest, 'معلومة عربية'))
        bot.get_chat_member.assert_awaited_once_with(dest, bot.id)
        self.ui.broadcast.assert_awaited_once_with(bot, 'معلومة عربية')
        bot.send_message.reset_mock()
        chat.type = 'supergroup'
        await self.ui.deliver_scheduled(bot, 'لا ترسل لمجموعة')
        bot.send_message.assert_not_awaited()
        chat.type = 'channel'
        member.can_post_messages = False
        await self.ui.deliver_scheduled(bot, 'لا إذن للنشر')
        bot.send_message.assert_not_awaited()
        member.can_post_messages = True
        bot.send_message.side_effect = NetworkError('unknown outcome')
        await self.ui.deliver_scheduled(bot, 'لا تعِد الإرسال')
        bot.send_message.assert_awaited_once()
        self.assertEqual(self.ui.broadcast.await_count, 4)

    async def test_admin_preview_and_broadcast(self):
        await self.update(text="/subscribe")
        await self.update(text="/postnews ممنوع")
        self.assertIn("للمشرف فقط", self.req.last("sendMessage")["text"])
        await self.update(text="/postnews من مجموعة", uid=ADMIN, chat_type="group")
        await self.update(text="/postnews أمر معدّل", uid=ADMIN, edited=True)
        self.assertIsNone(self.ui.draft)
        await self.update(text="/postnews خبر التجربة", uid=ADMIN)
        button = self.button(op="sendMessage")
        self.assertEqual(self.store.recent_news(), [])
        await self.update(data=button)
        self.assertEqual(self.store.recent_news(), [])
        await self.update(data=button, uid=ADMIN)
        await self.ui.manual_job
        self.assertEqual(self.store.recent_news()[0]["body"], "خبر التجربة")
        self.assertEqual(sum(op == "sendMessage" and d["chat_id"] == STUDENT and d["text"] == "خبر التجربة"
                             for op, d in self.req.calls), 1)
        await self.update(data=button, uid=ADMIN)
        self.assertEqual(len(self.store.recent_news()), 1)
        await self.update(text="/news")
        self.assertIn("خبر التجربة", self.req.last("sendMessage")["text"])
        await self.update(data=self.button(op="sendMessage"))
        self.assertIn("خبر التجربة", self.req.last("editMessageText")["text"])


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_rotation_persistence_no_duplicate_fallback(self):
        calls = []
        def api(request):
            category = request.url.path[1:]
            calls.append(category)
            titles = dict(trend='باحثون يدرسون استخدام النماذج في البرمجة', tool='إصدار أداة جديدة لكتابة الاختبارات', feature='إضافة ميزة جديدة لتوثيق الشفرة')
            xml = f'<rss><channel><item><title>{titles[category]}</title><description>يتيح الإصدار للمطورين اختبار الشفرة على أنظمة تشغيل متعددة قبل نشرها.</description><link>https://example.com/{category}?utm_source=feed</link></item></channel></rss>'
            return httpx.Response(200, text=xml)

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "db.sqlite3")
            store = Store(path)
            feeds = tuple((f"https://feed.example/{c}",) for c in ("trend", "tool", "feature"))
            auto = AutoNews(store, feeds, 3600, arabic_feeds=((), (), ()))
            async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
                self.assertIsNone(await auto.tick(client, 0))
                self.assertIsNone(await auto.tick(client, 3599))
                self.assertEqual(calls, [])
                self.assertIn("معلومة للمبرمجين | ترند تقني", await auto.tick(client, 3600))
                store.close()
                store = Store(path)
                auto = AutoNews(store, feeds, 3600, arabic_feeds=((), (), ()))
                self.assertIsNone(await auto.tick(client, 3601))
                self.assertIn("معلومة للمبرمجين | أداة للمبرمجين", await auto.tick(client, 7200))
                self.assertIn("معلومة للمبرمجين | ميزة جديدة", await auto.tick(client, 10800))
                self.assertIsNone(await auto.tick(client, 14400))
            self.assertEqual(calls, ["trend", "tool", "feature", "trend", "tool", "feature"])
            self.assertEqual(len(store.recent_news()), 3)
            store.close()

    async def test_english_skipped_in_favor_of_attributed_arabic(self):
        def api(request):
            date = 'Thu, 24 Dec 2026 08:00:00 +0000'
            if request.url.path == '/arabic':
                title = 'إصدار نموذج للبرمجة يدعم تشغيل الاختبارات'
                first = 'أعلنت الشركة أن النموذج متاح الآن للمطورين ضمن نسخة تجريبية.'
                summary = first + ' تفاصيل الأسعار وإتاحة النموذج للمستخدمين…'
            else:
                title, summary = 'Model for code', 'Released. English only.'
            xml = f'<rss><channel><item><title>{title}</title><description>{summary}</description><link>https://example.com{request.url.path}</link><pubDate>{date}</pubDate></item></channel></rss>'
            return httpx.Response(200, text=xml)
        now = int(datetime(2026,12,24,9,tzinfo=timezone.utc).timestamp())
        async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
            store = Store(":memory:")
            feeds = (("https://example.com/english",), (), ())
            auto = AutoNews(store, feeds, 3600, arabic_feeds=(("https://example.com/arabic",), (), ()))
            self.assertIsNone(await auto.tick(client, now - 3600))
            out = await auto.tick(client, now)
            self.assertIn('متاح الآن للمطورين ضمن نسخة تجريبية.', out)
            self.assertIn('المصدر: https://example.com/arabic', out)
            self.assertNotIn('تفاصيل الأسعار', out)
            self.assertNotIn('Model for code', out)
            self.assertIsNone(await auto.tick(client, now+3600))
            store.close()

    async def test_gemini_success_and_fallback(self):
        def success(request):
            self.assertEqual(request.headers["x-goog-api-key"], "fake-key")
            self.assertNotIn("fake-key", str(request.url))
            return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"text": "تساعد هذه الأداة المبتدئين على فهم الأمثلة البرمجية القصيرة."}]}}]})
        item = Item("Test", "https://example.com/item", "Example text", time.time())
        async with httpx.AsyncClient(transport=httpx.MockTransport(success)) as client:
            text = await gemini_summary(client, "fake-key", "gemini-3.5-flash-lite", "أداة", item)
            self.assertIn("المبتدئين", text)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(429))) as client:
            self.assertEqual(await gemini_summary(client, "fake-key", "gemini-3.5-flash-lite", "أداة", item), "")
            self.assertEqual(await gemini_summary(client, "", "gemini-3.5-flash-lite", "أداة", item), "")

    def test_atom_xml_and_ignore_non_https_link(self):
        source = b'''<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Atom title</title><link href="https://example.com/a"/>
        <summary>&lt;p&gt;A &amp; B&lt;/p&gt;</summary><updated>2026-12-20T10:00:00Z</updated></entry>
        <entry><title>Ignore</title><link href="ftp://example.com/a"/></entry></feed>'''
        [item] = parse_feed(source)
        self.assertEqual(item.title, "Atom title")
        self.assertEqual(item.summary, "A & B")
        self.assertIsNotNone(item.timestamp)


if __name__ == "__main__":
    unittest.main()
