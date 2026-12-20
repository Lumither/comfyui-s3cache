"""Serve and relay ComfyUI media via Cloudflare R2 with WebP previews and lossless downloads."""
import asyncio
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import urlencode

from aiohttp import web

from app.assets.services.ingest import register_file_in_place
from app.assets.services.path_utils import get_known_subfolder_tags
from comfy.cli_args import args
import folder_paths
import node_helpers
from server import PromptServer

from .r2 import IMAGE_TYPES, MAX_FILE_BYTES, MEDIA_TYPES, R2Transport, file_version

NODE_CLASS_MAPPINGS = {}
VIEW_PATHS = ("/view", "/api/view")
CONFIG_PATH = Path(os.environ.get("COMFY_S3_CONFIG", Path.home() / ".config/comfy-s3-transport/config.toml"))
WAIT_WINDOW = float(os.environ.get("COMFY_S3_WAIT_WINDOW", "75"))
MAX_WAIT_HOPS = 2
CONDITIONAL_HEADERS = ("If-None-Match", "If-Modified-Since", "If-Match", "If-Unmodified-Since")
UPLOAD_TYPES = ("input", "temp", "output")
HASHED_ASSET_RE = re.compile(
    r"^/assets/.+-[A-Za-z0-9_-]{6,}\.(?:js|mjs|css|woff2?|ttf|eot|svg|json|wasm)(?:\.map)?$"
)
CACHEABLE_STATIC_EXTS = (".js", ".mjs", ".css", ".woff", ".woff2", ".ttf", ".eot", ".svg", ".wasm", ".map")
COMPRESSIBLE_FILE_EXTS = (".js", ".mjs", ".css", ".html", ".json", ".svg", ".map", ".txt")
COMPRESSIBLE_TYPES = (
    "application/json",
    "application/javascript",
    "text/javascript",
    "text/css",
    "text/html",
    "text/plain",
    "image/svg+xml",
)

log = logging.getLogger("comfyui_s3_transport")
_transport: R2Transport | None = None


def _resolve_media(request):
    query = request.query
    filename = query.get("filename", "")
    if not filename or filename.startswith("blake3:") or filename[0] == "/" or ".." in filename:
        return None
    annotated_name, annotated_dir = folder_paths.annotated_filepath(filename)
    if annotated_dir is not None or not annotated_name or os.path.basename(annotated_name) != annotated_name:
        return None

    kind = query.get("type", "output")
    if kind not in UPLOAD_TYPES:
        return None
    base_dir = folder_paths.get_directory_by_type(kind)
    if base_dir is None:
        return None
    base_abs = os.path.abspath(base_dir)

    subfolder = query.get("subfolder", "")
    target_dir = os.path.join(base_abs, subfolder) if subfolder else base_abs
    if os.path.commonpath((os.path.abspath(target_dir), base_abs)) != base_abs:
        return None

    file_path = Path(target_dir) / annotated_name
    if not file_path.exists() or file_path.is_symlink():
        return None
    try:
        resolved = file_path.resolve(strict=True)
        if not resolved.is_relative_to(Path(base_abs).resolve(strict=True)):
            return None
    except OSError:
        return None

    if file_path.suffix.lower() not in MEDIA_TYPES:
        return None
    relative = Path(subfolder) / annotated_name if subfolder else Path(annotated_name)
    return file_path, str(relative), kind


def _resolve_upload_target(kind: str, subfolder: str, filename: str):
    if kind not in UPLOAD_TYPES:
        kind = "input"
    upload_dir = folder_paths.get_directory_by_type(kind)
    if upload_dir is None:
        return None
    if not filename or "/" in filename or "\\" in filename or ".." in filename or os.path.basename(filename) != filename:
        return None
    upload_abs = os.path.abspath(upload_dir)
    norm_sub = os.path.normpath(subfolder) if subfolder else ""
    full_dir = os.path.abspath(os.path.join(upload_abs, norm_sub)) if norm_sub and norm_sub != "." else upload_abs
    filepath = os.path.abspath(os.path.join(full_dir, filename))
    if os.path.commonpath((upload_abs, filepath)) != upload_abs:
        return None
    return upload_abs, full_dir, filepath, kind


def _select_variant(request, file_path: Path, kind: str, webp_preview: bool) -> str | None:
    ext = file_path.suffix.lower()
    query = request.query
    channel = query.get("channel", "rgba")

    if ext not in IMAGE_TYPES:
        return "original" if channel == "rgba" else None

    if "preview" in query:
        parts = query["preview"].split(";")
        fmt = parts[0].lower()
        if fmt not in ("webp", "jpeg") or "a" in channel:
            fmt = "webp"
        quality = int(parts[-1]) if parts[-1].isdigit() else 85
        quality = max(1, min(100, quality))
        if channel == "rgb":
            return f"{fmt};{quality};rgb"
        return f"{fmt};{quality}"

    if channel == "rgb":
        return "channel:rgb"
    if channel == "a":
        return "channel:a"
    if channel != "rgba":
        return None

    # MaskEditor loads clipspace-paint-*.png without a channel query parameter and needs lossless alpha.
    allow_webp = webp_preview and "Range" not in request.headers and not (
        kind == "input" and file_path.name.startswith("clipspace-paint-")
    )
    if allow_webp:
        dest = request.headers.get("Sec-Fetch-Dest", "")
        accept = request.headers.get("Accept", "").lower()
        # Over plain HTTP (e.g. Tailscale IP), browsers omit Sec-Fetch-Dest.
        # <img> sends Accept starting with image/ (with image/webp, without text/html),
        # while Open Image / <a download> sends text/html and fetch() sends */*.
        is_img_request = (
            (dest == "image" and (not accept or "image/webp" in accept or "*/*" in accept))
            or (not dest and "image/webp" in accept and "text/html" not in accept)
        )
        if is_img_request:
            return "webp;85"
    return "original"


def _retry_self_url(request, next_hop: int) -> str:
    params = [(k, v) for k, v in request.query.items() if k != "_r2_wait"]
    params.append(("_r2_wait", str(next_hop)))
    return f"{request.path}?{urlencode(params)}"


def _save_uploaded_bytes(full_dir: str, filepath: str, filename: str, data: bytes, overwrite: bool) -> tuple[str, str]:
    os.makedirs(full_dir, exist_ok=True)
    split = os.path.splitext(filename)
    is_duplicate = False

    if not overwrite:
        data_hash = node_helpers.hasher()(data).hexdigest()
        i = 1
        while os.path.exists(filepath):
            with open(filepath, "rb") as existing:
                if node_helpers.hasher()(existing.read()).hexdigest() == data_hash:
                    is_duplicate = True
                    break
            filename = f"{split[0]} ({i}){split[1]}"
            filepath = os.path.join(full_dir, filename)
            i += 1

    if not is_duplicate:
        with open(filepath, "wb") as f:
            f.write(data)
    return filename, filepath


async def _lifecycle(app):
    global _transport
    try:
        transport = R2Transport(CONFIG_PATH)
        await transport.start()
        _transport = transport
    except (OSError, ValueError) as exc:
        log.warning("[R2] Disabled: %s", exc)
        _transport = None
    try:
        yield
    finally:
        if _transport is not None:
            await _transport.close()
            _transport = None


@web.middleware
async def r2_view_middleware(request, handler):
    if request.method != "GET" or request.path not in VIEW_PATHS or _transport is None:
        return await handler(request)

    resolved = _resolve_media(request)
    if resolved is None:
        return await handler(request)
    file_path, relative, kind = resolved

    query = request.query
    if request.headers.get("Sec-Fetch-Mode") == "same-origin":
        log.info("[R2] view.local file=%r type=%s variant=original reason=same_origin_mode", relative, kind)
        return await handler(request)
    if any(h in request.headers for h in CONDITIONAL_HEADERS):
        log.info("[R2] view.local file=%r type=%s variant=original reason=conditional", relative, kind)
        return await handler(request)

    settings = PromptServer.instance.user_manager.settings.get_settings(request)
    webp_preview = bool(settings.get("R2.Transport.WebPPreview", True))
    fallback_local = bool(settings.get("R2.Transport.FallbackToLocal", False))
    preupload_original = bool(settings.get("R2.Transport.PreuploadOriginal", False))
    attachment = query.get("_r2_download") == "1"
    variant = "original" if attachment else _select_variant(request, file_path, kind, webp_preview)
    if variant is None:
        log.info("[R2] view.local file=%r type=%s variant=channel reason=unsupported_channel", relative, kind)
        return await handler(request)

    started = time.monotonic()
    url, status = await _transport.get_signed_url(
        file_path, relative, kind, variant, WAIT_WINDOW, attachment=attachment
    )
    wait_ms = (time.monotonic() - started) * 1000

    if status == "ok" and url is not None:
        log.info(
            "[R2] view.redirect file=%r type=%s variant=%s wait_ms=%.0f",
            relative, kind, variant, wait_ms,
        )
        if kind == "output" and variant not in ("original", "channel:rgb", "channel:a") and preupload_original:
            _transport.schedule_background_original(file_path, relative, kind)
        return web.Response(
            status=302,
            headers={
                "Location": url,
                "Cache-Control": "private, no-store",
                "Vary": "Sec-Fetch-Dest, Accept",
                "Referrer-Policy": "no-referrer",
            },
        )

    if status == "uploading":
        raw_hop = query.get("_r2_wait", "0")
        hop = int(raw_hop) if raw_hop.isdigit() else 0
        if hop < MAX_WAIT_HOPS:
            log.info(
                "[R2] view.wait_retry file=%r type=%s variant=%s hop=%d wait_ms=%.0f",
                relative, kind, variant, hop + 1, wait_ms,
            )
            return web.Response(
                status=307,
                headers={
                    "Location": _retry_self_url(request, hop + 1),
                    "Cache-Control": "private, no-store",
                },
            )

    if fallback_local:
        log.warning(
            "[R2] view.local file=%r type=%s variant=%s reason=%s wait_ms=%.0f",
            relative, kind, variant, status, wait_ms,
        )
        return await handler(request)

    log.warning(
        "[R2] view.unavailable file=%r type=%s variant=%s reason=%s wait_ms=%.0f",
        relative, kind, variant, status, wait_ms,
    )
    return web.Response(
        status=503,
        text="R2 upload in progress or failed; retry shortly",
        headers={
            "Retry-After": "5",
            "Cache-Control": "private, no-store",
        },
    )


def _register_upload_routes(routes):
    @routes.post("/s3cache/upload/presign")
    async def presign_upload(request):
        if _transport is None:
            return web.Response(status=503)
        settings = PromptServer.instance.user_manager.settings.get_settings(request)
        if not settings.get("R2.Transport.RelayUploads", True):
            return web.Response(status=403)
        try:
            body = await request.json()
        except ValueError:
            return web.Response(status=400)

        filename = str(body.get("filename") or "")
        subfolder = str(body.get("subfolder") or "")
        kind = str(body.get("type") or "input")
        size = body.get("size")
        if not isinstance(size, int) or not 0 < size <= MAX_FILE_BYTES:
            return web.Response(status=400)
        target = _resolve_upload_target(kind, subfolder, filename)
        if target is None:
            return web.Response(status=400)
        _, _, _, image_upload_type = target

        ext = Path(filename).suffix.lower() or ".png"
        token, key, put_url = _transport.create_upload_slot(ext)
        log.info(
            "[R2] relay.presign file=%r type=%s bytes=%d key=%s",
            str(Path(subfolder) / filename) if subfolder else filename,
            image_upload_type,
            size,
            key,
        )
        return web.json_response({"token": token, "put_url": put_url})

    @routes.post("/s3cache/upload/commit")
    async def commit_upload(request):
        if _transport is None:
            return web.Response(status=503)
        try:
            body = await request.json()
        except ValueError:
            return web.Response(status=400)

        token = str(body.get("token") or "")
        filename = str(body.get("filename") or "")
        subfolder = str(body.get("subfolder") or "")
        kind = str(body.get("type") or "input")
        overwrite = str(body.get("overwrite") or "").lower() in ("true", "1")

        target = _resolve_upload_target(kind, subfolder, filename)
        if not token or target is None:
            return web.Response(status=400)
        _, full_dir, filepath, image_upload_type = target

        fetched = await _transport.fetch_uploaded(token)
        if fetched is None:
            return web.Response(status=502, text="Failed to fetch uploaded object from R2")
        key, data = fetched

        saved_name, saved_path = await asyncio.to_thread(
            _save_uploaded_bytes, full_dir, filepath, filename, data, overwrite
        )
        saved_file = Path(saved_path)
        try:
            ver = file_version(saved_file.lstat())
            _transport.record_uploaded(saved_file, "original", ver, key)
        except OSError:
            pass

        log.info(
            "[R2] relay.commit file=%r type=%s bytes=%d key=%s",
            str(Path(subfolder) / saved_name) if subfolder else saved_name,
            image_upload_type,
            len(data),
            key,
        )

        resp = {"name": saved_name, "subfolder": subfolder, "type": image_upload_type}
        if args.enable_assets:
            try:
                tag = image_upload_type if image_upload_type in ("input", "output") else "input"
                tags = [tag]
                tags.extend(get_known_subfolder_tags(subfolder))
                result = register_file_in_place(abs_path=saved_path, name=saved_name, tags=tags)
                resp["asset"] = {
                    "id": result.ref.id,
                    "name": result.ref.name,
                    "asset_hash": result.asset.hash,
                    "size": result.asset.size_bytes,
                    "mime_type": result.asset.mime_type,
                    "tags": result.tags,
                }
            except Exception:
                log.warning("[R2] Failed to register relayed upload as asset", exc_info=True)
        return web.json_response(resp)


def _add_vary(response, token: str):
    existing = response.headers.get("Vary")
    if not existing:
        response.headers["Vary"] = token
    elif token.lower() not in (v.strip().lower() for v in existing.split(",")):
        response.headers["Vary"] = f"{existing}, {token}"


@web.middleware
async def asset_cache_middleware(request, handler):
    response = await handler(request)
    if request.method != "GET" or response.status != 200 or request.path in VIEW_PATHS:
        return response

    path = request.path
    lower_path = path.lower()
    if isinstance(response, web.FileResponse):
        if HASHED_ASSET_RE.match(path):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif "Cache-Control" not in response.headers and lower_path.endswith(CACHEABLE_STATIC_EXTS):
            # Override ComfyUI's default no-store so browsers revalidate via 304 Not Modified.
            response.headers["Cache-Control"] = "no-cache"

    if (
        "gzip" not in request.headers.get("Accept-Encoding", "").lower()
        or "Content-Encoding" in response.headers
        or "Range" in request.headers
    ):
        return response

    if isinstance(response, web.FileResponse):
        # Avoid aiohttp's FileResponse gzip trailer bug when conditional headers turn into 304.
        if (
            "If-Modified-Since" not in request.headers
            and "If-None-Match" not in request.headers
            and lower_path.endswith(COMPRESSIBLE_FILE_EXTS)
        ):
            response.enable_compression()
            _add_vary(response, "Accept-Encoding")
    elif isinstance(response, web.Response):
        if response.content_type in COMPRESSIBLE_TYPES and response.body and len(response.body) >= 1024:
            response.enable_compression()
            _add_vary(response, "Accept-Encoding")

    return response


if not args.disable_api_nodes:
    WEB_DIRECTORY = "./web"
    _register_upload_routes(PromptServer.instance.routes)
    PromptServer.instance.app.cleanup_ctx.append(_lifecycle)
    PromptServer.instance.app.middlewares.append(asset_cache_middleware)
    PromptServer.instance.app.middlewares.append(r2_view_middleware)
