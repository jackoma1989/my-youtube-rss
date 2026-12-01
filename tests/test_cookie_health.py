import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from podcast_sync.cookie_health import (
    COOKIE_MAX_AGE_DAYS,
    COOKIE_WARN_THRESHOLD_DAYS,
    CookieHealth,
    assess_cookie,
    cookie_age_days,
    parse_cookie_login_time,
)
from scripts.douyin_cookie_import import (
    load_cookies,
    parse_json_export,
    to_cookie_header,
)


def make_cookie(login_ms: int, extra: str = "") -> str:
    """A cookie string that looks like a logged-in Douyin session."""
    base = (
        "sessionid=abc123; sessionid_ss=abc123; sid_tt=abc123; sid_guard=xyz789; "
        "ttwid=ttwidvalue; s_v_web_id=verifyvalue; UIFID=uifidvalue; "
        "passport_csrf_token=csrfvalue"
    )
    if login_ms:
        base += f"; login_time={login_ms}"
    if extra:
        base += f"; {extra}"
    return base


def ms_days_ago(days: float) -> int:
    return int((datetime.now(tz=timezone.utc) - timedelta(days=days)).timestamp() * 1000)


class TestCookieAge(unittest.TestCase):

    def test_login_time_is_read(self):
        ms = ms_days_ago(3)
        got = parse_cookie_login_time(make_cookie(ms))
        self.assertIsNotNone(got)
        self.assertAlmostEqual((datetime.now(tz=timezone.utc) - got).total_seconds() / 86400, 3, delta=0.01)

    def test_missing_login_time_is_unknown_not_expired(self):
        self.assertIsNone(parse_cookie_login_time(make_cookie(0)))
        self.assertIsNone(cookie_age_days(make_cookie(0)))

    def test_absent_cookie_is_unknown(self):
        self.assertIsNone(cookie_age_days(""))

    def test_age_is_measured_in_days(self):
        self.assertAlmostEqual(cookie_age_days(make_cookie(ms_days_ago(10))), 10, delta=0.01)

    def test_garbage_login_time_does_not_raise(self):
        self.assertIsNone(cookie_age_days("sessionid=a; login_time=not-a-number"))


class TestCookieHealth(unittest.TestCase):

    def test_fresh_logged_in_cookie_is_usable(self):
        h = assess_cookie(make_cookie(ms_days_ago(1)), logged_in=True)
        self.assertTrue(h.is_usable)
        self.assertFalse(h.is_expired)
        self.assertFalse(h.should_warn)
        self.assertIsNotNone(h.days_remaining)

    def test_logged_out_cookie_is_not_usable(self):
        """The failure that went unnoticed for 69 days."""
        h = assess_cookie(make_cookie(ms_days_ago(1)), logged_in=False)
        self.assertFalse(h.is_usable)
        self.assertFalse(h.is_expired, "a logged-out session is not the same as an aged one")

    def test_expired_cookie_is_not_usable(self):
        h = assess_cookie(make_cookie(ms_days_ago(COOKIE_MAX_AGE_DAYS + 1)), logged_in=True)
        self.assertTrue(h.is_expired)
        self.assertFalse(h.is_usable)
        self.assertLess(h.days_remaining, 0)

    def test_unknown_age_is_not_expired(self):
        h = assess_cookie(make_cookie(0), logged_in=True)
        self.assertFalse(h.is_expired)
        self.assertTrue(h.is_usable)

    def test_warn_fires_before_expiry(self):
        h = assess_cookie(make_cookie(ms_days_ago(COOKIE_MAX_AGE_DAYS - 1)), logged_in=True)
        self.assertTrue(h.should_warn)
        self.assertFalse(h.is_expired)

    def test_warn_stays_on_until_replaced(self):
        """The remedy is manual, so the reminder repeats rather than firing once."""
        for age in (COOKIE_MAX_AGE_DAYS - 1, COOKIE_MAX_AGE_DAYS - 10, COOKIE_MAX_AGE_DAYS + 5):
            h = assess_cookie(make_cookie(ms_days_ago(age)), logged_in=True)
            self.assertTrue(h.should_warn, f"age {age} should still remind")

    def test_warn_threshold_is_the_documented_one(self):
        h = assess_cookie(make_cookie(ms_days_ago(COOKIE_MAX_AGE_DAYS - COOKIE_WARN_THRESHOLD_DAYS + 1)), logged_in=True)
        self.assertTrue(h.should_warn)
        h2 = assess_cookie(make_cookie(ms_days_ago(COOKIE_MAX_AGE_DAYS - COOKIE_WARN_THRESHOLD_DAYS - 1)), logged_in=True)
        self.assertFalse(h2.should_warn)

    def test_no_warn_on_a_fresh_cookie(self):
        h = assess_cookie(make_cookie(ms_days_ago(2)), logged_in=True)
        self.assertFalse(h.should_warn)

    def test_summary_mentions_the_guest_state(self):
        h = assess_cookie(make_cookie(ms_days_ago(2)), logged_in=False, detail=" body:not_login_module")
        self.assertIn("访客", h.summary())


class TestCookieImport(unittest.TestCase):

    def test_json_export_list_shape(self):
        entries = [
            {"domain": ".douyin.com", "name": "sessionid", "value": "s1"},
            {"domain": ".douyin.com", "name": "UIFID", "value": "u1"},
            {"domain": ".example.com", "name": "other", "value": "x"},
        ]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "c.json"
            p.write_text(json.dumps(entries), encoding="utf-8")
            cookies = parse_json_export(p)
        self.assertEqual(cookies, {"sessionid": "s1", "UIFID": "u1"})

    def test_json_export_domain_mapping_shape(self):
        payload = {"cookies": [{"domain": ".douyin.com", "name": "sid_tt", "value": "t"}]}
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "c.json"
            p.write_text(json.dumps(payload), encoding="utf-8")
            cookies = parse_json_export(p)
        self.assertEqual(cookies, {"sid_tt": "t"})

    def test_flat_mapping_shape(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "c.json"
            p.write_text(json.dumps({"sessionid": "abc", "sid_tt": "def"}), encoding="utf-8")
            cookies = parse_json_export(p)
        self.assertEqual(cookies, {"sessionid": "abc", "sid_tt": "def"})

    def test_netscape_export(self):
        content = (
            "# Netscape HTTP Cookie File\n"
            ".douyin.com\tTRUE\t/\tTRUE\t17999999999\tsessionid\tabc123\n"
            ".other.com\tTRUE\t/\tTRUE\t17999999999\tfoo\tbar\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cookies.txt"
            p.write_text(content, encoding="utf-8")
            cookies = load_cookies(p)
        self.assertEqual(cookies, {"sessionid": "abc123"})

    def test_cookie_header_rendering(self):
        header = to_cookie_header({"a": "1", "b": "2"})
        self.assertEqual(header, "a=1; b=2")

    def test_imported_cookie_is_usable(self):
        entries = [
            {"domain": ".douyin.com", "name": n, "value": "v"}
            for n in ("sessionid", "sessionid_ss", "sid_tt", "sid_guard",
                      "ttwid", "s_v_web_id", "UIFID", "passport_csrf_token")
        ]
        entries.append({"domain": ".douyin.com", "name": "login_time",
                        "value": str(ms_days_ago(1))})
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "c.json"
            p.write_text(json.dumps(entries), encoding="utf-8")
            cookies = load_cookies(p)
        header = to_cookie_header(cookies)
        h = assess_cookie(header, logged_in=True)
        self.assertTrue(h.is_usable)


class TestLegacyAliasFeeds(unittest.TestCase):
    """A renamed channel's old feed URL still has subscribers."""

    def test_alias_feed_is_published(self):
        from unittest.mock import MagicMock
        from run_douyin_sync import publish_legacy_alias_feeds

        storage = MagicMock()
        storage.upload_channel_feed.return_value = "https://example/caijinglukou.xml"
        publish_legacy_alias_feeds("lukoudaye", "路口大爷", "<rss/>", storage)
        storage.upload_channel_feed.assert_called_once_with("caijinglukou", "<rss/>")

    def test_no_alias_means_no_upload(self):
        from unittest.mock import MagicMock
        from run_douyin_sync import publish_legacy_alias_feeds

        storage = MagicMock()
        publish_legacy_alias_feeds("cuiyutao", "崔玉涛", "<rss/>", storage)
        storage.upload_channel_feed.assert_not_called()

    def test_alias_failure_does_not_raise(self):
        """One failing alias must not take the whole channel down."""
        from unittest.mock import MagicMock
        from run_douyin_sync import publish_legacy_alias_feeds

        storage = MagicMock()
        storage.upload_channel_feed.side_effect = RuntimeError("R2 down")
        publish_legacy_alias_feeds("lukoudaye", "路口大爷", "<rss/>", storage)  # must not raise


class TestLoginStateDetection(unittest.TestCase):
    """The two markers Douyin uses to say "you are not signed in"."""

    def test_body_marker_is_read(self):
        from podcast_sync.douyin_fetcher import DouyinFetcher
        f = DouyinFetcher(cookie=make_cookie(ms_days_ago(1)))
        f._inspect_login_state({"not_login_module": {"code": 1}}, {})
        self.assertFalse(f.logged_in)
        self.assertIn("not_login_module", f.login_check_detail)

    def test_header_marker_is_read(self):
        from podcast_sync.douyin_fetcher import DouyinFetcher
        f = DouyinFetcher(cookie=make_cookie(ms_days_ago(1)))
        f._inspect_login_state({}, {"whale-decision-custom": "black_no_login"})
        self.assertFalse(f.logged_in)
        self.assertIn("black_no_login", f.login_check_detail)

    def test_clean_response_is_logged_in(self):
        from podcast_sync.douyin_fetcher import DouyinFetcher
        f = DouyinFetcher(cookie=make_cookie(ms_days_ago(1)))
        f._inspect_login_state({"status_code": 0}, {"content-type": "application/json"})
        self.assertTrue(f.logged_in)
        self.assertEqual(f.login_check_detail, "")

    def test_empty_cookie_is_not_logged_in(self):
        from podcast_sync.douyin_fetcher import DouyinFetcher
        f = DouyinFetcher(cookie="")
        self.assertIsNone(f.logged_in)


if __name__ == "__main__":
    unittest.main()
