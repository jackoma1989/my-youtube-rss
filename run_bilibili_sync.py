import argparse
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

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from podcast_sync.bilibili_fetcher import BilibiliFetcher, parse_bilibili_cookies
from podcast_sync.config import Config, sanitize_channel_id
from podcast_sync.feed import (
    PodcastChannel,
    PodcastEpisode,
    PodcastTranscript,
    ensure_podcast_cover_compliance,
    generate_podcast_rss,
    validate_podcast_rss,
)
from podcast_sync.notifier import (
    send_bilibili_episode_notification,
    send_sync_warning_notification,
    describe_active_notification_channels,
)
from podcast_sync.storage import StorageManager

# Configure logging
LOG_DIR = PROJECT_ROOT / "output"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_FILE = LOG_DIR / "bilibili_sync.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
logger = logging.getLogger("bilibili_sync")


def setup_network_proxy():
    """Detect if proxy is explicitly configured."""
    if os.environ.get("CHINA_PROXY"):
        logger.info(f"Using CHINA_PROXY: {os.environ.get('CHINA_PROXY')}")


def sanitize_filename(name: str, max_length: int = 80) -> str:
    """Sanitize string for Windows filesystem filename."""
    cleaned = re.sub(r'[\/:*?"<>|\r\n\t]', "", name).strip()
    return cleaned[:max_length].rstrip(". ")


def slugify_name(name: str) -> str:
    """Convert Chinese/English UP name to a clean alphanumeric slug (pinyin for Chinese)."""
    try:
        from pypinyin import lazy_pinyin
        slug = "".join(lazy_pinyin(name))
    except Exception:
        slug = name
    slug = re.sub(r"[^a-zA-Z0-9_-]", "", slug).lower()
    return slug or "bilibili_channel"


def get_icloud_dir(channel: dict) -> Optional[Path]:
    """Determine destination folder in iCloud (Drive X:)."""
    if not channel.get("icloud_backup", True):
        return None

    custom_dir = channel.get("icloud_dir")
    if custom_dir:
        p = Path(custom_dir)
        if p.drive.upper() == "X:" or p.exists():
            return p

    channel_name = channel.get("name", "Bilibili播客")
    x_drive = Path("X:/")
    if x_drive.exists():
        target = x_drive / channel_name
        return target

    return None


def prune_icloud_folder(icloud_dir: Path, retained_episodes: List[PodcastEpisode], max_episodes: int) -> int:
    """Prune iCloud backup folder to keep strictly at most max_episodes files."""
    if not icloud_dir.exists():
        return 0

    retained_titles = {sanitize_filename(ep.title).lower() for ep in retained_episodes}
    audio_files = [f for f in icloud_dir.glob("*.*") if f.suffix.lower() in (".m4a", ".mp3")]
    audio_files.sort(key=lambda f: f.stat().st_mtime, reverse=True)

    pruned = 0
    for f in audio_files:
        stem = f.stem.lower()
        matched = any(rt in stem or stem in rt for rt in retained_titles)
        if not matched or len(audio_files) - pruned > max_episodes:
            try:
                f.unlink()
                pruned += 1
                logger.info(f"Pruned older audio from iCloud: {f.name}")
            except Exception as e:
                logger.warning(f"Failed to delete {f.name} from iCloud: {e}")

    return pruned


def sync_single_bilibili_channel(
    channel_conf: dict,
    cfg: Config,
    storage: StorageManager,
    fetcher: BilibiliFetcher,
    force: bool = False,
) -> bool:
    channel_id = sanitize_channel_id(channel_conf.get("id", "bilibili_channel"))
    channel_name = channel_conf.get("name") or channel_id
    space_url = channel_conf.get("url") or (f"https://space.bilibili.com/{channel_conf.get('mid')}" if channel_conf.get("mid") else None)
    
    # Strictly respect 15 episode limit by default unless overridden
    max_episodes = int(os.environ.get("MAX_EPISODES") or os.environ.get("BILI_MAX_EPISODES") or channel_conf.get("max_episodes") or 15)
    category = channel_conf.get("category", "Technology")
    language = channel_conf.get("language", "zh-cn")
    description = channel_conf.get("description", f"{channel_name} Bilibili 音频播客")

    logger.info(f"=== Starting sync for Bilibili UP: [{channel_name}] (ID: {channel_id}, max_episodes: {max_episodes}) ===")

    if not space_url:
        logger.error(f"[{channel_name}] Missing 'url' or 'mid' in configuration.")
        return None

    # 1. Scan recent videos from space (fetch with buffer to find up to max_episodes videos)
    recent_videos = fetcher.fetch_recent_videos(space_url, limit=max(15, max_episodes * 2))
    if not recent_videos:
        risk_reason = fetcher.last_risk_error or "未获取到 UP 主空间近期视频列表"
        logger.warning(f"[{channel_name}] No videos retrieved from {space_url}: {risk_reason}")

        # Send Feishu risk/rate-limit warning notification
        try:
            send_sync_warning_notification(
                platform="Bilibili",
                channel_name=channel_name,
                warning_type="平台晚高峰反爬风控拦截 (412 / 352)",
                detail=f"抓取 {space_url} 遭遇限制: {risk_reason}",
                action_summary="触发容灾平稳保护：已有播客数据与 R2 缓存完好保留，跳过本轮同步，等待下一轮自动重试",
                config=cfg,
            )
        except Exception as ne:
            logger.warning(f"Failed to dispatch risk warning to Feishu: {ne}")

        # Load existing manifest length for reporting
        existing_manifest = storage.load_episodes_manifest(channel_id)
        return {
            "id": channel_id,
            "title": channel_name,
            "new": 0,
            "total": len(existing_manifest),
            "feed_url": f"{cfg.r2_public_url}/{channel_id}.xml",
            "skipped_due_to_risk": True,
            "risk_reason": risk_reason,
        }

    # Auto-resolve channel_name and pinyin channel_id from uploader name unless explicitly overridden
    if recent_videos[0].get("uploader"):
        uploader_name = recent_videos[0]["uploader"]
        if channel_name == channel_id or channel_name.startswith("bili_"):
            channel_name = uploader_name
            channel_conf["name"] = channel_name
            description = f"{channel_name} Bilibili 音频播客"
            logger.info(f"Auto-resolved Bilibili UP creator name: [{channel_name}]")
        if not channel_conf.get("custom_id_override"):
            channel_id = sanitize_channel_id(slugify_name(uploader_name))
            channel_conf["id"] = channel_id
            logger.info(f"Auto-recognized pinyin channel ID: [{channel_id}]")

    channel_output_dir = cfg.output_dir / channel_id
    channel_output_dir.mkdir(parents=True, exist_ok=True)

    # 2. Load manifest from R2
    manifest: List[PodcastEpisode] = storage.load_episodes_manifest(channel_id)
    history_ids: set = storage.load_history_ids(channel_id)
    for ep in manifest:
        history_ids.add(ep.video_id)
    existing_video_ids = {ep.video_id for ep in manifest}.union(history_ids)
    logger.info(f"[{channel_name}] Loaded {len(manifest)} existing episode(s) from R2 manifest, {len(history_ids)} in history.")

    # Handle channel cover image: ensure local & R2 covers/{channel_id}.jpg exists
    cover_file = channel_output_dir / "cover.jpg"
    channel_cover_url = f"{cfg.r2_public_url}/covers/{channel_id}.jpg"
    cover_updated = False

    if not storage.cover_exists(channel_id):
        avatar_url = None
        for v in recent_videos:
            if v.get("uploader_face"):
                avatar_url = v["uploader_face"]
                break
        if not avatar_url and channel_conf.get("image_url"):
            avatar_url = channel_conf.get("image_url")
        if not avatar_url and recent_videos:
            avatar_url = recent_videos[0].get("cover")

        if avatar_url and fetcher.download_image(avatar_url, cover_file):
            ensure_podcast_cover_compliance(cover_file)
            storage.upload_cover(cover_file, channel_id)
            cover_updated = True
            logger.info(f"[{channel_name}] Uploaded new channel cover to R2: {channel_cover_url}")
        elif cover_file.exists():
            ensure_podcast_cover_compliance(cover_file)
            storage.upload_cover(cover_file, channel_id)
            cover_updated = True

    # Check if all needed recent videos are already processed and in manifest
    needed_videos = recent_videos[:max_episodes]
    all_synced = bool(needed_videos) and all(v["video_id"] in existing_video_ids for v in needed_videos)
    if all_synced and not force and not cover_updated:
        logger.info(f"[{channel_name}] All {len(needed_videos)} recent episode(s) already in manifest and up to date.")
        return {
            "id": channel_id,
            "title": channel_name,
            "feed_url": f"{cfg.r2_public_url}/{channel_id}.xml",
            "new": 0,
            "total": len(manifest),
        }

    # 3. Download the new episode(s) up to max_episodes
    newly_added_episodes: List[PodcastEpisode] = []
    icloud_dir = get_icloud_dir(channel_conf)
    if icloud_dir:
        icloud_dir.mkdir(parents=True, exist_ok=True)

    oldest_manifest_date = min((ep.pub_date for ep in manifest), default=None) if len(manifest) >= max_episodes else None

    for v_entry in recent_videos[:max_episodes]:
        vid = v_entry["video_id"]
        if vid in existing_video_ids and not force:
            logger.info(f"[{channel_name}] Video [{vid}] already synced. Skipping.")
            continue

        if oldest_manifest_date and v_entry.get("pub_date"):
            v_date = v_entry["pub_date"] if v_entry["pub_date"].tzinfo else v_entry["pub_date"].replace(tzinfo=timezone.utc)
            manifest_date = oldest_manifest_date if oldest_manifest_date.tzinfo else oldest_manifest_date.replace(tzinfo=timezone.utc)
            if v_date <= manifest_date:
                logger.info(
                    f"[{channel_name}] Skipping older/pinned post [{vid}] '{v_entry.get('title', '')}' "
                    f"({v_date.strftime('%Y-%m-%d')}) older than retention window ({manifest_date.strftime('%Y-%m-%d')})."
                )
                history_ids.add(vid)
                continue

        logger.info(f"[{channel_name}] Downloading audio for [{vid}]...")
        dl_res = fetcher.download_audio_for_video(vid, channel_output_dir)
        if not dl_res:
            logger.error(f"[{channel_name}] Failed to download audio for [{vid}]. Skipping.")
            continue

        audio_file = dl_res["audio_file"]
        title = dl_res["title"]
        duration = dl_res["duration"]
        pub_date = dl_res["pub_date"]
        ep_description = dl_res["description"] or title
        webpage_url = dl_res["webpage_url"]
        thumb_url = dl_res["thumbnail_url"]

        # 4. Upload audio to R2
        r2_audio_url = storage.upload_audio(audio_file, channel_id, vid)

        # 5. Copy to iCloud backup if available
        if icloud_dir and not cfg.dry_run:
            safe_name = sanitize_filename(f"{channel_name} - {title}")
            dest_file = icloud_dir / f"{safe_name}{audio_file.suffix}"
            try:
                shutil.copy2(audio_file, dest_file)
                logger.info(f"Backed up to iCloud: {dest_file.name}")
            except Exception as e:
                logger.warning(f"Failed to copy to iCloud {dest_file}: {e}")

        # 6. Create Episode object
        episode = PodcastEpisode(
            video_id=vid,
            title=title,
            description=ep_description,
            pub_date=pub_date,
            duration_seconds=duration,
            audio_filename=f"audio/{channel_id}/{vid}{audio_file.suffix}",
            audio_url=r2_audio_url,
            file_size_bytes=dl_res["file_size"],
            thumbnail_url=thumb_url,
            webpage_url=webpage_url,
            transcripts=[],
            transcripts_checked=True,
        )
        newly_added_episodes.append(episode)
        history_ids.add(vid)
        manifest = [ep for ep in manifest if ep.video_id != vid]
        manifest.insert(0, episode)

    if not newly_added_episodes and not force and not cover_updated:
        logger.info(f"[{channel_name}] No new episodes downloaded.")
        return {
            "id": channel_id,
            "title": channel_name,
            "feed_url": f"{cfg.r2_public_url}/{channel_id}.xml",
            "new": 0,
            "total": len(manifest),
        }

    # 8. Sort manifest descending by date & enforce max_episodes limit (default 1)
    unique_episodes = {ep.video_id: ep for ep in manifest}
    sorted_manifest = sorted(unique_episodes.values(), key=lambda ep: ep.pub_date, reverse=True)

    retained = sorted_manifest[:max_episodes]
    expired = sorted_manifest[max_episodes:]

    if expired:
        logger.info(f"[{channel_name}] Enforcing retention limit ({max_episodes}). Pruning {len(expired)} older episode(s)...")
        for exp in expired:
            logger.info(f"Deleting expired episode: [{exp.video_id}] {exp.title}")
            storage.delete_audio(channel_id, exp.video_id)
            storage.delete_transcripts(channel_id, exp.video_id)
            if not cfg.dry_run:
                for cand in channel_output_dir.glob(f"{exp.video_id}.*"):
                    try:
                        cand.unlink()
                    except Exception:
                        pass

        # Reconcile R2 audio & transcripts directory to ensure zero orphaned files
        storage.cleanup_orphan_and_expired_audio(channel_id, retained)
        storage.cleanup_orphan_and_expired_transcripts(channel_id, retained)

        if icloud_dir and not cfg.dry_run:
            pruned_ic = prune_icloud_folder(icloud_dir, retained, max_episodes)
            if pruned_ic > 0:
                logger.info(f"Pruned {pruned_ic} expired episode(s) from iCloud.")

    # 9. Save updated manifest and persistent history
    storage.save_episodes_manifest(channel_id, retained)
    storage.save_history_ids(channel_id, history_ids)

    # 10. Generate and Upload Podcast RSS XML
    feed_channel = PodcastChannel(
        title=channel_name,
        link=space_url,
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
            send_bilibili_episode_notification(
                creator_name=channel_name,
                episode=ep,
                feed_url=feed_url,
                config=cfg,
            )
    elif cfg.dry_run:
        logger.info(f"[DRY RUN] Would send {len(valid_new_episodes)} notification(s).")

    logger.info(f"=== Successfully completed sync for [{channel_name}] ===")
    return {
        "id": channel_id,
        "title": channel_name,
        "feed_url": feed_url,
        "new": len(newly_added_episodes),
        "total": len(retained),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Bilibili UP spaces to Apple Podcasts RSS feeds.")
    parser.add_argument("--config", default="bilibili_channels.json", help="Path to bilibili_channels.json")
    parser.add_argument("--dry-run", action="store_true", help="Simulate without uploading to R2")
    parser.add_argument("--force", action="store_true", help="Force re-download and re-generate feeds")
    args = parser.parse_args()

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

    # Support channel configuration via environment variables (BILIBILI_CHANNEL_URL, etc.)
    env_channels = [
        (k, v.strip()) for k, v in os.environ.items() if k.startswith("BILIBILI_CHANNEL_URL") and v.strip()
    ]
    def sort_key(item):
        k = item[0].replace("BILIBILI_CHANNEL_URL", "").strip("_")
        return int(k) if k.isdigit() else 0
    env_channels.sort(key=sort_key)

    active_json_channels = [ch for ch in channels_data if ch.get("enabled", True)]
    if not env_channels and not active_json_channels:
        logger.info("No Bilibili channels configured in environment variables or bilibili_channels.json. Skipping sync gracefully.")
        return 0

    setup_network_proxy()
    fetcher = BilibiliFetcher()

    if env_channels:
        merged = []
        seen_urls = set()
        for env_k, url_val in env_channels:
            norm_url = url_val.rstrip("/")
            if norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)

            suffix = env_k.replace("BILIBILI_CHANNEL_URL", "").strip("_")
            custom_id = (
                os.environ.get(f"BILIBILI_CHANNEL_ID_{suffix.upper()}")
                or os.environ.get(f"BILIBILI_CHANNEL_ID_{suffix}")
                or os.environ.get(f"BILIBILI_CHANNEL_ID{suffix}")
                or (os.environ.get("BILIBILI_CHANNEL_ID") if not suffix else None)
            )
            custom_name = (
                os.environ.get(f"BILIBILI_CHANNEL_NAME_{suffix.upper()}")
                or os.environ.get(f"BILIBILI_CHANNEL_NAME_{suffix}")
                or os.environ.get(f"BILIBILI_CHANNEL_NAME{suffix}")
                or (os.environ.get("BILIBILI_CHANNEL_NAME") if not suffix else None)
            )

            # Check if this URL or mid matches any entry in bilibili_channels.json
            matched = None
            mid_match = re.search(r"space\.bilibili\.com/(\d+)", url_val)
            extracted_mid = mid_match.group(1) if mid_match else None

            for ch in channels_data:
                ch_url = ch.get("url", "").rstrip("/")
                ch_mid = str(ch.get("mid", ""))
                if ch_url and ch_url == norm_url:
                    matched = dict(ch)
                    break
                if extracted_mid and ch_mid and ch_mid == extracted_mid:
                    matched = dict(ch)
                    break

            if matched:
                if custom_id:
                    matched["id"] = sanitize_channel_id(custom_id)
                    matched["custom_id_override"] = True
                if custom_name:
                    matched["name"] = custom_name
                matched["max_episodes"] = int(os.environ.get("MAX_EPISODES") or os.environ.get("BILI_MAX_EPISODES") or matched.get("max_episodes") or 15)
                matched["enabled"] = True
                merged.append(matched)
            else:
                # Resolve creator name and id intelligently
                resolved_name = custom_name
                resolved_face = None
                if not resolved_name and extracted_mid:
                    creator_info = fetcher.get_creator_info(extracted_mid)
                    if creator_info:
                        resolved_name = creator_info.get("name")
                        resolved_face = creator_info.get("face")

                if custom_id:
                    cid = sanitize_channel_id(custom_id)
                elif resolved_name:
                    cid = sanitize_channel_id(slugify_name(resolved_name))
                elif extracted_mid:
                    cid = f"bili_{extracted_mid}"
                elif suffix:
                    cid = f"bili_{suffix.lower()}"
                else:
                    cid = "bilibili_channel"

                cname = resolved_name or custom_name or cid
                merged.append({
                    "id": cid,
                    "custom_id_override": bool(custom_id),
                    "name": cname,
                    "mid": extracted_mid,
                    "url": url_val,
                    "image_url": resolved_face,
                    "max_episodes": int(os.environ.get("MAX_EPISODES") or os.environ.get("BILI_MAX_EPISODES") or 15),
                    "category": os.environ.get("PODCAST_CATEGORY", "Technology"),
                    "language": os.environ.get("PODCAST_LANGUAGE", "zh-cn"),
                    "description": f"{cname} Bilibili 音频播客",
                    "icloud_backup": True,
                    "enabled": True,
                })

        channels_data = merged
    else:
        for ch in channels_data:
            ch["max_episodes"] = int(os.environ.get("MAX_EPISODES") or os.environ.get("BILI_MAX_EPISODES") or ch.get("max_episodes") or 15)

    if not channels_data:
        logger.info(f"No Bilibili channels configured in {config_file} or environment variables. Exiting gracefully.")
        return 0

    cfg = Config.from_env()
    if args.dry_run:
        cfg.dry_run = True
    logger.info(f"Dry run mode: {cfg.dry_run}")
    logger.info(f"Notification channels armed: {describe_active_notification_channels(cfg)}")

    storage = StorageManager(cfg)
    storage.abort_incomplete_multipart_uploads()

    results = []
    enabled_count = 0
    for channel in channels_data:
        if not channel.get("enabled", True):
            logger.info(f"Skipping disabled channel: {channel.get('name')}")
            continue
        enabled_count += 1
        try:
            res = sync_single_bilibili_channel(channel, cfg, storage, fetcher, force=args.force)
            if res:
                results.append(res)
        except Exception as e:
            logger.error(f"Error syncing channel {channel.get('name')}: {e}", exc_info=True)

    if len(results) == enabled_count and results:
        try:
            persisted_ids = storage.list_persisted_channels(platform="bilibili")
            active_ids = {r["id"] for r in results}
            unsubscribed_ids = sorted(persisted_ids - active_ids)
            for unsub_id in unsubscribed_ids:
                logger.warning(
                    f"[{unsub_id}] Bilibili channel is no longer in active configuration. "
                    f"Clearing feed XML while preserving R2 audio files."
                )
                storage.remove_channel_feed(unsub_id)
        except Exception as e:
            logger.warning(f"Error checking unsubscribed Bilibili channels: {e}")

    logger.info(f"Finished Bilibili Podcast Sync. Successfully processed {len(results)}/{len(channels_data)} channel(s).")

    if results:
        print("\n" + "=" * 65)
        print("【播客专属订阅源列表 (Apple Podcasts Feeds)】")
        print("=" * 65)
        for r in results:
            if r.get("skipped_due_to_risk"):
                print(f"频道: {r['title']} [{r['id']}] (⚠️ 本轮遭遇风控，已容灾跳过)")
                print(f"  - 原因: {r.get('risk_reason')}")
                print(f"  - 保留历史期数: {r['total']}")
                print(f"  - 订阅链接: {r['feed_url']}")
            else:
                print(f"频道: {r['title']} [{r['id']}]")
                print(f"  - 新增集数: {r['new']} | 总期数: {r['total']}")
                print(f"  - 订阅链接: {r['feed_url']}")
            print("-" * 65)

    return 0 if results else 1


if __name__ == "__main__":
    sys.exit(main())
