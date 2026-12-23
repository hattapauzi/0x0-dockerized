# 0x0-dockerized API

This is the HTTP API for the 0x0-dockerized file host.

---

## Overview

- Direct file uploads via `multipart/form-data` POST.
- Canonical URLs are 64-character hexadecimal HMAC-SHA256 digests. Without `FHOST_LINK_SECRET`, a guessed URL does not tell you whether a file exists.
- Legacy 12-character tokens return HTTP 301 to the canonical HMAC URL.
- Browser previews for Markdown (`.md`), CSV (`.csv`), video (`video/*`), raster images, PDFs, and plain text (`text/*`).
- `/download/` keeps the original filename.
- `/raw/` serves raster image, video, and PDF bytes inline for preview tags (`<img>`, `<video>`, and `<iframe>`).
- `/thumb/` serves cached JPEG poster thumbnails for video and PDF previews.
- Public file, preview, and media responses send `X-Robots-Tag: noindex`.
- Identical bytes, extension, and filename reuse the existing link and refresh retention.
- Retention follows a size curve. Cleanup prunes database rows and writes audit rows without IP addresses.

Base URL (local Docker): `http://localhost:8081`  
Base URL (production with TLS): `https://your-domain.example`

---

## Endpoints

### 1. Upload file

Upload a file to the service.

- **URL:** `/`
- **Method:** `POST`
- **Content-Type:** `multipart/form-data`
- **Form field:** `file` (binary or text payload)

#### Request headers
| Header | Type | Description |
|---|---|---|
| `Content-Type` | `string` | Must be `multipart/form-data; boundary=...` |

#### Request parameters
| Parameter | Location | Type | Required | Description |
|---|---|---|---|---|
| `file` | Form body | File | Yes | File content to upload. |

#### Response
- **Status:** `200 OK`
- **Content-Type:** `text/html; charset=utf-8` (or a plain URL string)
- **Body:** Canonical public URL of the uploaded file followed by a newline (`\n`).

#### Deduplication and moderation
If an upload matches an active file record (`removed=False`) with the same SHA-256 digest, extension, and original filename, the service returns the existing canonical link. If the payload is on disk, its modification time is updated (`touch`) to refresh retention. No extra database row is inserted.

If any prior upload with the derived canonical link is marked removed (`removed=True`), the re-upload is rejected with `451 Unavailable For Legal Reasons`.

#### Examples

##### Using `curl`
```bash
curl -F'file=@document.pdf' https://your-domain.example/
```
Response:
```text
https://your-domain.example/8a9f60d3d526e85bd68e7ec8d21c3b5d2e3894df051394b0ac045e7f1bc8f8c7.pdf
```

##### Using `curl` with a custom filename
```bash
curl -F'file=@report.md;filename=project-overview.md' https://your-domain.example/
```
Response:
```text
https://your-domain.example/2c7d91e604f8736a4bc294c65e8b3941459a72d61cb5e483bf9b75249cf84691.md
```

##### Using Python (`requests`)
```python
import requests

with open("example.png", "rb") as f:
    response = requests.post("https://your-domain.example/", files={"file": f})

file_url = response.text.strip()
print(f"Uploaded to: {file_url}")
```

##### Using JavaScript (`fetch`)
```javascript
const formData = new FormData();
formData.append('file', fileBlob, 'video.mp4');

const response = await fetch('https://your-domain.example/', {
  method: 'POST',
  body: formData
});

const fileUrl = (await response.text()).trim();
console.log('Uploaded to:', fileUrl);
```

---

### 2. View or preview a file

Return an uploaded file or render a browser preview from its MIME type and extension.

Like `/`, HTML previews follow the browser's light or dark theme. The top row shows the original filename, size, and a single Download link. Images show dimensions after loading; fully indexed CSV files also show row and column counts.

- **URL:** `/<link><extension>`
- **Method:** `GET`

#### URL parameters
| Parameter | Type | Description |
|---|---|---|
| `link` | `string` | 64-character hexadecimal HMAC-SHA256 link, or a legacy 12-character token. |
| `extension` | `string` | File extension matching the uploaded file (for example `.md`, `.csv`, `.mp4`, `.png`, `.txt`). |

#### Behavior by file type

```mermaid
flowchart TD
    REQ["GET /:path"] --> LOOKUP{"Lookup file by name & ext"}
    LOOKUP -- "64 hex HMAC" --> MATCH_LINK{"Match file.link + ext"}
    LOOKUP -- "Legacy token" --> MATCH_TOKEN{"Match file.token + ext"}

    MATCH_TOKEN -- "Removed" --> E451["451 Unavailable For Legal Reasons"]
    MATCH_TOKEN -- "Missing storage" --> E404["404 Not Found"]
    MATCH_TOKEN -- "Active" --> REDIR["301 Moved Permanently\nRedirect to canonical /:link.:ext"]

    MATCH_LINK -- "Not found" --> E404
    MATCH_LINK -- "Any matching row removed" --> E451
    MATCH_LINK -- "Missing storage" --> E404
    MATCH_LINK -- "Valid" --> ROUTE{"File Type Check"}

    ROUTE -- ".csv extension (first)" --> CSV["Render CSV Table Preview\n(Virtualized Grid + /csv/ Tiles)"]
    ROUTE -- "Download-only MIME or extension" --> DLONLY["Opaque octet-stream attachment\n(CSP sandbox, never live render)"]
    ROUTE -- ".md, not download-only" --> MD["Render Markdown Preview\n(HTML + Mermaid.js + Download Link)"]
    ROUTE -- "video/* MIME" --> VID["Render Video Player Preview\n(HTML5 <video> + /raw/ + /thumb/)"]
    ROUTE -- "raster image/*" --> IMG["Render Image Preview\n(<img> + /raw/ inline bytes)"]
    ROUTE -- "application/pdf" --> PDF["Render PDF Preview\n(<iframe> + /raw/ + /thumb/)"]
    ROUTE -- "text/* MIME" --> TXT["Render Plain Text Preview\n(<pre> + Download Link)"]
    ROUTE -- "Other / Binary" --> BIN["Direct Attachment Download\n(Content-Disposition: attachment)"]
```

1. Legacy token redirects (`301 Moved Permanently`).
   A legacy 12-character token URL is checked for removal and storage first.
   If the file is removed, the response is `451` with no redirect, so the canonical link is not revealed.
   If the file is missing from storage, the response is `404` with no redirect.
   If the file is active, the response is `301 Moved Permanently` to the canonical 64-hex URL. Query parameters are kept.

2. Markdown preview (`.md` files).
   Renders HTML from Markdown (headings, lists, blockquotes, code blocks, tables).
   Markdown with embedded HTML still gets a sanitized preview. HTML documents named `.md` stay download-only: the upload check skips a UTF-8 BOM, whitespace, and leading HTML comments, then checks for `<!doctype`, `<html`, `<?xml`, or `<script`.
   `bleach` strips HTML tags and attributes that are not on the allow list, which blocks XSS.
   Mermaid diagrams in ` ```mermaid ` blocks are drawn in the browser.
   A Download link at the top points to `/download/<link><extension>`.
   Sets `X-Content-Type-Options: nosniff`.

3. CSV table preview (`.csv` files).
   Renders `csv_preview.html`, even if libmagic detects HTML in a cell. This extension-based preview runs before the download-only check; cells are displayed as text, not live HTML. Downloads still apply the download-only MIME policy.
   The grid paints only visible cells.
   Row numbers and column letters (`A`, `B`, … `AA`, and so on) are generated.
   Toolbar Row and Column boxes jump to coordinates.
   Column widths adapt. Horizontal scrolling still works.
   Headers and row numbers stay pinned. Scrolling can move by a fraction of a cell.
   Cell blocks load from `GET /csv/<link><extension>?rb=&cb=`.
   Clicking or tapping a cell opens a dialog with the full cell text from `GET /csv/<link><extension>?r=&c=`.
   A Download link at the top points to `/download/<link><extension>`.
   Sets `X-Content-Type-Options: nosniff`.

4. Video preview (`video/*` files).
   Renders `video_preview.html` with a native `<video controls playsinline preload="metadata">` player fitted to the space below the header without cropping.
   The player source is `/raw/<link><extension>`, which streams video inline with HTTP Range support (`206 Partial Content`).
   When a poster thumbnail is available, the `<video>` element sets `poster="/thumb/<link><extension>/poster.jpg"`.
   The top row includes duration and resolution when available.
   Includes Open Graph (`og:type="video.other"`, `og:site_name`, `og:url`, `og:title`, `og:description`, `og:video*`, and `og:image*` when a poster exists) and Twitter Card (`summary_large_image` with a poster, or `summary` without one) metadata, plus `theme-color`.
   If metadata/thumbnail extraction is busy, times out, or `ffmpeg`/`ffprobe` is unavailable, the route degrades immediately to a basic `200 OK` preview without blocking.
   Sets `X-Content-Type-Options: nosniff` and `X-Robots-Tag: noindex`.

5. Raster image preview (`image/*` except SVG).
   Renders `image_preview.html` with an `<img>` whose `src` is `/raw/<link><extension>` (`Content-Disposition: inline`).
   SVG is not included; it is download-only.
   A Download link points to `/download/<link><extension>`.
   Sets `X-Content-Type-Options: nosniff`.

6. PDF preview (`application/pdf`).
   Renders `pdf_preview.html` with an `<iframe>` pointing to `/raw/<link><extension>` (`Content-Disposition: inline`), plus Open and Download links in the top bar (so mobile browsers without inline PDF iframes can open `/raw/` directly).
   When a page-1 thumbnail is available, includes Open Graph (`og:type="website"`, `og:site_name`, `og:url`, `og:title`, `og:description` with size and page count, `og:image*` pointing to `/thumb/<link><extension>/poster.jpg`) and Twitter Card (`summary_large_image`, or `summary` without a thumbnail) metadata, plus `theme-color`.
   If metadata/thumbnail extraction is busy, times out, or `pdfinfo`/`pdftoppm` is unavailable, degrades immediately to a `200 OK` preview without blocking.
   Sets `X-Content-Type-Options: nosniff` and `X-Robots-Tag: noindex`.
   Browser PDF engines can still have bugs; this is not a malware scanner.

7. Plain text preview (`text/*` files that are not `.md`, `.csv`, HTML, XML, or JavaScript).
   Renders HTML with a Download link and HTML-escaped text inside `<pre>`.
   Sets `X-Content-Type-Options: nosniff`.

8. Download-only active web content (HTML, XHTML, MHTML, SVG, XML, JavaScript).
   Returns the original bytes as `application/octet-stream` with `Content-Disposition: attachment` and `Content-Security-Policy: sandbox; default-src 'none'; base-uri 'none'; form-action 'none'`.
   `/raw/` returns `404` for these files. CSV files use the safe table preview described above; `/download/` still returns opaque bytes.

9. Other binaries (for example `.zip`, `.tar.gz`).
   Returns the bytes with `Content-Disposition: attachment; filename="<original_filename>"`.
   Sets `X-Content-Type-Options: nosniff`.

#### Example
```bash
curl -i https://your-domain.example/8a9f60d3d526e85bd68e7ec8d21c3b5d2e3894df051394b0ac045e7f1bc8f8c7.png
```
Response is an HTML image preview. Inline bytes:

```bash
curl -i https://your-domain.example/raw/8a9f60d3d526e85bd68e7ec8d21c3b5d2e3894df051394b0ac045e7f1bc8f8c7.png
```
```http
HTTP/1.1 200 OK
Content-Type: image/png
Content-Disposition: inline; filename="document.png"
X-Content-Type-Options: nosniff
```

---

### 3. Direct download (original filename)

Download any file as an attachment, skipping HTML preview pages, and keep the original uploaded filename.

- **URL:** `/download/<link><extension>`
- **Method:** `GET`

#### URL parameters
| Parameter | Type | Description |
|---|---|---|
| `link` | `string` | 64-character hexadecimal HMAC link, or a legacy 12-character token. |
| `extension` | `string` | File extension matching the uploaded record. |

#### Response headers
| Header | Value | Description |
|---|---|---|
| `Content-Type` | Stored MIME, or `application/octet-stream` | Download-only MIME types and extensions always use `application/octet-stream` on this endpoint. |
| `Content-Disposition` | `attachment; filename="<original_filename>"` | Forces a download. Quotes and backslashes are escaped; non-ASCII names also have a UTF-8 `filename*` parameter and an ASCII fallback. |
| `X-Content-Type-Options` | `nosniff` | Stops the browser from MIME sniffing. |
| `Content-Security-Policy` | `sandbox; default-src 'none'; base-uri 'none'; form-action 'none'` | Set for download-only content. |
| `Accept-Ranges` | `bytes` | Allows byte-range seeking for media. |

#### Example
```bash
curl -OJ https://your-domain.example/download/2c7d91e604f8736a4bc294c65e8b3941459a72d61cb5e483bf9b75249cf84691.md
```
Saves the file as `project-overview.md`.

---

### 4. Inline media (raster images, videos, and PDFs)

Serve raster image, video, or PDF bytes inline for preview pages and embedded viewers.

- **URL:** `/raw/<link><extension>`
- **Method:** `GET`, `HEAD`

#### Behavior
- Serves raster images (`image/*` except SVG), videos (`video/*`), and PDFs (`application/pdf`).
- Returns `404 Not Found` for download-only types (HTML, SVG, XML, JavaScript) and all other MIME types.
- Legacy 12-character tokens return `301 Moved Permanently` to the canonical `/raw/<link><extension>` URL (or `451` if moderated, `404` if missing).
- Supports HTTP `Range` (`206 Partial Content`), returns `416 Range Not Satisfiable` for invalid ranges, and supports `HEAD` with matching headers and an empty body.
- Never invokes metadata or thumbnail extraction.

#### Response headers
| Header | Value | Description |
|---|---|---|
| `Content-Type` | Stored MIME | Original detected MIME type of the image or video. |
| `Content-Disposition` | `inline; filename="<original_filename>"` | Serves bytes inline for browser playback and display. |
| `Accept-Ranges` | `bytes` | Supports byte-range seeking. |
| `X-Content-Type-Options` | `nosniff` | Stops the browser from MIME sniffing. |
| `X-Robots-Tag` | `noindex` | Advisory header discouraging search indexing. |

---

### 5. Video and PDF poster thumbnail

Serve the cached JPEG poster image generated on-demand for a video (extracted frame) or PDF (page 1) upload.

- **URL:** `/thumb/<link><extension>/poster.jpg`
- **Method:** `GET`

#### Behavior
- Unknown link, missing payload, non-video/non-PDF file, download-only file, missing poster, or an invalid trailing path segment (only `poster.jpg` or no extra segment is accepted) returns `404 Not Found`.
- Removed/moderated videos return `451 Unavailable For Legal Reasons` with no redirect.
- Legacy 12-character tokens return `301 Moved Permanently` to the canonical `/thumb/<link><extension>/poster.jpg` URL.
- If all extraction slots or the per-video extraction lock are currently busy, returns `503 Service Unavailable` with `Retry-After: 5` and `Cache-Control: no-store`.
- Uses conditional revalidation (`ETag` / `Last-Modified`), returning `304 Not Modified` for unchanged active posters.

#### Response headers
| Header | Value | Description |
|---|---|---|
| `Content-Type` | `image/jpeg` | Extracted poster image. |
| `Content-Disposition` | `inline; filename="poster.jpg"` | Displays inline as an image. |
| `Cache-Control` | `public, no-cache` | Requires revalidation so moderated videos return `451` immediately. |
| `X-Content-Type-Options` | `nosniff` | Stops the browser from MIME sniffing. |
| `X-Robots-Tag` | `noindex` | Advisory header discouraging search indexing. |

---

### 6. CSV preview tiles and cell data

JSON for the CSV table preview. Only `.csv` files; other types return HTTP 404. Legacy tokens return 301.

- **URL:** `/csv/<link><extension>`
- **Method:** `GET`

#### Query modes

##### Tile fetch (`rb` and `cb`)
Returns a 200-row by 50-column block of cells.

- `rb`: row block index (0-indexed; `0` is rows 0–199, `1` is rows 200–399, and so on).
- `cb`: column block index (0-indexed; `0` is columns 0–49, `1` is columns 50–99, and so on).

Response format:
```json
{
  "rows": [
    ["cell_0_0", "cell_0_1", "..."],
    ["cell_1_0", "cell_1_1", "..."]
  ]
}
```

Cells longer than 50 characters are truncated with an ellipsis in the middle (for example `start…end`).

If `rb` is past the last row: `{"rows": []}`.  
If `cb` is past the last column and `rb` is in range: `N` empty lists.

##### Cell inspection (`r` and `c`)
Returns the full text of one cell after a click or tap.

- `r`: row index (0-indexed).
- `c`: column index (0-indexed).

Response format:
```json
{
  "text": "Full unabbreviated cell text content..."
}
```

If `r` or `c` is outside the sheet: `{"text": ""}`.

#### Errors and headers
Missing, negative, or non-integer query parameters return `400 Bad Request`.  
Responses include `X-Content-Type-Options: nosniff` and `Content-Type: application/json; charset=utf-8`.

---

### 7. Service landing page

Maximum upload size, retention formula, and blacklist rules in plain ASCII.

- **URL:** `/`
- **Method:** `GET`
- **Response:** `200 OK` (ASCII documentation page)

---

### 8. Crawler policy

Keeps `User-agent: *` / `Disallow: /` while allowing non-search link-preview crawlers only. `Applebot` is intentionally excluded because it enables search discoverability across Apple services.

- **URL:** `/robots.txt`
- **Method:** `GET`
- **Content-Type:** `text/plain; charset=utf-8`
- **Response:**
  ```text
  User-agent: Discordbot
  Allow: /

  User-agent: WhatsApp
  Allow: /

  User-agent: TelegramBot
  Allow: /

  User-agent: Twitterbot
  Allow: /

  User-agent: facebookexternalhit
  Allow: /

  User-agent: LinkedInBot
  Allow: /

  User-agent: Embedly
  Allow: /

  User-agent: *
  Disallow: /
  ```

Slack's crawler documentation explicitly states that Slackbots do not honor `robots.txt`. Public file, preview, and media responses (`/<path>`, `/raw/`, `/thumb/`, `/download/`) also send `X-Robots-Tag: noindex`. Both `robots.txt` and `X-Robots-Tag` are advisory hints, not access control.

---

## HTTP status and error codes

| Status code | Description | Reason / trigger |
|---|---|---|
| `200 OK` | Success | Upload succeeded or file/preview retrieved. |
| `206 Partial Content` | Partial content | Byte range request for media streaming. |
| `301 Moved Permanently` | Legacy redirect | Legacy 12-character token URL redirected to the canonical 64-hex HMAC link. |
| `400 Bad Request` | Bad request | Upload without a `file` multipart field, or invalid CSV tile query parameters. |
| `404 Not Found` | Not found | Link not found, extension mismatch, non-CSV file accessed via `/csv/`, or file missing on disk. |
| `411 Length Required` | Length required | Request submitted without a `Content-Length` header. |
| `413 Payload Too Large` | Payload too large | Upload exceeds `MAX_CONTENT_LENGTH`. |
| `414 URI Too Long` | URI too long | Request URL exceeds `MAX_URL_LENGTH` (4096 bytes). |
| `415 Unsupported Media Type` | Unsupported media type | Uploaded file is a Windows executable or Java class/archive (`FHOST_MIME_BLACKLIST` or `.exe`/`.jar`/`.class`). |
| `451 Unavailable For Legal Reasons` | Blocked content | File marked as `removed`, client IP in `FHOST_UPLOAD_BLACKLIST`, or re-upload of removed content. |
| `503 Service Unavailable` | Extraction busy | All video extraction slots or the per-video lock are busy on `/thumb/`; includes `Retry-After: 5`. |

---

## Security and content policies

### Blocked uploads (`FHOST_MIME_BLACKLIST` and executable names)
These are rejected with HTTP 415:

- `application/x-dosexec` (Windows/DOS executables)
- `application/java-archive` (`.jar` when detected as such)
- `application/java-vm` / `application/x-java-applet` (`.class`)
- Filenames ending in `.exe`, `.jar`, or `.class` (JARs are often detected as ZIP)

`python-magic` (`libmagic`) reads MIME type from the raw bytes, so renaming an EXE to `.txt` does not bypass the check. The 415 body names the detected type. JARs detected as ordinary ZIP archives can be accepted without a `.jar` filename; archive entries are not inspected. This is not antivirus scanning.

### Download-only types (`FHOST_DOWNLOAD_ONLY_MIMES` and `FHOST_DOWNLOAD_ONLY_EXTS`)
These are stored and returned as opaque attachments (`application/octet-stream`, `nosniff`, CSP `sandbox`):

- `text/html`, `application/xhtml+xml`
- `image/svg+xml`
- `application/xml`, `text/xml`
- `application/javascript`, `text/javascript`, `application/ecmascript`, `application/x-javascript`

They are never rendered as live pages. `/raw/` does not serve them. CSV cells and embedded HTML in Markdown may appear in safe previews, as described above.
Filename extensions `.html`, `.htm`, `.svg`, `.xml`, `.js`, `.xhtml`, `.mhtml`, `.mht`, `.mjs`, and `.cjs` are also download-only, so JavaScript or MHTML that libmagic labels `text/plain` is not shown as a text preview.

---

## Retention policy

Retention uses a non-linear cubic decay curve by file size:

$$\text{retention (days)} = 30 + (-365 + 30) \times \left(\frac{\text{file\_size}}{\text{MAX\_CONTENT\_LENGTH}} - 1\right)^3$$

- Minimum: 30 days (files at maximum upload size).
- Mid-size: about 197.5 days (files at 50% of max size).
- Maximum: 365 days (very small files).

Run `cleanup.py` to delete expired files.
