"""In-process Cloudflare R2 / S3v4 uploader, presigner, and upload relay."""
import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
from io import BytesIO
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time
import tomllib
from urllib.parse import quote, urlsplit
import uuid

import aiohttp
from PIL import Image

log = logging.getLogger("comfyui_s3_transport")

IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
MEDIA_TYPES = {
    **IMAGE_TYPES,
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}
MAX_FILE_BYTES = 256 * 1024 * 1024
CONNECT_TIMEOUT = 10.0
MIN_ATTEMPT_TIMEOUT = 30.0
MIN_RATE_BYTES_PER_SEC = 64 * 1024
MAX_ATTEMPTS = 4
PRESIGN_EXPIRES = 300
MAX_PENDING_UPLOADS = 64
RETRYABLE_STATUSES = (408, 425, 429, 500, 502, 503, 504)


def file_version(st):
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_key(secret: str, date_stamp: str, region: str) -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "s3")
    return _hmac_sha256(k_service, "aws4_request")


def _encode_path(bucket: str, key: str) -> str:
    parts = [quote(bucket, safe="-_.~")]
    parts.extend(quote(seg, safe="-_.~") for seg in key.split("/"))
    return "/" + "/".join(parts)


def load_config(config_path: Path):
    st = config_path.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("R2 config must be owned by this account with mode 0600")
    with config_path.open("rb") as f:
        settings = tomllib.load(f)
    account = settings.get("account_id", "")
    endpoint = settings.get("endpoint")
    if account:
        if not re.fullmatch(r"[a-fA-F0-9]{32}", account):
            raise ValueError("Expected a 32-char Cloudflare account_id")
        endpoint = f"https://{account}.r2.cloudflarestorage.com"
    if not endpoint:
        raise ValueError("Fill in account_id or endpoint in config.toml")
    parsed = urlsplit(endpoint)
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Invalid storage endpoint")
    is_loopback = parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if parsed.scheme != "https" and not is_loopback:
        raise ValueError("Use HTTPS or a loopback endpoint")
    bucket = settings.get("bucket")
    region = settings.get("region") or "auto"
    access_key = settings.get("access_key_id")
    secret_key = settings.get("secret_access_key")
    if not bucket or not access_key or not secret_key:
        raise ValueError("Fill in bucket, access_key_id and secret_access_key")
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    scope = hashlib.sha256(repr((base_url, region, bucket)).encode()).hexdigest()[:20]
    return {
        "base_url": base_url,
        "host": parsed.netloc,
        "region": region,
        "bucket": bucket,
        "access_key": access_key,
        "secret_key": secret_key,
        "scope": scope,
    }


def _read_regular_file(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_FILE_BYTES:
            return None, None
        data = f.read(MAX_FILE_BYTES + 1)
        if len(data) != st.st_size or file_version(os.fstat(f.fileno())) != file_version(st):
            return None, None
    return data, file_version(st)


def _is_opaque_rgb(path: Path) -> bool:
    try:
        with Image.open(path) as img:
            return img.mode == "RGB" and "transparency" not in img.info
    except OSError:
        return False


def _encode_preview(data: bytes, fmt: str, quality: int, drop_alpha: bool = False) -> bytes:
    with Image.open(BytesIO(data)) as img:
        if fmt == "jpeg" or drop_alpha:
            img = img.convert("RGB")
        buf = BytesIO()
        save_kwargs = {"format": fmt.upper(), "quality": quality}
        if fmt == "webp":
            save_kwargs["method"] = 4
        img.save(buf, **save_kwargs)
        return buf.getvalue()


def _encode_channel_rgb(data: bytes) -> bytes:
    with Image.open(BytesIO(data)) as img:
        if img.mode == "RGBA":
            r, g, b, _ = img.split()
            rgb = Image.merge("RGB", (r, g, b))
        else:
            rgb = img.convert("RGB")
        buf = BytesIO()
        rgb.save(buf, format="WEBP", lossless=True, quality=75, method=4)
        return buf.getvalue()


def _encode_channel_alpha(data: bytes) -> bytes:
    with Image.open(BytesIO(data)) as img:
        if img.mode == "RGBA":
            _, _, _, a = img.split()
        else:
            a = Image.new("L", img.size, 255)
        alpha_img = Image.new("RGBA", img.size)
        alpha_img.putalpha(a)
        buf = BytesIO()
        alpha_img.save(buf, format="PNG")
        return buf.getvalue()


def _prepare_payload(path: Path, kind: str, variant: str):
    data, ver = _read_regular_file(path)
    if data is None:
        return None
    ext = path.suffix.lower()
    src_hash = hashlib.sha256(data).hexdigest()

    if variant == "original":
        content_type = MEDIA_TYPES[ext]
        key = f"comfyui/{kind}/{src_hash}{ext}"
        return ver, key, data, content_type

    if variant == "channel:rgb":
        encoded = _encode_channel_rgb(data)
        key = f"comfyui/channel/{kind}/{src_hash}-rgb.webp"
        return ver, key, encoded, "image/webp"

    if variant == "channel:a":
        encoded = _encode_channel_alpha(data)
        out_hash = hashlib.sha256(encoded).hexdigest()
        key = f"comfyui/channel/a/{out_hash}.png"
        return ver, key, encoded, "image/png"

    parts = variant.split(";")
    fmt = parts[0] if parts[0] in ("webp", "jpeg") else "webp"
    quality = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 85
    quality = max(1, min(100, quality))
    drop_alpha = len(parts) > 2 and parts[2] == "rgb"
    if fmt == "webp" and ext == ".webp" and not drop_alpha and len(data) <= 512 * 1024:
        encoded = data
    else:
        encoded = _encode_preview(data, fmt, quality, drop_alpha=drop_alpha)
    out_ext = ".jpg" if fmt == "jpeg" else ".webp"
    content_type = "image/jpeg" if fmt == "jpeg" else "image/webp"
    suffix = "-rgb" if drop_alpha else ""
    key = f"comfyui/preview/{kind}/{src_hash}-{fmt}-{quality}{suffix}{out_ext}"
    return ver, key, encoded, content_type


class R2Transport:
    def __init__(self, config_path: Path, db_dir: Path | None = None):
        self.cfg = load_config(config_path)
        db_dir = db_dir or config_path.parent
        db_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_dir / f"objects-{self.cfg['scope']}.sqlite")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS objects ("
            "path TEXT NOT NULL, variant TEXT NOT NULL, version TEXT NOT NULL, key TEXT NOT NULL, "
            "PRIMARY KEY (path, variant))"
        )
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_objects_key ON objects(key)")
        self.db.commit()
        self.session: aiohttp.ClientSession | None = None
        self.inflight: dict[tuple[str, str, str], asyncio.Task] = {}
        self.pending_uploads: dict[str, tuple[str, float]] = {}
        self.preview_sem = asyncio.Semaphore(3)
        self.original_sem = asyncio.Semaphore(1)
        self.bg_tasks: set[asyncio.Task] = set()
        self.active_previews = 0
        self.preview_idle = asyncio.Event()
        self.preview_idle.set()

    async def start(self):
        connector = aiohttp.TCPConnector(limit=8, enable_cleanup_closed=True)
        self.session = aiohttp.ClientSession(connector=connector)
        log.info("[R2] Transport ready (bucket=%s)", self.cfg["bucket"])

    async def close(self):
        for task in list(self.bg_tasks) + list(self.inflight.values()):
            task.cancel()
        if self.bg_tasks or self.inflight:
            await asyncio.gather(*self.bg_tasks, *self.inflight.values(), return_exceptions=True)
        if self.session is not None:
            await self.session.close()
            self.session = None
        self.db.close()

    def _put_headers(self, canonical_path: str, payload_hash: str, content_type: str, force_close: bool):
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        scope = f"{date_stamp}/{self.cfg['region']}/s3/aws4_request"
        canonical_headers = (
            f"cache-control:private, no-store\n"
            f"content-type:{content_type}\n"
            f"host:{self.cfg['host']}\n"
            f"x-amz-content-sha256:{payload_hash}\n"
            f"x-amz-date:{amz_date}\n"
        )
        signed_headers = "cache-control;content-type;host;x-amz-content-sha256;x-amz-date"
        canonical_request = (
            f"PUT\n{canonical_path}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
        )
        string_to_sign = (
            f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
            f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
        )
        sig_key = _sigv4_key(self.cfg["secret_key"], date_stamp, self.cfg["region"])
        signature = hmac.new(sig_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        headers = {
            "Cache-Control": "private, no-store",
            "Content-Type": content_type,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self.cfg['access_key']}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
        }
        if force_close:
            headers["Connection"] = "close"
        return headers

    def _presign(self, method: str, key: str, extra_params: list[tuple[str, str]], expires: int) -> str:
        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        scope = f"{date_stamp}/{self.cfg['region']}/s3/aws4_request"
        canonical_path = _encode_path(self.cfg["bucket"], key)
        params = [
            ("X-Amz-Algorithm", "AWS4-HMAC-SHA256"),
            ("X-Amz-Credential", f"{self.cfg['access_key']}/{scope}"),
            ("X-Amz-Date", amz_date),
            ("X-Amz-Expires", str(expires)),
            ("X-Amz-SignedHeaders", "host"),
            *extra_params,
        ]
        encoded_params = sorted(
            (quote(k, safe="-_.~"), quote(v, safe="-_.~")) for k, v in params
        )
        canonical_query = "&".join(f"{k}={v}" for k, v in encoded_params)
        canonical_request = (
            f"{method}\n{canonical_path}\n{canonical_query}\n"
            f"host:{self.cfg['host']}\n\nhost\nUNSIGNED-PAYLOAD"
        )
        string_to_sign = (
            f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
            f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
        )
        sig_key = _sigv4_key(self.cfg["secret_key"], date_stamp, self.cfg["region"])
        signature = hmac.new(sig_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{self.cfg['base_url']}{canonical_path}?{canonical_query}&X-Amz-Signature={signature}"

    def presign_get(self, key: str, download_name: str, expires: int = PRESIGN_EXPIRES, attachment: bool = False) -> str:
        disp_type = "attachment" if attachment else "inline"
        disposition = f"{disp_type}; filename*=UTF-8''" + quote(download_name, safe="")
        return self._presign("GET", key, [("response-content-disposition", disposition)], expires)

    def presign_put(self, key: str, expires: int = PRESIGN_EXPIRES) -> str:
        return self._presign("PUT", key, [], expires)

    def create_upload_slot(self, ext: str) -> tuple[str, str, str]:
        now = time.monotonic()
        expired = [tok for tok, (_, exp) in self.pending_uploads.items() if exp < now]
        for tok in expired:
            del self.pending_uploads[tok]
        if len(self.pending_uploads) >= MAX_PENDING_UPLOADS:
            oldest = min(self.pending_uploads, key=lambda t: self.pending_uploads[t][1])
            del self.pending_uploads[oldest]
        safe_ext = ext.lower() if re.fullmatch(r"\.[a-z0-9]{1,8}", ext.lower()) else ".bin"
        key = f"comfyui/uploads/{uuid.uuid4().hex}{safe_ext}"
        token = secrets.token_urlsafe(24)
        self.pending_uploads[token] = (key, now + PRESIGN_EXPIRES)
        return token, key, self.presign_put(key, PRESIGN_EXPIRES)

    async def fetch_uploaded(self, token: str) -> tuple[str, bytes] | None:
        assert self.session is not None
        entry = self.pending_uploads.pop(token, None)
        if entry is None:
            return None
        key, expires_at = entry
        if time.monotonic() > expires_at:
            return None
        url = self._presign("GET", key, [], 60)
        started = time.monotonic()
        timeout = aiohttp.ClientTimeout(total=120, connect=CONNECT_TIMEOUT, sock_connect=CONNECT_TIMEOUT, sock_read=30)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                async with self.session.get(url, timeout=timeout) as resp:
                    if 200 <= resp.status < 300:
                        if resp.content_length and resp.content_length > MAX_FILE_BYTES:
                            return None
                        data = await resp.read()
                        if not 0 < len(data) <= MAX_FILE_BYTES:
                            return None
                        log.info(
                            "[R2] relay.fetch key=%s bytes=%d elapsed_ms=%.0f retries=%d",
                            key, len(data), (time.monotonic() - started) * 1000, attempt - 1,
                        )
                        return key, data
                    if resp.status not in RETRYABLE_STATUSES:
                        log.warning("[R2] relay.fetch_failed key=%s status=%d", key, resp.status)
                        return None
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                log.warning(
                    "[R2] relay.fetch_retry key=%s attempt=%d/%d error=%s",
                    key, attempt, MAX_ATTEMPTS, type(exc).__name__,
                )
            if attempt < MAX_ATTEMPTS:
                await asyncio.sleep(min(attempt, 3))
        return None

    async def _put_once(self, key: str, data: bytes, content_type: str, force_close: bool):
        assert self.session is not None
        canonical_path = _encode_path(self.cfg["bucket"], key)
        url = f"{self.cfg['base_url']}{canonical_path}"
        payload_hash = hashlib.sha256(data).hexdigest()
        headers = self._put_headers(canonical_path, payload_hash, content_type, force_close)
        headers["Content-Length"] = str(len(data))

        attempt_timeout = max(MIN_ATTEMPT_TIMEOUT, 20.0 + len(data) / MIN_RATE_BYTES_PER_SEC)
        timeout = aiohttp.ClientTimeout(
            total=attempt_timeout,
            connect=CONNECT_TIMEOUT,
            sock_connect=CONNECT_TIMEOUT,
            sock_read=attempt_timeout,
        )
        async with self.session.put(url, data=data, headers=headers, timeout=timeout) as resp:
            await resp.read()
            return resp.status

    async def _put_with_retry(self, name: str, variant: str, key: str, data: bytes, content_type: str):
        started = time.monotonic()
        log.info("[R2] upload.start file=%r variant=%s bytes=%d key=%s", name, variant, len(data), key)
        last_status = "-"
        last_error = "unknown"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                status = await self._put_once(key, data, content_type, force_close=(attempt > 1))
                last_status = status
                if 200 <= status < 300:
                    elapsed_ms = (time.monotonic() - started) * 1000
                    log.info(
                        "[R2] upload.success file=%r variant=%s bytes=%d elapsed_ms=%.0f status=%d retries=%d",
                        name, variant, len(data), elapsed_ms, status, attempt - 1,
                    )
                    return True
                last_error = f"HTTP{status}"
                if status not in RETRYABLE_STATUSES:
                    break
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                last_status = "-"
                last_error = type(exc).__name__
            if attempt < MAX_ATTEMPTS:
                elapsed_ms = (time.monotonic() - started) * 1000
                log.warning(
                    "[R2] upload.retry file=%r variant=%s attempt=%d/%d elapsed_ms=%.0f error=%s status=%s",
                    name, variant, attempt, MAX_ATTEMPTS, elapsed_ms, last_error, last_status,
                )
                await asyncio.sleep(min(attempt, 3))
        elapsed_ms = (time.monotonic() - started) * 1000
        log.warning(
            "[R2] upload.failed file=%r variant=%s bytes=%d elapsed_ms=%.0f error=%s status=%s retries=%d",
            name, variant, len(data), elapsed_ms, last_error, last_status, attempt - 1,
        )
        return False

    def _lookup_cached(self, path: Path, variant: str, ver: str) -> str | None:
        row = self.db.execute(
            "SELECT version, key FROM objects WHERE path=? AND variant=?",
            (str(path), variant),
        ).fetchone()
        if row and row[0] == ver:
            return row[1]
        return None

    def _key_exists(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM objects WHERE key=? LIMIT 1", (key,)).fetchone() is not None

    def record_uploaded(self, path: Path, variant: str, ver: str, key: str):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO objects VALUES (?, ?, ?, ?)",
                (str(path), variant, ver, key),
            )

    async def _upload_task(self, path: Path, name: str, kind: str, variant: str, ver: str, is_background: bool):
        is_preview = variant != "original" and variant != "channel:rgb"
        if is_preview:
            self.active_previews += 1
            self.preview_idle.clear()
        try:
            if is_background and not is_preview:
                await self.preview_idle.wait()
            sem = self.preview_sem if is_preview else self.original_sem
            async with sem:
                cached = self._lookup_cached(path, variant, ver)
                if cached:
                    return cached
                prepared = await asyncio.to_thread(_prepare_payload, path, kind, variant)
                if prepared is None:
                    return None
                actual_ver, key, payload, content_type = prepared
                if actual_ver != ver:
                    return None
                if not self._key_exists(key):
                    ok = await self._put_with_retry(name, variant, key, payload, content_type)
                    if not ok:
                        return None
                try:
                    if file_version(path.lstat()) != ver:
                        return None
                except OSError:
                    return None
                self.record_uploaded(path, variant, ver, key)
                return key
        except (OSError, ValueError, sqlite3.Error) as exc:
            log.warning("[R2] publish.failed file=%r variant=%s error=%s", name, variant, type(exc).__name__)
            return None
        finally:
            if is_preview:
                self.active_previews -= 1
                if self.active_previews == 0:
                    self.preview_idle.set()
            self.inflight.pop((str(path), variant, ver), None)

    def _get_or_start_upload(self, path: Path, name: str, kind: str, variant: str, ver: str, is_background: bool = False):
        task_key = (str(path), variant, ver)
        task = self.inflight.get(task_key)
        if task is None:
            task = asyncio.create_task(self._upload_task(path, name, kind, variant, ver, is_background))
            self.inflight[task_key] = task
        return task

    def schedule_background_original(self, path: Path, name: str, kind: str):
        try:
            ver = file_version(path.lstat())
        except OSError:
            return
        if self._lookup_cached(path, "original", ver):
            return
        task_key = (str(path), "original", ver)
        if task_key in self.inflight:
            return
        task = self._get_or_start_upload(path, name, kind, "original", ver, is_background=True)
        self.bg_tasks.add(task)
        task.add_done_callback(self.bg_tasks.discard)

    async def get_signed_url(
        self,
        path: Path,
        name: str,
        kind: str,
        variant: str,
        wait_timeout: float,
        attachment: bool = False,
    ):
        try:
            st = path.lstat()
        except OSError:
            return None, "missing"
        if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_FILE_BYTES:
            return None, "invalid_file"
        ver = file_version(st)
        key = self._lookup_cached(path, variant, ver)

        # For channel=rgb on an already-opaque RGB image, reuse cached original on R2 with zero extra upload.
        if key is None and variant == "channel:rgb":
            orig_key = self._lookup_cached(path, "original", ver)
            if orig_key is not None and await asyncio.to_thread(_is_opaque_rgb, path):
                self.record_uploaded(path, variant, ver, orig_key)
                key = orig_key

        if key is None:
            task = self._get_or_start_upload(path, name, kind, variant, ver, is_background=False)
            try:
                key = await asyncio.wait_for(asyncio.shield(task), timeout=wait_timeout)
            except asyncio.TimeoutError:
                return None, "uploading"
            if key is None:
                return None, "upload_failed"

        download_name = path.name
        if variant == "channel:a":
            download_name = f"{path.stem}.png"
        elif variant == "channel:rgb":
            download_name = path.name if key.endswith(path.suffix.lower()) else f"{path.stem}.webp"
        elif variant != "original":
            fmt = variant.partition(";")[0]
            ext = ".jpg" if fmt == "jpeg" else ".webp"
            download_name = f"{path.stem}{ext}"
        return self.presign_get(key, download_name, attachment=attachment), "ok"
