"""Serve ComfyUI images and media via Cloudflare R2 with WebP previews and lossless downloads."""
import logging
import os
from pathlib import Path
import time
from urllib.parse import urlencode

from aiohttp import web

import folder_paths
from comfy.cli_args import args
from server import PromptServer

from .r2 import IMAGE_TYPES, MEDIA_TYPES, R2Transport

NODE_CLASS_MAPPINGS = {}
VIEW_PATHS = ("/view", "/api/view")
CONFIG_PATH = Path(os.environ.get("COMFY_S3_CONFIG", Path.home() / ".config/comfy-s3-transport/config.toml"))
WAIT_WINDOW = float(os.environ.get("COMFY_S3_WAIT_WINDOW", "75"))
MAX_WAIT_HOPS = 2
CONDITIONAL_HEADERS = ("If-None-Match", "If-Modified-Since", "If-Match", "If-Unmodified-Since")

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
    if kind not in ("output", "temp", "input"):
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


def _select_variant(request, file_path: Path, kind: str, webp_preview: bool) -> str:
    ext = file_path.suffix.lower()
    if ext not in IMAGE_TYPES:
        return "original"
    query = request.query
    if "preview" in query:
        parts = query["preview"].split(";")
        fmt = parts[0].lower()
        if fmt not in ("webp", "jpeg"):
            fmt = "webp"
        quality = int(parts[-1]) if parts[-1].isdigit() else 85
        return f"{fmt};{max(1, min(100, quality))}"
    if webp_preview and kind in ("output", "temp") and "Range" not in request.headers:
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
    if query.get("channel", "rgba") != "rgba":
        log.info("[R2] view.local file=%r type=%s variant=channel reason=channel", relative, kind)
        return await handler(request)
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
        if kind == "output" and variant != "original" and preupload_original:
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


if not args.disable_api_nodes:
    WEB_DIRECTORY = "./web"
    PromptServer.instance.app.cleanup_ctx.append(_lifecycle)
    PromptServer.instance.app.middlewares.append(r2_view_middleware)
