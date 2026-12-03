import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from podcast_sync.config import Config, sanitize_channel_id
from podcast_sync.cookie_health import COOKIE_MAX_AGE_DAYS, assess_cookie
from podcast_sync.douyin_db import DouyinDatabase
from podcast_sync.douyin_fetcher import DouyinFetcher
from podcast_sync.feed import (
    PodcastChannel,
    PodcastEpisode,
    ensure_podcast_cover_compliance,
    generate_podcast_rss,
    validate_podcast_rss,
)
from podcast_sync.notifier import (
    send_douyin_episode_notification,
    send_sync_warning_notification,
    describe_active_notification_channels,
)
from podcast_sync.storage import StorageManager

# Configure logging
LOG_DIR = PROJECT_ROOT / "output"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "douyin_sync.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
logger = logging.getLogger("douyin_sync")

#: Set once a run has reported the credential's age, so a run over several
#: channels produces one reminder rather than one per channel.
_cookie_alert_sent: List[bool] = []

#: Channel ids that were used before a channel was renamed, and whose feeds
#: still have subscribers.
LEGACY_ALIAS_FEEDS: Dict[str, tuple] = {
    "lukoudaye": ("caijinglukou",),
    "jikewangeekerwan": ("geekerwan",),
}

#: What the operator has to do when the credential needs replacing.
#:
#: The rotation is a manual step - a fresh cookie export from a logged-in
#: browser - so the alert has to say exactly what is needed, otherwise it
#: becomes noise that gets ignored. The file the export arrives in is the
#: same format ``scripts/douyin_cookie_import.py`` reads.
COOKIE_REPLACEMENT_GUIDE = (
    "\n\n【如何更换 Cookie】"
    "\n1. 在已登录抖音的浏览器中，用 cookie 导出插件导出 douyin.com 的 Cookie（JSON 或 cookies.txt 格式）"
    "\n2. 把导出的文件交给 Jerry，由它执行："
    "\n   python scripts/douyin_cookie_import.py <导出的文件> --check --github-secret"
    "\n   （该脚本会把导出文件转成 Cookie 请求头，并加密写入仓库 Secret DOUYIN_COOKIE）"
    "\n3. 重新派发 douyin_sync 工作流验证"
)


def setup_network_proxy():
    """Detect if local proxy (e.g. Clash/V2Ray on 127.0.0.1:7890) is available on local machine."""
    # If CHINA_PROXY is set (e.g. GitHub Actions selective routing), keep global network direct!
    if os.environ.get("CHINA_PROXY"):
        return
    if os.environ.get("HTTP_PROXY") or os.environ.get("HTTPS_PROXY"):
        return
    import socket
    s = socket.socket()
    s.settimeout(0.5)
    try:
        if s.connect_ex(("127.0.0.1", 7890)) == 0:
            os.environ["HTTP_PROXY"] = "http://127.0.0.1:7890"
            os.environ["HTTPS_PROXY"] = "http://127.0.0.1:7890"
            logger.info("Auto-detected and enabled local proxy (http://127.0.0.1:7890) for high-speed Cloudflare R2 uploads.")
    except Exception:
        pass
    finally:
        s.close()




def sanitize_filename(name: str, max_length: int = 80) -> str:
    """Sanitize string for Windows filesystem filename."""
    cleaned = re.sub(r'[\/:*?"<>|\r\n\t]', "", name).strip()
    return cleaned[:max_length].rstrip(". ")


def get_icloud_dir(channel: dict) -> Optional[Path]:
    """Determine destination folder in iCloud (Drive X:)."""
    if not channel.get("icloud_backup", True):
        return None

    custom_dir = channel.get("icloud_dir")
    if custom_dir:
        p = Path(custom_dir)
        if p.drive.upper() == "X:" or p.exists():
            return p

    channel_name = channel.get("name", "抖音播客")
    x_drive = Path("X:/")
    if x_drive.exists():
        target = x_drive / channel_name
        return target

    return None


def prune_icloud_folder(icloud_dir: Path, retained_episodes: List[PodcastEpisode], max_episodes: int) -> int:
    """Prune iCloud backup folder to keep strictly at most max_episodes files."""
    if not icloud_dir.exists():
        return 0

    retained_titles = {sanitize_filename(ep.title) for ep in retained_episodes}
    retained_ids = {ep.video_id for ep in retained_episodes}

    deleted_count = 0
    mp3_files = sorted(
        icloud_dir.glob("*.mp3"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )

    for f in mp3_files:
        # Check if file belongs to any retained episode
        is_retained = False
        for tid in retained_ids:
            if tid in f.stem:
                is_retained = True
                break
        if not is_retained:
            for t_title in retained_titles:
                if t_title and t_title in f.stem:
                    is_retained = True
                    break

        if not is_retained:
            try:
                f.unlink()
                logger.info(f"Pruned expired iCloud audio: {f.name}")
                deleted_count += 1
            except Exception as e:
                logger.warning(f"Failed to delete iCloud file {f}: {e}")

    # Extra safety check: if files count still exceeds max_episodes, delete oldest
    remaining_files = sorted(
        icloud_dir.glob("*.mp3"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    if len(remaining_files) > max_episodes:
        for extra in remaining_files[max_episodes:]:
            try:
                extra.unlink()
                logger.info(f"Pruned extra iCloud audio by count: {extra.name}")
                deleted_count += 1
            except Exception as e:
                logger.warning(f"Failed to delete extra iCloud file {extra}: {e}")

    return deleted_count


def publish_legacy_alias_feeds(
    channel_id: str,
    channel_name: str,
    rss_xml: str,
    storage: StorageManager,
) -> None:
    """Publish the feed under any legacy channel ids this channel used to have.

    A channel that was renamed keeps its old feed URL alive, and people are
    still subscribed to it. Those feeds have to be refreshed on the same
    schedule as the current one - publishing them only when something new
    was downloaded left them pointing at a stale snapshot for as long as no
    new post arrived, which is exactly the window in which a subscriber is
    most likely to be checking.
    """
    for alias_id in LEGACY_ALIAS_FEEDS.get(channel_id, ()):
        try:
            alias_url = storage.upload_channel_feed(alias_id, rss_xml)
            logger.info(f"[{channel_name}] Also published legacy alias feed: {alias_url}")
        except Exception as e:
            logger.warning(f"[{channel_name}] Failed to publish legacy alias feed [{alias_id}]: {e}")


async def sync_channel(
    channel: dict,
    cfg: Config,
    storage: StorageManager,
    db: DouyinDatabase,
    fetcher: DouyinFetcher,
    force: bool = False,
) -> bool:
    channel_id = channel.get("id") or "douyin_channel"
    channel_name = channel.get("name") or channel_id
    sec_uid = (channel.get("sec_uid") or "").strip()
    url = (channel.get("url") or "").strip()
    max_episodes = int(channel.get("max_episodes", 15))
    category = channel.get("category", "Business")
    language = channel.get("language", "zh-cn")
    description = channel.get("description") or f"{channel_name} 抖音音频播客"

    # 1. Resolve sec_uid if needed
    if not sec_uid or sec_uid.startswith("http"):
        resolved = fetcher.resolve_sec_uid(url or sec_uid)
        if resolved and not resolved.startswith("http"):
            sec_uid = resolved
            channel["sec_uid"] = sec_uid
            logger.info(f"Resolved sec_uid: {sec_uid}")
        else:
            logger.error(f"Failed to resolve sec_uid for [{channel_name}] from '{url}'")
            return False

    logger.info(f"=== Starting sync for [{channel_name}] ({channel_id}) ===")

    # 2. Fetch latest creator posts from Douyin API
    posts = await fetcher.fetch_creator_posts(sec_user_id=sec_uid, max_posts=max_episodes)

    # 2b. Judge the credential before trusting what came back.
    # A guest session is answered with a reduced view of the feed: the newest
    # posts are missing. Treating that as "nothing new" would report a
    # fortnight-old feed as up to date, so the channel is skipped and the
    # operator is told the credential needs replacing.
    health = assess_cookie(
        fetcher.cookie,
        logged_in=fetcher.logged_in,
        detail=fetcher.login_check_detail,
    )
    logger.info(f"[{channel_name}] Cookie health: {health.summary()}")

    if health.logged_in is False:
        logger.error(
            f"[{channel_name}] Douyin is answering as a guest - the newest posts are "
            f"hidden from this session. Skipping this channel to avoid reporting "
            f"stale episodes as new."
        )
        send_sync_warning_notification(
            platform="Douyin",
            channel_name=channel_name,
            warning_type="抖音登录态失效（会话被降级为访客）",
            detail=(
                "抖音返回 not_login_module / whale-decision-custom=black_no_login，"
                f"说明当前 Cookie 已不被识别为登录态。访客视角下抖音会隐藏作者最新作品，"
                f"因此本轮已跳过该频道，避免把一周前的作品当成新更新推送。"
                f"（{health.summary()}）"
                + COOKIE_REPLACEMENT_GUIDE
            ),
            action_summary=(
                "已跳过本轮同步。请重新导出抖音 Cookie（浏览器导出 JSON/cookies.txt），"
                "交给 Jerry 执行 scripts/douyin_cookie_import.py 转换并写入 DOUYIN_COOKIE 后重跑"
            ),
            config=cfg,
        )
        return False

    if health.is_expired or health.should_warn:
        remaining = health.days_remaining
        logger.warning(
            f"[{channel_name}] Cookie is {health.age_days:.0f} days old "
            f"(limit {COOKIE_MAX_AGE_DAYS} days, {remaining:.0f} days remaining). "
            f"The credential should be replaced."
        )
        # One alert for the whole run, not one per channel: the remedy is the
        # same for all of them, and three identical cards is noise.
        if not _cookie_alert_sent:
            _cookie_alert_sent.append(True)
            send_sync_warning_notification(
                platform="Douyin",
                channel_name="所有抖音频道",
                warning_type=(
                    f"抖音 Cookie 已使用 {health.age_days:.0f} 天"
                    f"（上限 {COOKIE_MAX_AGE_DAYS} 天，剩余 {remaining:.0f} 天）"
                ),
                detail=(
                    f"当前 Cookie 的登录时间为 {health.login_time:%Y-%m-%d %H:%M} UTC，"
                    f"已使用 {health.age_days:.0f} 天。抖音的登录会话通常在 60~70 天后失效，"
                    f"届时接口会返回访客视角的数据（隐藏最新作品），"
                    f"流水线会在察觉后跳过同步并再次告警。"
                    f"请在失效前重新导出 Cookie。"
                    + COOKIE_REPLACEMENT_GUIDE
                ),
                action_summary=(
                    f"请在 Cookie 失效前重新导出并交给 Jerry 更新 DOUYIN_COOKIE"
                    f"（scripts/douyin_cookie_import.py --github-secret）"
                ),
                config=cfg,
            )

    if not posts:
        logger.warning(f"[{channel_name}] No posts fetched from Douyin API. Skipping.")
        return False

    # Always auto-recognize creator name and pinyin ID from Douyin API response unless explicitly overridden
    if posts:
        author_name = posts[0].get("author_name")
        if author_name:
            if not channel.get("name") or channel_name.startswith("douyin_"):
                channel_name = author_name
                channel["name"] = author_name
                description = f"{channel_name} 抖音音频播客"
                logger.info(f"Auto-detected creator name: {channel_name}")
            if not channel.get("custom_id_override"):
                channel_id = sanitize_channel_id(author_name)
                channel["id"] = channel_id
                logger.info(f"Auto-recognized pinyin channel ID: {channel_id}")

    logger.info(f"[{channel_name}] Fetched {len(posts)} recent post(s) from Douyin.")

    # 3. Load existing manifest and persistent history from R2
    manifest: List[PodcastEpisode] = storage.load_episodes_manifest(channel_id)
    history_ids: set = storage.load_history_ids(channel_id)
    for ep in manifest:
        history_ids.add(ep.video_id)
    logger.info(f"[{channel_id}] Current R2 manifest has {len(manifest)} episode(s), history has {len(history_ids)} ID(s).")

    # Seed local database with any known episodes from manifest
    db.sync_from_manifest(channel_id, manifest)
    seen_ids = db.get_seen_ids(channel_id).union(history_ids)

    # 4. Handle channel cover image
    channel_output_dir = cfg.output_dir / channel_id
    channel_output_dir.mkdir(parents=True, exist_ok=True)
    cover_file = channel_output_dir / "cover.jpg"
    channel_cover_url = f"{cfg.r2_public_url}/covers/{channel_id}_v2.jpg"

    # If cover doesn't exist locally, try downloading creator avatar
    if not cover_file.exists():
        for p in posts:
            avatar_url = p.get("avatar_url")
            if avatar_url:
                if fetcher.download_image(avatar_url, cover_file):
                    ensure_podcast_cover_compliance(cover_file)
                    storage.upload_cover(cover_file, channel_id)
                    try:
                        storage.upload_cover(cover_file, f"{channel_id}_v2")
                    except Exception:
                        pass
                    break

    # 5. Clean & Deduplicate existing manifest
    deduped_manifest = []
    seen_titles = set()
    manifest_changed = False
    for ep in sorted(manifest, key=lambda x: x.pub_date, reverse=True):
        clean_title = sanitize_filename(ep.title).strip().lower()
        if clean_title in seen_titles:
            logger.info(f"Removing duplicate title from manifest: [{ep.video_id}] {ep.title}")
            storage.delete_audio(channel_id, ep.video_id)
            manifest_changed = True
            continue
        seen_titles.add(clean_title)
        deduped_manifest.append(ep)
    if manifest_changed:
        manifest = deduped_manifest
        storage.save_episodes_manifest(channel_id, manifest)

    # 6. Identify new episodes
    manifest_ids = {ep.video_id for ep in manifest}
    oldest_manifest_date = min((ep.pub_date for ep in manifest), default=None) if len(manifest) >= max_episodes else None

    new_posts = []
    for p in posts:
        vid = p["video_id"]
        clean_p_title = sanitize_filename(p["title"]).strip().lower()

        # Skip if already in active manifest on R2 (by ID or title)
        if vid in manifest_ids or clean_p_title in seen_titles:
            continue

        # Skip if already processed in persistent history
        if vid in history_ids and not force:
            continue

        # Skip if post is older than the oldest retained episode when manifest is already full (15 episodes)
        # Prevents pinned (is_top) or old backlog videos from repeatedly downloading and pruning!
        if oldest_manifest_date and p.get("pub_date"):
            p_date = p["pub_date"] if p["pub_date"].tzinfo else p["pub_date"].replace(tzinfo=timezone.utc)
            manifest_date = oldest_manifest_date if oldest_manifest_date.tzinfo else oldest_manifest_date.replace(tzinfo=timezone.utc)
            if p_date <= manifest_date:
                logger.info(
                    f"[{channel_name}] Skipping older/pinned post [{vid}] '{p['title']}' "
                    f"({p_date.strftime('%Y-%m-%d')}) older than retention window ({manifest_date.strftime('%Y-%m-%d')})."
                )
                history_ids.add(vid)
                continue

        # Download if genuinely a new post
        if vid not in seen_ids or force or len(manifest) + len(new_posts) < max_episodes:
            new_posts.append(p)



    if not new_posts:
        logger.info(f"[{channel_name}] Up to date. No new episodes found.")
        # Ensure RSS XML is present and matches current manifest
        if manifest:
            feed_channel = PodcastChannel(
                title=channel_name,
                link=url or f"https://www.douyin.com/user/{sec_uid}",
                description=description,
                author=channel_name,
                image_url=channel_cover_url,
                language=language,
                category=category,
                episodes=manifest,
            )
            rss_xml = generate_podcast_rss(feed_channel)
            validate_podcast_rss(rss_xml, channel_id, expected_count=len(manifest))
            storage.upload_channel_feed(channel_id, rss_xml)
            publish_legacy_alias_feeds(channel_id, channel_name, rss_xml, storage)
        return True

    logger.info(f"[{channel_name}] Found {len(new_posts)} new episode(s) to download.")

    # 6. Process new episodes (older first, so newest is added last)
    newly_added_episodes: List[PodcastEpisode] = []
    icloud_dir = get_icloud_dir(channel)
    if icloud_dir:
        icloud_dir.mkdir(parents=True, exist_ok=True)

    for post in reversed(new_posts):
        vid = post["video_id"]
        title = post["title"]
        audio_url = post.get("audio_url", "")
        video_url = post.get("video_url", "")
        pub_date = post["pub_date"]
        duration = post["duration_seconds"]

        if not audio_url and not video_url:
            logger.warning(f"[{channel_name}] Skipping [{vid}] '{title}': No audio or video play_url.")
            continue

        temp_audio_path = channel_output_dir / f"{vid}.mp3"
        file_size = 0

        if cfg.dry_run:
            logger.info(f"[DRY RUN] Simulating download for [{title}] ({vid})")
            file_size = 5000000
        else:
            download_success = False

            # 1. Try high-speed direct audio download first
            if audio_url:
                logger.info(f"Downloading direct audio for [{title}] ({vid})...")
                download_success = fetcher.download_audio(audio_url, temp_audio_path)

            # 2. Fallback to video download & ffmpeg audio extraction if audio_url is missing or direct audio failed
            if not download_success and video_url:
                if not audio_url:
                    logger.info(f"[{channel_name}] No direct audio stream for [{vid}] '{title}', falling back to video stream download & ffmpeg extraction...")
                else:
                    logger.warning(f"[{channel_name}] Direct audio download failed for [{vid}], falling back to video extraction...")
                download_success = fetcher.download_video_and_extract_audio(video_url, temp_audio_path)

            if not download_success:
                logger.error(f"Failed to obtain audio for [{vid}] '{title}'. Skipping.")
                continue

            file_size = temp_audio_path.stat().st_size

            # Backup to iCloud if enabled
            if icloud_dir:
                pub_date_str = pub_date.strftime("%Y%m%d")
                clean_title = sanitize_filename(title)
                icloud_file = icloud_dir / f"{channel_name} - {pub_date_str} - {clean_title}.mp3"
                try:
                    shutil.copy2(temp_audio_path, icloud_file)
                    logger.info(f"Backed up to iCloud: {icloud_file.name}")
                except Exception as e:
                    logger.warning(f"Failed to copy to iCloud {icloud_file}: {e}")

        # Upload MP3 to R2
        r2_audio_url = storage.upload_audio(temp_audio_path, channel_id, vid)

        # Create PodcastEpisode object
        episode = PodcastEpisode(
            video_id=vid,
            title=title,
            description=post["description"],
            pub_date=pub_date,
            duration_seconds=duration,
            audio_filename=f"audio/{channel_id}/{vid}.mp3",
            audio_url=r2_audio_url,
            file_size_bytes=file_size,
            thumbnail_url=None,
            webpage_url=post["webpage_url"],
        )

        manifest.append(episode)
        newly_added_episodes.append(episode)
        history_ids.add(vid)

        # Record in local SQLite database
        if not cfg.dry_run:
            db.mark_seen(
                channel_id=channel_id,
                aweme_id=vid,
                title=title,
                duration=duration,
                pub_date=pub_date.isoformat(),
                r2_url=r2_audio_url,
            )

    # 7. Deduplicate by video_id & title, and Sort manifest by pub_date descending
    unique_episodes = {}
    for ep in manifest:
        unique_episodes[ep.video_id] = ep

    sorted_by_date = sorted(unique_episodes.values(), key=lambda ep: ep.pub_date, reverse=True)
    seen_titles = set()
    sorted_manifest = []
    for ep in sorted_by_date:
        clean_title = sanitize_filename(ep.title).strip().lower()
        if clean_title in seen_titles:
            logger.info(f"Removing duplicate title episode from manifest: [{ep.video_id}] {ep.title}")
            storage.delete_audio(channel_id, ep.video_id)
            continue
        seen_titles.add(clean_title)
        sorted_manifest.append(ep)

    # 8. Enforce 15-episode retention limit
    retained = sorted_manifest[:max_episodes]
    expired = sorted_manifest[max_episodes:]

    if expired:
        logger.info(f"[{channel_name}] Enforcing retention limit ({max_episodes}). Pruning {len(expired)} expired episode(s)...")
        for exp in expired:
            logger.info(f"Deleting expired episode: [{exp.video_id}] {exp.title}")
            # Delete from R2
            storage.delete_audio(channel_id, exp.video_id)
            # Delete from local cache
            if not cfg.dry_run:
                loc_f = channel_output_dir / f"{exp.video_id}.mp3"
                if loc_f.exists():
                    try:
                        loc_f.unlink()
                    except Exception as e:
                        logger.debug(f"Failed to delete local cache {loc_f}: {e}")

        # Reconcile R2 audio directory
        storage.cleanup_orphan_and_expired_audio(channel_id, retained)

        # Prune iCloud directory
        if icloud_dir and not cfg.dry_run:
            pruned_ic = prune_icloud_folder(icloud_dir, retained, max_episodes)
            if pruned_ic > 0:
                logger.info(f"Pruned {pruned_ic} expired episode(s) from iCloud.")

    # 9. Save updated manifest and persistent history to R2 and local disk
    storage.save_episodes_manifest(channel_id, retained)
    storage.save_history_ids(channel_id, history_ids)

    # 10. Generate and Upload Apple Podcasts RSS Feed XML
    feed_channel = PodcastChannel(
        title=channel_name,
        link=url or f"https://www.douyin.com/user/{sec_uid}",
        description=description,
        author=channel_name,
        image_url=channel_cover_url,
        language=language,
        category=category,
        episodes=retained,
    )
    rss_xml = generate_podcast_rss(feed_channel)
    validate_podcast_rss(rss_xml, channel_id, expected_count=len(retained))
    feed_url = storage.upload_channel_feed(channel_id, rss_xml)
    logger.info(f"[{channel_name}] RSS Feed successfully published: {feed_url}")

    # Also maintain legacy alias feeds on R2 for backwards compatibility
    publish_legacy_alias_feeds(channel_id, channel_name, rss_xml, storage)

    # 11. Send notification (AI Inbox / Feishu / WeChat / Telegram) for new episodes that are actually retained in the feed
    retained_ids = {ep.video_id for ep in retained}
    valid_new_episodes = [ep for ep in newly_added_episodes if ep.video_id in retained_ids]
    has_notification = bool(
        (cfg.telegram_bot_token and cfg.telegram_chat_id)
        or (cfg.wechat_bot_token and cfg.wechat_user_id)
        or cfg.feishu_webhook_url
        or (cfg.feishu_app_id and cfg.feishu_app_secret and cfg.feishu_receive_id)
        or (cfg.ai_inbox_base_url and cfg.ai_inbox_api_key)
    )
    if not cfg.dry_run and has_notification:
        for ep in valid_new_episodes:
            logger.info(f"Sending notification for [{ep.title}]...")
            send_douyin_episode_notification(
                creator_name=channel_name,
                episode=ep,
                feed_url=feed_url,
                config=cfg,
            )
    elif cfg.dry_run:
        logger.info(f"[DRY RUN] Would send {len(valid_new_episodes)} notification(s).")


    logger.info(f"=== Successfully completed sync for [{channel_name}] ===")
    return True


async def main_async(args: argparse.Namespace) -> int:
    config_file = Path(args.config)
    channels_data = []

    if config_file.exists():
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, list):
                    channels_data = loaded
        except Exception as e:
            logger.warning(f"Failed to read {config_file}: {e}")

    # Check for channels configured via environment variables (e.g. GitHub Secrets)
    env_channel_items = [
        (env_k, env_v.strip())
        for env_k, env_v in os.environ.items()
        if env_k.startswith("DOUYIN_CHANNEL_URL") and env_v.strip()
    ]
    def _sort_key(item):
        suffix = item[0].replace("DOUYIN_CHANNEL_URL", "").strip("_")
        return int(suffix) if suffix.isdigit() else 0
    env_channel_items.sort(key=_sort_key)

    active_json_channels = [c for c in channels_data if c.get("enabled", True)]
    if not env_channel_items and not active_json_channels:
        logger.info("No Douyin channels configured in DOUYIN_CHANNEL_URL environment variables or douyin_channels.json. Skipping sync gracefully.")
        return 0

    if env_channel_items:
        json_by_url = {ch.get("url", "").rstrip("/"): ch for ch in channels_data if ch.get("url")}
        json_by_sec = {ch.get("sec_uid", ""): ch for ch in channels_data if ch.get("sec_uid")}
        merged_channels = []
        seen_urls = set()
        for env_k, url_val in env_channel_items:
            norm_url = url_val.rstrip("/")
            if norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)

            matched = json_by_url.get(norm_url)
            if not matched:
                for sec, ch in json_by_sec.items():
                    if sec and sec in url_val:
                        matched = ch
                        break

            suffix = env_k.replace("DOUYIN_CHANNEL_URL", "").strip("_")
            custom_id = (
                os.environ.get(f"DOUYIN_CHANNEL_ID_{suffix.upper()}")
                or os.environ.get(f"DOUYIN_CHANNEL_ID_{suffix}")
                or os.environ.get(f"DOUYIN_CHANNEL_ID{suffix}")
                or (os.environ.get("DOUYIN_CHANNEL_ID") if not suffix else None)
            )
            custom_name = (
                os.environ.get(f"DOUYIN_CHANNEL_NAME_{suffix.upper()}")
                or os.environ.get(f"DOUYIN_CHANNEL_NAME_{suffix}")
                or os.environ.get(f"DOUYIN_CHANNEL_NAME{suffix}")
                or (os.environ.get("DOUYIN_CHANNEL_NAME") if not suffix else None)
            )

            if matched:
                ch_copy = dict(matched)
                if custom_id:
                    ch_copy["id"] = sanitize_channel_id(custom_id)
                    ch_copy["custom_id_override"] = True
                if custom_name:
                    ch_copy["name"] = custom_name
                ch_copy["max_episodes"] = int(os.environ.get("MAX_EPISODES", ch_copy.get("max_episodes", 15)))
                ch_copy["enabled"] = True
                merged_channels.append(ch_copy)
            else:
                if custom_id:
                    raw_id = sanitize_channel_id(custom_id)
                else:
                    raw_id = f"douyin_{suffix.lower()}" if suffix else "douyin_channel"

                merged_channels.append({
                    "id": raw_id,
                    "custom_id_override": bool(custom_id),
                    "url": url_val,
                    "name": custom_name,
                    "max_episodes": int(os.environ.get("MAX_EPISODES", 15)),
                    "category": os.environ.get("PODCAST_CATEGORY", "Business"),
                    "language": os.environ.get("PODCAST_LANGUAGE", "zh-cn"),
                    "icloud_backup": True,
                    "enabled": True,
                })

        channels_data = merged_channels

    if not channels_data:
        logger.info(f"No Douyin channels configured in {config_file} or DOUYIN_CHANNEL_URL environment variables. Exiting gracefully.")
        return 0

    setup_network_proxy()

    # Load system config & storage
    cfg = Config.from_env()
    if args.dry_run:
        cfg.dry_run = True
    logger.info(f"Dry run mode: {cfg.dry_run}")
    logger.info(f"Notification channels armed: {describe_active_notification_channels(cfg)}")

    storage = StorageManager(cfg)
    storage.abort_incomplete_multipart_uploads()
    db = DouyinDatabase()
    fetcher = DouyinFetcher()

    if not fetcher.cookie:
        logger.error("No Douyin Cookie available. Please configure DOUYIN_COOKIE in .env or settings.json")
        return 1

    target_channel_id = args.channel.strip().lower() if args.channel else None
    all_resolved = True
    active_channel_ids = set()

    for ch in channels_data:
        ch_id = ch.get("id", "").strip().lower()
        if not ch.get("enabled", True):
            logger.info(f"Skipping disabled channel: [{ch.get('name', ch_id)}]")
            continue

        if target_channel_id and ch_id != target_channel_id:
            continue

        ok = await sync_channel(
            channel=ch,
            cfg=cfg,
            storage=storage,
            db=db,
            fetcher=fetcher,
            force=args.force,
        )
        if ok:
            active_channel_ids.add(ch.get("id", "").strip().lower())
        else:
            all_resolved = False

    if not target_channel_id and all_resolved and active_channel_ids:
        try:
            persisted_ids = storage.list_persisted_channels(platform="douyin")
            unsubscribed_ids = sorted(persisted_ids - active_channel_ids - {"caijinglukou", "geekerwan"})
            for unsub_id in unsubscribed_ids:
                logger.warning(
                    f"[{unsub_id}] Douyin channel is no longer in active configuration. "
                    f"Clearing feed XML while preserving R2 audio files."
                )
                storage.remove_channel_feed(unsub_id)
        except Exception as e:
            logger.warning(f"Error checking unsubscribed Douyin channels: {e}")

    return 0


def main():
    parser = argparse.ArgumentParser(description="Douyin Podcast Sync to Cloudflare R2")
    parser.add_argument("--config", default="douyin_channels.json", help="Path to douyin_channels.json")
    parser.add_argument("--channel", default="", help="Sync specific channel ID only")
    parser.add_argument("--dry-run", action="store_true", help="Simulate run without uploading")
    parser.add_argument("--force", action="store_true", help="Force re-download seen episodes")
    args = parser.parse_args()

    exit_code = asyncio.run(main_async(args))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
