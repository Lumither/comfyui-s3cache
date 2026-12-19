# comfyui-s3cache

Zero-dependency ComfyUI custom node that offloads `/view` and `/api/view` media (`output/`, `temp/`, `input/`, images and video) to Cloudflare R2 (or S3-compatible storage) via presigned `302` redirects.

- **WebP previews, lossless originals**: `<img>` previews and `?preview=` requests are uploaded and served as WebP; downloads (`Save Image`) get `Content-Disposition: attachment` originals in-place; `Open Image` / `Copy Image` get original files.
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

Fill in `account_id`, `bucket`, `access_key_id`, and `secret_access_key` (or `endpoint` for non-R2 S3), then allow your WebUI origin(s) in bucket CORS with methods `GET`, `HEAD` and headers `Comfy-User`, `Range`.

Restart ComfyUI and check for `[R2] Transport ready` in logs. Settings are available under **Settings > R2**.
