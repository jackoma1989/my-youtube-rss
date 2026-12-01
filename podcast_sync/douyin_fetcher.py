import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from curl_cffi import requests

# Ensure scratch_repo is available on sys.path
SCRATCH_REPO_PATH = Path(__file__).resolve().parent.parent / "scratch_repo"
if str(SCRATCH_REPO_PATH) not in sys.path:
    sys.path.insert(0, str(SCRATCH_REPO_PATH))

logger = logging.getLogger("douyin_fetcher")


class DouyinFetcher:
    def __init__(self, cookie: Optional[str] = None, proxy: Optional[str] = None):
        self.cookie = cookie or self._load_cookie()
        self.uifid = self._extract_uifid(self.cookie)
        self.proxy = proxy or os.environ.get("CHINA_PROXY", "").strip() or None
        if self.proxy:
            logger.info(f"DouyinFetcher using proxy: {self.proxy}")

        # Login-state probe results, filled in by the most recent API call.
        # Douyin answers a guest with a reduced view of an author's feed: the
        # newest posts are left out. A run that cannot tell a guest apart from
        # a signed-in reader would happily report week-old posts as "new", so
        # every response is inspected for the markers Douyin uses to say
        # "you are not signed in".
        self.logged_in: Optional[bool] = None
        self.login_check_detail: str = ""
        self.last_response_headers: Dict[str, str] = {}

    def _inspect_login_state(self, payload: Optional[dict], headers: Optional[dict]) -> None:
        """Record whether Douyin treated this request as a signed-in one.

        Two independent markers, either of which is conclusive:

        * ``not_login_module`` in the response body - Douyin's own flag for
          "the caller is not logged in".
        * ``whale-decision-custom: black_no_login`` in the response headers -
          the risk-control verdict for the same condition.

        When both are absent Douyin did not raise a guest signal, which is the
        state a healthy, logged-in request is in.
        """
        headers = headers or {}
        self.last_response_headers = {str(k).lower(): str(v) for k, v in headers.items()}

        body_flag = False
        if isinstance(payload, dict) and payload.get("not_login_module"):
            body_flag = True

        header_flag = False
        for key, value in self.last_response_headers.items():
            if key == "whale-decision-custom" and "black_no_login" in value.lower():
                header_flag = True
                break

        if body_flag or header_flag:
            self.logged_in = False
            markers = []
            if body_flag:
                markers.append("body:not_login_module")
            if header_flag:
                markers.append("header:whale-decision-custom=black_no_login")
            self.login_check_detail = " Douyin flagged this session as not logged in (" + ", ".join(markers) + ")."
            logger.warning(f"Douyin session is NOT logged in ({', '.join(markers)}). "
                           "The feed returned to a guest omits the author's newest posts.")
        else:
            self.logged_in = True
            self.login_check_detail = ""

    def _load_cookie(self) -> str:
        # Check environment variable first
        env_cookie = os.environ.get("DOUYIN_COOKIE", "").strip()
        if env_cookie:
            return env_cookie

        # Fallback to scratch_tk/Volume/settings.json
        settings_path = Path("scratch_tk/Volume/settings.json")
        if settings_path.exists():
            try:
                with open(settings_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data.get("cookie", "").strip()
            except Exception as e:
                logger.warning(f"Failed to read cookie from {settings_path}: {e}")
        return ""

    def _extract_uifid(self, cookie: str) -> str:
        m = re.search(r"UIFID=([^;]+)", cookie)
        return m.group(1).strip() if m else ""

    def cookie_age_days(self) -> Optional[float]:
        """Age of the cookie's login session in days, or None if unknowable.

        Douyin's cookie carries ``login_time`` - the moment the account signed
        in, in milliseconds. A session goes stale after a while, and Douyin
        then answers with the reduced guest view of a creator's feed, so the
        age of this field is how long the credential can still be trusted.

        Returns None when the field is missing or unparsable, which means
        "unknown", not "expired".
        """
        if not self.cookie:
            return None
        m = re.search(r"login_time=([^;]+)", self.cookie)
        if not m:
            return None
        try:
            login_ms = int(m.group(1).strip())
        except (TypeError, ValueError):
            return None
        if login_ms <= 0:
            return None
        login_dt = datetime.fromtimestamp(login_ms / 1000.0, tz=timezone.utc)
        return (datetime.now(tz=timezone.utc) - login_dt).total_seconds() / 86400.0

    def cookie_login_time(self) -> Optional[datetime]:
        """The moment the cookie's session was established, if the cookie says."""
        if not self.cookie:
            return None
        m = re.search(r"login_time=([^;]+)", self.cookie)
        if not m:
            return None
        try:
            login_ms = int(m.group(1).strip())
        except (TypeError, ValueError):
            return None
        if login_ms <= 0:
            return None
        return datetime.fromtimestamp(login_ms / 1000.0, tz=timezone.utc)

    def resolve_sec_uid(self, url: str) -> str:
        """Resolve short link or user homepage URL to sec_user_id."""
        url = url.strip()
        if "/user/" in url:
            sec_uid = url.split("/user/")[-1].split("?")[0].strip("/").strip()
            return sec_uid

        # Resolve short share link (e.g. https://v.douyin.com/xxxx/)
        try:
            req_kwargs = {"impersonate": "chrome120", "allow_redirects": True, "timeout": 10}
            if self.proxy:
                req_kwargs["proxies"] = {"all": self.proxy}
            resp = requests.get(url, **req_kwargs)
            final_url = resp.url
            if "/user/" in final_url:
                return final_url.split("/user/")[-1].split("?")[0].strip("/").strip()
        except Exception as e:
            logger.warning(f"Failed to resolve Douyin URL '{url}': {e}")

        return url

    async def fetch_creator_posts(
        self,
        sec_user_id: str,
        max_posts: int = 15,
        pages: int = 1,
    ) -> List[Dict]:
        """Fetch latest posts for a creator using dual-signed API, sorted newest first."""
        if not self.cookie:
            logger.error("No Douyin Cookie found. Please configure DOUYIN_COOKIE in .env or settings.json")
            return []

        # Populate test_cookie.ini so Params() initializes cleanly without warning
        try:
            ini_path = SCRATCH_REPO_PATH / "Volume" / "test_cookie.ini"
            ini_path.parent.mkdir(parents=True, exist_ok=True)
            ini_path.write_text(
                f"[dy]\ncookie = {self.cookie}\nuifid = {self.uifid}\nmsToken = \n\n[tk]\ncookie = \nmsToken = \n",
                encoding="utf-8",
            )
        except Exception:
            pass

        from src.interface.account import Account
        from src.testers import Params

        async with Params() as params:
            params.cookie_str = self.cookie
            params.headers["Cookie"] = self.cookie
            params.max_retry = 2
            params.timeout = 45
            params.max_pages = pages

            if self.proxy:
                params.proxy = self.proxy
                from src.tools import create_client
                params.client = create_client(
                    timeout=params.timeout,
                    proxy=self.proxy,
                    impersonate=params.impersonate,
                )

            # Fetch extra posts so pinned (is_top) older posts don't push out recent ones
            fetch_count = min(max(max_posts + 5, 10), 20)
            account = Account(
                params=params,
                cookie=self.cookie,
                sec_user_id=sec_user_id,
                tab="post",
                pages=pages,
                count=fetch_count,
            )
            # Inject UIFID to enable WebSign
            account.params["uifid"] = self.uifid

            # Observe the raw response so the login state can be judged.
            # ``Account.run()`` hands back only the parsed list, but the guest
            # marker lives in the body root and in the response headers, so the
            # base class's response hook is wrapped to capture both.
            captured: Dict[str, object] = {}
            # The base class defines this as a plain function on the class, so
            # the class attribute is the unbound function. It is looked up on
            # the class rather than the instance because the instance may
            # already carry a replacement from an earlier call.
            original_func = getattr(type(account), "_API__return_response", None)

            async def _observed_return(_instance, http_response, _func=original_func):
                try:
                    payload = http_response.json()
                except Exception:
                    payload = None
                captured["payload"] = payload
                try:
                    captured["headers"] = dict(http_response.headers)
                except Exception:
                    captured["headers"] = {}
                if _func is None:
                    return payload
                # Call the unbound function with the instance, the way Python
                # would have.
                return await _func(_instance, http_response)

            if original_func is not None:
                # Rebinding as a plain attribute would leave it unbound; bind
                # the replacement to the instance so the call site's
                # ``self.__return_response(response)`` still works.
                account._API__return_response = _observed_return.__get__(account, type(account))

            posts_raw, _, _ = await account.run()

            self._inspect_login_state(captured.get("payload"), captured.get("headers"))

            if not posts_raw:
                logger.warning(f"No posts returned for sec_user_id: {sec_user_id}")
                return []

            posts = []
            for item in posts_raw:
                aweme_id = item.get("aweme_id")
                desc = item.get("desc", "").strip()
                create_time = item.get("create_time", 0)
                pub_date = datetime.fromtimestamp(create_time, tz=timezone.utc)

                music = item.get("music", {})
                music_urls = music.get("play_url", {}).get("url_list", [])
                audio_url = music_urls[0] if music_urls else ""
                duration = int(music.get("duration", 0))

                video = item.get("video", {})
                video_urls = (
                    video.get("play_addr", {}).get("url_list", [])
                    or video.get("play_addr_h264", {}).get("url_list", [])
                )
                video_url = video_urls[0] if video_urls else ""
                cover_urls = video.get("cover", {}).get("url_list", [])
                cover_url = cover_urls[0] if cover_urls else ""

                author = item.get("author", {})
                avatar_urls = (
                    author.get("avatar_larger", {}).get("url_list", [])
                    or author.get("avatar_medium", {}).get("url_list", [])
                    or author.get("avatar_thumb", {}).get("url_list", [])
                )
                avatar_url = avatar_urls[0] if avatar_urls else ""
                nickname = author.get("nickname", "抖音博主")

                # Derive clean title from description
                first_line = desc.split("\n")[0].strip() if desc else f"Episode {aweme_id}"
                # Clean hashtag suffixes from title
                title_clean = re.sub(r"#\S+", "", first_line).strip() or first_line

                posts.append({
                    "video_id": aweme_id,
                    "title": title_clean,
                    "description": desc,
                    "pub_date": pub_date,
                    "duration_seconds": duration,
                    "audio_url": audio_url,
                    "video_url": video_url,
                    "cover_url": cover_url,
                    "avatar_url": avatar_url,
                    "author_name": nickname,
                    "webpage_url": f"https://www.douyin.com/video/{aweme_id}",
                    "is_top": bool(item.get("is_top", 0)),
                })

            # Sort strictly newest first by pub_date
            posts.sort(key=lambda p: p["pub_date"], reverse=True)
            return posts[:max_posts]

    def download_audio(self, audio_url: str, output_path: Path) -> bool:
        """Download direct MP3 stream from Douyin CDN (tries direct first for max speed, fallback to proxy).
        Uses chunked streaming with socket-inactivity timeouts so large (60MB+) files are never prematurely killed.
        """
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_suffix(".tmp")
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://www.douyin.com/",
        }

        # 1. Try high-speed direct chunked streaming download first
        try:
            req = urllib.request.Request(audio_url, headers=headers)
            with urllib.request.urlopen(req, timeout=45) as resp, open(temp_path, "wb") as out_f:
                if resp.status == 200:
                    shutil.copyfileobj(resp, out_f, length=512 * 1024)
            if temp_path.exists() and temp_path.stat().st_size > 1000:
                temp_path.replace(output_path)
                logger.info(f"Downloaded audio directly to {output_path} ({output_path.stat().st_size / 1024 / 1024:.2f} MB)")
                return True
        except Exception as e:
            logger.warning(f"Direct audio download failed ({e}), falling back to proxy...")
            if temp_path.exists():
                temp_path.unlink()

        # 2. Fallback to proxy if direct failed (inactivity timeout = 90s, allowing large files over home uplink)
        try:
            handlers = []
            if self.proxy:
                handlers.append(urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy}))
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(audio_url, headers=headers)
            with opener.open(req, timeout=90) as resp, open(temp_path, "wb") as out_f:
                if resp.status == 200:
                    shutil.copyfileobj(resp, out_f, length=512 * 1024)
            if temp_path.exists() and temp_path.stat().st_size > 1000:
                temp_path.replace(output_path)
                logger.info(f"Downloaded audio via proxy to {output_path} ({output_path.stat().st_size / 1024 / 1024:.2f} MB)")
                return True
            else:
                logger.error(f"Download failed for {audio_url}")
                return False
        except Exception as e:
            logger.error(f"Exception downloading audio from {audio_url}: {e}")
            if temp_path.exists():
                temp_path.unlink()
            return False

    def download_image(self, image_url: str, output_path: Path) -> bool:
        """Download cover or avatar image (tries direct first, fallback to proxy)."""
        output_path.parent.mkdir(parents=True, exist_ok=True)
        # 1. Try direct download first
        try:
            resp = requests.get(image_url, impersonate="chrome120", timeout=30)
            if resp.status_code == 200 and len(resp.content) > 500:
                output_path.write_bytes(resp.content)
                logger.info(f"Downloaded image directly to {output_path}")
                return True
        except Exception:
            pass

        # 2. Fallback to proxy
        try:
            req_kwargs = {"impersonate": "chrome120", "timeout": 60}
            if self.proxy:
                req_kwargs["proxies"] = {"all": self.proxy}
            resp = requests.get(image_url, **req_kwargs)
            if resp.status_code == 200 and len(resp.content) > 500:
                output_path.write_bytes(resp.content)
                logger.info(f"Downloaded image via proxy to {output_path}")
                return True
            return False
        except Exception as e:
            logger.warning(f"Failed to download image from {image_url}: {e}")
            return False

    def download_video(self, video_url: str, output_path: Path) -> bool:
        """Download full MP4 video stream from Douyin CDN (tries direct first for max speed, fallback to proxy).
        Uses chunked streaming with socket-inactivity timeouts so large (150MB+) files are never prematurely killed.
        """
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = output_path.with_suffix(".tmp")
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://www.douyin.com/",
        }

        # 1. Try high-speed direct chunked streaming download first
        try:
            req = urllib.request.Request(video_url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp, open(temp_path, "wb") as out_f:
                if resp.status == 200:
                    shutil.copyfileobj(resp, out_f, length=512 * 1024)
            if temp_path.exists() and temp_path.stat().st_size > 1000:
                temp_path.replace(output_path)
                logger.info(f"Downloaded video directly to {output_path} ({output_path.stat().st_size / 1024 / 1024:.2f} MB)")
                return True
        except Exception as e:
            logger.warning(f"Direct video download failed ({e}), falling back to proxy...")
            if temp_path.exists():
                temp_path.unlink()

        # 2. Fallback to proxy if direct failed
        try:
            handlers = []
            if self.proxy:
                handlers.append(urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy}))
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(video_url, headers=headers)
            with opener.open(req, timeout=120) as resp, open(temp_path, "wb") as out_f:
                if resp.status == 200:
                    shutil.copyfileobj(resp, out_f, length=512 * 1024)
            if temp_path.exists() and temp_path.stat().st_size > 1000:
                temp_path.replace(output_path)
                logger.info(f"Downloaded video via proxy to {output_path} ({output_path.stat().st_size / 1024 / 1024:.2f} MB)")
                return True
            else:
                logger.error(f"Video download failed for {video_url}")
                return False
        except Exception as e:
            logger.error(f"Exception downloading video from {video_url}: {e}")
            if temp_path.exists():
                temp_path.unlink()
            return False

    def extract_audio_from_video(self, video_path: Path, output_audio_path: Path, quality: str = "4") -> bool:
        """Extract and transcode audio to standard podcast MP3 format using ffmpeg."""
        output_audio_path.parent.mkdir(parents=True, exist_ok=True)
        temp_audio = output_audio_path.with_suffix(".tmp.mp3")
        if temp_audio.exists():
            temp_audio.unlink()

        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(video_path),
            "-vn",
            "-acodec", "libmp3lame",
            "-q:a", quality,
            str(temp_audio),
        ]
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180)
            if res.returncode == 0 and temp_audio.exists() and temp_audio.stat().st_size > 500:
                temp_audio.replace(output_audio_path)
                logger.info(f"Extracted audio to {output_audio_path} ({output_audio_path.stat().st_size / 1024 / 1024:.2f} MB)")
                return True
            else:
                logger.error(f"ffmpeg extraction failed (code {res.returncode}): {res.stderr}")
                if temp_audio.exists():
                    temp_audio.unlink()
                return False
        except Exception as e:
            logger.error(f"Exception during ffmpeg audio extraction: {e}")
            if temp_audio.exists():
                temp_audio.unlink()
            return False

    def download_video_and_extract_audio(self, video_url: str, output_mp3_path: Path, quality: str = "4") -> bool:
        """Fallback pipeline: Download MP4 video stream, extract to MP3 via ffmpeg, and clean up temporary video."""
        output_mp3_path.parent.mkdir(parents=True, exist_ok=True)
        temp_video_path = output_mp3_path.with_suffix(".temp.mp4")

        try:
            logger.info("Downloading full MP4 video for audio extraction...")
            if not self.download_video(video_url, temp_video_path):
                logger.error("Failed to download video stream for extraction.")
                return False

            logger.info("Extracting standard MP3 podcast audio with ffmpeg...")
            success = self.extract_audio_from_video(temp_video_path, output_mp3_path, quality=quality)
            return success
        finally:
            # Always clean up the temporary large MP4 video file to save disk space
            if temp_video_path.exists():
                try:
                    temp_video_path.unlink()
                except Exception as e:
                    logger.warning(f"Failed to delete temp video {temp_video_path}: {e}")


