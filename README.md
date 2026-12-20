# comfyui-s3cache

Zero-dependency ComfyUI custom node that offloads `/view`, `/api/view`, and `/upload/image` media (`output/`, `temp/`, `input/`, images, video, and MaskEditor layers) to Cloudflare R2 (or S3-compatible storage).

- **WebP previews, lossless originals & MaskEditor**: `<img>` previews (`output`, `temp`, `input`) and `?preview=` requests are served as WebP from R2; `Save Image` downloads get `Content-Disposition: attachment` originals in-place; MaskEditor `channel=rgb` (lossless WebP or cached RGB original), `channel=a` (deduplicated alpha PNG), and `clipspace-paint-*` stay lossless via R2.
- **Direct-to-R2 upload relay**: `/upload/image` POSTs >= 64 KB (including MaskEditor saves) upload directly from the browser to R2 via presigned `PUT`, then ComfyUI pulls from R2 and caches the object key. Automatically falls back to native upload if `PUT` is blocked by CORS.
- **Fast page reloads**: sets `Cache-Control: public, max-age=31536000, immutable` on Vite-hashed `/assets/*` bundles, `no-cache` (304 revalidation) on other static JS/CSS instead of ComfyUI's `no-store`, and gzip-compresses static JS/CSS and large JSON API responses (`/api/object_info`, `/api/history`).
- **No tunnel fallback by default**: retries stalled/5xx uploads on fresh connections, uses `307` wait hops under proxy timeouts, and returns `503` instead of falling back to local media unless enabled in settings.
- **Native logging**: logs `[R2]` events through ComfyUI's standard `logging` setup.

## Setup

```sh
cd /path/to/ComfyUI/custom_nodes
git clone git@github.com:Lumither/comfyui-s3cache.git

mkdir -m 700 -p ~/.config/comfy-s3-transport
cp comfyui-s3cache/config.example.toml ~/.config/comfy-s3-transport/config.toml
chmod 600 ~/.config/comfy-s3-transport/config.toml
```

Fill in `account_id`, `bucket`, `access_key_id`, and `secret_access_key` (or `endpoint` for non-R2 S3), then allow your WebUI origin(s) in bucket CORS with methods `GET`, `HEAD`, `PUT` and headers `Comfy-User`, `Range`, `Content-Type`.

Restart ComfyUI and check for `[R2] Transport ready` in logs. Settings are available under **Settings > R2**.
