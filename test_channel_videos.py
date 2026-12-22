import unittest
from unittest.mock import AsyncMock
from datetime import datetime, timezone
from defusedxml.common import DefusedXmlException
from channel_videos import CHANNEL_ID, MAX_STALE_SECONDS, Video, VideoDirectory, parse_videos


def entry(vid, date, channel=CHANNEL_ID):
    return f'<entry><yt:channelId>{channel}</yt:channelId><yt:videoId>{vid}</yt:videoId><title>  بايثون   للمبتدئين </title><published>{date}</published><link href="https://example.test/other" /></entry>'


class TestDirectory(unittest.IsolatedAsyncioTestCase):
    def test_channel_order_duplicates_and_links(self):
        data = ('<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">' + entry('abcDEFGh123', '2026-03-01T00:00:00Z') + entry('zyxDEFGh123', '2026-03-02T00:00:00Z')*2 + entry('abcDEFGh124', '2026-04-04T00:00:00Z', 'Wrong') + '</feed>').encode()
        videos = parse_videos(data)
        self.assertEqual([x.id for x in videos], ['zyxDEFGh123','abcDEFGh123'])
        self.assertEqual(videos[0].url,'https://www.youtube.com/watch?v=zyxDEFGh123')
        self.assertEqual(videos[0].title,'بايثون للمبتدئين')
        with self.assertRaises(DefusedXmlException):
            parse_videos(b'<!DOCTYPE x [<!ENTITY ext SYSTEM "file:///tmp/no">]><x>&ext;</x>')

    async def test_success_cache_stale_and_expiry(self):
        good = (Video('abcDEFGh123','Python',datetime.now(timezone.utc)),)
        f = AsyncMock(side_effect=[good, ValueError(), ValueError()])
        now = 10
        directory = VideoDirectory(fetch=f, clock=lambda: now)
        self.assertEqual(await directory.get(),(good, False))
        self.assertEqual(await directory.get(),(good, False))
        now += 1800
        self.assertEqual(await directory.get(),(good, True))
        self.assertEqual(await directory.get(),(good, True))
        self.assertEqual(f.await_count,2)
        now += MAX_STALE_SECONDS
        self.assertEqual(await directory.get(),((),False))
