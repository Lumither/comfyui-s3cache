import { app } from "../../scripts/app.js";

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

app.registerExtension({
    name: "ComfyUI.S3Transport.R2",
    settings: [
        {
            id: "R2.Transport.WebPPreview",
            name: "Serve WebP previews from R2",
            tooltip: "Encode canvas, history, and PreviewImage previews as WebP; downloads and Open Image still return original files.",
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
