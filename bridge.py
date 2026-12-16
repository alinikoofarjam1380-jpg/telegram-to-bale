"""Mirror every new post of a Telegram channel into a Bale channel.

Standard library only (Python 3.9+). Configuration comes from environment
variables or a ``.env`` file next to this script; see ``.env.example``.

How it works: a Telegram bot that is an admin of the source channel receives
``channel_post`` updates through long polling (``getUpdates``). Each post is
re-published by a Bale bot (admin of the target channel) through Bale's
Telegram-compatible Bot API at ``https://tapi.bale.ai``. Media is downloaded
from Telegram and uploaded to Bale. Albums are re-sent as one media group.
The last processed update id is stored in a state file so restarts never
duplicate posts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger("bridge")

HERE = Path(__file__).resolve().parent
ALBUM_WAIT_SECONDS = 3.0
TELEGRAM_DOWNLOAD_LIMIT = 20 * 1024 * 1024  # Bot API getFile limit


# --------------------------------------------------------------------------- config

def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


class Config:
    def __init__(self) -> None:
        missing = [k for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL", "BALE_BOT_TOKEN", "BALE_CHANNEL")
                   if not os.environ.get(k)]
        if missing:
            raise SystemExit("Missing settings: " + ", ".join(missing) + " (see .env.example)")
        self.tg_token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
        self.tg_channel = os.environ["TELEGRAM_CHANNEL"].strip()
        self.bale_token = os.environ["BALE_BOT_TOKEN"].strip()
        self.bale_channel = os.environ["BALE_CHANNEL"].strip()
        self.tg_api = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
        self.bale_api = os.environ.get("BALE_API_BASE", "https://tapi.bale.ai").rstrip("/")
        self.state_file = Path(os.environ.get("STATE_FILE", str(HERE / "state.json")))
        self.footer = os.environ.get("BALE_FOOTER", "").replace("\\n", "\n")
        # Posts whose video is larger than this are not imported at all (0 disables the rule).
        self.max_video_bytes = int(float(os.environ.get("MAX_VIDEO_MB") or 10) * 1024 * 1024)
        # Telegram channel/admin IDs in posts are replaced by this address on Bale ("off" disables).
        site = os.environ.get("SITE_URL", "").strip() or "https://iranaipro.com"
        self.site_url = "" if site.lower() in ("off", "0", "none") else site
        # Extra usernames to replace, besides the channel and its human admins (found automatically).
        self.extra_usernames = os.environ.get("REPLACE_USERNAMES", "").replace(",", " ").split()


# --------------------------------------------------------------------------- http

class ApiError(Exception):
    def __init__(self, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _multipart(fields: dict[str, Any], files: dict[str, tuple[str, bytes]]) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for name, value in fields.items():
        if value is None:
            continue
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            + value.encode("utf-8") + b"\r\n"
        )
    for name, (filename, data) in files.items():
        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def call(base: str, token: str, method: str, fields: dict[str, Any] | None = None,
         files: dict[str, tuple[str, bytes]] | None = None, timeout: float = 120) -> Any:
    url = f"{base}/bot{token}/{method}"
    fields = {k: v for k, v in (fields or {}).items() if v is not None}
    if files:
        body, ctype = _multipart(fields, files)
    else:
        body, ctype = json.dumps(fields, ensure_ascii=False).encode("utf-8"), "application/json"
    req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except Exception:
            raise ApiError(f"{method}: HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ApiError(f"{method}: network error {exc}") from None
    if not payload.get("ok"):
        retry = (payload.get("parameters") or {}).get("retry_after")
        raise ApiError(f"{method}: {payload.get('error_code')} {payload.get('description')}", retry)
    return payload.get("result")


def download(url: str, timeout: float = 300) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read()


# --------------------------------------------------------------------------- text

def _utf16_slice(text: str, offset: int, length: int) -> str:
    encoded = text.encode("utf-16-le")
    return encoded[offset * 2:(offset + length) * 2].decode("utf-16-le")


def render_text(text: str | None, entities: list[dict] | None) -> str:
    """Return plain text, keeping hidden link targets visible as ``label (url)``.

    Telegram formatting entities are not reliably supported by Bale, so the
    post is sent as plain text; only ``text_link`` URLs would otherwise be lost.
    """
    if not text:
        return ""
    links = sorted((e for e in entities or [] if e.get("type") == "text_link" and e.get("url")),
                   key=lambda e: e["offset"], reverse=True)
    encoded = text.encode("utf-16-le")
    for ent in links:
        end = (ent["offset"] + ent["length"]) * 2
        label = _utf16_slice(text, ent["offset"], ent["length"])
        if ent["url"] in label:
            continue
        insert = f" ({ent['url']})".encode("utf-16-le")
        encoded = encoded[:end] + insert + encoded[end:]
    return encoded.decode("utf-16-le")


# --------------------------------------------------------------------------- bridge

MEDIA_KINDS = [
    # telegram field, bale method, bale field, default filename
    ("photo", "sendPhoto", "photo", "photo.jpg"),
    ("video", "sendVideo", "video", "video.mp4"),
    ("animation", "sendAnimation", "animation", "animation.mp4"),
    ("audio", "sendAudio", "audio", "audio.mp3"),
    ("voice", "sendVoice", "voice", "voice.ogg"),
    ("video_note", "sendVideo", "video", "video_note.mp4"),
    ("document", "sendDocument", "document", "file.bin"),
]


class Bridge:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.state = self._load_state()
        self.channel_id: int | None = None
        self.album: list[dict] = []
        self.album_id: str | None = None
        self.album_seen_at = 0.0

    # ---- state
    def _load_state(self) -> dict:
        try:
            return json.loads(self.cfg.state_file.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {"offset": 0}

    def _save_state(self) -> None:
        tmp = self.cfg.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state), encoding="utf-8")
        tmp.replace(self.cfg.state_file)

    # ---- api helpers
    def tg(self, method: str, **fields: Any) -> Any:
        # Retry brief network drops: a failed confirmation would make the next run re-send a post.
        for attempt in range(1, 5):
            try:
                return call(self.cfg.tg_api, self.cfg.tg_token, method, fields,
                            timeout=fields.get("timeout", 0) + 30)
            except ApiError as exc:
                if attempt == 4 or "network error" not in str(exc):
                    raise
                log.warning("Telegram %s failed (%s); retrying", method, exc)
                time.sleep(3 * attempt)

    def bale(self, method: str, fields: dict[str, Any], files: dict | None = None) -> Any:
        fields = {"chat_id": self.cfg.bale_channel, **fields}
        attempts = 3 if files else 5
        for attempt in range(1, attempts + 1):
            try:
                # Uploads normally finish in seconds; a stalled upload is retried, and
                # after a few tries the run stops so the next run picks the post up again.
                return call(self.cfg.bale_api, self.cfg.bale_token, method, fields, files,
                            timeout=60 if files else 120)
            except ApiError as exc:
                if attempt == attempts:
                    raise
                wait = exc.retry_after or min(60, 2 ** attempt)
                log.warning("Bale %s failed (%s); retry in %ss", method, exc, wait)
                time.sleep(wait)

    def fetch_file(self, file_id: str, size: int | None) -> bytes:
        if size and size > TELEGRAM_DOWNLOAD_LIMIT:
            raise ApiError(f"file is {size} bytes; Telegram bots can only download up to 20 MB")
        info = self.tg("getFile", file_id=file_id)
        url = f"{self.cfg.tg_api}/file/bot{self.cfg.tg_token}/{info['file_path']}"
        return download(url)

    def resolve_channel(self) -> None:
        chat = self.tg("getChat", chat_id=self.cfg.tg_channel)
        self.channel_id = chat["id"]
        log.info("Watching Telegram channel %s (%s)", chat.get("title"), self.channel_id)
        self.id_pattern = None
        if not self.cfg.site_url:
            return
        names = [chat.get("username") or ""] + [n.lstrip("@") for n in self.cfg.extra_usernames]
        try:
            admins = self.tg("getChatAdministrators", chat_id=self.channel_id)
            names += [a["user"].get("username") or "" for a in admins if not a["user"].get("is_bot")]
        except Exception as exc:  # keep mirroring even if the admin list is unavailable
            log.warning("Could not read channel admins: %s", exc)
        names = sorted({n for n in names if n}, key=len, reverse=True)
        if names:
            alt = "|".join(re.escape(n) for n in names)
            # t.me links (with or without scheme) and @mentions of these usernames
            self.id_pattern = re.compile(
                rf"(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/(?:{alt})\b(?:/[\w-]+)*/?|(?<![\w@])@(?:{alt})\b",
                re.IGNORECASE)
            log.info("Replacing %d Telegram IDs with %s", len(names), self.cfg.site_url)

    def replace_ids(self, text: str) -> str:
        if not text or not getattr(self, "id_pattern", None):
            return text
        return self.id_pattern.sub(self.cfg.site_url, text)

    # ---- post handling
    def caption_of(self, post: dict) -> str:
        text = self.replace_ids(render_text(post.get("text") or post.get("caption"),
                                            post.get("entities") or post.get("caption_entities")))
        if self.cfg.footer:
            text = f"{text}\n\n{self.cfg.footer}" if text else self.cfg.footer
        return text

    @staticmethod
    def media_of(post: dict) -> tuple[str, str, str, str, dict] | None:
        for tg_field, method, bale_field, default_name in MEDIA_KINDS:
            item = post.get(tg_field)
            if not item:
                continue
            if tg_field == "photo":
                item = max(item, key=lambda p: p.get("file_size") or p.get("width", 0) * p.get("height", 0))
            return tg_field, method, bale_field, item.get("file_name") or default_name, item
        return None

    def too_big_video(self, post: dict) -> int | None:
        """Return the video size if this post carries a video over MAX_VIDEO_MB."""
        limit = self.cfg.max_video_bytes
        if not limit:
            return None
        for field in ("video", "animation", "video_note", "document"):
            item = post.get(field)
            if not item or (field == "document" and not str(item.get("mime_type", "")).startswith("video/")):
                continue
            if (item.get("file_size") or 0) > limit:
                return item["file_size"]
        return None

    def send_post(self, post: dict) -> None:
        size = self.too_big_video(post)
        if size:
            log.info("Skipping post %s: video is %.1f MB (limit %.0f MB)", post["message_id"],
                     size / 1048576, self.cfg.max_video_bytes / 1048576)
            return
        text = self.caption_of(post)
        media = self.media_of(post)
        if media:
            tg_field, method, bale_field, filename, item = media
            try:
                data = self.fetch_file(item["file_id"], item.get("file_size"))
            except ApiError as exc:
                log.error("Could not download %s of post %s: %s", tg_field, post["message_id"], exc)
                if text:
                    self.bale("sendMessage", {"text": text})
                return
            fields: dict[str, Any] = {"caption": text[:1024] or None}
            if tg_field in ("audio", "video", "voice", "animation"):
                fields["duration"] = item.get("duration")
            try:
                self.bale(method, fields, {bale_field: (filename, data)})
            except ApiError as exc:
                if method == "sendDocument" or "network error" in str(exc):
                    raise
                log.warning("Bale %s rejected; sending as document", method)
                self.bale("sendDocument", {"caption": fields["caption"]}, {"document": (filename, data)})
            if len(text) > 1024:
                self.bale("sendMessage", {"text": text[1024:]})
        elif text:
            self.bale("sendMessage", {"text": text})
        elif post.get("location"):
            loc = post["location"]
            self.bale("sendLocation", {"latitude": loc["latitude"], "longitude": loc["longitude"]})
        elif post.get("contact"):
            c = post["contact"]
            self.bale("sendContact", {"phone_number": c["phone_number"], "first_name": c.get("first_name", ""),
                                      "last_name": c.get("last_name")})
        else:
            kinds = [k for k in post if k not in ("message_id", "chat", "date", "sender_chat", "author_signature")]
            log.warning("Skipping post %s: unsupported content %s", post["message_id"], kinds)
            return
        log.info("Mirrored post %s", post["message_id"])

    def send_album(self, posts: list[dict]) -> None:
        media, files = [], {}
        kept = [p for p in posts if not self.too_big_video(p)]
        # Keep a caption that sat on a skipped video by moving it to the first kept item.
        moved_caption = next((self.caption_of(p) for p in posts if p not in kept and p.get("caption")), "")
        if len(kept) < len(posts):
            log.info("Album: skipping %d video(s) over the size limit", len(posts) - len(kept))
        posts = kept
        for index, post in enumerate(posts):
            found = self.media_of(post)
            if not found or found[0] not in ("photo", "video", "document", "audio"):
                continue
            tg_field, _, _, filename, item = found
            data = self.fetch_file(item["file_id"], item.get("file_size"))
            key = f"file{index}"
            files[key] = (filename, data)
            entry: dict[str, Any] = {"type": tg_field, "media": f"attach://{key}"}
            if not media:
                caption = self.caption_of(post) if post.get("caption") else moved_caption
            else:
                caption = self.replace_ids(render_text(post.get("caption"), post.get("caption_entities")))
            if caption:
                entry["caption"] = caption[:1024]
            media.append(entry)
        if not media:
            return
        try:
            self.bale("sendMediaGroup", {"media": media}, files)
            log.info("Mirrored album of %d items", len(media))
        except ApiError as exc:
            log.warning("Bale sendMediaGroup failed (%s); sending items one by one", exc)
            for post in posts:
                self.send_post(post)

    def flush_album(self) -> None:
        if self.album:
            posts, self.album, self.album_id = self.album, [], None
            try:
                self.send_album(posts)
            except ApiError as exc:
                log.error("Album lost: %s", exc)

    def handle(self, post: dict) -> None:
        group = post.get("media_group_id")
        if group and group == self.album_id:
            self.album.append(post)
            self.album_seen_at = time.monotonic()
            return
        self.flush_album()
        if group:
            self.album, self.album_id, self.album_seen_at = [post], group, time.monotonic()
            return
        try:
            self.send_post(post)
        except ApiError as exc:
            log.error("Post %s lost after retries: %s", post.get("message_id"), exc)

    # ---- loop
    def run(self) -> None:
        self.resolve_channel()
        log.info("Bridge started; posting to Bale chat %s", self.cfg.bale_channel)
        saved_offset = self.state["offset"]
        while True:
            poll = 1 if self.album else 50
            try:
                updates = self.tg("getUpdates", offset=self.state["offset"], timeout=poll,
                                  allowed_updates=["channel_post"])
            except ApiError as exc:
                log.warning("Telegram polling error: %s", exc)
                time.sleep(5)
                continue
            for update in updates:
                post = update.get("channel_post")
                if post and post["chat"]["id"] == self.channel_id:
                    self.handle(post)
                self.state["offset"] = update["update_id"] + 1
            if self.album and time.monotonic() - self.album_seen_at >= ALBUM_WAIT_SECONDS:
                self.flush_album()
            # Persist only when no album is half-collected, so a restart re-reads it whole.
            if not self.album and self.state["offset"] != saved_offset:
                self._save_state()
                saved_offset = self.state["offset"]

    def run_once(self) -> None:
        """Mirror everything queued on Telegram, then exit (for scheduled runners).

        Telegram keeps unconfirmed updates for 24 hours and treats a getUpdates
        call with a higher offset as confirmation. Each post (or whole album) is
        confirmed only after Bale accepted it; on a Bale error the run stops and
        the post stays queued for the next run.
        """
        self.resolve_channel()
        offset, count = self.state["offset"], 0
        allowed = ["channel_post"]
        while True:
            updates = self.tg("getUpdates", offset=offset, timeout=0, limit=100, allowed_updates=allowed)
            if not updates:
                break
            i = 0
            while i < len(updates):
                last = i
                post = updates[i].get("channel_post")
                if post and post["chat"]["id"] == self.channel_id:
                    group = post.get("media_group_id")
                    if group:
                        posts = [post]
                        while last + 1 < len(updates) and \
                                (updates[last + 1].get("channel_post") or {}).get("media_group_id") == group:
                            last += 1
                            posts.append(updates[last]["channel_post"])
                        self.send_album(posts)
                    else:
                        self.send_post(post)
                    count += 1
                offset = updates[last]["update_id"] + 1
                self.tg("getUpdates", offset=offset, timeout=0, limit=1, allowed_updates=allowed)  # confirm
                self.state["offset"] = offset
                self._save_state()
                i = last + 1
        log.info("Run finished: %d channel posts mirrored", count)


    def _peek(self, relay_chat: str, message_id: int) -> dict | None:
        """Read an old channel post by forwarding it to a private chat, then deleting the copy."""
        try:
            msg = self.tg("forwardMessage", chat_id=relay_chat, from_chat_id=self.channel_id,
                          message_id=message_id, disable_notification=True)
        except ApiError:
            return None  # deleted post or service message
        try:
            self.tg("deleteMessage", chat_id=relay_chat, message_id=msg["message_id"])
        except ApiError as exc:
            log.warning("Could not delete relay copy of %s: %s", message_id, exc)
        msg["message_id"] = message_id
        return msg

    def backfill(self, count: int, relay_chat: str, start_hint: int, skip: set[int]) -> None:
        """Send the last ``count`` channel posts to Bale, oldest first.

        The Bot API cannot read channel history, so each post is forwarded to
        ``relay_chat`` (a private chat with the bot), read, and the copy deleted.
        Albums arrive as separate items. Posts in ``skip`` count towards
        ``count`` but are not sent (already on Bale).
        """
        self.resolve_channel()
        latest, probe, misses = None, start_hint, 0
        while misses < 15:
            if self._peek(relay_chat, probe):
                latest, misses = probe, 0
            else:
                misses += 1
            probe += 1
        if latest is None:
            raise SystemExit(f"No channel post found at or after id {start_hint}")
        posts: list[dict] = []
        found, mid = 0, latest
        while found < count and mid > 0 and latest - mid < count * 4:
            post = self._peek(relay_chat, mid)
            if post:
                found += 1
                if mid not in skip:
                    posts.append(post)
            mid -= 1
        posts.reverse()
        log.info("Latest post %s; sending %d of the last %d posts: %s",
                 latest, len(posts), found, [p["message_id"] for p in posts])
        for post in posts:
            self.send_post(post)
            time.sleep(1)
        log.info("Backfill finished")


def main() -> None:
    load_env_file(HERE / ".env")
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(message)s")
    bridge = Bridge(Config())
    if "--check" in sys.argv:
        # Short hashes let you compare tokens across machines without revealing them.
        log.info("Token fingerprints: telegram %s, bale %s",
                 hashlib.sha256(bridge.cfg.tg_token.encode()).hexdigest()[:8],
                 hashlib.sha256(bridge.cfg.bale_token.encode()).hexdigest()[:8])
        bridge.resolve_channel()
        me = call(bridge.cfg.bale_api, bridge.cfg.bale_token, "getMe")
        chat = bridge.bale("getChat", {})
        log.info("Bale bot @%s can reach channel %s", me.get("username"), chat.get("title"))
        return
    if "--upload-test" in sys.argv:
        # Upload random data to an invalid chat: measures Bale upload speed, publishes nothing.
        for size_mb in (1, 3, 10):
            started = time.monotonic()
            try:
                call(bridge.cfg.bale_api, bridge.cfg.bale_token, "sendDocument", {"chat_id": "1"},
                     {"document": ("t.bin", os.urandom(size_mb * 1024 * 1024))}, timeout=60)
            except ApiError as exc:
                log.info("%d MB upload: %.1fs -> %s", size_mb, time.monotonic() - started, exc)
        return
    if "--backfill" in sys.argv:
        skip = {int(x) for x in os.environ.get("BACKFILL_SKIP", "").replace(",", " ").split()}
        bridge.backfill(int(os.environ.get("BACKFILL_COUNT", "30")), os.environ["RELAY_CHAT"],
                        int(os.environ.get("BACKFILL_FROM", "1")), skip)
        return
    if "--once" in sys.argv:
        bridge.run_once()
        return
    try:
        bridge.run()
    except KeyboardInterrupt:
        log.info("Stopped")


if __name__ == "__main__":
    main()
