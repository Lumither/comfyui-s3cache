import { api } from "../../scripts/api.js";
import { app } from "../../scripts/app.js";

const RELAY_MIN_BYTES = 64 * 1024;

// Cross-origin 302 redirects ignore the HTML <a download> attribute and rely on
// the target's Content-Disposition header. Tag ComfyUI download links so the
// backend signs R2 with Content-Disposition: attachment and downloads in place
// without navigating away from the ComfyUI tab.
document.addEventListener(
    "click",
    (event) => {
        const link = event.target instanceof Element ? event.target.closest("a[download]") : null;
        if (!link || !link.href) return;
        try {
            const url = new URL(link.href, window.location.origin);
            if (url.origin !== window.location.origin) return;
            if (url.pathname !== "/view" && url.pathname !== "/api/view") return;
            url.searchParams.delete("preview");
            url.searchParams.set("_r2_download", "1");
            link.href = url.toString();
        } catch {
            // Ignore non-HTTP hrefs such as blob: or data:
        }
    },
    true,
);

// Relay large /upload/image POSTs (e.g. MaskEditor layers, LoadImage uploads)
// directly to R2 via presigned PUT, then ask ComfyUI to pull from R2.
// Falls back transparently to native /upload/image if R2 PUT/CORS fails.
const origFetchApi = api.fetchApi.bind(api);
api.fetchApi = async function (route, options) {
    const method = (options?.method || "GET").toUpperCase();
    const isUploadRoute = route === "/upload/image" || route.startsWith("/upload/image?");
    if (!isUploadRoute || method !== "POST" || !(options?.body instanceof FormData)) {
        return origFetchApi(route, options);
    }
    const relayEnabled = app.extensionManager?.setting?.get("R2.Transport.RelayUploads") ?? true;
    if (!relayEnabled) {
        return origFetchApi(route, options);
    }

    const image = options.body.get("image");
    if (!(image instanceof Blob) || image.size < RELAY_MIN_BYTES) {
        return origFetchApi(route, options);
    }

    const filename = image instanceof File && image.name ? image.name : "upload.png";
    const type = String(options.body.get("type") || "input");
    const subfolder = String(options.body.get("subfolder") || "");
    const overwrite = String(options.body.get("overwrite") || "");

    try {
        const preRes = await origFetchApi("/s3cache/upload/presign", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ filename, size: image.size, type, subfolder }),
            signal: options.signal,
        });
        if (!preRes.ok) {
            return origFetchApi(route, options);
        }
        const { token, put_url: putUrl } = await preRes.json();

        const putRes = await fetch(putUrl, {
            method: "PUT",
            body: image,
            signal: options.signal,
        });
        if (!putRes.ok) {
            throw new Error(`R2 PUT failed (${putRes.status})`);
        }

        const commitRes = await origFetchApi("/s3cache/upload/commit", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token, filename, type, subfolder, overwrite }),
            signal: options.signal,
        });
        if (commitRes.ok) {
            return commitRes;
        }
        throw new Error(`R2 commit failed (${commitRes.status})`);
    } catch (err) {
        if (err?.name === "AbortError") {
            throw err;
        }
        console.warn("[R2] Direct upload relay failed (ensure R2 CORS allows PUT); falling back:", err);
        return origFetchApi(route, options);
    }
};

app.registerExtension({
    name: "ComfyUI.S3Transport.R2",
    settings: [
        {
            id: "R2.Transport.WebPPreview",
            name: "Serve WebP previews from R2",
            tooltip: "Encode canvas, history, input, and PreviewImage previews as WebP; downloads and MaskEditor layers stay lossless.",
            type: "boolean",
            defaultValue: true,
        },
        {
            id: "R2.Transport.RelayUploads",
            name: "Relay image uploads through R2",
            tooltip: "Upload images >= 64 KB (including MaskEditor saves) directly to R2 via presigned PUT so large uploads bypass control tunnels. Requires PUT in bucket CORS.",
            type: "boolean",
            defaultValue: true,
        },
        {
            id: "R2.Transport.PreuploadOriginal",
            name: "Pre-upload original outputs in background",
            tooltip: "Upload original output files at low priority when idle. Off by default to upload originals on demand.",
            type: "boolean",
            defaultValue: false,
        },
        {
            id: "R2.Transport.FallbackToLocal",
            name: "Fallback to local file on R2 failure",
            tooltip: "Off by default to prevent large media from falling back over control tunnels; returns 503 instead.",
            type: "boolean",
            defaultValue: false,
        },
    ],
});
