"""Lesson validation and local SQLite storage."""

import hashlib
import json
import re
import secrets
import sqlite3
from pathlib import Path


def _text(value, maxlen):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= maxlen


def load_lessons(path):
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, list) or not 1 <= len(doc) <= 30:
        raise ValueError("lessons.json: expected 1 to 30 lessons")
    result = {}
    for n, lesson in enumerate(doc, 1):
        error = f"lessons.json: invalid lesson #{n}"
        if not isinstance(lesson, dict):
            raise ValueError(error)
        key = lesson.get("id")
        if (not isinstance(key, str) or not re.fullmatch(r"[a-z0-9_]{1,24}", key)
                or key in result or not _text(lesson.get("title"), 55)):
            raise ValueError(error + " (id/title)")
        steps = lesson.get("steps")
        quiz = lesson.get("quiz")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 20 or not all(
            _text(step, 1100) for step in steps
        ):
            raise ValueError(error + " (steps)")
        if not isinstance(quiz, list) or not 1 <= len(quiz) <= 10:
            raise ValueError(error + " (quiz)")
        for i, item in enumerate(quiz, 1):
            item_error = f"{error}, question #{i}"
            if not isinstance(item, dict):
                raise ValueError(item_error)
            options = item.get("options")
            correct = item.get("correct")
            if (not _text(item.get("question"), 500) or not isinstance(options, list)
                    or not 2 <= len(options) <= 5 or not all(_text(x, 55) for x in options)
                    or len({x.strip() for x in options}) != len(options)
                    or type(correct) is not int or not 0 <= correct < len(options)
                    or not _text(item.get("explanation"), 350)):
                raise ValueError(item_error)
        # Changing a lesson invalidates that lesson's old buttons and score only.
        version = hashlib.sha256(json.dumps(lesson, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        result[key] = {**lesson, "version": version}
    return result


class Store:
    def __init__(self, path):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS subscribers (
                user_id INTEGER PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS progress (
                user_id INTEGER NOT NULL,
                lesson_id TEXT NOT NULL,
                version TEXT NOT NULL,
                phase TEXT NOT NULL,
                pos INTEGER NOT NULL,
                score INTEGER NOT NULL,
                nonce TEXT NOT NULL,
                feedback TEXT NOT NULL,
                PRIMARY KEY (user_id, lesson_id)
            );
            CREATE TABLE IF NOT EXISTS schedule (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                next_at INTEGER NOT NULL,
                category INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feed_seen (key TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS news (
                id INTEGER PRIMARY KEY,
                body TEXT NOT NULL,
                published_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
            );
        """)

    def close(self):
        self.conn.close()

    def subscribed(self, user_id):
        return bool(self.conn.execute("SELECT 1 FROM subscribers WHERE user_id=?", (user_id,)).fetchone())

    def subscribe(self, user_id):
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO subscribers VALUES (?)", (user_id,))

    def unsubscribe(self, user_id):
        with self.conn:
            self.conn.execute("DELETE FROM subscribers WHERE user_id=?", (user_id,))

    def subscribers(self):
        return [r["user_id"] for r in self.conn.execute("SELECT user_id FROM subscribers ORDER BY user_id")]

    def delete_user(self, user_id):
        with self.conn:
            self.conn.execute("DELETE FROM subscribers WHERE user_id=?", (user_id,))
            self.conn.execute("DELETE FROM progress WHERE user_id=?", (user_id,))

    def progress(self, user_id, lesson_id, version):
        return self.conn.execute("SELECT * FROM progress WHERE user_id=? AND lesson_id=? AND version=?",
                                 (user_id, lesson_id, version)).fetchone()

    def save_progress(self, user_id, lesson_id, version, phase="step", pos=0, score=0, feedback=""):
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO progress VALUES (?,?,?,?,?,?,?,?)",
                              (user_id, lesson_id, version, phase, pos, score,
                               secrets.token_hex(6), feedback))
        return self.progress(user_id, lesson_id, version)

    def add_news(self, body):
        with self.conn:
            self.conn.execute("INSERT INTO news (body) VALUES (?)", (body,))

    def recent_news(self):
        return self.conn.execute("SELECT * FROM news ORDER BY id DESC LIMIT 3").fetchall()

    def news_item(self, news_id):
        return self.conn.execute("SELECT * FROM news WHERE id=?", (news_id,)).fetchone()

    def next_auto_at(self):
        row = self.conn.execute("SELECT next_at FROM schedule WHERE id=1").fetchone()
        return row[0] if row else None

    def claim_auto(self, now, interval):
        """Reserve a slot before network I/O. No backfill or double-send after restart."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute("SELECT * FROM schedule WHERE id=1").fetchone()
            if row is None:
                self.conn.execute("INSERT INTO schedule VALUES (1, ?, 0)", (now + interval,))
                return None
            if row["next_at"] > now:
                return None
            self.conn.execute("UPDATE schedule SET next_at=?, category=? WHERE id=1",
                              (now + interval, (row["category"] + 1) % 3))
            return row["category"]

    def seen(self, key):
        return bool(self.conn.execute("SELECT 1 FROM feed_seen WHERE key=?", (key,)).fetchone())

    def publish_auto(self, key, body, next_category):
        with self.conn:
            if self.conn.execute("INSERT OR IGNORE INTO feed_seen VALUES (?)", (key,)).rowcount == 0:
                return False
            self.conn.execute("INSERT INTO news (body) VALUES (?)", (body,))
            self.conn.execute("UPDATE schedule SET category=? WHERE id=1", (next_category,))
        return True
