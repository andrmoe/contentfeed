"""Refreshing everything: a subscription rebuilt from scratch (see server.full_refresh_subscription)."""

import copy
import threading
from unittest.mock import patch

import server
from test_server import REAL_SCHEDULE, ServerCase

DAY = 1_772_712_000


class RefreshCase(ServerCase):
    """A subscription of two posts with saved details, its pages served by page()."""

    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(server, "full_refreshes", {}))
        self.old = {"url": "https://example.com/old", "title": "Stale title", "description": "Stale",
                    "published": 500_000, "estimated_minutes": 99, "media": None, "video_metadata_checked": 1}
        server.subscriptions[self.url].update(items=[self.post, self.old], etag="e", older_loaded=1, error="old error",
                                              title="Stale name")
        self.fetched_long_ago(self.old)
        self.pages = {}  # url -> what fetch_metadata gives, or an HTTP status

    def page(self, url):
        answer = self.pages.get(url, {"title": "Some page", "published": DAY, "estimated_minutes": 4})
        if isinstance(answer, int):
            return {"url": url, "title": url, "description": "", "fetched": server.time.time(),
                    "error": f"HTTP Error {answer}", **({"gone": True} if answer in server.GONE_STATUSES else {})}
        return {"url": url, "fetched": server.time.time(), "length_version": 1, "media": None, **answer}

    def run_refresh(self, fresh, source="feed"):
        with patch.object(server, "read_source", return_value=(source, fresh)) as read, \
                patch.object(server, "schedule", REAL_SCHEDULE), \
                patch.object(server, "fetch_metadata", side_effect=self.page):
            server.full_refresh_subscription(self.url)
            run = server.full_refreshes[self.url]
            self.assertTrue(run.get("error") or run["batch"].wait(5))
        read.assert_called_once_with(self.url, None, True)  # found again and read whole
        with server.lock:
            return server.full_refresh_status(self.url)

    def saved(self):
        return server.subscriptions[self.url]

    def shown(self, url):
        return next(p for p in server.feed("score", subscription_url=self.url)["items"] if p["url"] == url)



class FromScratchTests(RefreshCase):
    def test_what_was_saved_is_read_again(self):
        fresh = {"title": "Example", "feed_url": self.url, "items": [dict(self.post, title="New title")]}
        status = self.run_refresh(fresh)
        self.assertEqual(status["phase"], "done")
        entry = self.saved()
        for field in ("etag", "older_loaded", "error"):
            self.assertNotIn(field, entry)
        self.assertEqual(entry["title"], "Example")
        self.assertEqual(entry["items"][0]["title"], "New title")

    def test_a_post_the_source_no_longer_lists_comes_from_its_page(self):
        server.viewed[self.old["url"]], server.colors[self.old["url"]] = 123, "green"
        self.pages[self.old["url"]] = {"title": "From its page", "published": DAY, "estimated_minutes": 7}
        self.run_refresh({"title": "Example", "items": [copy.deepcopy(self.post)]})
        self.assertIn(server.address_only(self.old), self.saved()["items"])
        self.assertEqual(server.address_only(self.old), {"url": self.old["url"], "title": None, "published": None})
        post = self.shown(self.old["url"])
        self.assertEqual((post["title"], post["published"], post["estimated_minutes"]), ("From its page", DAY, 7))
        self.assertNotIn("description", {k for k, v in post.items() if v == "Stale"})
        self.assertEqual((post["last_viewed"], post["color"]), (123, "green"))  # what you did with it stays

    def test_a_post_whose_page_is_gone_is_dropped(self):
        self.pages[self.old["url"]] = 404
        status = self.run_refresh({"title": "Example", "items": [copy.deepcopy(self.post)]})
        self.assertEqual([p["url"] for p in self.saved()["items"]], [self.post["url"]])
        self.assertEqual(status["summary"]["gone"], 1)

    def test_a_post_whose_page_failed_waits_with_what_it_got(self):
        self.pages[self.old["url"]] = 503
        status = self.run_refresh({"title": "Example", "items": [copy.deepcopy(self.post)]})
        self.assertIn(server.address_only(self.old), self.saved()["items"])
        result = server.feed("score", subscription_url=self.url)
        self.assertIn(self.old["url"], [p["url"] for p in result["incomplete"]])
        self.assertEqual((status["summary"]["gone"], status["summary"]["failed"]), (0, 1))

    def test_a_youtube_video_it_no_longer_lists_gets_its_watch_page(self):
        self.old.update(url="https://www.youtube.com/watch?v=old1", youtube="old1")
        with patch.object(server, "schedule_video_metadata") as video:
            self.run_refresh({"title": "Example", "items": [copy.deepcopy(self.post)]})
        video.assert_not_called()
        self.assertIn({"url": self.old["url"], "youtube": "old1", "title": None, "published": None}, self.saved()["items"])
        self.assertEqual(self.shown(self.old["url"])["title"], "Some page")

    def test_sources_without_pages_or_that_list_everything_keep_none_it_no_longer_lists(self):
        for source, fresh in (("jellyfin", {"title": "Example", "items": [copy.deepcopy(self.post)]}),
                              ("feed", {"title": "Example", "items": [copy.deepcopy(self.post)], "complete": True})):
            with self.subTest(source=source):
                server.subscriptions[self.url]["items"] = [self.post, self.old]
                self.run_refresh(fresh, source)
                self.assertEqual([p["url"] for p in self.saved()["items"]], [self.post["url"]])

    def test_past_the_daily_limit_nothing_changes(self):
        before = copy.deepcopy(self.saved())
        new = [{"url": f"https://example.com/new{i}", "title": "New", "published": DAY} for i in range(2)]
        with patch.object(server, "DAILY_CHANGE_LIMIT", 1):
            status = self.run_refresh({"title": "Example", "items": [copy.deepcopy(self.post), *new]})
        self.assertEqual(self.saved(), before)
        self.assertIn("daily limit", status["error"])


class CancelTests(RefreshCase):
    """Cancelling a full refresh (see server.cancel_full_refresh)."""

    def test_cancelling_drops_waiting_fetches_and_keeps_whats_done(self):
        posts = [{"url": f"https://example.com/p{i}", "title": f"P{i}", "published": DAY, "estimated_minutes": 3}
                 for i in range(3)]
        started, release, fetched = threading.Event(), threading.Event(), []

        def page(url):
            fetched.append(url)
            started.set()
            release.wait(5)  # the first fetch is under way while the others wait in example.com's queue
            return self.page(url)
        with patch.object(server, "read_source", return_value=("feed", {"title": "Example", "items": posts})), \
                patch.object(server, "schedule", REAL_SCHEDULE), patch.object(server, "fetch_metadata", side_effect=page):
            server.full_refresh_subscription(self.url)
            self.assertTrue(started.wait(5))
            self.assertTrue(server.cancel_full_refresh(self.url))
            release.set()
            self.assertTrue(server.full_refreshes[self.url]["batch"].wait(5))
        with server.lock:
            status = server.full_refresh_status(self.url)
        self.assertEqual(len(fetched), 1)
        self.assertEqual((status["phase"], status["cancelled"], status["done"], status["total"]), ("done", True, 1, 5))
        self.assertIsNotNone(status["summary"])
        self.assertEqual(len(self.saved()["items"]), 5)  # the rebuild was done before cancelling: it stays
        self.assertFalse(server.pending)
        self.assertFalse(server.cancel_full_refresh(self.url))  # it's over

    def test_cancelling_while_it_reads_the_source_changes_nothing(self):
        before = copy.deepcopy(self.saved())

        def read(*args):
            server.cancel_full_refresh(self.url)
            return "feed", {"title": "Example", "items": []}
        with patch.object(server, "read_source", side_effect=read), \
                patch.object(server, "fetch_metadata", side_effect=AssertionError("nothing is fetched")):
            server.full_refresh_subscription(self.url)
        self.assertEqual(self.saved(), before)
        with server.lock:
            status = server.full_refresh_status(self.url)
        self.assertEqual((status["phase"], status["cancelled"], status["total"]), ("done", True, 0))

    def test_nothing_to_cancel(self):
        self.assertFalse(server.cancel_full_refresh(self.url))
        body, code = server.POST_APIS["/api/subscriptions/full-refresh/cancel"]({"url": self.url})
        self.assertEqual(code, 404)
        self.assertIn("subscriptions", body)


class StartTests(RefreshCase):
    def test_a_refresh_shows_under_way_as_soon_as_its_started(self):
        with patch.object(server, "submit_once") as submit:
            self.assertTrue(server.start_full_refresh(self.url))
            self.assertTrue(server.start_full_refresh(self.url))  # one at a time
        submit.assert_called_once_with(server.full_refresh_subscription, self.url)
        status = server.subscription_status()[0]["full_refresh"]
        self.assertEqual((status["phase"], status["cancelled"]), ("queued", False))

    def test_cancelled_before_it_started_it_reads_nothing(self):
        with patch.object(server, "submit_once"):
            server.start_full_refresh(self.url)
        self.assertTrue(server.cancel_full_refresh(self.url))
        with patch.object(server, "read_source", side_effect=AssertionError("nothing is read")):
            server.full_refresh_subscription(self.url)
        with server.lock:
            self.assertEqual(server.full_refresh_status(self.url)["phase"], "done")
