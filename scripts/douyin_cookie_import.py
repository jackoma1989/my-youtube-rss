"""Turn a Douyin cookie export into the credential the sync pipeline uses.

The pipeline needs one string: the value of the ``Cookie`` request header.
What a browser gives you is usually a file - a JSON array of cookie objects,
or Netscape's ``cookies.txt`` - and those have to be reduced to that header
before they are worth anything.

The script reads either format, keeps the Douyin cookies, and writes the
header string out. It also reports what it found, because the difference
between a working credential and a dead one is not visible from the file
itself: a session that Douyin no longer recognises still contains every
field it ever had.

    python scripts/douyin_cookie_import.py export.json --out cookie.txt

Use ``--check`` to judge an existing cookie string without converting
anything, and ``--github-secret`` to push the result straight into the
repository's ``DOUYIN_COOKIE`` secret.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.request
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from podcast_sync.cookie_health import (  # noqa: E402
    COOKIE_MAX_AGE_DAYS,
    cookie_age_days,
    parse_cookie_login_time,
)

#: Domains a Douyin cookie may come from and still be usable.
DOUYIN_DOMAINS = ("douyin.com", "iesdouyin.com")

#: The fields a usable session must carry. Their absence means Douyin is
#: being asked for a guest's view of the feed.
SESSION_MARKERS = ("sessionid", "sid_tt", "sid_guard", "passport_csrf_token")

#: Fields the pipeline actually reads.
REQUIRED_FIELDS = ("sessionid", "sessionid_ss", "sid_tt", "sid_guard", "ttwid",
                   "s_v_web_id", "UIFID", "passport_csrf_token")


def _is_douyin_domain(domain: str) -> bool:
    domain = domain.lstrip(".").lower()
    return any(domain == d or domain.endswith("." + d) for d in DOUYIN_DOMAINS)


def parse_json_export(path: Path) -> Dict[str, str]:
    """Read a browser cookie export in JSON form.

    Handles the two shapes these exports come in: a list of cookie objects,
    and a mapping of domain to a list of objects.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries: List[dict] = []

    if isinstance(raw, list):
        entries = [e for e in raw if isinstance(e, dict)]
    elif isinstance(raw, dict):
        # Some exporters write {"cookies": [...]} or {"domain": [...]}.
        for value in raw.values():
            if isinstance(value, list):
                entries.extend(e for e in value if isinstance(e, dict))
        if not entries and all(isinstance(v, (str, int, float)) for v in raw.values()):
            # A flat {"name": "value"} mapping.
            return {str(k): str(v) for k, v in raw.items()}
    else:
        raise ValueError(f"Unsupported JSON export shape: {type(raw).__name__}")

    cookies: Dict[str, str] = {}
    for entry in entries:
        name = entry.get("name")
        value = entry.get("value")
        if not name or value is None:
            continue
        domain = str(entry.get("domain", ""))
        if domain and not _is_douyin_domain(domain):
            continue
        cookies[str(name)] = str(value)
    return cookies


def parse_netscape_export(path: Path) -> Dict[str, str]:
    """Read a Netscape ``cookies.txt`` export."""
    cookies: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, _path, secure, expiry, name, value = parts[:7]
        if not _is_douyin_domain(domain):
            continue
        if secure.upper() == "TRUE":
            cookies[name] = value
    return cookies


def load_cookies(path: Path) -> Dict[str, str]:
    """Load cookies from an export, guessing the format from the content."""
    if path.suffix.lower() == ".txt":
        return parse_netscape_export(path)
    text = path.read_text(encoding="utf-8", errors="ignore").lstrip()
    if text.startswith("{") or text.startswith("["):
        try:
            return parse_json_export(path)
        except json.JSONDecodeError:
            pass
    return parse_netscape_export(path)


def to_cookie_header(cookies: Dict[str, str]) -> str:
    """Render cookies as the value of a ``Cookie`` request header."""
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def report(cookie_header: str) -> Dict[str, object]:
    """Describe a cookie header: what it carries and how old it is."""
    present = {name for name in REQUIRED_FIELDS if f"{name}=" in cookie_header}
    missing = [name for name in REQUIRED_FIELDS if name not in present]
    session_missing = [name for name in SESSION_MARKERS if f"{name}=" not in cookie_header]
    age = cookie_age_days(cookie_header)
    login_time = parse_cookie_login_time(cookie_header)

    print("=== Cookie 检查 ===")
    print(f"  长度: {len(cookie_header)}")
    print(f"  关键字段: {len(present)}/{len(REQUIRED_FIELDS)} 存在")
    if missing:
        print(f"  缺失字段: {', '.join(missing)}")
    if session_missing:
        print(f"  缺少登录态字段: {', '.join(session_missing)}  <- 会被抖音当访客")
    if login_time:
        from datetime import timezone
        print(f"  登录时间: {login_time.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC")
    if age is None:
        print("  年龄: 未知（没有 login_time 字段）")
    else:
        verdict = "已过期" if age > COOKIE_MAX_AGE_DAYS else "在有效期内"
        print(f"  年龄: {age:.1f} 天（上限 {COOKIE_MAX_AGE_DAYS} 天，{verdict}）")
    return {
        "missing": missing,
        "session_missing": session_missing,
        "age_days": age,
        "usable": not session_missing and age is not None and age <= COOKIE_MAX_AGE_DAYS,
    }


def update_github_secret(secret_value: str, repo: str, name: str, token: str) -> bool:
    """Encrypt and store a secret in the repository.

    GitHub takes the value sealed to the repository's public key, so the
    plaintext never crosses the wire.
    """
    try:
        from nacl.public import PublicKey, SealedBox
    except ImportError:
        print("PyNaCl is required to update the secret: pip install pynacl", file=sys.stderr)
        return False

    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/secrets/public-key",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "douyin-cookie-import",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        key_info = json.loads(resp.read())

    pubkey = PublicKey(base64.b64decode(key_info["key"]))
    encrypted = SealedBox(pubkey).encrypt(secret_value.encode("utf-8"))
    payload = json.dumps({
        "encrypted_value": base64.b64encode(encrypted).decode(),
        "key_id": key_info["key_id"],
    }).encode()

    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/secrets/{name}",
        data=payload,
        method="PUT",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "douyin-cookie-import",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status in (204, 200)


def main() -> int:
    parser = argparse.ArgumentParser(description="Import a Douyin cookie export")
    parser.add_argument("export", nargs="?", type=Path,
                        help="cookie export file (JSON or Netscape cookies.txt)")
    parser.add_argument("--out", type=Path, help="write the Cookie header value here")
    parser.add_argument("--check", action="store_true",
                        help="only report on the cookie, change nothing")
    parser.add_argument("--github-secret", action="store_true",
                        help="store the result in the repository's DOUYIN_COOKIE secret")
    parser.add_argument("--repo", default="jackoma1989/my-youtube-rss")
    parser.add_argument("--secret-name", default="DOUYIN_COOKIE")
    parser.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""),
                        help="GitHub token with repo secret write access")
    args = parser.parse_args()

    if args.export:
        cookies = load_cookies(args.export)
        if not cookies:
            print("No Douyin cookies found in the export.", file=sys.stderr)
            return 1
        cookie_header = to_cookie_header(cookies)
        print(f"Read {len(cookies)} Douyin cookie(s) from {args.export.name}.")
    else:
        cookie = os.environ.get("DOUYIN_COOKIE", "").strip()
        if not cookie:
            print("Give an export file, or set DOUYIN_COOKIE in the environment.", file=sys.stderr)
            return 1
        cookie_header = cookie

    result = report(cookie_header)

    if args.check:
        return 0 if result["usable"] else 1

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(cookie_header, encoding="utf-8")
        print(f"\nWrote Cookie header to {args.out}")

    if args.github_secret:
        if not args.token:
            print("A GitHub token is required (--token or GITHUB_TOKEN).", file=sys.stderr)
            return 1
        ok = update_github_secret(cookie_header, args.repo, args.secret_name, args.token)
        print(f"Secret {args.secret_name}: {'updated' if ok else 'FAILED'}")
        return 0 if ok else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
