import contextlib
from email.message import Message
import copy
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import ranking
import server

REAL_SCHEDULE = server.schedule  # ServerCase replaces it; tests that run fetches use it


class ServerCase(unittest.TestCase):
    """A server with one subscription, of one post that has its details."""

    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for name in ("LINKS_FILE", "FEEDS_FILE", "CACHE_FILE", "FEED_CACHE_FILE", "LIMIT_FILE",
                     "STATE_FILE", "SETTINGS_FILE", "JELLYFIN_FILE", "CALDAV_FILE"):
            self.stack.enter_context(patch.object(server, name, root / name, create=True))
        for name in ("subscriptions", "cache", "added", "viewed", "colors", "ranked_cache", "daily_limit"):
            self.stack.enter_context(patch.object(server, name, {}))
        self.stack.enter_context(patch.object(server, "pending", set()))
        self.stack.enter_context(patch.object(server, "state_version", 0))
        self.stack.enter_context(patch.object(ranking, "TERMS", dict(ranking.DEFAULT_TERMS)))
        # One mode, on whatever the calendar holds, whose settings are ranking.TERMS.
        self.stack.enter_context(patch.object(server, "modes", [{"name": "Normal", "when": dict.fromkeys(server.SITUATIONS, True),
                                                      "terms": ranking.TERMS}]))
        self.stack.enter_context(patch.object(server, "schedule", return_value=None))
        self.stack.enter_context(patch.object(server, "schedule_subscription", return_value=None))
        self.stack.enter_context(patch.object(server, "schedule_video_metadata", return_value=None))
        self.stack.enter_context(patch.object(server.jellyfin, "read_logins", return_value=({}, None)))
        self.stack.enter_context(patch.object(server.jellyfin, "login_for", return_value=None))
        self.url = "https://example.com/feed"
        self.post = {"url": "https://example.com/post", "title": "Example",
                     "published": 1_000_000, "estimated_minutes": 5}
        server.FEEDS_FILE.write_text(self.url)
        server.subscriptions[self.url] = {"title": "Example", "feed_url": self.url, "source": "feed",
                                           "items": [self.post], "fetched": 1}
        self.fetched_long_ago(self.post)

    def fetched_long_ago(self, *posts):
        """Mark posts' pages as read long ago, so the ones missing details are due to be fetched again
        (see server.enrichment_key)."""
        for post in posts:
            server.cache[post["url"]] = {"url": post["url"], "fetched": 1, "length_version": 1, "media": None}
        return list(posts)

    def refresh(self, fresh):
        with patch.object(server.feeds, "fetch", return_value=fresh):
            server.refresh_subscription(self.url)


class FeedCacheTests(ServerCase):
    def test_pending_count_does_not_rerank(self):
        with patch.object(ranking, "rank", wraps=ranking.rank) as rank:
            server.feed("score")
            server.pending.add("fetch")
            self.assertEqual(server.feed("score")["pending"], 1)
            server.pending.clear()
            self.assertEqual(server.feed("score")["pending"], 0)
        self.assertEqual(rank.call_count, 1)

    def test_unchanged_refresh_preserves_cache(self):
        with patch.object(ranking, "rank", wraps=ranking.rank) as rank:
            server.feed("score")
            self.refresh(None)  # HTTP 304
            server.feed("score")
            self.refresh({"title": "Example", "items": [copy.deepcopy(self.post)]})
            server.feed("score")
        self.assertEqual(rank.call_count, 1)

    def test_known_rss_refresh_does_not_probe_caldav(self):
        with patch.object(server.caldav, "fetch", side_effect=AssertionError("unexpected CalDAV probe")):
            self.refresh({"title": "Example", "items": [copy.deepcopy(self.post)]})

    def test_caldav_subscription_does_not_fall_through_to_feed_discovery(self):
        url = "https://calendar.example/work/"
        event = {"url": url + "#item=event", "title": "Event", "published": 2_000_000,
                 "calendar_kind": "event", "calendar_start": 2_000_000, "deadline": None}
        fresh = {"title": "Work", "site": url, "items": [], "events": [event], "complete": True}
        with patch.object(server.caldav, "fetch", return_value=fresh), \
                patch.object(server.feeds, "discover") as discover:
            self.assertIsNone(server.subscribe(url))
        discover.assert_not_called()
        self.assertEqual(server.subscriptions[url]["events"], [event])
        self.assertEqual(server.subscriptions[url]["items"], [])
        self.assertGreater(server.subscriptions[url]["fetched"], 0)

    def test_source_is_found_once_and_saved(self):
        url = "https://calendar.example/work/"
        fresh = {"title": "Work", "site": url, "items": [], "events": [], "complete": True}
        with patch.object(server.caldav, "fetch", return_value=fresh) as fetch, \
                patch.object(server.feeds, "discover") as discover:
            self.assertIsNone(server.subscribe(url))
            server.refresh_subscription(url, force=True)
        self.assertEqual(server.subscriptions[url]["source"], "caldav")
        self.assertEqual(fetch.call_count, 2)
        discover.assert_not_called()

    def test_saved_subscriptions_get_their_source_from_what_was_saved(self):
        self.refresh({"title": "Example", "items": [copy.deepcopy(self.post)]})
        self.assertEqual(server.subscriptions[self.url]["source"], "feed")
        self.assertEqual(server.known_source("https://x.example/", {"page": True}), "page")
        self.assertEqual(server.known_source("https://x.example/", {"items": [{"url": "u", "jellyfin": True}]}), "jellyfin")
        self.assertEqual(server.known_source("https://x.example/", {"events": [{}]}), "caldav")
        self.assertEqual(server.known_source("https://tv.nrk.no/serie/skam", {}), "nrk")
        self.assertIsNone(server.known_source("https://x.example/", {}))

    def test_vanished_feed_falls_back_to_reading_the_page(self):
        page = {"title": "Example", "page": True, "items": [copy.deepcopy(self.post)]}
        with patch.object(server.feeds, "fetch", side_effect=server.feeds.NoFeed("gone")), \
                patch.object(server.pages, "fetch", return_value=page):
            server.refresh_subscription(self.url)
        self.assertEqual(server.subscriptions[self.url]["source"], "page")

    def test_caldav_login_is_loaded_server_side_and_passed_to_fetch(self):
        url = "https://calendar.example/work/"
        login = {"username": "reader", "password": "secret"}
        fresh = {"title": "Work", "site": url, "items": [], "complete": True}
        with patch.object(server.caldav, "read_logins", return_value=({url: login}, None)), \
                patch.object(server.caldav, "fetch", return_value=fresh) as fetch:
            self.assertIsNone(server.subscribe(url))
        fetch.assert_called_once_with(url, login)
        self.assertNotIn("secret", server.subscription_status()[0]["url"])

    def test_selected_calendar_urls_can_be_added_separately_with_parent_login(self):
        parent = "https://calendar.example/andreas/"
        urls = [parent + "work/", parent + "family/"]
        login = {"username": "reader", "password": "secret"}
        fresh = [{"title": name, "site": url, "items": [], "complete": True}
                 for url, name in zip(urls, ("Work", "Family"))]
        with patch.object(server.caldav, "read_logins", return_value=({parent: login}, None)), \
                patch.object(server.caldav, "fetch", side_effect=fresh) as fetch:
            for url in urls:
                self.assertIsNone(server.subscribe(url))
        self.assertEqual([call.args for call in fetch.call_args_list], [(urls[0], login), (urls[1], login)])
        self.assertEqual(server.FEEDS_FILE.read_text(), "\n".join((self.url, *urls)) + "\n")
        self.assertTrue(set(urls).issubset({entry["url"] for entry in server.subscription_status()}))

    def test_subscription_rejects_credentials_embedded_in_url(self):
        error = server.subscribe("https://reader:secret@calendar.example/work/")
        self.assertIn("caldav.json", error)

    def test_legacy_calendar_url_credentials_are_moved_out_of_feed_files(self):
        old_url = "https://reader:p%40ss@calendar.example/work/"
        clean_url = "https://calendar.example/work/"
        server.FEEDS_FILE.write_text(old_url + " home\n")
        server.subscriptions.clear()
        server.subscriptions[old_url] = {"title": "Work", "items": []}
        self.assertEqual(server.migrate_caldav_url_credentials(), 1)
        logins, problem = server.caldav.read_logins(server.CALDAV_FILE)
        self.assertIsNone(problem)
        self.assertEqual(logins[clean_url], {"username": "reader", "password": "p@ss"})
        self.assertEqual(server.CALDAV_FILE.stat().st_mode & 0o077, 0)
        self.assertEqual(server.FEEDS_FILE.read_text(), clean_url + " home\n")
        self.assertNotIn("p%40ss", server.FEEDS_FILE.read_text())
        self.assertNotIn("p%40ss", server.FEED_CACHE_FILE.read_text())
        self.assertIn(clean_url, server.subscriptions)
        self.assertNotIn(old_url, server.subscriptions)
        self.assertNotIn("p@ss", str(server.subscription_status()))

    def test_first_rss_subscription_falls_back_after_caldav_probe(self):
        url = "https://example.test/articles"
        fresh = {"title": "Articles", "feed_url": "https://example.test/articles.xml",
                 "items": [dict(self.post, url="https://example.test/post")]}
        with patch.object(server.caldav, "fetch", side_effect=server.caldav.CalDAVError("not CalDAV")), \
                patch.object(server.feeds, "discover", return_value=fresh["feed_url"]) as discover, \
                patch.object(server.feeds, "fetch", return_value=fresh) as fetch:
            self.assertIsNone(server.subscribe(url))
        discover.assert_called_once_with(url)
        fetch.assert_called_once_with(fresh["feed_url"])
        self.assertEqual(server.subscriptions[url]["title"], "Articles")

    def test_failed_refresh_preserves_cache(self):
        with patch.object(ranking, "rank", wraps=ranking.rank) as rank:
            server.feed("score")
            with patch.object(server.feeds, "fetch", side_effect=server.feeds.FeedError("offline")):
                server.refresh_subscription(self.url)
            server.feed("score")
        self.assertEqual(rank.call_count, 1)
        self.assertEqual(server.subscriptions[self.url]["error"], "offline")

    def test_changed_posts_or_title_invalidate_cache(self):
        with patch.object(ranking, "rank", wraps=ranking.rank) as rank:
            server.feed("score")
            self.refresh({"title": "Renamed", "items": [copy.deepcopy(self.post)]})
            self.assertEqual(server.feed("score")["items"][0]["feed"], "Renamed")
            changed = dict(self.post, title="Changed post")
            self.refresh({"title": "Renamed", "items": [changed]})
            self.assertEqual(server.feed("score")["items"][0]["title"], "Changed post")
        self.assertEqual(rank.call_count, 3)

    def test_view_and_settings_changes_invalidate_cache(self):
        with patch.object(ranking, "rank", wraps=ranking.rank) as rank:
            server.feed("score")
            self.assertTrue(server.set_viewed(self.post["url"]))
            self.assertIsNotNone(server.feed("score")["items"][0]["last_viewed"])
            self.assertIsNone(server.save_settings(dict(ranking.TERMS, similar_penalty=0)))
            self.assertIsNone(server.feed("score")["items"][0]["similar"])
        self.assertEqual(rank.call_count, 3)

    def test_expired_cache_reranks(self):
        with patch.object(ranking, "rank", wraps=ranking.rank) as rank:
            server.feed("score")
            for cached in server.ranked_cache.values():
                cached.built = 0  # age the entry, keep the rest
            server.feed("score")
        self.assertEqual(rank.call_count, 2)

    def test_per_item_files_move_into_state_json(self):
        data = server.STATE_FILE.parent
        (data / "added.json").write_text('{"a": 1}')
        (data / "viewed.json").write_text('{"a": 2, "b": 3}')
        (data / "skipped.json").write_text('{"b": 4}')
        (data / "colors.json").write_text('{"a": "green"}')
        server.load_state()
        self.assertEqual(server.load_json(server.STATE_FILE), {"version": 1, "items": {
            "a": {"added": 1, "viewed": 2, "color": "green"}, "b": {"viewed": 3, "color": "white"}}})
        self.assertFalse((data / "viewed.json").exists())
        self.assertTrue((data / "viewed.json.bak").exists())
        for values in (server.added, server.viewed, server.colors):
            values.clear()
        server.load_state()  # now from state.json
        self.assertEqual((server.added, server.viewed, server.colors),
                         ({"a": 1}, {"a": 2, "b": 3}, {"a": "green", "b": "white"}))

    def test_skips_in_state_json_become_maybe_later(self):
        """Only a skip still in effect, on an untagged item, becomes the white tag; the skip field goes."""
        server.save_json(server.STATE_FILE, {"version": 1, "items": {
            "skipped": {"skipped": 5}, "reopened": {"viewed": 6, "skipped": 5},
            "red": {"skipped": 5, "color": "red"}, "opened": {"viewed": 1}}})
        server.load_state()
        self.assertEqual(server.colors, {"skipped": "white", "red": "red"})
        self.assertEqual(server.viewed, {"reopened": 6, "opened": 1})
        saved = server.load_json(server.STATE_FILE)["items"]
        self.assertFalse(any("skipped" in fields for fields in saved.values()))

    def test_tags_only_set_the_tag(self):
        """No tag counts as opening the item; "none" removes the tag."""
        for tag in ranking.TAGS:
            self.assertTrue(server.set_color(self.post["url"], tag))
            self.assertEqual(server.colors[self.post["url"]], tag)
            self.assertNotIn(self.post["url"], server.viewed)
            self.assertEqual(server.load_json(server.STATE_FILE)["items"][self.post["url"]], {"color": tag})
        self.assertTrue(server.set_color(self.post["url"], "none"))
        self.assertNotIn(self.post["url"], server.colors)
        self.assertFalse(server.set_color(self.post["url"], "blue"))

    def test_saved_green_points_carry_over_only_if_changed(self):
        old = dict(ranking.DEFAULT_TERMS)
        for key in ("green_points", "white_points", "red_points"):
            del old[key]
        for green, expected in ((0, 1), (25, 25)):
            with self.subTest(green=green):
                server.save_json(server.SETTINGS_FILE, {"version": 1, "terms": dict(old, green_bonus_points=green)})
                server.load_settings()
                self.assertEqual((server.terms_for("Normal")["green_points"], server.terms_for("Normal")["white_points"], server.terms_for("Normal")["red_points"]),
                                 (expected, -5, -100))

    def test_settings_are_saved_with_their_version_and_served_with_limits(self):
        self.assertIsNone(server.save_settings(dict(ranking.DEFAULT_TERMS, task_bonus=5)))
        saved = server.load_json(server.SETTINGS_FILE)
        self.assertEqual(saved["version"], server.SETTINGS_VERSION)
        server.load_settings()  # task_bonus is the fixed term here, not the old deadline ramp
        self.assertEqual((server.terms_for("Normal")["task_bonus"], server.terms_for("Normal")["task_deadline_bonus"]), (5, 20))
        limits = server.settings()["limits"]
        self.assertEqual(limits["seen_bonus"], {"min": -ranking.LIMIT, "max": ranking.LIMIT, "integer": False})
        self.assertEqual(limits["post_limit"], {"min": 0, "max": ranking.LIMIT, "integer": True})

    def test_saved_settings_ignore_removed_tag_similarity(self):
        server.save_json(server.SETTINGS_FILE, {"terms": dict(ranking.DEFAULT_TERMS, tag_similarity=99)})
        server.load_settings()
        self.assertEqual(server.terms_for("Normal"), ranking.DEFAULT_TERMS)

    def test_settings_saved_under_the_old_weights_key_still_load(self):
        server.save_json(server.SETTINGS_FILE, {"weights": dict(ranking.DEFAULT_TERMS, seen_bonus=-50)})
        server.load_settings()
        self.assertEqual(server.terms_for("Normal")["seen_bonus"], -50)

    def test_old_calendar_urgency_values_migrate_to_renamed_settings(self):
        old = {key: value for key, value in ranking.DEFAULT_TERMS.items() if key != "task_deadline_bonus"}
        old.update(task_bonus=60, event_urgency_bonus=80)  # the removed event ramp is dropped
        server.save_json(server.SETTINGS_FILE, {"terms": old})
        server.load_settings()
        self.assertEqual(server.terms_for("Normal")["task_deadline_bonus"], 60)
        self.assertEqual(server.terms_for("Normal")["task_bonus"], 0)
        self.assertNotIn("event_urgency_bonus", server.terms_for("Normal"))
        self.assertEqual(server.terms_for("Normal")["event_lead_minutes"], 0)

    def test_state_changed_during_ranking_is_not_cached(self):
        original_rank = ranking.rank

        def rank_and_change(*args, **kwargs):
            result = original_rank(*args, **kwargs)
            server.save_state()
            return result

        with patch.object(ranking, "rank", side_effect=rank_and_change):
            server.feed("score")
        self.assertFalse(server.ranked_cache)

    def test_new_link_can_use_cache_after_added_time_is_saved(self):
        url = "https://example.com/link"
        server.LINKS_FILE.write_text(url)
        server.cache[url] = {"url": url, "title": "Link"}
        with patch.object(ranking, "rank", wraps=ranking.rank) as rank:
            server.feed("score")
            server.feed("score")
        self.assertEqual(rank.call_count, 1)

    def test_pagination_resumes_cached_ranking_and_preserves_total(self):
        server.subscriptions[self.url]['items'] = self.fetched_long_ago(*(dict(self.post, url=f'https://example.com/{i}') for i in range(20)))
        with patch.object(ranking, 'rank', wraps=ranking.rank) as rank:
            first = server.feed('score', limit=2)
            cached = next(iter(server.ranked_cache.values())).ranked
            self.assertEqual(len(cached.items), 2)
            self.assertEqual(first['total'], 20)
            next_page = server.feed('score', limit=5)
            self.assertEqual(len(cached.items), 5)
            self.assertEqual(next_page['items'][:2], first['items'])
            self.assertEqual(server.feed('score', limit=1)['items'], first['items'][:1])
            self.assertEqual(next_page['total'], 20)
        rank.assert_called_once()

    def test_enrichment_fetches_the_incomplete_posts_on_the_page(self):
        server.subscriptions[self.url]['items'] = self.fetched_long_ago(*(
            dict(self.post, url=f'https://example.com/{i}', estimated_minutes=10 if i % 2 else None)
            for i in range(40)))
        result = server.feed('score', limit=10, enrich=True, subscription_url=self.url)
        self.assertEqual(result['total'], 40)
        cached = next(iter(server.ranked_cache.values())).ranked
        self.assertEqual(len(cached.items), 10)  # nothing past the page is ranked to find more
        shown = [it['url'] for it in result['items'] if not it.get('estimated_minutes')]
        self.assertEqual(len(shown), 5)
        self.assertEqual([call.args[0] for call in server.schedule.call_args_list], shown)

    def test_the_main_feed_fetches_the_posts_it_leaves_out(self):
        server.subscriptions[self.url]['items'] = self.fetched_long_ago(*(
            dict(self.post, url=f'https://example.com/{i}', estimated_minutes=10 if i % 2 else None)
            for i in range(40)))
        result = server.feed('score', limit=10)
        self.assertEqual((result['total'], result['waiting']), (20, 20))
        self.assertEqual(len(server.schedule.call_args_list), 20)

if __name__ == "__main__":
    unittest.main()


class LengthEnrichmentTests(ServerCase):
    """Fetching the lengths of posts shown on a subscription's page, which lists the posts missing them."""

    def setUp(self):
        super().setUp()
        del self.post["estimated_minutes"]

    def test_missing_subscription_length_is_scheduled_and_used(self):
        ranking.TERMS["length_per_minute"] = -2
        result = server.feed("score", enrich=True, subscription_url=self.url)
        server.schedule.assert_called_with(self.post["url"], force=True)
        self.assertEqual(result["items"][0]["score"], 0)
        server.cache[self.post["url"]] = {"estimated_minutes": 12, "length_version": 1}
        server.state_version += 1
        server.schedule.reset_mock()
        result = server.feed("score", subscription_url=self.url)
        self.assertEqual(result["items"][0]["score"], -24)
        server.schedule.assert_not_called()

    def test_missing_length_is_not_fetched_with_zero_weight(self):
        server.feed("score", subscription_url=self.url)
        server.schedule.assert_not_called()

    def test_feed_refresh_preserves_known_runtime(self):
        old = dict(self.post, estimated_minutes=20)
        merged = server.merge_posts([old], [dict(self.post, estimated_minutes=None)], 2000000)
        self.assertEqual(merged[0]["estimated_minutes"], 20)

    def test_playlist_enriches_existing_video_without_replacing_date(self):
        self.post["youtube"] = "abc"
        with patch.object(server.feeds, "older_videos", return_value=[
                dict(self.post, published=1, date_approx=True, estimated_minutes=15)]):
            server.load_older(self.url)
        post = server.subscriptions[self.url]["items"][0]
        self.assertEqual(post["estimated_minutes"], 15)
        self.assertEqual(post["published"], self.post["published"])

    def test_metadata_fetch_reads_youtube_player_runtime(self):
        import io
        from email.message import Message
        response = io.BytesIO(b'<html><script>{"lengthSeconds":"720"}</script></html>')
        response.headers = Message()
        response.headers['Content-Type'] = 'text/html; charset=utf-8'
        response.geturl = lambda: 'https://www.youtube.com/watch?v=abcdefghijk'
        with patch.object(server.feeds, "open_url", return_value=response):
            result = server.fetch_metadata(response.geturl())
        self.assertEqual(result['estimated_minutes'], 12)
        self.assertEqual(result['length_version'], 1)

    def test_video_update_gets_date_and_runtime_for_every_copy(self):
        self.post.update(youtube='abc', date_approx=True)
        duplicate = dict(self.post)
        server.subscriptions['other'] = {'items': [duplicate]}
        server.pending.add('video:abc')
        with patch.object(server.feeds, 'video_metadata', return_value={
                'published': 900000, 'estimated_minutes': 12}) as fetch:
            server.update_video_metadata('abc')
        fetch.assert_called_once_with('abc')
        for post in [server.subscriptions[self.url]['items'][0], server.subscriptions['other']['items'][0]]:
            self.assertEqual(post['published'], 900000)
            self.assertEqual(post['estimated_minutes'], 12)
            self.assertNotIn('date_approx', post)
        self.assertNotIn('video:abc', server.pending)

    def test_background_video_uses_existing_updater(self):
        self.post.update(youtube='abc', date_approx=True)
        ranking.TERMS['length_per_minute'] = -1
        with patch.object(server, 'schedule_video_metadata') as schedule:
            server.feed('score', enrich=True, subscription_url=self.url)
        schedule.assert_called_once_with('abc')
        server.schedule.assert_not_called()

    def test_opening_video_updates_missing_runtime_even_with_exact_date(self):
        self.post.update(youtube='abc')
        with patch.object(server, 'schedule_video_metadata') as schedule:
            self.assertTrue(server.set_viewed(self.post['url']))
        schedule.assert_called_once_with('abc')

    def test_failed_video_update_keeps_approximate_date_and_can_retry(self):
        self.post.update(youtube='abc', date_approx=True)
        with patch.object(server.feeds, 'video_metadata', return_value={}):
            server.update_video_metadata('abc')
        self.assertTrue(self.post['date_approx'])
        self.assertNotIn('video:abc', server.pending)
        with patch.object(server, 'schedule_video_metadata') as schedule:
            server.set_viewed(self.post['url'])
        schedule.assert_called_once_with('abc')


    def test_load_enriches_the_incomplete_posts_shown_highest_first(self):
        posts = [dict(self.post, url=f'https://example.com/{i}', published=100 + i,
                      estimated_minutes=10 if i == 9 else None) for i in range(10)]
        server.subscriptions[self.url]['items'] = self.fetched_long_ago(*posts)
        server.feed('score', enrich=True, subscription_url=self.url)
        self.assertEqual([call.args[0] for call in server.schedule.call_args_list],
                         [f'https://example.com/{i}' for i in range(8, -1, -1)])
        server.schedule.reset_mock()
        server.feed('score', subscription_url=self.url)
        server.schedule.assert_not_called()

    def test_only_when_asked_also_on_a_cached_feed(self):
        server.feed('score', subscription_url=self.url)
        server.schedule.assert_not_called()
        server.feed('score', enrich=True, subscription_url=self.url)
        server.schedule.assert_called_once_with(self.post['url'], force=True)


class MissingDetailsTests(ServerCase):
    """Posts missing their length or exact date stay out of the main feed until they have them, and
    their subscription's page lists and counts them. Each test starts with the post's page unread."""

    def setUp(self):
        super().setUp()
        del self.post["estimated_minutes"]
        server.cache.clear()

    def test_a_post_enters_the_feed_once_its_details_are_fetched(self):
        result = server.feed('score')
        self.assertEqual((result['items'], result['total'], result['waiting']), ([], 0, 1))
        server.schedule.assert_called_once_with(self.post['url'], force=True)  # without being asked
        self.assertEqual(len(server.feed('score', subscription_url=self.url)['items']), 1)  # its page lists it
        server.cache[self.post['url']] = {"url": self.post['url'], "fetched": time.time(), "length_version": 1,
                                          "estimated_minutes": 12, "media": None}
        server.state_version += 1
        result = server.feed('score')
        self.assertEqual(([it['url'] for it in result['items']], result['waiting']), ([self.post['url']], 0))
        self.assertEqual(result['items'][0]['estimated_minutes'], 12)

    def test_a_post_whose_details_are_unavailable_stays_out(self):
        server.cache[self.post['url']] = {"url": self.post['url'], "fetched": time.time(), "length_version": 1,
                                          "error": "timed out"}
        result = server.feed('score')
        self.assertEqual((result['items'], result['waiting']), ([], 1))

    def test_the_subscription_lists_and_counts_its_posts_missing_details(self):
        complete = dict(self.post, url='https://example.com/complete', estimated_minutes=5, media=None)
        server.subscriptions[self.url]['items'] = [self.post, complete]
        page = server.feed('score', subscription_url=self.url)
        self.assertEqual([it['url'] for it in page['incomplete']], [self.post['url']])
        self.assertEqual(len(page['items']), 2)
        self.assertEqual(server.subscription_status()[0]['missing_details'], 1)
        server.cache[self.post['url']] = {"url": self.post['url'], "estimated_minutes": 12, "media": None}  # fetched
        self.assertEqual(server.subscription_status()[0]['missing_details'], 0)

    def test_youtube_posts_wait_for_their_video_details(self):
        self.post['youtube'] = 'abc'
        with patch.object(server, 'schedule_video_metadata') as video:
            self.assertEqual(server.feed('score')['waiting'], 1)
            video.assert_called_once_with('abc')
        self.post['estimated_minutes'] = 12
        self.post['video_metadata_checked'] = time.time()
        server.state_version += 1
        self.assertEqual(server.feed('score')['waiting'], 0)

    def test_complete_posts_and_ones_that_cant_be_fetched_enter_at_once(self):
        for post in (dict(self.post, estimated_minutes=5, media=None), dict(self.post, scholar=True), dict(self.post, jellyfin=True)):
            server.subscriptions[self.url]['items'] = [post]
            server.state_version += 1
            self.assertEqual(len(server.feed('score')['items']), 1, post)
        unchecked = dict(self.post, estimated_minutes=5)  # length and date, but nothing has checked its type
        server.subscriptions[self.url]['items'] = [unchecked]
        server.state_version += 1
        self.assertEqual(server.feed('score')['waiting'], 1)
        late = dict(self.post, estimated_minutes=5, media=None, date_approx=True)  # its exact date is missing
        server.subscriptions[self.url]['items'] = [late]
        server.state_version += 1
        self.assertEqual(server.feed('score')['waiting'], 1)

    def test_a_post_a_rule_types_isnt_fetched_for_its_type(self):
        # A podcast episode and a YouTube video have their type from their own details: nothing to check
        episode = dict(self.post, url='https://pod.example/3', audio='https://cdn.example/3.mp3', estimated_minutes=30)
        video = dict(self.post, url='https://www.youtube.com/watch?v=x', youtube='x', estimated_minutes=9)
        server.subscriptions[self.url]['items'] = [episode, video]
        result = server.feed('score')
        self.assertEqual((len(result['items']), result['waiting']), (2, 0))
        server.schedule.assert_not_called()

    def test_reading_a_page_records_what_it_is(self):
        class Page:
            def __init__(self, html):
                self.html = html.encode()
                self.headers = Message()
                self.headers["Content-Type"] = "text/html; charset=utf-8"
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def geturl(self): return "https://a.example/p"
            def read(self, n=-1): return self.html
        with patch.object(server.feeds, "open_url", return_value=Page("<title>Text</title><p>words</p>")):
            self.assertIsNone(server.fetch_metadata("https://a.example/p")["media"])  # checked: not a recording
        with patch.object(server.feeds, "open_url", return_value=Page('<title>Clip</title><video src="c.mp4"></video>')):
            self.assertEqual(server.fetch_metadata("https://a.example/p")["media"], "video")
        with patch.object(server.feeds, "open_url", side_effect=OSError("down")):
            self.assertNotIn("media", server.fetch_metadata("https://a.example/p"))  # not checked: try again later

    def test_an_audio_file_without_a_length_waits_and_is_fetched(self):
        audio = dict(self.post, url='https://archive.example/a.mp3', audio='https://archive.example/a.mp3')
        episode = dict(self.post, url='https://pod.example/2', audio='https://cdn.example/2.mp3')
        server.subscriptions[self.url]['items'] = [audio, episode]
        result = server.feed('score')
        self.assertEqual((result['items'], result['waiting']), ([], 2))
        # The file is read for its length; the episode's page isn't, as its text would give a reading time.
        server.schedule.assert_called_once_with(audio['url'], force=True)


class SiteQueueTests(unittest.TestCase):
    def test_each_site_works_through_its_own_jobs_in_order(self):
        done, gate = [], threading.Event()

        @server.job("test:")
        def work(arg):
            if arg == "slow-1":
                gate.wait(5)
            done.append(arg)

        with patch.object(server, "pending", set()), patch.object(server, "site_queues", {}):
            for arg, site in (("slow-1", "slow"), ("slow-2", "slow"), ("fast-1", "fast")):
                self.assertTrue(server.submit_once(work, arg, site=site))
            self.assertFalse(server.submit_once(work, "slow-2", site="slow"))  # already queued
            for _ in range(100):
                if "fast-1" in done:
                    break
                time.sleep(0.01)
            self.assertEqual(done, ["fast-1"])  # not held up by the slow site
            gate.set()
            for _ in range(100):
                if len(done) == 3 and not server.site_queues:
                    break
                time.sleep(0.01)
            self.assertEqual(done, ["fast-1", "slow-1", "slow-2"])
            self.assertEqual((server.pending, server.site_queues), (set(), {}))


class GitVersionTests(unittest.TestCase):
    @unittest.skipUnless((server.ROOT / ".git").exists(), "not running from a git checkout")
    def test_reads_a_checkout_owned_by_another_user_from_another_directory(self):
        # As the service: its own working directory, no home, and a checkout owned by root
        env = {"PATH": os.environ.get("PATH", ""), "HOME": "/nonexistent", "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
        with tempfile.TemporaryDirectory() as cwd, patch.dict(os.environ, env, clear=True), contextlib.chdir(cwd):
            self.assertRegex(server.git("rev-parse", "--short", "HEAD"), r"^[0-9a-f]{4,}$")


class FullRefreshTests(ServerCase):
    """Refreshing everything in a subscription: checking it for new posts, then fetching every post's
    details again, with its progress and what changed."""

    def setUp(self):
        super().setUp()
        del self.post["estimated_minutes"]  # its length is its page's, as for most posts
        server.cache[self.post["url"]] = {"url": self.post["url"], "fetched": 1, "length_version": 1,
                                          "estimated_minutes": 1, "media": None}
        self.stack.enter_context(patch.object(server, "full_refreshes", {}))
        self.read = self.stack.enter_context(patch.object(server, "read_source", side_effect=lambda *a: (
            "feed", {"title": "Example", "feed_url": self.url, "items": [copy.deepcopy(self.post)]})))

    def test_fetches_details_it_has_and_says_what_changed(self):
        release = threading.Event()

        def fetch(url):
            release.wait(5)
            return {"url": url, "fetched": 2, "length_version": 1, "estimated_minutes": 229, "media": "video"}
        with patch.object(server, "schedule", REAL_SCHEDULE), patch.object(server, "fetch_metadata", side_effect=fetch):
            server.full_refresh_subscription(self.url)
            with server.lock:
                status = server.full_refresh_status(self.url)
            self.assertEqual((status["phase"], status["done"], status["total"]), ("details", 0, 1))
            release.set()
            self.assertTrue(server.full_refreshes[self.url]["batch"].wait(5))
        with server.lock:
            status = server.full_refresh_status(self.url)
        self.assertEqual((status["phase"], status["done"]), ("done", 1))
        change, = status["summary"]["changed"]
        self.assertEqual((change["before"]["minutes"], change["before"]["media"]), (1, "article"))
        self.assertEqual((change["after"]["minutes"], change["after"]["media"]), (229, "video"))
        self.assertEqual((status["summary"]["new"], status["summary"]["missing"]), (0, 0))

    def test_shown_with_the_subscription(self):
        self.assertIsNone(server.subscription_status()[0]["full_refresh"])
        with patch.object(server, "submit_once") as submit:
            self.assertTrue(server.start_full_refresh(self.url))
            self.assertFalse(server.start_full_refresh("https://elsewhere.example/feed"))
        submit.assert_called_once_with(server.full_refresh_subscription, self.url)
        server.full_refresh_subscription(self.url)
        self.assertEqual(server.subscription_status()[0]["full_refresh"]["phase"], "done")  # nothing pending

    def test_only_posts_whose_details_can_be_fetched(self):
        self.assertEqual(server.details_key({"url": "https://a.example/1"}), "https://a.example/1")
        self.assertEqual(server.details_key({"url": "https://y.example/1", "youtube": "abc", "kind": "subscription"}), "video:abc")
        self.assertIsNone(server.details_key({"url": "https://pod.example/2", "audio": "https://cdn.example/a.mp3"}))
        self.assertIsNone(server.details_key({"url": "https://jf.example/1", "jellyfin": {"id": 1}}))


class DailyLimitTests(ServerCase):
    """The daily limit on how many posts the subscriptions gain and lose (see server.admit_change)."""

    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(server, "DAILY_CHANGE_LIMIT", 3))

    def posts(self, *numbers):
        return [{"url": f"https://example.com/p{n}", "title": f"Post {n}", "published": 2_000_000 + n,
                 "estimated_minutes": 5} for n in numbers]

    def urls(self):
        return {p["url"] for p in server.subscriptions[self.url]["items"]}

    def test_a_day_s_posts_up_to_the_limit_are_saved_and_counted(self):
        self.refresh({"title": "Example", "items": self.posts(1, 2)})
        self.refresh({"title": "Example", "items": self.posts(3)})
        self.assertEqual(len(self.urls()), 4)
        self.assertEqual((server.daily_limit["added"], server.daily_limit["removed"]), (3, 0))
        self.assertIsNone(server.paused_now())
        server.daily_limit["day"] = "2000-01-01"  # a new day starts the count again
        self.refresh({"title": "Example", "items": self.posts(4, 5)})
        self.assertEqual(server.daily_limit["added"], 2)

    def test_past_the_limit_nothing_is_saved_and_every_subscription_waits(self):
        self.refresh({"title": "Example", "items": self.posts(1, 2, 3, 4)})
        self.assertEqual(self.urls(), {self.post["url"]})
        paused = server.paused_now()
        self.assertEqual(paused["subscriptions"], [{"url": self.url, "title": "Example", "added": 4, "removed": 0}])
        self.assertTrue(json.loads(server.LIMIT_FILE.read_text())["paused"])  # until you allow it, after a restart too
        with patch.object(server.feeds, "fetch") as fetch:  # no subscription is even checked meanwhile
            server.refresh_subscription(self.url)
        fetch.assert_not_called()
        self.assertEqual(server.feed("score")["paused"]["limit"], 3)

    def test_allowing_lets_that_change_through_once(self):
        self.refresh({"title": "Example", "items": self.posts(1, 2, 3, 4)})
        self.assertTrue(server.allow_paused())
        server.schedule_subscription.assert_called_once_with(self.url, force=True)
        self.refresh({"title": "Example", "items": self.posts(1, 2, 3, 4, 5)})  # one more since
        self.assertEqual(len(self.urls()), 6)
        self.assertEqual(server.daily_limit["added"], 1)  # beyond what you allowed, it counts
        self.assertFalse(server.allow_paused())  # not paused

    def test_what_you_allowed_one_subscription_isnt_anothers(self):
        self.refresh({"title": "Example", "items": self.posts(1, 2, 3, 4)})
        server.unsubscribe(self.url)  # instead of letting it through
        self.assertEqual(server.paused_now()["subscriptions"], [])
        self.assertTrue(server.allow_paused())
        self.assertEqual(server.daily_limit["allowance"], {})

    def test_removals_count_too(self):
        with patch.object(server, "DAILY_CHANGE_LIMIT", 100):
            self.refresh({"title": "Example", "items": self.posts(1, 2, 3, 4), "complete": True})
        server.daily_limit["added"] = 0
        self.refresh({"title": "Example", "items": [], "complete": True})  # a library that answers empty
        self.assertEqual(len(self.urls()), 4)
        self.assertEqual(server.paused_now()["subscriptions"][0]["removed"], 4)

    def test_older_videos_past_the_limit_load_again_once_allowed(self):
        server.subscriptions[self.url]["feed_url"] = "https://www.youtube.com/feeds/videos.xml?channel_id=UCabc"
        older = [{**p, "youtube": f"v{i}"} for i, p in enumerate(self.posts(1, 2, 3, 4))]
        with patch.object(server.feeds, "older_videos", return_value=older), \
             patch.object(server.feeds, "channel_playlists", return_value=[]):
            server.load_older(self.url)
            self.assertNotIn("older_loaded", server.subscriptions[self.url])
            self.assertTrue(server.paused_now())
            server.allow_paused()
            server.load_older(self.url)
        self.assertIn("older_loaded", server.subscriptions[self.url])
        self.assertEqual(len(self.urls()), 5)
