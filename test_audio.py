import unittest
from datetime import datetime, timezone
from unittest import mock

import io
from email.message import Message

import content_length
import feeds
import pages
import ranking
import server
import test_content_length


def ts(*args):
    return datetime(*args, tzinfo=timezone.utc).timestamp()


PODCAST = b"""<?xml version="1.0"?>
<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" version="2.0"><channel>
<title>A podcast</title><link>https://pod.example/</link>
<itunes:image href="https://pod.example/cover.jpg"/>
<item><title>Episode 2</title><link>https://pod.example/2</link>
  <enclosure url="https://cdn.example/ep2.mp3" length="1" type="audio/mpeg"/>
  <itunes:duration>1:02:03</itunes:duration><description>""" + b"word " * 900 + b"""</description>
  <pubDate>Tue, 02 Jan 2024 00:00:00 GMT</pubDate></item>
<item><title>Episode 1</title><guid isPermaLink="false">ep1</guid>
  <enclosure url="https://cdn.example/ep1.m4a" length="1"/><itunes:image href="https://pod.example/ep1.jpg"/>
  <pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
<item><title>A blog post</title><link>https://pod.example/post</link>
  <enclosure url="https://pod.example/pic.jpg" type="image/jpeg"/></item>
</channel></rss>"""

ARCHIVE = """<html><head><title>Audio Recordings</title></head><body>
<nav><a href="/documents/1/nav.mp3/x">Nav</a></nav>
<a href="/about">About</a> <a href="/visit/hours">Hours</a>
<table><thead><tr><th>Date</th><th>Description</th><th>Audio</th></tr></thead><tbody>
<tr id="r1"><td>1920</td><td><a name="r1"></a> Americanism - Recording made under the heading of "Nation's Forum"
  by Columbia Phonograph Co. Excerpts from his acceptance speech, given at Hyde Park, NY, August 9, 1920. (4 min.)</td>
  <td><audio controls preload="none"><source src="/documents/1/a001.mp3/f5f4-91" type="audio/mp4">Your browser
  does not support the audio element.</audio><br><a href="/documents/1/a001.mp3/f5f4-91">Download Audio File</a></td>
  <td>RLxA-1-P</td></tr>
<tr id="r2"><td>1924/06/26</td><td>New York City - Remarks to the convention (13 min 42 sec)</td>
  <td><a href="/documents/1/a002.mp3/a00f-8d">Download Audio File</a></td><td>73-7</td></tr>
<tr id="r3"><td>1928/06/27</td><td>Houston, TX - "The Happy Warrior" speech (25 secs)</td>
  <td><a href="/documents/1/a003.mp3/557c-ad">Download Audio File</a></td><td>73-8</td></tr>
</tbody></table></body></html>"""


class FakeResponse:
    def __init__(self, url, body, ctype="text/html"):
        self.url, self.body = url, body.encode()
        self.headers = mock.Mock(get_content_charset=lambda: "utf-8", get_content_type=lambda: ctype)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def geturl(self):
        return self.url

    def read(self, n=-1):
        return self.body


class PodcastFeedTests(unittest.TestCase):
    def test_episodes_get_their_audio_cover_and_length(self):
        items = {it["title"]: it for it in feeds.parse(PODCAST, "https://pod.example/feed.xml")["items"]}
        ep2, ep1, post = items["Episode 2"], items["Episode 1"], items["A blog post"]
        self.assertEqual((ep2["url"], ep2["audio"]), ("https://pod.example/2", "https://cdn.example/ep2.mp3"))
        self.assertEqual(ep2["image"], "https://pod.example/cover.jpg")  # the podcast's cover
        self.assertEqual(ep2["estimated_minutes"], 62.05)  # its duration, not its show notes' reading time
        # No page of its own: the episode is its audio file. An untyped enclosure counts by its extension.
        self.assertEqual((ep1["url"], ep1["audio"]), ("https://cdn.example/ep1.m4a", "https://cdn.example/ep1.m4a"))
        self.assertEqual(ep1["image"], "https://pod.example/ep1.jpg")
        self.assertNotIn("audio", post)
        self.assertEqual(post["image"], "https://pod.example/pic.jpg")

    def test_audio_is_its_own_media_type(self):
        self.assertEqual(ranking.media_type({"url": "https://pod.example/2", "audio": "https://cdn.example/a.mp3"}), "audio")
        self.assertIsNone(ranking.media_type({"url": "https://pod.example/2"}))  # not checked yet
        self.assertEqual(ranking.media_type({"url": "https://pod.example/2", "media": None}), "article")
        self.assertEqual(ranking.DEFAULT_TERMS["audio_bonus"], 0)
        self.assertIn("audio_bonus", ranking.SIGNED)

    def test_an_episode_page_is_not_fetched_for_its_length(self):
        self.assertIsNone(server.details_job({"url": "https://pod.example/2", "audio": "https://cdn.example/a.mp3"}, {}))

    def test_an_audio_file_is_fetched_for_its_length(self):
        post = {"url": "https://cdn.example/a.mp3", "audio": "https://cdn.example/a.mp3"}
        self.assertEqual(server.details_job(post, {}), ("https://cdn.example/a.mp3", 0))
        self.assertIsNone(server.details_job({**post, "title": "A", "estimated_minutes": 4, "published": 1_000_000}, {}))


def mp3_head(bitrate_byte=0x90, xing_frames=None, id3=b""):
    """An MP3 file's first bytes: optional ID3 tags, then one MPEG-1 layer III mono frame header at
    44.1 kHz (0x90: 128 kbit/s), with a Xing header giving the frame count if xing_frames is given."""
    tags = b"ID3\x03\x00\x00" + bytes([0, 0, len(id3) >> 7, len(id3) & 0x7F]) + id3 if id3 else b""
    frame = bytearray(b"\xff\xfb" + bytes([bitrate_byte, 0xC4]) + bytes(400))
    if xing_frames is not None:
        frame[4 + 17:4 + 29] = b"Xing" + (1).to_bytes(4, "big") + xing_frames.to_bytes(4, "big")
    return tags + bytes(frame)


class AudioFileLengthTests(unittest.TestCase):
    def test_constant_bitrate_length_from_the_file_size(self):
        head = mp3_head(id3=b"x" * 100)
        audio_bytes = 128000 // 8 * 600  # ten minutes at 128 kbit/s
        self.assertAlmostEqual(content_length.mp3_minutes(head, 110 + audio_bytes), 10)

    def test_variable_bitrate_length_from_the_frame_count(self):
        # 1152 samples a frame at 44.1 kHz: 2297 frames is 60 seconds, whatever the file's size
        self.assertAlmostEqual(content_length.mp3_minutes(mp3_head(xing_frames=2297), 10**9), 2297 * 1152 / 44100 / 60)

    def test_not_an_mp3(self):
        self.assertIsNone(content_length.mp3_minutes(b"\x00\x00\x00\x20ftypM4A " + bytes(500), 10**6))
        self.assertIsNone(content_length.mp3_minutes(b"ID3\x03\x00\x00\x7f\x7f\x7f\x7f" + bytes(500), 10**6))  # tags past the head

    def test_metadata_fetch_reads_only_the_start_of_an_audio_file(self):
        head = mp3_head()
        response = io.BytesIO(head)
        response.headers = Message()
        response.headers["Content-Type"] = "audio/mp4"  # as the FDR Library serves its MP3s
        response.headers["Content-Range"] = f"bytes 0-{len(head) - 1}/{len(head) + 128000 // 8 * 90}"
        response.geturl = lambda: "https://archive.example/documents/1/a.mp3/f5f4-91"
        with mock.patch.object(server.feeds, "open_url", return_value=response) as opened:
            result = server.fetch_metadata(response.geturl())
        self.assertEqual(opened.call_args.args[2], {"Range": f"bytes=0-{server.AUDIO_HEAD_BYTES - 1}"})
        self.assertAlmostEqual(result["estimated_minutes"], 1.5, places=2)
        self.assertEqual(result["audio"], response.geturl())

    def test_a_length_cut_short_in_the_list(self):
        card = pages.audio_card("https://archive.example/a.mp3", [
            {"text": ["Download"], "row": {"cells": ["1942/12/24", "Washington, DC - Christmas Eve message (7 m"]}}], "")
        self.assertEqual(card["estimated_minutes"], 7)


class AudioPageTests(unittest.TestCase):
    def fetch(self, html=ARCHIVE, known=frozenset()):
        url = "https://archive.example/recordings"
        with mock.patch.object(pages, "open_url", side_effect=lambda u, accept: FakeResponse(url, html)) as opened:
            result = pages.fetch(url, known)
        return result, opened

    def test_audio_files_listed_on_a_page_are_its_posts(self):
        result, opened = self.fetch()
        self.assertEqual(opened.call_count, 1)  # the audio files themselves aren't fetched
        self.assertEqual([it["url"] for it in result["items"]], [
            "https://archive.example/documents/1/a001.mp3/f5f4-91",
            "https://archive.example/documents/1/a002.mp3/a00f-8d",
            "https://archive.example/documents/1/a003.mp3/557c-ad"])
        first, second, third = result["items"]
        self.assertEqual(first["audio"], first["url"])
        # The row's text, not "Download Audio File" or the player's fallback text
        self.assertEqual(first["title"], 'Americanism - Recording made under the heading of "Nation\'s Forum" by Columbia Phonograph Co.')
        self.assertTrue(first["description"].endswith("August 9, 1920. (4 min.)"))
        self.assertEqual(second["title"], "New York City - Remarks to the convention (13 min 42 sec)")
        self.assertEqual(second["description"], "")
        self.assertEqual([it["published"] for it in result["items"]], [ts(1920, 1, 1), ts(1924, 6, 26), ts(1928, 6, 27)])
        self.assertEqual(first["estimated_minutes"], 4)
        self.assertAlmostEqual(second["estimated_minutes"], 13.7)
        self.assertAlmostEqual(third["estimated_minutes"], 25 / 60)

    def test_known_audio_posts_are_left_out(self):
        result, _ = self.fetch(known={"https://archive.example/documents/1/a002.mp3/a00f-8d"})
        self.assertEqual(len(result["items"]), 2)

    def test_posts_under_the_page_win_over_a_few_audio_files(self):
        html = ARCHIVE.replace("<table>", '<a href="/recordings/one">One</a> <a href="/recordings/two">Two</a><table>')
        found = pages.post_links(self.links(html), "https://archive.example/recordings")
        self.assertEqual(list(found), ["https://archive.example/recordings/one", "https://archive.example/recordings/two"])

    def test_a_folder_of_pages_wins_over_fewer_audio_files(self):
        posts = "".join(f'<a href="/post/{i}">Post {i}</a>' for i in range(5))
        found = pages.post_links(self.links(posts + ARCHIVE), "https://archive.example/recordings")
        self.assertEqual(len(found), 5)
        self.assertTrue(all("/post/" in u for u in found))

    @staticmethod
    def links(html):
        parser = pages.Links()
        parser.feed(html)
        return parser.links


if __name__ == "__main__":
    unittest.main()


class VideoPagePostTests(unittest.TestCase):
    def test_a_post_whose_page_plays_a_video_file_gets_no_reading_time(self):
        url = "https://stortinget.example/videoarkiv/?msid=311"
        post = {"url": url, "title": "Storting", "image": None, "published": None}
        html = ('<html><head><meta property="og:video" content="https://cdn.example/m_1080p.mp4"></head>'
                '<body>Storting tirsdag.</body></html>')
        with mock.patch.object(pages, "open_url", return_value=FakeResponse(url, html)):
            self.assertIsNone(pages.read_post(post)["estimated_minutes"])
        with mock.patch.object(pages, "open_url", return_value=FakeResponse(url, html.replace("og:video", "og:audio"))):
            self.assertEqual(pages.read_post(post)["estimated_minutes"], 1)


class PageAudioFileTests(unittest.TestCase):
    PAGE = "https://pod.example/episodes/12"
    FILE = "https://cdn.example/ep12.mp3"

    def fetch(self, html, file=b"", ctype="audio/mpeg"):
        """fetch_metadata of PAGE, whose audio file, at any address, is file served as ctype."""
        self.opened = []

        def open_url(url, accept, headers=None):
            self.opened.append(url)
            if url == self.PAGE:
                return test_content_length.Response(html.encode(), "text/html; charset=utf-8", url)
            start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
            resp = test_content_length.Response(file[start:end + 1], ctype, url, 206)
            resp.headers["Content-Range"] = f"bytes {start}-{min(end, len(file) - 1)}/{len(file)}"
            return resp
        with mock.patch.object(server.feeds, "open_url", side_effect=open_url):
            return server.fetch_metadata(self.PAGE)

    def mp3(self, seconds):
        return mp3_head() + bytes(128000 // 8 * seconds)  # at 128 kbit/s

    def test_each_place_a_page_names_its_audio_file(self):
        notes = "<p>" + "word " * 1000 + "</p>"  # show notes, whose reading time must not count
        for head in (f'<meta property="og:audio" content="{self.FILE}">',
                     f'<meta property="og:audio:secure_url" content="{self.FILE}">',
                     '<audio controls><source src="/ep12.mp3" type="audio/mpeg"></audio>',
                     '<script type="application/ld+json">{"@type": "PodcastEpisode", "associatedMedia": '
                     f'{{"@type": "MediaObject", "contentUrl": "{self.FILE}"}}}}</script>',
                     '<script type="application/ld+json">[{"@type": "WebPage"}, {"@type": "AudioObject", '
                     f'"contentUrl": "{self.FILE}"}}]</script>'):
            with self.subTest(head=head):
                result = self.fetch(head + notes, self.mp3(600))
                self.assertAlmostEqual(result["estimated_minutes"], 10, places=1)
                self.assertEqual(result["media"], "audio")
                self.assertTrue(result["audio"].endswith("/ep12.mp3"))
                self.assertEqual(ranking.media_type(result), "audio")

    def test_an_m4a_file_is_read_by_its_header(self):
        result = self.fetch(f'<audio src="{self.FILE}"></audio>', test_content_length.mp4_file(1500), "audio/mp4")
        self.assertAlmostEqual(result["estimated_minutes"], 25)

    def test_a_length_the_page_states_is_used_without_reading_the_file(self):
        html = (f'<meta property="og:audio" content="{self.FILE}">'
                '<script type="application/ld+json">{"@type": "PodcastEpisode", "duration": "PT45M"}</script>')
        result = self.fetch(html)
        self.assertEqual(result["estimated_minutes"], 45)
        self.assertEqual(self.opened, [self.PAGE])

    def test_a_file_that_cant_be_read_leaves_the_length_empty(self):
        notes = "<p>" + "word " * 1000 + "</p>"
        for file, ctype in ((b"<html>not found</html>", "text/html"), (bytes(500), "audio/ogg")):
            with self.subTest(ctype=ctype):
                result = self.fetch(f'<audio src="{self.FILE}"></audio>' + notes, file, ctype)
                self.assertIsNone(result["estimated_minutes"])
                self.assertEqual(result["media"], "audio")

    def test_a_page_without_an_audio_file_is_unchanged(self):
        for html in ("<p>" + "word " * 1000 + "</p>",
                     '<script type="application/ld+json">{"@type": "VideoObject", "contentUrl": "x.mp4"}</script>'
                     "<p>" + "word " * 1000 + "</p>",
                     '<audio src="blob:https://pod.example/1"></audio><p>' + "word " * 1000 + "</p>"):
            with self.subTest(html=html[:40]):
                result = self.fetch(html)
                self.assertEqual(result["estimated_minutes"], 5)
                self.assertIsNone(result["media"])
                self.assertNotIn("audio", result)
                self.assertEqual(self.opened, [self.PAGE])

    def test_a_video_file_wins_over_an_audio_file(self):
        html = f'<video src="https://cdn.example/v.mp4"></video><audio src="{self.FILE}"></audio>'
        result = self.fetch(html, test_content_length.mp4_file(120), "video/mp4")
        self.assertEqual((result["estimated_minutes"], result["media"]), (2, "video"))
        self.assertNotIn("audio", result)
