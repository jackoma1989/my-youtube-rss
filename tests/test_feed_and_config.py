import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from podcast_sync.config import ChannelConfig, Config, sanitize_channel_id
from podcast_sync.feed import PodcastChannel, PodcastEpisode, PodcastTranscript, generate_podcast_rss, format_duration, validate_podcast_rss
from podcast_sync.youtube import sanitize_vtt_file


class TestPodcastSync(unittest.TestCase):
    def test_duration_formatter(self):
        self.assertEqual(format_duration(45), "00:45")
        self.assertEqual(format_duration(125), "02:05")
        self.assertEqual(format_duration(3665), "01:01:05")

    def test_rss_generation(self):
        ep1 = PodcastEpisode(
            video_id="dQw4w9WgXcQ",
            title="Test Episode 1",
            description="A classic music video.",
            pub_date=datetime(2026, 9, 16, 12, 0, 0, tzinfo=timezone.utc),
            duration_seconds=212,
            audio_filename="audio/test/dQw4w9WgXcQ.m4a",
            audio_url="https://podcast.example.com/audio/test/dQw4w9WgXcQ.m4a",
            file_size_bytes=3456789,
            thumbnail_url="https://img.youtube.com/vi/dQw4w9WgXcQ/maxresdefault.jpg",
            webpage_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        )

        channel = PodcastChannel(
            title="My Tech Show",
            link="https://www.youtube.com/@mytechshow",
            description="Tech talk.",
            author="Tech Host",
            image_url="https://podcast.example.com/cover.jpg",
            language="zh-cn",
            category="Technology",
            episodes=[ep1],
        )

        xml_output = generate_podcast_rss(channel)

        root = ET.fromstring(xml_output)
        self.assertEqual(root.tag, "rss")
        self.assertEqual(root.attrib.get("version"), "2.0")

        channel_elem = root.find("channel")
        self.assertIsNotNone(channel_elem)
        self.assertEqual(channel_elem.find("title").text, "My Tech Show")

        itunes_ns = "http://www.itunes.com/dtds/podcast-1.0.dtd"
        author_elem = channel_elem.find(f"{{{itunes_ns}}}author")
        self.assertEqual(author_elem.text, "Tech Host")

        item = channel_elem.find("item")
        self.assertIsNotNone(item)
        enclosure = item.find("enclosure")
        self.assertEqual(enclosure.attrib["url"], ep1.audio_url)
        self.assertEqual(enclosure.attrib["type"], "audio/x-m4a")

    def test_transcript_rss_and_sanitization(self):
        # 1. Test VTT sanitization
        with tempfile.NamedTemporaryFile("w+", suffix=".vtt", delete=False, encoding="utf-8") as tmp:
            tmp.write("WEBVTT\nKind: captions\nLanguage: zh-Hans\n\n00:00.000 --> 00:05.000\nHello\n")
            tmp_path = Path(tmp.name)

        try:
            sanitize_vtt_file(tmp_path)
            content = tmp_path.read_text(encoding="utf-8")
            self.assertIn("WEBVTT", content)
            self.assertNotIn("Kind: captions", content)
            self.assertNotIn("Language: zh-Hans", content)
            self.assertIn("00:00.000 --> 00:05.000", content)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

        # 2. Test RSS transcript generation without rel="captions" and with show notes links
        ep = PodcastEpisode(
            video_id="test12345",
            title="Episode with Transcript",
            description="Episode discussion details.",
            pub_date=datetime(2026, 9, 16, 12, 0, 0, tzinfo=timezone.utc),
            duration_seconds=120,
            audio_filename="audio/test/test12345.m4a",
            audio_url="https://podcast.example.com/audio/test/test12345.m4a",
            file_size_bytes=1000,
            transcripts=[
                PodcastTranscript(
                    url="https://podcast.example.com/transcripts/test/test12345.zh-Hans.vtt",
                    type="text/vtt",
                    language="zh-CN",
                )
            ],
        )

        ch = PodcastChannel(
            title="Channel",
            link="https://example.com",
            description="Desc",
            author="Author",
            image_url="https://example.com/img.jpg",
            episodes=[ep],
        )

        xml = generate_podcast_rss(ch)
        root = ET.fromstring(xml)
        item = root.find("channel/item")
        self.assertIsNotNone(item)

        # Check podcast:transcript tag
        podcast_ns = "https://podcastindex.org/namespace/1.0"
        transcript_tag = item.find(f"{{{podcast_ns}}}transcript")
        self.assertIsNotNone(transcript_tag)
        self.assertEqual(transcript_tag.attrib["url"], "https://podcast.example.com/transcripts/test/test12345.zh-Hans.vtt")
        self.assertEqual(transcript_tag.attrib["type"], "text/vtt")
        self.assertEqual(transcript_tag.attrib["language"], "zh-CN")
        # Audio transcript should NOT have rel="captions"
        self.assertNotIn("rel", transcript_tag.attrib)

        # Check episode description show notes link
        desc = item.find("description").text
        self.assertIn("📝 字幕/文稿在线阅读：", desc)
        self.assertIn("https://podcast.example.com/transcripts/test/test12345.zh-Hans.vtt", desc)
        self.assertIn("简体中文字幕 (WebVTT)", desc)

    def test_channel_sanitization(self):
        self.assertEqual(sanitize_channel_id("Wang-ZhiAn_123"), "wang-zhian_123")
        self.assertEqual(sanitize_channel_id("@channel!#$"), "channel")

    def test_multi_channel_config_loading(self):
        data = [
            {"id": "channel1", "url": "https://www.youtube.com/@ch1", "max_episodes": 10},
            {"id": "channel2", "url": "https://www.youtube.com/@ch2", "category": "News"},
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump(data, tmp)
            tmp_path = Path(tmp.name)

        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("YOUTUBE_CHANNEL_URL")}
        with patch.dict(os.environ, clean_env, clear=True):
            try:
                cfg = Config.from_env(env_path=Path("nonexistent.env"), channels_file=tmp_path)
                cfg.dry_run = True
                cfg.validate()
                self.assertEqual(len(cfg.channels), 2)
                self.assertEqual(cfg.channels[0].id, "channel1")
                self.assertEqual(cfg.channels[0].max_episodes, 10)
                self.assertEqual(cfg.channels[1].category, "News")
                self.assertEqual(cfg.channels[1].max_episodes, 15)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink()

    def test_channel_manifest_isolation(self):
        from podcast_sync.storage import StorageManager
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            cfg = Config(dry_run=True, output_dir=tmp_path)
            storage = StorageManager(cfg)

            channel_dir = tmp_path / "chaijing2023"
            channel_dir.mkdir(parents=True, exist_ok=True)

            # Manifest containing one contaminated root episode and one valid channel episode
            test_episodes = [
                {
                    "video_id": "2exrmt3_Z-M",
                    "title": "Legacy Root Video",
                    "description": "Legacy",
                    "pub_date": "2026-09-16T12:00:00+00:00",
                    "duration_seconds": 120,
                    "audio_filename": "audio/2exrmt3_Z-M.m4a",
                    "audio_url": "https://podcast.example.com/audio/2exrmt3_Z-M.m4a",
                    "file_size_bytes": 1000,
                    "thumbnail_url": "",
                    "webpage_url": "",
                },
                {
                    "video_id": "valid123",
                    "title": "Chai Jing Video",
                    "description": "Chai Jing",
                    "pub_date": "2026-09-16T13:00:00+00:00",
                    "duration_seconds": 300,
                    "audio_filename": "audio/chaijing2023/valid123.m4a",
                    "audio_url": "https://podcast.example.com/audio/chaijing2023/valid123.m4a",
                    "file_size_bytes": 2000,
                    "thumbnail_url": "",
                    "webpage_url": "",
                },
            ]

            with open(channel_dir / "episodes.json", "w", encoding="utf-8") as f:
                json.dump(test_episodes, f)

            loaded = storage.load_episodes_manifest("chaijing2023")
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].video_id, "valid123")
            self.assertEqual(loaded[0].audio_filename, "audio/chaijing2023/valid123.m4a")

    def test_ignored_videos_management(self):
        from podcast_sync.storage import StorageManager
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            cfg = Config(dry_run=True, output_dir=tmp_path)
            storage = StorageManager(cfg)

            # Initially empty
            ignored = storage.load_ignored_videos("wangzhian")
            self.assertEqual(len(ignored), 0)

            # Mark a members-only video
            storage.mark_video_ignored(
                channel_id="wangzhian",
                video_id="member_video_1",
                reason="members_only",
                title="Member Only Episode",
                error="This video is available to this channel's members",
            )

            # Verify persisted and reloaded
            reloaded = storage.load_ignored_videos("wangzhian")
            self.assertIn("member_video_1", reloaded)
            self.assertEqual(reloaded["member_video_1"]["reason"], "members_only")
            self.assertEqual(reloaded["member_video_1"]["title"], "Member Only Episode")
            self.assertEqual(reloaded["member_video_1"]["check_count"], 1)

            # Mark again with incremented count
            storage.mark_video_ignored(
                channel_id="wangzhian",
                video_id="member_video_1",
                reason="members_only",
                title="Member Only Episode",
                error="Still members only",
                check_count=2,
            )
            reloaded2 = storage.load_ignored_videos("wangzhian")
            self.assertEqual(reloaded2["member_video_1"]["check_count"], 2)

            # Unmark video (when transitioning to public)
            storage.unmark_video_ignored("wangzhian", "member_video_1")
            reloaded3 = storage.load_ignored_videos("wangzhian")
            self.assertNotIn("member_video_1", reloaded3)

    def test_validate_podcast_rss(self):
        ep = PodcastEpisode(
            video_id="abc1234",
            title="Episode 1",
            description="Good show",
            pub_date=datetime(2026, 9, 16, 12, 0, 0, tzinfo=timezone.utc),
            duration_seconds=120,
            audio_filename="audio/test_ch/abc1234.m4a",
            audio_url="https://podcast.example.com/audio/test_ch/abc1234.m4a",
            file_size_bytes=1024,
            thumbnail_url=None,
            webpage_url="https://www.youtube.com/watch?v=abc1234",
        )
        ch = PodcastChannel(
            title="Test Show",
            link="https://www.youtube.com/@test_ch",
            description="Test Description",
            author="Test Host",
            image_url="https://podcast.example.com/cover.jpg",
            episodes=[ep],
        )

        valid_xml = generate_podcast_rss(ch)

        # 1. Valid feed passes
        res = validate_podcast_rss(valid_xml, channel_id="test_ch", expected_count=1)
        self.assertTrue(res["valid"])
        self.assertEqual(res["episodes_count"], 1)

        # 2. Cross-channel enclosure URL raises error
        with self.assertRaises(ValueError) as ctx:
            validate_podcast_rss(valid_xml, channel_id="wrong_ch", expected_count=1)
        self.assertIn("Enclosure URL validation failed", str(ctx.exception))

        # 3. Episode count mismatch raises error
        with self.assertRaises(ValueError) as ctx:
            validate_podcast_rss(valid_xml, channel_id="test_ch", expected_count=2)
        self.assertIn("Episode count mismatch", str(ctx.exception))

        # 4. Malformed XML raises error
        with self.assertRaises(ValueError):
            validate_podcast_rss("<rss><unclosed>", channel_id="test_ch")

    def test_env_secret_precedence(self):
        import os
        # channels.json has 2 channels
        data = [
            {"id": "channel1", "url": "https://www.youtube.com/@ch1", "name": "Channel 1"},
            {"id": "channel2", "url": "https://www.youtube.com/@ch2", "name": "Channel 2"},
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump(data, tmp)
            tmp_path = Path(tmp.name)

        orig_env = dict(os.environ)
        try:
            # User only has YOUTUBE_CHANNEL_URL for ch1 (ch2 deleted from secret)
            os.environ["YOUTUBE_CHANNEL_URL"] = "https://www.youtube.com/@ch1"
            if "YOUTUBE_CHANNEL_URL_2" in os.environ:
                del os.environ["YOUTUBE_CHANNEL_URL_2"]

            cfg = Config.from_env(channels_file=tmp_path)
            # Only ch1 should be active
            self.assertEqual(len(cfg.channels), 1)
            self.assertEqual(cfg.channels[0].id, "channel1")
            self.assertEqual(cfg.channels[0].name, "Channel 1")
        finally:
            os.environ.clear()
            os.environ.update(orig_env)
            if tmp_path.exists():
                tmp_path.unlink()

    def test_unsubscribed_feed_removal_preserves_audio(self):
        from podcast_sync.storage import StorageManager
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            cfg = Config(dry_run=True, output_dir=tmp_path)
            storage = StorageManager(cfg)

            ch_dir = tmp_path / "dashibingfa"
            ch_dir.mkdir(parents=True, exist_ok=True)
            manifest_file = ch_dir / "episodes.json"
            manifest_file.write_text("[]", encoding="utf-8")

            # Feed XML
            feed_file = tmp_path / "dashibingfa.xml"
            feed_file.write_text("<rss></rss>", encoding="utf-8")

            # Audio file
            audio_dir = tmp_path / "audio" / "dashibingfa"
            audio_dir.mkdir(parents=True, exist_ok=True)
            audio_file = audio_dir / "episode1.m4a"
            audio_file.write_text("fake audio content", encoding="utf-8")

            # 1. list_persisted_channels detects dashibingfa
            persisted = storage.list_persisted_channels()
            self.assertIn("dashibingfa", persisted)

            # 2. remove_channel_feed removes dashibingfa.xml
            storage.remove_channel_feed("dashibingfa")
            self.assertFalse(feed_file.exists())

            # 3. Audio file and manifest are strictly PRESERVED!
            self.assertTrue(audio_file.exists())
            self.assertTrue(manifest_file.exists())

    def test_telegram_notification_formatting_and_fallback(self):
        from unittest.mock import patch, MagicMock
        import io
        from podcast_sync.notifier import send_new_episode_notification, send_telegram_message

        ep = PodcastEpisode(
            video_id="test1234",
            title="<Special> Episode & Title",
            description="Sample",
            pub_date=datetime(2026, 9, 17, 10, 0, 0, tzinfo=timezone.utc),
            duration_seconds=3665,
            audio_filename="audio/wangzhian/test1234.m4a",
            audio_url="https://podcast.example.com/audio/wangzhian/test1234.m4a",
            file_size_bytes=123456,
            thumbnail_url="",
            webpage_url="https://www.youtube.com/watch?v=test1234",
        )

        # 1. Test empty credentials returns None safely
        self.assertIsNone(send_new_episode_notification("", "", "王局", ep))

        # 2. Test successful delivery
        fake_response = MagicMock()
        fake_response.read.return_value = json.dumps({"ok": True, "result": {"message_id": 999}}).encode("utf-8")
        fake_response.__enter__.return_value = fake_response

        with patch("urllib.request.urlopen", return_value=fake_response) as mock_urlopen:
            res = send_new_episode_notification(
                bot_token="fake_token",
                chat_id="fake_chat",
                channel_title="王局拍案",
                episode=ep,
                feed_url="https://podcast.hemajia.fun/wangzhian.xml",
            )
            self.assertIsNotNone(res)
            self.assertTrue(res.get("ok"))
            self.assertEqual(mock_urlopen.call_count, 1)

            # Inspect request payload
            req = mock_urlopen.call_args[0][0]
            req_data = json.loads(req.data.decode("utf-8"))
            self.assertEqual(req_data["chat_id"], "fake_chat")
            self.assertEqual(req_data["parse_mode"], "HTML")
            self.assertIn("&lt;Special&gt; Episode &amp; Title", req_data["text"])
            self.assertIn("01:01:05", req_data["text"])
            self.assertIn("https://podcast.hemajia.fun/wangzhian.xml", req_data["text"])

        # 3. Test fallback to plain text when HTML fails
        with patch("urllib.request.urlopen", side_effect=[Exception("400 Bad Request"), fake_response]) as mock_retry:
            res = send_telegram_message("fake_token", "fake_chat", "test text")
            self.assertIsNotNone(res)
            self.assertEqual(mock_retry.call_count, 2)
            # Second call should not have parse_mode
            fallback_req = mock_retry.call_args_list[1][0][0]
            fallback_data = json.loads(fallback_req.data.decode("utf-8"))
            self.assertNotIn("parse_mode", fallback_data)

    def test_youtube_format_prioritizes_native_m4a(self):
        import inspect
        from podcast_sync.youtube import YouTubeFetcher
        src = inspect.getsource(YouTubeFetcher.download_audio_for_video)
        self.assertIn("ba[ext=m4a]/ba[acodec^=mp4a]/bestaudio/best", src)

    def test_transcript_data_model_and_rss(self):
        from podcast_sync.feed import PodcastTranscript

        t_zh = PodcastTranscript(
            url="https://podcast.hemajia.fun/transcripts/wangzhian/v123.zh-Hans.vtt",
            type="text/vtt",
            language="zh-CN",
            rel="captions",
        )
        t_en = PodcastTranscript(
            url="https://podcast.hemajia.fun/transcripts/wangzhian/v123.en.vtt",
            type="text/vtt",
            language="en",
            rel="captions",
        )

        ep = PodcastEpisode(
            video_id="v123",
            title="Episode with Transcripts",
            description="Testing transcripts",
            pub_date=datetime(2026, 9, 17, 10, 0, 0, tzinfo=timezone.utc),
            duration_seconds=120,
            audio_filename="audio/wangzhian/v123.m4a",
            audio_url="https://podcast.hemajia.fun/audio/wangzhian/v123.m4a",
            file_size_bytes=100000,
            transcripts=[t_zh, t_en],
        )

        # 1. Test serialization and deserialization
        d = ep.to_dict()
        self.assertIn("transcripts", d)
        self.assertEqual(len(d["transcripts"]), 2)
        self.assertEqual(d["transcripts"][0]["language"], "zh-CN")

        restored_ep = PodcastEpisode.from_dict(d)
        self.assertEqual(len(restored_ep.transcripts), 2)
        self.assertEqual(restored_ep.transcripts[0].url, t_zh.url)

        # 2. Test backward compatibility when transcripts field is missing
        del d["transcripts"]
        legacy_ep = PodcastEpisode.from_dict(d)
        self.assertEqual(legacy_ep.transcripts, [])

        # 3. Test RSS XML generation contains <podcast:transcript>
        ch = PodcastChannel(
            title="Test Show",
            link="https://www.youtube.com/@wangzhian",
            description="Description",
            author="Host",
            image_url="https://podcast.hemajia.fun/cover.jpg",
            episodes=[ep],
        )
        xml_output = generate_podcast_rss(ch)
        self.assertIn("xmlns:podcast=\"https://podcastindex.org/namespace/1.0\"", xml_output)
        self.assertIn("<podcast:transcript", xml_output)
        self.assertIn("url=\"https://podcast.hemajia.fun/transcripts/wangzhian/v123.zh-Hans.vtt\"", xml_output)
        self.assertIn("type=\"text/vtt\"", xml_output)
        self.assertIn("language=\"zh-CN\"", xml_output)

        # 4. Test RSS validation succeeds
        val_res = validate_podcast_rss(xml_output, channel_id="wangzhian", expected_count=1)
        self.assertTrue(val_res["valid"])

    def test_transcript_storage_operations(self):
        from podcast_sync.storage import StorageManager
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            cfg = Config(dry_run=True, output_dir=tmp_path, r2_public_url="https://podcast.hemajia.fun")
            storage = StorageManager(cfg)

            dummy_vtt = tmp_path / "v123.zh-Hans.vtt"
            dummy_vtt.write_text("WEBVTT\n00:00:00.000 --> 00:00:05.000\nHello", encoding="utf-8")

            url = storage.upload_transcript(dummy_vtt, "wangzhian", "v123", "zh-Hans")
            self.assertEqual(url, "https://podcast.hemajia.fun/transcripts/wangzhian/v123.zh-Hans.vtt")

    def test_youtube_subtitles_disabled(self):
        from podcast_sync.youtube import YouTubeFetcher
        cfg = Config(dry_run=True)
        yt = YouTubeFetcher(cfg)

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            subs = yt.fetch_subtitles_for_video("vid1", tmp_path)
            self.assertEqual(subs, [])

    def test_subtitles_disabled_in_sync_single_channel(self):
        from unittest.mock import MagicMock
        from podcast_sync.main import sync_single_channel
        from podcast_sync.storage import StorageManager
        from podcast_sync.youtube import YouTubeFetcher

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            cfg = Config(dry_run=True, output_dir=tmp_path, r2_public_url="https://podcast.hemajia.fun")
            channel_cfg = ChannelConfig(id="testch", url="https://www.youtube.com/@testch")

            # Create an existing episode with NO transcripts
            existing_ep = PodcastEpisode(
                video_id="existing_1",
                title="Existing Episode",
                description="Desc",
                pub_date=datetime(2026, 9, 17, 8, 0, 0, tzinfo=timezone.utc),
                duration_seconds=180,
                audio_filename="audio/testch/existing_1.m4a",
                audio_url="https://podcast.hemajia.fun/audio/testch/existing_1.m4a",
                file_size_bytes=5000,
                transcripts=[],
            )

            # Mock storage
            storage = StorageManager(cfg)
            storage.load_episodes_manifest = MagicMock(return_value=[existing_ep])
            storage.load_ignored_videos = MagicMock(return_value={})
            storage.cleanup_orphan_and_expired_audio = MagicMock()
            storage.cleanup_orphan_and_expired_transcripts = MagicMock()
            storage.save_episodes_manifest = MagicMock()
            storage.upload_channel_feed = MagicMock(return_value="https://podcast.hemajia.fun/testch.xml")

            # Mock youtube
            yt = YouTubeFetcher(cfg)
            yt.get_channel_info_and_entries = MagicMock(return_value=(
                {"title": "Test Show", "link": "https://www.youtube.com/@testch", "description": "Desc", "author": "Host", "image_url": ""},
                [{"id": "existing_1", "title": "Existing Episode"}]
            ))
            yt.fetch_subtitles_for_video = MagicMock(return_value=[])

            res = sync_single_channel(channel_cfg, cfg, storage, yt)
            self.assertEqual(res["total"], 1)
            # Subtitle backfill is completely disabled: fetch_subtitles_for_video is NEVER called
            self.assertEqual(yt.fetch_subtitles_for_video.call_count, 0)
            self.assertEqual(existing_ep.transcripts, [])

    def test_notifier_omits_subtitles(self):
        from podcast_sync.notifier import _format_episode_plain, _format_episode_feishu_markdown

        ep = PodcastEpisode(
            video_id="ep1",
            title="Episode 1",
            description="Desc",
            pub_date=datetime(2026, 9, 17, 8, 0, 0, tzinfo=timezone.utc),
            duration_seconds=180,
            audio_filename="audio/test/ep1.m4a",
            audio_url="https://podcast.hemajia.fun/audio/test/ep1.m4a",
            file_size_bytes=5000,
            transcripts=[],
        )

        plain_text = _format_episode_plain("YouTube", "频道", "测试频道", ep, "https://podcast.hemajia.fun/feed.xml")
        feishu_text = _format_episode_feishu_markdown("YouTube", "频道", "测试频道", ep, "https://podcast.hemajia.fun/feed.xml")

        self.assertNotIn("字幕", plain_text)
        self.assertNotIn("字幕", feishu_text)

    def test_wechat_and_dual_notifications(self):
        from unittest.mock import patch, MagicMock
        from podcast_sync.notifier import (
            send_wechat_message,
            send_dual_episode_notification,
            send_new_episode_notification,
            send_douyin_episode_notification,
            send_bilibili_episode_notification,
        )

        ep = PodcastEpisode(
            video_id="test_ep_dual",
            title="Dual Notification Episode",
            description="Sample description",
            pub_date=datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc),
            duration_seconds=600,
            audio_filename="audio/test/test_ep_dual.m4a",
            audio_url="https://podcast.example.com/audio/test/test_ep_dual.m4a",
            file_size_bytes=10240,
            thumbnail_url="",
            webpage_url="https://www.youtube.com/watch?v=test_ep_dual",
        )

        # 1. Test send_wechat_message without credentials returns None
        self.assertIsNone(send_wechat_message("", "", "test"))

        # 2. Test send_wechat_message successful mock
        fake_wechat_resp = MagicMock()
        fake_wechat_resp.read.return_value = json.dumps({"ret": 0, "message_id": "wx_msg_123"}).encode("utf-8")
        fake_wechat_resp.__enter__.return_value = fake_wechat_resp

        with patch("urllib.request.urlopen", return_value=fake_wechat_resp) as mock_wx:
            res_wx = send_wechat_message(
                bot_token="test_wx_token",
                user_id="test_user@im.wechat",
                text="新单集更新！",
                title="测试标题",
                context_token="test_ctx",
            )
            self.assertIsNotNone(res_wx)
            self.assertEqual(res_wx.get("message_id"), "wx_msg_123")
            # Verify headers and payload
            req = mock_wx.call_args[0][0]
            self.assertEqual(req.headers.get("Authorizationtype"), "ilink_bot_token")
            self.assertEqual(req.headers.get("Authorization"), "Bearer test_wx_token")
            payload = json.loads(req.data.decode("utf-8"))
            self.assertEqual(payload["msg"]["to_user_id"], "test_user@im.wechat")
            self.assertEqual(payload["msg"]["context_token"], "test_ctx")

        # 3. Test dual notification: both Telegram and WeChat triggered in parallel
        fake_tg_resp = MagicMock()
        fake_tg_resp.read.return_value = json.dumps({"ok": True, "result": {"message_id": 888}}).encode("utf-8")
        fake_tg_resp.__enter__.return_value = fake_tg_resp

        def fake_urlopen_dispatcher(req, *args, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
            if "telegram.org" in url:
                return fake_tg_resp
            else:
                return fake_wechat_resp

        with patch("urllib.request.urlopen", side_effect=fake_urlopen_dispatcher) as mock_dual:
            dual_res = send_dual_episode_notification(
                platform="youtube",
                creator_name="测试频道",
                episode=ep,
                feed_url="https://podcast.example.com/feed.xml",
                telegram_bot_token="tg_tok",
                telegram_chat_id="tg_chat",
                wechat_bot_token="wx_tok",
                wechat_user_id="wx_user@im.wechat",
            )
            self.assertIsNotNone(dual_res["telegram"])
            self.assertIsNotNone(dual_res["wechat"])
            self.assertEqual(mock_dual.call_count, 2)

        # 4. Test fault tolerance: Telegram fails but WeChat still delivers successfully
        def tg_fails_wx_succeeds(req, *args, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
            if "telegram.org" in url:
                raise Exception("Telegram Connection Timeout")
            return fake_wechat_resp

        with patch("urllib.request.urlopen", side_effect=tg_fails_wx_succeeds):
            fault_res = send_dual_episode_notification(
                platform="bilibili",
                creator_name="影视飓风",
                episode=ep,
                feed_url="https://podcast.example.com/tim.xml",
                telegram_bot_token="tg_tok",
                telegram_chat_id="tg_chat",
                wechat_bot_token="wx_tok",
                wechat_user_id="wx_user@im.wechat",
            )
            self.assertIsNone(fault_res["telegram"])
            self.assertIsNotNone(fault_res["wechat"])

        # 5. Test Config integration via send_new_episode_notification wrapper
        test_cfg = Config(
            dry_run=True,
            telegram_bot_token="cfg_tg_token",
            telegram_chat_id="cfg_tg_chat",
            wechat_bot_token="cfg_wx_token",
            wechat_user_id="cfg_wx_user",
        )
        with patch("podcast_sync.notifier.send_dual_episode_notification") as mock_disp:
            mock_disp.return_value = {"telegram": {"ok": True}, "wechat": {"ret": 0}, "feishu": None}
            res_wrap = send_new_episode_notification(
                channel_title="YouTube Channel",
                episode=ep,
                feed_url="https://podcast.example.com/yt.xml",
                config=test_cfg,
            )
            self.assertIsNotNone(res_wrap)
            mock_disp.assert_called_once()
            call_kw = mock_disp.call_args[1]
            self.assertEqual(call_kw["telegram_bot_token"], "cfg_tg_token")
            self.assertEqual(call_kw["wechat_bot_token"], "cfg_wx_token")
            self.assertEqual(call_kw["wechat_user_id"], "cfg_wx_user")

    def test_feishu_and_triple_channel_notifications(self):
        from unittest.mock import patch, MagicMock
        from podcast_sync.notifier import (
            get_feishu_tenant_access_token,
            send_feishu_message,
            send_dual_episode_notification,
            send_new_episode_notification,
        )

        ep = PodcastEpisode(
            video_id="test_ep_feishu",
            title="Feishu Notification Episode",
            description="Testing Feishu card message",
            pub_date=datetime(2026, 10, 15, 10, 0, 0, tzinfo=timezone.utc),
            duration_seconds=360,
            audio_filename="audio/test/test_ep_feishu.m4a",
            audio_url="https://podcast.example.com/audio/test/test_ep_feishu.m4a",
            file_size_bytes=8192,
            thumbnail_url="",
            webpage_url="https://www.youtube.com/watch?v=test_ep_feishu",
        )

        # 1. Missing credentials returns None
        self.assertIsNone(get_feishu_tenant_access_token("", ""))
        self.assertIsNone(send_feishu_message(app_id="app", app_secret="sec", receive_id=""))

        # 2. Test get_feishu_tenant_access_token
        fake_token_resp = MagicMock()
        fake_token_resp.read.return_value = json.dumps({"code": 0, "tenant_access_token": "t-dummy-token"}).encode("utf-8")
        fake_token_resp.__enter__.return_value = fake_token_resp

        with patch("urllib.request.urlopen", return_value=fake_token_resp):
            tok = get_feishu_tenant_access_token("cli_test", "sec_test")
            self.assertEqual(tok, "t-dummy-token")

        # 3. Test send_feishu_message via OpenAPI with interactive card
        fake_msg_resp = MagicMock()
        fake_msg_resp.read.return_value = json.dumps({"code": 0, "msg": "ok", "data": {"message_id": "om_123"}}).encode("utf-8")
        fake_msg_resp.__enter__.return_value = fake_msg_resp

        def urlopen_feishu(req, *args, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
            if "tenant_access_token" in url:
                return fake_token_resp
            return fake_msg_resp

        with patch("urllib.request.urlopen", side_effect=urlopen_feishu) as mock_fs:
            res_fs = send_feishu_message(
                app_id="cli_test",
                app_secret="sec_test",
                receive_id="oc_ed8e3ca546c71c1b91d445a7b68a472d",
                text="播客新单集已同步！",
                title="📻 新单集上线",
            )
            self.assertIsNotNone(res_fs)
            self.assertEqual(res_fs.get("code"), 0)
            self.assertEqual(mock_fs.call_count, 2)
            # Verify message request
            msg_req = mock_fs.call_args_list[1][0][0]
            self.assertIn("receive_id_type=chat_id", msg_req.full_url if hasattr(msg_req, "full_url") else msg_req.get_full_url())
            payload = json.loads(msg_req.data.decode("utf-8"))
            self.assertEqual(payload["msg_type"], "interactive")
            self.assertEqual(payload["receive_id"], "oc_ed8e3ca546c71c1b91d445a7b68a472d")

        # 4. Test Webhook mode
        fake_webhook_resp = MagicMock()
        fake_webhook_resp.read.return_value = json.dumps({"StatusCode": 0, "msg": "success"}).encode("utf-8")
        fake_webhook_resp.__enter__.return_value = fake_webhook_resp

        with patch("urllib.request.urlopen", return_value=fake_webhook_resp):
            res_wh = send_feishu_message(
                webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/fake",
                text="Webhook test",
            )
            self.assertIsNotNone(res_wh)

        # 5. Test Triple-channel dispatch: Telegram + WeChat + Feishu
        def triple_dispatcher(req, *args, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
            if "telegram.org" in url:
                tg_mock = MagicMock()
                tg_mock.read.return_value = json.dumps({"ok": True}).encode("utf-8")
                tg_mock.__enter__.return_value = tg_mock
                return tg_mock
            elif "ilinkai.weixin.qq.com" in url:
                wx_mock = MagicMock()
                wx_mock.read.return_value = json.dumps({"ret": 0, "message_id": "wx_999"}).encode("utf-8")
                wx_mock.__enter__.return_value = wx_mock
                return wx_mock
            elif "tenant_access_token" in url:
                return fake_token_resp
            else:
                return fake_msg_resp

        with patch("urllib.request.urlopen", side_effect=triple_dispatcher) as mock_triple:
            triple_res = send_dual_episode_notification(
                platform="youtube",
                creator_name="测试频道",
                episode=ep,
                feed_url="https://podcast.example.com/feed.xml",
                telegram_bot_token="tg_tok",
                telegram_chat_id="tg_chat",
                wechat_bot_token="wx_tok",
                wechat_user_id="wx_user@im.wechat",
                feishu_app_id="cli_test",
                feishu_app_secret="sec_test",
                feishu_receive_id="oc_test_chat",
            )
            self.assertIsNotNone(triple_res["telegram"])
            self.assertIsNotNone(triple_res["wechat"])
            self.assertIsNotNone(triple_res["feishu"])
            self.assertEqual(mock_triple.call_count, 4)  # 1 tg + 1 wx + 1 fs token + 1 fs msg

        # 6. Test Config auto-resolution with Feishu
        test_cfg = Config(
            dry_run=True,
            feishu_app_id="cli_cfg",
            feishu_app_secret="sec_cfg",
            feishu_receive_id="oc_cfg",
        )
        with patch("podcast_sync.notifier.send_dual_episode_notification") as mock_disp:
            mock_disp.return_value = {"telegram": None, "wechat": None, "feishu": {"code": 0}}
            res_wrap = send_new_episode_notification(
                channel_title="YouTube Channel",
                episode=ep,
                feed_url="https://podcast.example.com/yt.xml",
                config=test_cfg,
            )
            self.assertIsNotNone(res_wrap)
            mock_disp.assert_called_once()
            call_kw = mock_disp.call_args[1]
            self.assertEqual(call_kw["feishu_app_id"], "cli_cfg")
            self.assertEqual(call_kw["feishu_app_secret"], "sec_cfg")
            self.assertEqual(call_kw["feishu_receive_id"], "oc_cfg")

    def test_youtube_flatten_and_filter_entries(self):
        from podcast_sync.youtube import flatten_and_filter_youtube_entries, is_valid_youtube_video_id

        # 1. Test video ID validation
        self.assertTrue(is_valid_youtube_video_id("dQw4w9WgXcQ"))
        self.assertTrue(is_valid_youtube_video_id("zN6NRq9779M"))
        self.assertFalse(is_valid_youtube_video_id("UC9Zr2ImHA-0wKVjdF34IVBA"))  # Channel ID (24 chars)
        self.assertFalse(is_valid_youtube_video_id(""))
        self.assertFalse(is_valid_youtube_video_id("too_short"))

        # 2. Test nested playlist/tabs: strictly keeps Videos tab, excludes Shorts & Live
        raw_mock = [
            {
                "_type": "playlist",
                "id": "UC9Zr2ImHA-0wKVjdF34IVBA",
                "title": "清月已经不困了 - Videos",
                "entries": [
                    {"id": "zN6NRq9779M", "title": "Real Video 1", "url": "https://www.youtube.com/watch?v=zN6NRq9779M"},
                    {"id": "hqUnzqtrFMY", "title": "Real Video 2", "url": "https://www.youtube.com/watch?v=hqUnzqtrFMY"},
                ],
            },
            {
                "_type": "playlist",
                "id": "UC9Zr2ImHA-0wKVjdF34IVBA",
                "title": "清月已经不困了 - Live",
                "entries": [
                    {"id": "tK5vvHU4xHw", "title": "Live Stream 1", "url": "https://www.youtube.com/watch?v=tK5vvHU4xHw"},
                ],
            },
            {
                "_type": "playlist",
                "id": "UC9Zr2ImHA-0wKVjdF34IVBA",
                "title": "清月已经不困了 - Shorts",
                "entries": [
                    {"id": "oqfE9KHaSIs", "title": "Shorts 1", "url": "https://www.youtube.com/shorts/oqfE9KHaSIs"},
                    {"id": "zN6NRq9779M", "title": "Duplicate Video 1", "url": "https://www.youtube.com/watch?v=zN6NRq9779M"},
                ],
            },
            # Channel/invalid leaf entry
            {"id": "UC9Zr2ImHA-0wKVjdF34IVBA", "title": "Channel Header"},
        ]

        flattened = flatten_and_filter_youtube_entries(raw_mock, max_items=15)
        # Only regular videos must be retained (no Live, no Shorts)
        self.assertEqual(len(flattened), 2)
        self.assertEqual([e["id"] for e in flattened], ["zN6NRq9779M", "hqUnzqtrFMY"])
        # Channel ID, Live streams, and Shorts must NEVER be included
        self.assertNotIn("UC9Zr2ImHA-0wKVjdF34IVBA", [e["id"] for e in flattened])
        self.assertNotIn("tK5vvHU4xHw", [e["id"] for e in flattened])
        self.assertNotIn("oqfE9KHaSIs", [e["id"] for e in flattened])

        # 3. Test leaf-level filtering for individual Shorts and Live items
        mixed_leafs = [
            {"id": "11111111111", "title": "Regular Video", "url": "https://www.youtube.com/watch?v=11111111111"},
            {"id": "22222222222", "title": "Short Video", "url": "https://www.youtube.com/shorts/22222222222"},
            {"id": "33333333333", "title": "Active Live", "url": "https://www.youtube.com/watch?v=33333333333", "is_live": True},
            {"id": "44444444444", "title": "Upcoming Live", "url": "https://www.youtube.com/watch?v=44444444444", "live_status": "is_upcoming"},
        ]
        leaf_res = flatten_and_filter_youtube_entries(mixed_leafs, max_items=10)
        self.assertEqual(len(leaf_res), 1)
        self.assertEqual(leaf_res[0]["id"], "11111111111")

    def test_sync_warning_feishu_notification(self):
        from unittest.mock import patch, MagicMock
        from podcast_sync.notifier import send_sync_warning_notification

        fake_token_resp = MagicMock()
        fake_token_resp.read.return_value = json.dumps({"code": 0, "tenant_access_token": "mock_token"}).encode("utf-8")
        fake_token_resp.__enter__.return_value = fake_token_resp

        fake_card_resp = MagicMock()
        fake_card_resp.read.return_value = json.dumps({"code": 0, "msg": "ok"}).encode("utf-8")
        fake_card_resp.__enter__.return_value = fake_card_resp

        def fake_dispatcher(req, *args, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
            if "tenant_access_token" in url:
                return fake_token_resp
            return fake_card_resp

        with patch("urllib.request.urlopen", side_effect=fake_dispatcher) as mock_urlopen:
            res = send_sync_warning_notification(
                platform="Bilibili",
                channel_name="巫师财经",
                warning_type="平台晚高峰反爬风控拦截 (412 / 352)",
                detail="抓取 space 失败: B站服务器返回 HTTP 412",
                action_summary="触发容灾保护：跳过本轮平稳退出",
                feishu_app_id="test_app",
                feishu_app_secret="test_sec",
                feishu_receive_id="oc_test_chat",
            )
            self.assertIsNotNone(res)
            self.assertEqual(res.get("code"), 0)
            self.assertEqual(mock_urlopen.call_count, 2)
            sent_body = json.loads(mock_urlopen.call_args[0][0].data.decode("utf-8"))
            card_data = json.loads(sent_body["content"])
            self.assertEqual(card_data["header"]["template"], "orange")
            self.assertIn("巫师财经", card_data["elements"][0]["text"]["content"])
            self.assertIn("容灾保护", card_data["elements"][0]["text"]["content"])


    def test_ai_inbox_message_delivery(self):
        from unittest.mock import MagicMock
        from podcast_sync.notifier import send_ai_inbox_message

        # 1. Missing credentials -> no request is made at all
        with patch("podcast_sync.notifier.urllib.request.urlopen") as mock_urlopen:
            self.assertIsNone(send_ai_inbox_message("", "key", "标题", "正文"))
            self.assertIsNone(send_ai_inbox_message("https://inbox.example.com", "", "标题", "正文"))
            self.assertEqual(mock_urlopen.call_count, 0)

        # 2. Successful delivery: correct URL, method, header and payload
        fake_resp = MagicMock()
        fake_resp.read.return_value = json.dumps({"id": 42, "message": "created"}).encode("utf-8")
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False
        with patch("podcast_sync.notifier.urllib.request.urlopen", return_value=fake_resp) as mock_urlopen:
            res = send_ai_inbox_message(
                base_url="https://inbox.example.com/",
                api_key="secret-key",
                title="抖音播客有新单集更新",
                content="正文内容",
                source="podcast-douyin",
                url="https://example.com/v/1",
                tags=["播客", "抖音"],
            )
        self.assertEqual(res.get("id"), 42)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://inbox.example.com/api/inbox")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.headers.get("X-api-key"), "secret-key")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["title"], "抖音播客有新单集更新")
        self.assertEqual(body["content"], "正文内容")
        self.assertEqual(body["source"], "podcast-douyin")
        self.assertEqual(body["url"], "https://example.com/v/1")
        self.assertEqual(body["tags"], ["播客", "抖音"])

    def test_ai_inbox_opens_the_notification_gate_in_every_sync_entrypoint(self):
        """Regression guard (2026-12-03): the workflows no longer inject FEISHU_* creds.

        If an entrypoint's has_notification check ignores the AI Inbox, every
        notification for that platform is silently skipped. douyin/bilibili hit
        exactly this bug, so the gate is asserted statically for all three.
        """
        import ast

        repo_root = Path(__file__).resolve().parent.parent
        for rel in ("podcast_sync/main.py", "run_douyin_sync.py", "run_bilibili_sync.py"):
            path = repo_root / rel
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
            gates = [
                node for node in ast.walk(tree)
                if isinstance(node, ast.Assign)
                and any(getattr(t, "id", None) == "has_notification" for t in node.targets)
            ]
            self.assertTrue(gates, f"{rel} 未找到 has_notification 赋值")
            segment = ast.get_source_segment(source, gates[0]) or ""
            self.assertIn(
                "ai_inbox", segment,
                f"{rel} 的 has_notification 未包含 ai_inbox 分支，通知会被整段跳过",
            )

    def test_sync_warning_notification_reaches_the_ai_inbox(self):
        from unittest.mock import patch, MagicMock
        from podcast_sync.notifier import send_sync_warning_notification

        fake_resp = MagicMock()
        fake_resp.read.return_value = json.dumps({"id": 7, "message": "created"}).encode("utf-8")
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False
        with patch("podcast_sync.notifier.urllib.request.urlopen", return_value=fake_resp) as mock_urlopen:
            res = send_sync_warning_notification(
                platform="Bilibili",
                channel_name="巫师财经",
                warning_type="平台晚高峰反爬风控拦截 (412 / 352)",
                detail="抓取 space 失败: B站服务器返回 HTTP 412",
                action_summary="触发容灾保护：跳过本轮平稳退出",
                ai_inbox_base_url="https://inbox.example.com",
                ai_inbox_api_key="secret-key",
            )
        self.assertIsNotNone(res)
        self.assertEqual(res["ai_inbox"].get("id"), 7)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://inbox.example.com/api/inbox")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["source"], "podcast-sync-warning")
        self.assertIn("风控", body["title"])
        self.assertIn("巫师财经", body["content"])


    def test_douyin_and_bilibili_wrappers_route_to_the_ai_inbox(self):
        """The platform-specific wrappers must reach the inbox with the right source/tags."""
        from unittest.mock import patch, MagicMock
        from podcast_sync.notifier import (
            send_douyin_episode_notification,
            send_bilibili_episode_notification,
        )

        ep = PodcastEpisode(
            video_id="ep_inbox_route",
            title="收件箱路由验证",
            description="Desc",
            pub_date=datetime(2026, 12, 3, 1, 0, 0, tzinfo=timezone.utc),
            duration_seconds=300,
            audio_filename="audio/test/ep_inbox_route.m4a",
            audio_url="https://podcast.example.com/audio/test/ep_inbox_route.m4a",
            file_size_bytes=2048,
            thumbnail_url="",
            webpage_url="https://example.com/v/ep_inbox_route",
        )

        for func, source, tag in (
            (send_douyin_episode_notification, "podcast-douyin", "抖音"),
            (send_bilibili_episode_notification, "podcast-bilibili", "B站"),
        ):
            fake_resp = MagicMock()
            fake_resp.read.return_value = json.dumps({"id": 9, "message": "created"}).encode("utf-8")
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.__exit__.return_value = False
            with patch("podcast_sync.notifier.urllib.request.urlopen", return_value=fake_resp) as mock_urlopen:
                res = func(
                    creator_name="某创作者",
                    episode=ep,
                    feed_url="https://podcast.example.com/feed.xml",
                    ai_inbox_base_url="https://inbox.example.com",
                    ai_inbox_api_key="secret-key",
                )
            self.assertIsNotNone(res, f"{func.__name__} 未返回收件箱投递结果")
            req = mock_urlopen.call_args[0][0]
            self.assertEqual(req.full_url, "https://inbox.example.com/api/inbox")
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["source"], source)
            self.assertIn(tag, body["tags"])
            self.assertIn("播客", body["tags"])
            self.assertIn("收件箱路由验证", body["content"])

    def test_active_channel_description(self):
        from podcast_sync.notifier import describe_active_notification_channels

        class _Cfg:
            ai_inbox_base_url = "https://inbox.example.com"
            ai_inbox_api_key = "k"
            telegram_bot_token = None
            telegram_chat_id = None
            wechat_bot_token = None
            wechat_user_id = None
            feishu_webhook_url = None
            feishu_app_id = None
            feishu_app_secret = None
            feishu_receive_id = None

        self.assertEqual(describe_active_notification_channels(_Cfg()), "AI Inbox")
        self.assertEqual(describe_active_notification_channels(None), "none")

        class _OnlyFeishu(_Cfg):
            ai_inbox_base_url = None
            ai_inbox_api_key = None
            feishu_webhook_url = "https://open.feishu.cn/hook/x"

        self.assertEqual(describe_active_notification_channels(_OnlyFeishu()), "Feishu")


if __name__ == "__main__":
    unittest.main()
