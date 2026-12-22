"""Read a bounded, cached recent-video directory from the verified channel."""
import asyncio
from dataclasses import dataclass
from datetime import datetime
import re
import time
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
import httpx

CHANNEL_ID = 'UCJm6q53MXEtbmRZzipe1N7g'
CHANNEL_URL = 'https://www.youtube.com/channel/' + CHANNEL_ID
FEED_URL = 'https://www.youtube.com/feeds/videos.xml?channel_id=' + CHANNEL_ID
NS = {'atom': 'http://www.w3.org/2005/Atom', 'yt': 'http://www.youtube.com/xml/schemas/2015'}
VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}')
BIDI_CONTROLS = dict.fromkeys(range(0x202A, 0x202F)) | dict.fromkeys(range(0x2066, 0x206A))
MAX_BYTES = 300_000
MAX_VIDEOS = 8
CACHE_SECONDS = 1800
RETRY_SECONDS = 300
MAX_STALE_SECONDS = 86400

@dataclass(frozen=True)
class Video:
    id: str
    title: str
    published: datetime

    @property
    def url(self):
        return 'https://www.youtube.com/watch?v=' + self.id

def parse_videos(payload):
    if len(payload) > MAX_BYTES:
        raise ValueError('YouTube feed exceeds the permitted size')
    root = ElementTree.fromstring(payload)
    if root.tag != '{'+NS['atom']+'}feed':
        raise ValueError('Expected Atom feed')
    videos = {}
    for entry in root.findall('atom:entry', NS):
        video_id = entry.findtext('yt:videoId', '', NS)
        if entry.findtext('yt:channelId', '', NS) != CHANNEL_ID or not VIDEO_ID.fullmatch(video_id):
            continue
        title = ' '.join(entry.findtext('atom:title', '', NS).translate(BIDI_CONTROLS).split())[:180]
        raw = entry.findtext('atom:published', '', NS)
        try:
            published = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except ValueError:
            continue
        if title and published.tzinfo is not None:
            videos.setdefault(video_id, Video(video_id, title, published))
    return tuple(sorted(videos.values(), key=lambda v: v.published, reverse=True)[:MAX_VIDEOS])

async def load_feed():
    data = bytearray()
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        async with client.stream('GET', FEED_URL, headers={'Accept':'application/atom+xml, application/xml, text/xml'}) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes(chunk_size=8192):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise ValueError('YouTube feed exceeds the permitted size')
    return parse_videos(bytes(data))

class VideoDirectory:
    def __init__(self, fetch=load_feed, clock=time.monotonic):
        self.fetch = fetch
        self.clock = clock
        self._lock = asyncio.Lock()
        self._retry_after = 0
        self._last_good_at = None
        self._videos = ()

    def _cached(self, now):
        if self._last_good_at is None or now - self._last_good_at > MAX_STALE_SECONDS:
            return (), False
        return self._videos, now - self._last_good_at >= CACHE_SECONDS

    async def get(self):
        async with self._lock:
            now = self.clock()
            if now < self._retry_after:
                return self._cached(now)
            try:
                videos = await asyncio.wait_for(self.fetch(), timeout=7)
                if not videos:
                    raise ValueError('No videos from the configured channel')
            except (ValueError, httpx.HTTPError, ParseError, DefusedXmlException, asyncio.TimeoutError):
                now = self.clock()
                self._retry_after = now + RETRY_SECONDS
                return self._cached(now)
            self._videos, self._last_good_at = videos, self.clock()
            self._retry_after = self._last_good_at + CACHE_SECONDS
            return videos, False
