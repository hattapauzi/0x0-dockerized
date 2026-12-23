#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
    Copyright © 2020 Mia Herkt
    Licensed under the EUPL, Version 1.2 or - as soon as approved
    by the European Commission - subsequent versions of the EUPL
    (the "License");
    You may not use this work except in compliance with the License.
    You may obtain a copy of the license at:

        https://joinup.ec.europa.eu/software/page/eupl

    Unless required by applicable law or agreed to in writing,
    software distributed under the License is distributed on an
    "AS IS" basis, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND,
    either express or implied.
    See the License for the specific language governing permissions
    and limitations under the License.
"""

from flask import Flask, abort, has_request_context, make_response, redirect, request, send_from_directory, url_for, Response, render_template
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from sqlalchemy.exc import IntegrityError
from jinja2.exceptions import *
from jinja2 import ChoiceLoader, FileSystemLoader
from markupsafe import Markup
from urllib.parse import quote
from werkzeug.http import quote_header_value
from hashlib import sha256
from magic import Magic
from mimetypes import guess_extension
import bleach
import csv
import errno
import fcntl
import hmac
import json
import markdown
import math
import os
import re
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import resource
except ImportError:
    resource = None

app = Flask(__name__, instance_relative_config=True)
app.config.update(
    SQLALCHEMY_TRACK_MODIFICATIONS = False,
    PREFERRED_URL_SCHEME = "https", # nginx users: make sure to have 'uwsgi_param UWSGI_SCHEME $scheme;' in your config
    MAX_CONTENT_LENGTH = 256 * 1024 * 1024,
    MAX_URL_LENGTH = 4096,
    USE_X_SENDFILE = False,
    FHOST_USE_X_ACCEL_REDIRECT = False,  # disabled - no nginx
    FHOST_STORAGE_PATH = "up",
    FHOST_MAX_EXT_LENGTH = 9,
    FHOST_EXT_OVERRIDE = {
        "audio/flac" : ".flac",
        "image/gif" : ".gif",
        "image/jpeg" : ".jpg",
        "image/png" : ".png",
        "image/svg+xml" : ".svg",
        "video/webm" : ".webm",
        "video/x-matroska" : ".mkv",
        "application/octet-stream" : ".bin",
        "text/plain" : ".log",
        "text/plain" : ".txt",
        "text/x-diff" : ".diff",
    },
    FHOST_MIME_BLACKLIST = [
        "application/x-dosexec",
        "application/java-archive",
        "application/java-vm",
        "application/x-java-applet",
    ],
    # shortcut: JARs detected as ZIP rely on .jar names; inspect entries if stricter blocking is needed.
    FHOST_EXECUTABLE_EXTS = (".exe", ".jar", ".class"),
    FHOST_DOWNLOAD_ONLY_MIMES = [
        "application/javascript",
        "application/ecmascript",
        "application/xhtml+xml",
        "application/xml",
        "application/x-javascript",
        "image/svg+xml",
        "text/html",
        "text/javascript",
        "text/xml",
    ],
    FHOST_DOWNLOAD_ONLY_EXTS = (
        ".html", ".htm", ".svg", ".xml", ".js", ".xhtml", ".mhtml", ".mht", ".mjs", ".cjs",
    ),
    FHOST_UPLOAD_BLACKLIST = None,
    NSFW_DETECT = False,
    NSFW_THRESHOLD = 0.608,
    URL_ALPHABET = "DEQhd2uFteibPwq0SWBInTpA_jcZL5GKz3YCR14Ulk87Jors9vNHgfaOmMXy6Vx-",
    FHOST_LINK_SECRET = None,
    FHOST_SITE_NAME = None,
    FHOST_EMBED_COLOR = "#1d9bf0",
    FHOST_VIDEO_EXTRACT_CONCURRENCY = 2,
    FHOST_VIDEO_EXTRACT_BUDGET = 4.0,
    FHOST_VIDEO_MAX_MEMORY_MB = 768,
    FHOST_VIDEO_RETRY_COOLDOWN = 300,
)

if not app.config["TESTING"]:
    app.config.from_pyfile("config.py")
    if not app.config.get("FHOST_LINK_SECRET"):
        raise RuntimeError("FHOST_LINK_SECRET is required outside testing mode")
    app.jinja_loader = ChoiceLoader([
        FileSystemLoader(str(Path(app.instance_path) / "templates")),
        app.jinja_loader
    ])

    if app.config["DEBUG"]:
        app.config["FHOST_USE_X_ACCEL_REDIRECT"] = False

if app.config["NSFW_DETECT"]:
    from nsfw_detect import NSFWDetector
    nsfw = NSFWDetector()

try:
    mimedetect = Magic(mime=True, mime_encoding=False)
except:
    print("""Error: You have installed the wrong version of the 'magic' module.
Please install python-magic.""")
    sys.exit(1)

db = SQLAlchemy(app)
migrate = Migrate(app, db)

class URL(db.Model):
    id = db.Column(db.Integer, primary_key = True)
    url = db.Column(db.UnicodeText, unique = True)

    def __init__(self, url):
        self.url = url

    def getname(self):
        return su.enbase(self.id)

    def geturl(self):
        return url_for("get", path=self.getname(), _external=True, _scheme="https") + "\n"

    def get(url):
        u = URL.query.filter_by(url=url).first()

        if not u:
            u = URL(url)
            db.session.add(u)
            db.session.commit()

        return u

def make_link(sha256_val, ext_val, original_name_val, secret=None):
    if secret is None:
        secret = app.config.get("FHOST_LINK_SECRET") or b"test-secret"
    if isinstance(secret, str):
        secret = secret.encode("utf-8")
    msg = "\0".join([sha256_val or "", ext_val or "", original_name_val or ""])
    return hmac.new(secret, msg.encode("utf-8"), "sha256").hexdigest()

class FileAudit(db.Model):
    __tablename__ = "file_audit"
    id = db.Column(db.Integer, primary_key=True)
    sha256 = db.Column(db.String, nullable=False, index=True)
    link = db.Column(db.String(64), nullable=True, index=True)
    action = db.Column(db.String(32), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)

class File(db.Model):
    id = db.Column(db.Integer, primary_key = True)
    sha256 = db.Column(db.String, index = True)
    token = db.Column(db.String(32), unique = True, nullable = True)
    link = db.Column(db.String(64), nullable = False)
    ext = db.Column(db.UnicodeText)
    mime = db.Column(db.UnicodeText)
    addr = db.Column(db.UnicodeText)
    removed = db.Column(db.Boolean, default=False)
    nsfw_score = db.Column(db.Float)
    original_name = db.Column(db.UnicodeText)

    def __init__(self, sha256, token, ext, mime, addr, original_name=None, link=None):
        self.sha256 = sha256
        self.token = token
        self.ext = ext
        self.mime = mime
        self.addr = addr
        self.original_name = original_name
        self.link = link or make_link(sha256, ext, original_name)

    def getname(self):
        return u"{0}{1}".format(self.link, self.ext)

    def getdownloadname(self):
        return self.original_name or self.getname()

    def geturl(self):
        n = self.getname()
        scheme = app.config.get("PREFERRED_URL_SCHEME") or (request.scheme if has_request_context() else "https")

        if self.nsfw_score and self.nsfw_score > app.config["NSFW_THRESHOLD"]:
            return url_for("get", path=n, _external=True, _scheme=scheme, _anchor="nsfw") + "\n"
        else:
            return url_for("get", path=n, _external=True, _scheme=scheme) + "\n"

    def store(file_, addr):
        data = file_.stream.read()
        digest = sha256(data).hexdigest()

        def get_mime():
            guess = mimedetect.from_buffer(data)
            app.logger.debug(f"MIME - specified: '{file_.content_type}' - detected: '{guess}'")

            if guess and "/" in guess:
                mime = guess
            elif file_.content_type and "/" in file_.content_type:
                mime = file_.content_type
            else:
                mime = "application/octet-stream"

            if mime in app.config["FHOST_MIME_BLACKLIST"] or guess in app.config["FHOST_MIME_BLACKLIST"]:
                abort(415, description=(guess or mime).split(";", 1)[0].strip())

            suffix = Path(file_.filename or "").suffix.lower()
            if suffix in app.config["FHOST_EXECUTABLE_EXTS"]:
                abort(415, description=(guess or mime or suffix).split(";", 1)[0].strip())

            if mime.startswith("text/") and not "charset" in mime:
                mime += "; charset=utf-8"

            return mime

        def get_ext(mime):
            suffixes = Path(file_.filename or "").suffixes[-2:]
            ext = "".join(suffixes)
            gmime = mime.split(";")[0]
            guess = guess_extension(gmime)
            max_len = app.config["FHOST_MAX_EXT_LENGTH"]

            app.logger.debug(f"extension - specified: '{ext}' - detected: '{guess}'")

            if not ext:
                if gmime in app.config["FHOST_EXT_OVERRIDE"]:
                    ext = app.config["FHOST_EXT_OVERRIDE"][gmime]
                else:
                    ext = guess_extension(gmime)

            # Extra dots in a basename are not a compound extension. Keep
            # short pairs such as .tar.gz, otherwise use only the last suffix.
            if ext and len(ext) > max_len and len(suffixes) > 1:
                ext = suffixes[-1]

            return ext[:max_len] or ".bin"

        def get_original_name(ext):
            original_name = Path(file_.filename or "").name

            if not original_name:
                return f"file{ext}"

            if not original_name.endswith(ext):
                return f"{original_name}{ext}"

            return original_name

        mime = get_mime()
        ext = get_ext(mime)
        # libmagic also labels Markdown containing embedded scripts as HTML.
        if ext.lower() == ".md" and _bare_mime(mime) in ("text/html", "application/xhtml+xml"):
            document = data.decode("utf-8-sig", errors="replace")
            start = re.match(r"\s*(?:<!--.*?-->\s*)*", document, re.DOTALL).end()
            if not document[start:start + 16].lower().startswith(("<!doctype", "<html", "<?xml", "<script")):
                mime = "text/plain; charset=utf-8"
        original_name = get_original_name(ext)
        link = make_link(digest, ext, original_name)

        storage = Path(app.config["FHOST_STORAGE_PATH"])
        storage.mkdir(parents=True, exist_ok=True)
        p = storage / digest

        if File.query.filter_by(link=link, removed=True).first():
            abort(451)

        existing = File.query.filter_by(link=link, removed=False).first()
        if existing:
            if not p.is_file():
                file_.stream.seek(0)
                file_.save(p)
            else:
                p.touch()
            return existing

        f = File(digest, None, ext, mime, addr, original_name=original_name, link=link)

        if not p.is_file():
            file_.stream.seek(0)
            file_.save(p)
        else:
            p.touch()

        if not f.nsfw_score and app.config["NSFW_DETECT"]:
            f.nsfw_score = nsfw.detect(p)

        try:
            db.session.add(f)
            db.session.commit()
            return f
        except IntegrityError:
            db.session.rollback()
            if File.query.filter_by(link=link, removed=True).first():
                abort(451)
            existing = File.query.filter_by(link=link, removed=False).first()
            if existing:
                return existing
            raise



class UrlEncoder(object):
    def __init__(self,alphabet, min_length):
        self.alphabet = alphabet
        self.min_length = min_length

    def enbase(self, x):
        n = len(self.alphabet)
        str = ""
        while x > 0:
            str = (self.alphabet[int(x % n)]) + str
            x = int(x // n)
        padding = self.alphabet[0] * (self.min_length - len(str))
        return '%s%s' % (padding, str)

    def debase(self, x):
        n = len(self.alphabet)
        result = 0
        for i, c in enumerate(reversed(x)):
            result += self.alphabet.index(c) * (n ** i)
        return result

su = UrlEncoder(alphabet=app.config["URL_ALPHABET"], min_length=1)

def in_upload_bl(addr):
    if app.config["FHOST_UPLOAD_BLACKLIST"]:
        with app.open_instance_resource(app.config["FHOST_UPLOAD_BLACKLIST"]) as bl:
            check = addr.lstrip("::ffff:")
            for l in bl.readlines():
                if not l.startswith("#"):
                    if check == l.rstrip():
                        return True

    return False

def store_file(f, addr):
    if in_upload_bl(addr):
        return "Your host is blocked from uploading files.\n", 451

    sf = File.store(f, addr)

    return sf.geturl()

def _bare_mime(mime):
    return (mime or "").split(";", 1)[0].strip().lower()


def is_download_only(f):
    if _bare_mime(f.mime) in app.config["FHOST_DOWNLOAD_ONLY_MIMES"]:
        return True
    return Path("x" + (f.ext or "")).suffix.lower() in app.config["FHOST_DOWNLOAD_ONLY_EXTS"]


def build_file_response(f, fpath, inline=False):
    mime = "application/octet-stream" if is_download_only(f) else f.mime
    if app.config["FHOST_USE_X_ACCEL_REDIRECT"]:
        response = make_response()
        response.headers["Content-Length"] = fpath.stat().st_size
        response.headers["X-Accel-Redirect"] = "/" + str(fpath)
    else:
        response = send_from_directory(app.config["FHOST_STORAGE_PATH"], f.sha256, mimetype = mime)

    response.headers["Content-Type"] = mime
    disposition = "inline" if inline and not is_download_only(f) else "attachment"
    filename = f.getdownloadname().replace("\r", "").replace("\n", "")
    ascii_filename = filename.encode("ascii", "ignore").decode("ascii")
    response.headers["Content-Disposition"] = (
        f"{disposition}; filename={quote_header_value(ascii_filename, allow_token=False)}"
    )
    if ascii_filename != filename:
        response.headers["Content-Disposition"] += f"; filename*=UTF-8''{quote(filename, safe='')}"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Robots-Tag"] = "noindex"
    if is_download_only(f):
        response.headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; base-uri 'none'; form-action 'none'"
        )
    return response


def should_preview_file(f):
    return bool(f.mime and f.mime.startswith("text/")) and not is_download_only(f)


def should_render_markdown(f):
    return bool(f.ext and f.ext.lower() == ".md")


def should_preview_video(f):
    return bool(f.mime and f.mime.startswith("video/"))


def should_preview_image(f):
    return _bare_mime(f.mime).startswith("image/") and not is_download_only(f)


def should_preview_pdf(f):
    return _bare_mime(f.mime) == "application/pdf"


def should_render_csv(f):
    return bool(f.ext and f.ext.lower().endswith(".csv"))


MERMAID_BLOCK_RE = re.compile(r"```mermaid\s*\n(?P<diagram>[\s\S]*?)\n```", re.IGNORECASE)
MERMAID_PLACEHOLDER_RE = re.compile(r"<p>MERMAID_BLOCK_(?P<index>\d+)</p>")


def extract_mermaid_blocks(content):
    diagrams = []

    def replace_block(match):
        diagrams.append(match.group("diagram"))
        return f"\n\nMERMAID_BLOCK_{len(diagrams) - 1}\n\n"

    return MERMAID_BLOCK_RE.sub(replace_block, content), diagrams


def render_markdown_with_mermaid(sanitized_html, diagrams):
    def replace_placeholder(match):
        diagram = diagrams[int(match.group("index"))]
        return '<div class="mermaid">{}</div>'.format(bleach.clean(diagram, tags=[], strip=True))

    return MERMAID_PLACEHOLDER_RE.sub(replace_placeholder, sanitized_html)


def render_markdown(content):
    markdown_source, mermaid_diagrams = extract_mermaid_blocks(content)
    rendered_html = markdown.markdown(
        markdown_source,
        extensions=["fenced_code", "tables"],
        output_format="html5",
    )
    sanitized_html = bleach.clean(
        rendered_html,
        tags=[
            "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
            "blockquote", "pre", "code", "a", "strong", "em", "table", "thead",
            "tbody", "tr", "th", "td", "br", "hr", "img",
        ],
        attributes={
            "a": ["href", "title"],
            "img": ["src", "alt", "title"],
            "th": ["align"],
            "td": ["align"],
        },
        protocols=["http", "https", "mailto"],
        strip=True,
    )
    return Markup(render_markdown_with_mermaid(sanitized_html, mermaid_diagrams))


def build_preview_response(f, fpath, template, *, video=None, pdf=None, **context):
    try:
        size = fpath.stat().st_size
    except FileNotFoundError:
        abort(404)
    description = (
        format_pdf_description(size, pdf)
        if pdf is not None
        else format_preview_description(size, video)
    )
    response = make_response(render_template(
        template,
        title=f.getdownloadname(),
        description=description,
        download_url=url_for("download", path=f.getname()),
        **context,
    ))
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


VIDEO_META_VERSION = 1
VIDEO_MAX_DIMENSION = 8192
VIDEO_MAX_PIXELS = 33_554_432
VIDEO_THUMB_REENCODE_BYTES = 450_000
VIDEO_THUMB_HARD_MAX_BYTES = 580_000
EMBED_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
})
_VIDEO_META_STATUSES = frozenset({"ok", "partial", "retry", "failed"})
_FFMPEG_IO_ERROR_MARKERS = (
    "no space left on device",
    "disk quota exceeded",
    "read-only file system",
    "permission denied",
)


def _video_meta_dir():
    return Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta"


def _pdf_meta_dir():
    return Path(app.config["FHOST_STORAGE_PATH"]) / ".pdf-meta"


def _validated_embed_color(color):
    if isinstance(color, str) and EMBED_COLOR_RE.fullmatch(color):
        return color
    return "#1d9bf0"


def _config_int(key, default, min_value=0):
    raw = app.config.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        return max(min_value, int(raw))
    except (TypeError, ValueError):
        return default


def _config_float_pos(key, default):
    raw = app.config.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val) or val <= 0:
        return default
    return val


def _format_file_size(size_bytes):
    size = float(max(0, size_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0


def _format_duration(seconds):
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not math.isfinite(seconds)
        or seconds <= 0
    ):
        return None
    total = max(1, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_preview_description(size_bytes, meta=None):
    parts = [_format_file_size(size_bytes)]
    if meta:
        duration = _format_duration(meta.get("duration"))
        if duration:
            parts.append(duration)
        width = meta.get("width")
        height = meta.get("height")
        if (
            isinstance(width, int) and not isinstance(width, bool) and width > 0
            and isinstance(height, int) and not isinstance(height, bool) and height > 0
        ):
            parts.append(f"{width}\u00d7{height}")
    return " \u00b7 ".join(parts)


def _parse_jpeg_dimensions(path):
    try:
        with open(path, "rb") as fh:
            if fh.read(2) != b"\xff\xd8":
                return None, None
            while True:
                b = fh.read(1)
                if not b:
                    return None, None
                if b != b"\xff":
                    continue
                marker_b = fh.read(1)
                while marker_b == b"\xff":
                    marker_b = fh.read(1)
                if not marker_b:
                    return None, None
                marker = marker_b[0]
                if marker == 0x00 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
                    continue
                if marker in (0xD8, 0xD9, 0xDA):
                    return None, None
                seg_len_raw = fh.read(2)
                if len(seg_len_raw) < 2:
                    return None, None
                seg_len = struct.unpack(">H", seg_len_raw)[0]
                if seg_len < 2:
                    return None, None
                if marker in _JPEG_SOF_MARKERS:
                    if seg_len < 7:
                        return None, None
                    sof = fh.read(5)
                    if len(sof) < 5:
                        return None, None
                    height, width = struct.unpack(">HH", sof[1:5])
                    if width > 0 and height > 0:
                        return width, height
                    return None, None
                fh.seek(seg_len - 2, os.SEEK_CUR)
    except (OSError, struct.error):
        return None, None


def _make_rlimit_preexec(max_memory_mb):
    if resource is None or not max_memory_mb or max_memory_mb <= 0:
        return None
    requested = int(max_memory_mb) * 1024 * 1024

    def _set_limits():
        try:
            _, hard = resource.getrlimit(resource.RLIMIT_AS)
            limit = requested if hard == resource.RLIM_INFINITY else min(requested, hard)
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except (ValueError, OSError):
            pass

    return _set_limits


def _acquire_video_slot(meta_dir, max_slots):
    slots_dir = meta_dir / ".slots"
    slots_dir.mkdir(parents=True, exist_ok=True)
    count = max(1, int(max_slots))
    for idx in range(count):
        slot_path = slots_dir / f"slot-{idx}"
        fh = open(slot_path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError as exc:
            fh.close()
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                continue
            raise
    return None


def _unlink_quiet(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _read_video_meta_cache(meta_dir, sha, *, version=VIDEO_META_VERSION, kind="video"):
    meta_path = meta_dir / f"{sha}.json"
    try:
        raw = meta_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        app.logger.warning("Failed reading %s meta cache for %s: %s", kind, sha, exc)
        return None

    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        _unlink_quiet(meta_path)
        return None

    if (
        not isinstance(data, dict)
        or data.get("v") != version
        or data.get("status") not in _VIDEO_META_STATUSES
        or not isinstance(data.get("has_thumb"), bool)
    ):
        _unlink_quiet(meta_path)
        return None

    status = data["status"]
    if status in ("retry", "partial") and "retry_after" in data:
        retry_after = data["retry_after"]
        if retry_after is not None:
            if (
                isinstance(retry_after, bool)
                or not isinstance(retry_after, (int, float))
                or not math.isfinite(retry_after)
            ):
                _unlink_quiet(meta_path)
                return None
            if time.time() >= retry_after:
                return None

    if data["has_thumb"] and not (meta_dir / f"{sha}.jpg").is_file():
        return None

    return data


def _write_video_meta_json(meta_dir, sha, payload, *, kind="video"):
    tmp = meta_dir / f"{sha}.tmp-{os.getpid()}-{threading.get_ident()}.json"
    target = meta_dir / f"{sha}.json"
    try:
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(str(tmp), str(target))
    except FileNotFoundError:
        _unlink_quiet(tmp)
    except OSError as exc:
        _unlink_quiet(tmp)
        app.logger.warning("Failed writing %s meta cache for %s: %s", kind, sha, exc)


def _probe_video(fpath, timeout, preexec_fn):
    cmd = [
        "ffprobe", "-v", "error",
        "-protocol_whitelist", "file",
        "-probesize", "5M", "-analyzeduration", "5M",
        "-select_streams", "V:0",
        "-show_entries", "stream=width,height,sample_aspect_ratio,display_aspect_ratio,duration:stream_side_data=rotation:stream_tags=rotate:format=duration",
        "-of", "json", str(fpath),
    ]
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            preexec_fn=preexec_fn,
        )
    except FileNotFoundError:
        return "unavailable", None
    except subprocess.TimeoutExpired:
        return "timeout", None
    except (OSError, MemoryError):
        return "unavailable", None
    except subprocess.SubprocessError:
        return "failed", None

    if proc.returncode != 0:
        return "failed", None

    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return "failed", None

    streams = data.get("streams") if isinstance(data, dict) else None
    if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
        return "failed", None

    stream = streams[0]
    try:
        raw_w = int(stream["width"])
        raw_h = int(stream["height"])
    except (KeyError, ValueError, TypeError):
        return "failed", None
    if raw_w <= 0 or raw_h <= 0:
        return "failed", None

    disp_w = raw_w
    disp_h = raw_h
    sar = stream.get("sample_aspect_ratio")
    if isinstance(sar, str) and ":" in sar:
        parts = sar.split(":", 1)
        try:
            sar_n = int(parts[0])
            sar_d = int(parts[1])
            if sar_n > 0 and sar_d > 0 and sar_n != sar_d:
                disp_w = max(2, round(raw_w * sar_n / sar_d / 2) * 2)
        except (ValueError, TypeError):
            pass

    rotation = None
    for sd in stream.get("side_data_list") or ():
        if isinstance(sd, dict) and sd.get("rotation") is not None:
            rotation = sd["rotation"]
            break
    if rotation is None and isinstance(stream.get("tags"), dict):
        rotation = stream["tags"].get("rotate")
    if rotation is not None:
        try:
            if abs(int(round(float(rotation)))) % 180 == 90:
                disp_w, disp_h = disp_h, disp_w
        except (ValueError, TypeError, OverflowError):
            pass

    duration = None
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    for candidate in (stream.get("duration"), fmt.get("duration")):
        if candidate is None:
            continue
        try:
            d = float(candidate)
            if math.isfinite(d) and d > 0:
                duration = d
                break
        except (ValueError, TypeError):
            continue

    return "ok", {
        "width": disp_w,
        "height": disp_h,
        "raw_width": raw_w,
        "raw_height": raw_h,
        "duration": duration,
    }


def _build_thumb_vf(max_dim):
    return (
        f"scale='trunc(iw*if(gt(sar,0),sar,1)/2)*2':ih,setsar=1,"
        f"scale='if(lt(iw,300),if(lte(ih*300/iw,{max_dim}),300,iw),iw)':-2,"
        f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,"
        f"pad='max(iw,300)':'max(ih,ceil(max(iw,300)/4/2)*2)':(ow-iw)/2:(oh-ih)/2:black"
    )


def _extract_thumbnail(fpath, tmp_jpg, duration, deadline, preexec_fn):
    seek = min(1.0, duration * 0.1) if (duration is not None and duration >= 2.0) else 0.0

    def _run_ffmpeg(cur_seek, max_dim, q, timeout, out_path):
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-protocol_whitelist", "file",
            "-probesize", "5M", "-analyzeduration", "5M",
            "-max_pixels", str(VIDEO_MAX_PIXELS),
            "-threads", "1", "-filter_threads", "1", "-filter_complex_threads", "1",
            "-ss", str(cur_seek), "-i", str(fpath),
            "-map", "0:V:0", "-frames:v", "1", "-an", "-sn", "-dn",
            "-threads", "1",
            "-vf", _build_thumb_vf(max_dim),
            "-vcodec", "mjpeg", "-q:v", str(q),
            str(out_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                preexec_fn=preexec_fn,
            )
        except (FileNotFoundError, OSError, MemoryError):
            return "unavailable"
        except (subprocess.TimeoutExpired, subprocess.SubprocessError):
            return "retry"
        if proc.returncode != 0:
            err = (proc.stderr or "").lower()
            if any(marker in err for marker in _FFMPEG_IO_ERROR_MARKERS):
                return "unavailable"
            return "retry"
        return "ok"

    def _file_size(path):
        try:
            return path.stat().st_size if path.is_file() else 0
        except OSError:
            return -1

    remaining = deadline - time.monotonic()
    if remaining < 0.5:
        return "retry", None
    status = _run_ffmpeg(seek, 1280, 4, min(2.5, remaining), tmp_jpg)
    if status == "unavailable":
        return "unavailable", None

    used_seek = seek
    size = _file_size(tmp_jpg)
    if size < 0:
        return "unavailable", None

    if size == 0 and seek > 0:
        remaining = deadline - time.monotonic()
        if remaining >= 0.5:
            used_seek = 0.0
            status = _run_ffmpeg(0.0, 1280, 4, min(1.5, remaining), tmp_jpg)
            if status == "unavailable":
                return "unavailable", None
            size = _file_size(tmp_jpg)
            if size < 0:
                return "unavailable", None

    if size == 0:
        return "retry", None

    if size > VIDEO_THUMB_REENCODE_BYTES:
        remaining = deadline - time.monotonic()
        if remaining >= 0.5:
            re_jpg = tmp_jpg.with_name(f"{tmp_jpg.name}.re.jpg")
            try:
                re_status = _run_ffmpeg(used_seek, 960, 8, min(1.5, remaining), re_jpg)
                if re_status == "unavailable":
                    app.logger.warning(
                        "Video thumbnail re-encode unavailable for %s; keeping initial frame",
                        fpath.name,
                    )
                elif re_status == "ok":
                    re_size = _file_size(re_jpg)
                    if re_size > 0:
                        try:
                            os.replace(str(re_jpg), str(tmp_jpg))
                            size = re_size
                        except OSError as exc:
                            app.logger.warning(
                                "Failed replacing re-encoded thumbnail for %s: %s; keeping initial frame",
                                fpath.name,
                                exc,
                            )
            finally:
                _unlink_quiet(re_jpg)

    if size >= VIDEO_THUMB_HARD_MAX_BYTES:
        _unlink_quiet(tmp_jpg)
        return "size_exceeded", None

    thumb_w, thumb_h = _parse_jpeg_dimensions(tmp_jpg)
    if not (thumb_w and thumb_h):
        return "retry", None

    return "ok", (thumb_w, thumb_h)


def video_meta(fpath):
    meta_dir = _video_meta_dir()
    sha = fpath.name
    cached = _read_video_meta_cache(meta_dir, sha)
    if cached is not None:
        return cached

    video_fd = open(fpath, "rb")
    slot_fd = None
    tmp_jpg = None
    try:
        try:
            meta_dir.mkdir(parents=True, exist_ok=True)
            slot_fd = _acquire_video_slot(
                meta_dir,
                _config_int("FHOST_VIDEO_EXTRACT_CONCURRENCY", 2, min_value=1),
            )
        except OSError as exc:
            app.logger.warning("Video metadata cache unavailable for %s: %s", sha, exc)
            return {"v": VIDEO_META_VERSION, "status": "unavailable", "has_thumb": False}
        if slot_fd is None:
            return {"v": VIDEO_META_VERSION, "status": "busy", "has_thumb": False}

        try:
            fcntl.flock(video_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                return {"v": VIDEO_META_VERSION, "status": "busy", "has_thumb": False}
            app.logger.warning("Video lock failed for %s: %s", sha, exc)
            return {"v": VIDEO_META_VERSION, "status": "unavailable", "has_thumb": False}

        cached = _read_video_meta_cache(meta_dir, sha)
        if cached is not None:
            return cached

        budget = _config_float_pos("FHOST_VIDEO_EXTRACT_BUDGET", 4.0)
        deadline = time.monotonic() + budget
        cooldown = _config_int("FHOST_VIDEO_RETRY_COOLDOWN", 300, min_value=0)
        preexec_fn = _make_rlimit_preexec(_config_int("FHOST_VIDEO_MAX_MEMORY_MB", 768, min_value=0))

        probe_timeout = min(2.0, deadline - time.monotonic())
        if probe_timeout <= 0:
            payload = {
                "v": VIDEO_META_VERSION,
                "status": "retry",
                "has_thumb": False,
                "retry_after": time.time() + cooldown,
            }
            _write_video_meta_json(meta_dir, sha, payload)
            return payload

        probe_status, probe_info = _probe_video(fpath, probe_timeout, preexec_fn)
        if probe_status == "unavailable":
            return {"v": VIDEO_META_VERSION, "status": "unavailable", "has_thumb": False}
        if probe_status == "timeout":
            payload = {
                "v": VIDEO_META_VERSION,
                "status": "retry",
                "has_thumb": False,
                "retry_after": time.time() + cooldown,
            }
            _write_video_meta_json(meta_dir, sha, payload)
            return payload
        if probe_status != "ok" or probe_info is None:
            payload = {
                "v": VIDEO_META_VERSION,
                "status": "failed",
                "has_thumb": False,
            }
            _write_video_meta_json(meta_dir, sha, payload)
            return payload

        width = probe_info["width"]
        height = probe_info["height"]
        raw_w = probe_info["raw_width"]
        raw_h = probe_info["raw_height"]
        duration = probe_info["duration"]

        base_partial = {
            "v": VIDEO_META_VERSION,
            "status": "partial",
            "width": width,
            "height": height,
            "duration": duration,
            "has_thumb": False,
        }

        if (
            raw_w > VIDEO_MAX_DIMENSION
            or raw_h > VIDEO_MAX_DIMENSION
            or raw_w * raw_h > VIDEO_MAX_PIXELS
        ):
            _write_video_meta_json(meta_dir, sha, base_partial)
            return base_partial

        tmp_jpg = meta_dir / f"{sha}.tmp-{os.getpid()}-{threading.get_ident()}.jpg"
        thumb_status, thumb_dims = _extract_thumbnail(
            fpath, tmp_jpg, duration, deadline, preexec_fn,
        )
        if thumb_status == "ok" and thumb_dims is not None:
            thumb_w, thumb_h = thumb_dims
            target_jpg = meta_dir / f"{sha}.jpg"
            try:
                os.replace(str(tmp_jpg), str(target_jpg))
                tmp_jpg = None
            except OSError as exc:
                app.logger.warning("Failed storing video thumbnail for %s: %s", sha, exc)
                return base_partial
            payload = {
                "v": VIDEO_META_VERSION,
                "status": "ok",
                "width": width,
                "height": height,
                "duration": duration,
                "thumb_width": thumb_w,
                "thumb_height": thumb_h,
                "has_thumb": True,
            }
            _write_video_meta_json(meta_dir, sha, payload)
            return payload
        if thumb_status == "size_exceeded":
            _write_video_meta_json(meta_dir, sha, base_partial)
            return base_partial
        if thumb_status == "unavailable":
            return base_partial

        retry_partial = dict(base_partial, retry_after=time.time() + cooldown)
        _write_video_meta_json(meta_dir, sha, retry_partial)
        return retry_partial
    finally:
        if tmp_jpg is not None:
            _unlink_quiet(tmp_jpg)
        if slot_fd is not None:
            slot_fd.close()
        video_fd.close()


def build_video_preview_response(f, fpath):
    try:
        meta = video_meta(fpath)
    except FileNotFoundError:
        abort(404)

    scheme = app.config.get("PREFERRED_URL_SCHEME") or request.scheme or "https"
    has_thumb = bool(meta.get("has_thumb")) and (_video_meta_dir() / f"{f.sha256}.jpg").is_file()
    thumb_path = f"{f.getname()}/poster.jpg"

    return build_preview_response(
        f, fpath, "video_preview.html", video=meta,
        site_name=app.config.get("FHOST_SITE_NAME") or request.host,
        embed_color=_validated_embed_color(app.config.get("FHOST_EMBED_COLOR")),
        og_url=url_for("get", path=f.getname(), _external=True, _scheme=scheme),
        og_video_url=url_for("raw", path=f.getname(), _external=True, _scheme=scheme),
        og_image_url=(
            url_for("thumb", path=thumb_path, _external=True, _scheme=scheme)
            if has_thumb else None
        ),
        video_type=_bare_mime(f.mime),
        video_width=meta.get("width"),
        video_height=meta.get("height"),
        thumb_width=meta.get("thumb_width") if has_thumb else None,
        thumb_height=meta.get("thumb_height") if has_thumb else None,
        media_url=url_for("raw", path=f.getname()),
        poster_url=url_for("thumb", path=thumb_path) if has_thumb else None,
        mime=f.mime,
    )


PDF_META_VERSION = 1
_PDFINFO_PAGES_RE = re.compile(r"^Pages:\s+(\d+)\s*$", re.MULTILINE)


def format_pdf_description(size_bytes, meta=None):
    parts = ["PDF", _format_file_size(size_bytes)]
    if meta:
        pages = meta.get("pages")
        if isinstance(pages, int) and not isinstance(pages, bool) and pages > 0:
            parts.append(f"{pages} page" if pages == 1 else f"{pages} pages")
    return " \u00b7 ".join(parts)


def _probe_pdf(fpath, timeout, preexec_fn):
    cmd = ["pdfinfo", str(fpath)]
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            preexec_fn=preexec_fn,
        )
    except FileNotFoundError:
        return "unavailable", None
    except subprocess.TimeoutExpired:
        return "timeout", None
    except (OSError, MemoryError):
        return "unavailable", None
    except subprocess.SubprocessError:
        return "failed", None

    if proc.returncode != 0:
        return "failed", None

    match = _PDFINFO_PAGES_RE.search(proc.stdout or "")
    if not match:
        return "failed", None
    pages = int(match.group(1))
    if pages <= 0:
        return "failed", None
    return "ok", {"pages": pages}


def _extract_pdf_thumbnail(fpath, tmp_jpg, deadline, preexec_fn):
    def _run_pdftoppm(scale_to, quality, timeout, out_jpg):
        prefix = str(out_jpg.with_suffix(""))
        cmd = [
            "pdftoppm", "-jpeg", "-jpegopt", f"quality={quality}",
            "-cropbox", "-f", "1", "-l", "1", "-singlefile",
            "-scale-to", str(scale_to),
            str(fpath), prefix,
        ]
        try:
            proc = subprocess.run(
                cmd,
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                preexec_fn=preexec_fn,
            )
        except (FileNotFoundError, OSError, MemoryError):
            return "unavailable"
        except (subprocess.TimeoutExpired, subprocess.SubprocessError):
            return "retry"
        if proc.returncode != 0:
            err = (proc.stderr or "").lower()
            if any(marker in err for marker in _FFMPEG_IO_ERROR_MARKERS):
                return "unavailable"
            return "retry"
        return "ok"

    def _file_size(path):
        try:
            return path.stat().st_size if path.is_file() else 0
        except OSError:
            return -1

    remaining = deadline - time.monotonic()
    if remaining < 0.5:
        return "retry", None
    status = _run_pdftoppm(1280, 85, min(2.5, remaining), tmp_jpg)
    if status == "unavailable":
        return "unavailable", None
    if status != "ok":
        return "retry", None

    size = _file_size(tmp_jpg)
    if size < 0:
        return "unavailable", None
    if size == 0:
        return "retry", None

    if size > VIDEO_THUMB_REENCODE_BYTES:
        remaining = deadline - time.monotonic()
        if remaining >= 0.5:
            re_jpg = tmp_jpg.with_name(f"{tmp_jpg.stem}.re.jpg")
            try:
                re_status = _run_pdftoppm(960, 70, min(1.5, remaining), re_jpg)
                if re_status == "unavailable":
                    app.logger.warning(
                        "PDF thumbnail re-encode unavailable for %s; keeping initial page",
                        fpath.name,
                    )
                elif re_status == "ok":
                    re_size = _file_size(re_jpg)
                    if re_size > 0:
                        try:
                            os.replace(str(re_jpg), str(tmp_jpg))
                            size = re_size
                        except OSError as exc:
                            app.logger.warning(
                                "Failed replacing re-encoded PDF thumbnail for %s: %s; keeping initial page",
                                fpath.name,
                                exc,
                            )
            finally:
                _unlink_quiet(re_jpg)

    if size >= VIDEO_THUMB_HARD_MAX_BYTES:
        _unlink_quiet(tmp_jpg)
        return "size_exceeded", None

    thumb_w, thumb_h = _parse_jpeg_dimensions(tmp_jpg)
    if not (thumb_w and thumb_h):
        return "retry", None

    return "ok", (thumb_w, thumb_h)


def pdf_meta(fpath):
    meta_dir = _pdf_meta_dir()
    sha = fpath.name
    cached = _read_video_meta_cache(meta_dir, sha, version=PDF_META_VERSION, kind="PDF")
    if cached is not None:
        return cached

    pdf_fd = open(fpath, "rb")
    slot_fd = None
    tmp_jpg = None
    try:
        try:
            meta_dir.mkdir(parents=True, exist_ok=True)
            slot_fd = _acquire_video_slot(
                _video_meta_dir(),
                _config_int("FHOST_VIDEO_EXTRACT_CONCURRENCY", 2, min_value=1),
            )
        except OSError as exc:
            app.logger.warning("PDF metadata cache unavailable for %s: %s", sha, exc)
            return {"v": PDF_META_VERSION, "status": "unavailable", "has_thumb": False}
        if slot_fd is None:
            return {"v": PDF_META_VERSION, "status": "busy", "has_thumb": False}

        try:
            fcntl.flock(pdf_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                return {"v": PDF_META_VERSION, "status": "busy", "has_thumb": False}
            app.logger.warning("PDF lock failed for %s: %s", sha, exc)
            return {"v": PDF_META_VERSION, "status": "unavailable", "has_thumb": False}

        cached = _read_video_meta_cache(meta_dir, sha, version=PDF_META_VERSION, kind="PDF")
        if cached is not None:
            return cached

        budget = _config_float_pos("FHOST_VIDEO_EXTRACT_BUDGET", 4.0)
        deadline = time.monotonic() + budget
        cooldown = _config_int("FHOST_VIDEO_RETRY_COOLDOWN", 300, min_value=0)
        preexec_fn = _make_rlimit_preexec(_config_int("FHOST_VIDEO_MAX_MEMORY_MB", 768, min_value=0))

        probe_timeout = min(2.0, deadline - time.monotonic())
        if probe_timeout <= 0:
            payload = {
                "v": PDF_META_VERSION,
                "status": "retry",
                "has_thumb": False,
                "retry_after": time.time() + cooldown,
            }
            _write_video_meta_json(meta_dir, sha, payload, kind="PDF")
            return payload

        probe_status, probe_info = _probe_pdf(fpath, probe_timeout, preexec_fn)
        if probe_status == "unavailable":
            return {"v": PDF_META_VERSION, "status": "unavailable", "has_thumb": False}
        if probe_status == "timeout":
            payload = {
                "v": PDF_META_VERSION,
                "status": "retry",
                "has_thumb": False,
                "retry_after": time.time() + cooldown,
            }
            _write_video_meta_json(meta_dir, sha, payload, kind="PDF")
            return payload
        if probe_status != "ok" or probe_info is None:
            payload = {
                "v": PDF_META_VERSION,
                "status": "failed",
                "has_thumb": False,
            }
            _write_video_meta_json(meta_dir, sha, payload, kind="PDF")
            return payload

        pages = probe_info["pages"]
        base_partial = {
            "v": PDF_META_VERSION,
            "status": "partial",
            "pages": pages,
            "has_thumb": False,
        }

        tmp_jpg = meta_dir / f"{sha}.tmp-{os.getpid()}-{threading.get_ident()}.jpg"
        thumb_status, thumb_dims = _extract_pdf_thumbnail(
            fpath, tmp_jpg, deadline, preexec_fn,
        )
        if thumb_status == "ok" and thumb_dims is not None:
            thumb_w, thumb_h = thumb_dims
            target_jpg = meta_dir / f"{sha}.jpg"
            try:
                os.replace(str(tmp_jpg), str(target_jpg))
                tmp_jpg = None
            except OSError as exc:
                app.logger.warning("Failed storing PDF thumbnail for %s: %s", sha, exc)
                return base_partial
            payload = {
                "v": PDF_META_VERSION,
                "status": "ok",
                "pages": pages,
                "thumb_width": thumb_w,
                "thumb_height": thumb_h,
                "has_thumb": True,
            }
            _write_video_meta_json(meta_dir, sha, payload, kind="PDF")
            return payload
        if thumb_status == "size_exceeded":
            _write_video_meta_json(meta_dir, sha, base_partial, kind="PDF")
            return base_partial
        if thumb_status == "unavailable":
            return base_partial

        retry_partial = dict(base_partial, retry_after=time.time() + cooldown)
        _write_video_meta_json(meta_dir, sha, retry_partial, kind="PDF")
        return retry_partial
    finally:
        if tmp_jpg is not None:
            _unlink_quiet(tmp_jpg)
        if slot_fd is not None:
            slot_fd.close()
        pdf_fd.close()


def build_pdf_preview_response(f, fpath):
    try:
        meta = pdf_meta(fpath)
    except FileNotFoundError:
        abort(404)

    scheme = app.config.get("PREFERRED_URL_SCHEME") or request.scheme or "https"
    has_thumb = bool(meta.get("has_thumb")) and (_pdf_meta_dir() / f"{f.sha256}.jpg").is_file()
    thumb_path = f"{f.getname()}/poster.jpg"

    return build_preview_response(
        f, fpath, "pdf_preview.html",
        pdf=meta,
        site_name=app.config.get("FHOST_SITE_NAME") or request.host,
        embed_color=_validated_embed_color(app.config.get("FHOST_EMBED_COLOR")),
        og_url=url_for("get", path=f.getname(), _external=True, _scheme=scheme),
        og_image_url=(
            url_for("thumb", path=thumb_path, _external=True, _scheme=scheme)
            if has_thumb else None
        ),
        thumb_width=meta.get("thumb_width") if has_thumb else None,
        thumb_height=meta.get("thumb_height") if has_thumb else None,
        media_url=url_for("raw", path=f.getname()),
    )


CSV_BLOCK_ROWS = 200
CSV_TILE_COLS = 50
CSV_CELL_PREVIEW_CHARS = 50
CSV_MAX_LINE_BYTES = 4 * 1024 * 1024
CSV_INDEX_HEADER = struct.Struct("<QQQ")
CSV_INDEX_OFFSET = struct.Struct("<Q")
CSV_BOM = b"\xef\xbb\xbf"


def _csv_index_dir():
    return Path(app.config["FHOST_STORAGE_PATH"]) / ".csv-index"


def _write_csv_index(path, rows, cols, stopped, offsets):
    payload = CSV_INDEX_HEADER.pack(rows, cols, 1 if stopped else 0)
    payload += b"".join(CSV_INDEX_OFFSET.pack(off) for off in offsets)
    path.write_bytes(payload)


def _read_csv_header(path):
    with path.open("rb") as f:
        data = f.read(CSV_INDEX_HEADER.size)
    if len(data) < CSV_INDEX_HEADER.size:
        raise struct.error("short CSV index header")
    rows, cols, stopped = CSV_INDEX_HEADER.unpack(data)
    return rows, cols, bool(stopped)


def _read_csv_offset(path, block):
    with path.open("rb") as f:
        f.seek(CSV_INDEX_HEADER.size + block * CSV_INDEX_OFFSET.size)
        data = f.read(CSV_INDEX_OFFSET.size)
    if len(data) < CSV_INDEX_OFFSET.size:
        raise struct.error("short CSV index offset")
    return CSV_INDEX_OFFSET.unpack(data)[0]


def _drop_csv_index(path):
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _scan_csv_file(fpath):
    size = fpath.stat().st_size
    if size == 0:
        return 0, 0, False, []
    if size == 3 and fpath.read_bytes() == CSV_BOM:
        return 0, 0, False, []

    rows = 0
    cols = 0
    stopped = False
    offsets = []
    pos = 0
    first_line = True
    oversize = False

    def lines(raw):
        nonlocal pos, first_line, oversize
        while True:
            line = raw.readline()
            if not line:
                return
            if len(line) > CSV_MAX_LINE_BYTES:
                oversize = True
                return
            pos += len(line)
            text = line.decode("utf-8", "replace")
            if first_line:
                if text.startswith("\ufeff"):
                    text = text[1:]
                first_line = False
            # Python 3.14 treats a lone \r as an empty row; older csv raised Error.
            if "\r" in text and not text.endswith("\n"):
                raise csv.Error("CR line ending")
            yield text

    try:
        with open(fpath, "rb") as raw:
            reader = csv.reader(lines(raw))
            while True:
                start = pos
                try:
                    row = next(reader)
                except StopIteration:
                    break
                if oversize:
                    stopped = True
                    break
                if rows % CSV_BLOCK_ROWS == 0:
                    offsets.append(start)
                rows += 1
                if len(row) > cols:
                    cols = len(row)
            if oversize:
                stopped = True
    except csv.Error:
        stopped = True

    return rows, cols, stopped, offsets


def csv_index(fpath):
    index_path = _csv_index_dir() / fpath.name
    try:
        if index_path.is_file():
            rows, cols, stopped = _read_csv_header(index_path)
            return rows, cols, stopped, index_path
    except (struct.error, OSError):
        _drop_csv_index(index_path)

    _csv_index_dir().mkdir(parents=True, exist_ok=True)

    try:
        raw = open(fpath, "rb")
    except FileNotFoundError:
        abort(404)

    try:
        fcntl.flock(raw.fileno(), fcntl.LOCK_EX)
        try:
            if index_path.is_file():
                rows, cols, stopped = _read_csv_header(index_path)
                return rows, cols, stopped, index_path
        except (struct.error, OSError):
            _drop_csv_index(index_path)

        rows, cols, stopped, offsets = _scan_csv_file(fpath)
        # Name must be <sha256>.tmp-<pid>-<thread> so cleanup's split(".")[0] is the sha.
        tmp = _csv_index_dir() / "{}.tmp-{}-{}".format(fpath.name, os.getpid(), threading.get_ident())
        try:
            _write_csv_index(tmp, rows, cols, stopped, offsets)
            os.replace(str(tmp), str(index_path))
        except FileNotFoundError:
            abort(404)
        return rows, cols, stopped, index_path
    finally:
        raw.close()


def _parse_csv_from(fpath, offset, count, strip_bom):
    rows = []
    first_line = True

    def lines(raw):
        nonlocal first_line
        while True:
            line = raw.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace")
            if first_line and strip_bom and text.startswith("\ufeff"):
                text = text[1:]
            first_line = False
            yield text

    with open(fpath, "rb") as raw:
        raw.seek(offset)
        reader = csv.reader(lines(raw))
        for _ in range(count):
            try:
                rows.append(next(reader))
            except (StopIteration, csv.Error):
                break
    return rows


def csv_rows(fpath, index_path, start_row, count):
    try:
        rows, _, _ = _read_csv_header(index_path)
        if start_row >= rows or count <= 0:
            return []
        offset = _read_csv_offset(index_path, start_row // CSV_BLOCK_ROWS)
    except (struct.error, OSError):
        _drop_csv_index(index_path)
        rows, _, _, index_path = csv_index(fpath)
        if start_row >= rows or count <= 0:
            return []
        offset = _read_csv_offset(index_path, start_row // CSV_BLOCK_ROWS)
    skip = start_row % CSV_BLOCK_ROWS
    parsed = _parse_csv_from(
        fpath, offset, skip + min(count, rows - start_row), strip_bom=(offset == 0)
    )
    return parsed[skip:]


def _csv_json(payload):
    response = make_response(json.dumps(payload, ensure_ascii=False))
    response.headers["Content-Type"] = "application/json; charset=utf-8"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _csv_int_arg(name):
    if name not in request.args:
        return None
    raw = request.args[name]
    if not re.fullmatch(r"[0-9]+", raw):
        abort(400)
    return int(raw)


def build_csv_preview_response(f, fpath):
    try:
        rows, cols, stopped, _ = csv_index(fpath)
    except FileNotFoundError:
        abort(404)
    return build_preview_response(
        f, fpath, "csv_preview.html",
        rows=rows,
        cols=cols,
        stopped=stopped,
        data_url=url_for("csv_data", path=f.getname()),
    )


HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

def lookup_file(path):
    parts = path.split("/", 1)
    file_part = Path(parts[0])
    extra = parts[1] if len(parts) > 1 else None
    sufs = "".join(file_part.suffixes[-2:])
    name = file_part.name[:-len(sufs) or None]

    if not sufs or not name:
        abort(404)

    is_legacy = False
    if HEX64_RE.match(name):
        rows = File.query.filter_by(link=name, ext=sufs).all()
        if not rows:
            abort(404)
        if any(r.removed for r in rows):
            abort(451)
        f = rows[0]
    else:
        # ponytail: legacy token links. Remove when
        #   SELECT count(*) FROM file WHERE token IS NOT NULL;  -> 0
        # then: migration dropping file.token and recreating uq_file_link without WHERE.
        f = File.query.filter_by(token=name, ext=sufs).first()
        if not f:
            abort(404)
        if f.removed:
            abort(451)
        if f.link and File.query.filter_by(link=f.link, removed=True).first():
            abort(451)
        is_legacy = True

    fpath = Path(app.config["FHOST_STORAGE_PATH"]) / f.sha256
    if not fpath.is_file():
        abort(404)

    return f, fpath, is_legacy, extra


def _make_legacy_redirect(endpoint, f, extra=None):
    qs = f"?{request.query_string.decode('utf-8')}" if request.query_string else ""
    target_path = f.getname() if not extra else f"{f.getname()}/{extra}"
    scheme = app.config.get("PREFERRED_URL_SCHEME") or request.scheme or "https"
    target = url_for(endpoint, path=target_path, _external=True, _scheme=scheme) + qs
    return redirect(target, code=301)


@app.route("/download/<path:path>")
def download(path):
    f, fpath, is_legacy, extra = lookup_file(path)
    if is_legacy:
        return _make_legacy_redirect("download", f, extra)
    return build_file_response(f, fpath)


@app.route("/raw/<path:path>")
def raw(path):
    f, fpath, is_legacy, extra = lookup_file(path)
    if is_legacy:
        return _make_legacy_redirect("raw", f, extra)
    if is_download_only(f) or not (
        should_preview_image(f) or should_preview_video(f) or should_preview_pdf(f)
    ):
        abort(404)
    return build_file_response(f, fpath, inline=True)


@app.route("/thumb/<path:path>")
def thumb(path):
    f, fpath, is_legacy, extra = lookup_file(path)
    if extra not in (None, "poster.jpg"):
        abort(404)
    if is_legacy:
        return _make_legacy_redirect("thumb", f, extra or "poster.jpg")
    if is_download_only(f):
        abort(404)
    if should_preview_video(f):
        meta_fn = video_meta
        meta_dir = _video_meta_dir()
    elif should_preview_pdf(f):
        meta_fn = pdf_meta
        meta_dir = _pdf_meta_dir()
    else:
        abort(404)
    try:
        meta = meta_fn(fpath)
    except FileNotFoundError:
        abort(404)
    if meta.get("status") == "busy":
        return Response(
            "",
            status=503,
            headers={
                "Retry-After": "5",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Robots-Tag": "noindex",
            },
        )
    thumb_path = meta_dir / f"{f.sha256}.jpg"
    if not meta.get("has_thumb") or not thumb_path.is_file():
        abort(404)
    try:
        if app.config["FHOST_USE_X_ACCEL_REDIRECT"]:
            response = make_response()
            response.headers["Content-Length"] = thumb_path.stat().st_size
            response.headers["X-Accel-Redirect"] = "/" + str(thumb_path).lstrip("/")
        else:
            response = send_from_directory(
                str(meta_dir.resolve()),
                f"{f.sha256}.jpg",
                mimetype="image/jpeg",
                conditional=True,
            )
    except FileNotFoundError:
        abort(404)
    if response.status_code != 304:
        response.headers["Content-Type"] = "image/jpeg"
        response.headers["Content-Disposition"] = 'inline; filename="poster.jpg"'
    response.headers["Cache-Control"] = "public, no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Robots-Tag"] = "noindex"
    return response


@app.route("/csv/<path:path>")
def csv_data(path):
    f, fpath, is_legacy, extra = lookup_file(path)
    if is_legacy:
        return _make_legacy_redirect("csv_data", f, extra)
    if not should_render_csv(f):
        abort(404)
    try:
        nrows, ncols, stopped, index_path = csv_index(fpath)
    except FileNotFoundError:
        abort(404)

    try:
        if "r" in request.args or "c" in request.args:
            r = _csv_int_arg("r")
            c = _csv_int_arg("c")
            if r is None or c is None:
                abort(400)
            if r >= nrows or c >= ncols:
                return _csv_json({"text": ""})
            row = csv_rows(fpath, index_path, r, 1)
            if not row or c >= len(row[0]):
                return _csv_json({"text": ""})
            return _csv_json({"text": row[0][c]})

        rb = _csv_int_arg("rb")
        cb = _csv_int_arg("cb")
        if rb is None or cb is None:
            abort(400)
        start = rb * CSV_BLOCK_ROWS
        if start >= nrows:
            return _csv_json({"rows": []})
        n = min(CSV_BLOCK_ROWS, nrows - start)
        col0 = cb * CSV_TILE_COLS
        if col0 >= ncols:
            return _csv_json({"rows": [[] for _ in range(n)]})
        parsed = csv_rows(fpath, index_path, start, n)
        out = []
        left = (CSV_CELL_PREVIEW_CHARS - 1) // 2
        right = CSV_CELL_PREVIEW_CHARS - 1 - left
        for row in parsed:
            slice_ = row[col0:col0 + CSV_TILE_COLS]
            out.append([
                cell if len(cell) <= CSV_CELL_PREVIEW_CHARS else cell[:left] + "…" + cell[-right:]
                for cell in slice_
            ])
        return _csv_json({"rows": out})
    except FileNotFoundError:
        abort(404)


@app.route("/<path:path>")
def get(path):
    f, fpath, is_legacy, extra = lookup_file(path)
    if is_legacy:
        return _make_legacy_redirect("get", f, extra)

    if should_render_csv(f):
        return build_csv_preview_response(f, fpath)

    if is_download_only(f):
        return build_file_response(f, fpath)

    if should_render_markdown(f):
        return build_preview_response(
            f, fpath, "markdown_preview.html",
            content=render_markdown(fpath.read_text(encoding="utf-8", errors="replace")),
        )

    if should_preview_video(f):
        return build_video_preview_response(f, fpath)

    if should_preview_image(f):
        return build_preview_response(
            f, fpath, "image_preview.html", media_url=url_for("raw", path=f.getname()),
        )

    if should_preview_pdf(f):
        return build_pdf_preview_response(f, fpath)

    if should_preview_file(f):
        return build_preview_response(
            f, fpath, "preview.html", content=fpath.read_text(encoding="utf-8", errors="replace"),
        )

    return build_file_response(f, fpath)

@app.route("/", methods=["GET", "POST"])
def fhost():
    if request.method == "POST":
        if "file" in request.files:
            return store_file(request.files["file"], request.remote_addr)

        abort(400)
    else:
        return render_template("index.html")

@app.route("/robots.txt")
def robots():
    return Response(
        """User-agent: Discordbot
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
""",
        mimetype="text/plain; charset=utf-8",
    )

@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(411)
@app.errorhandler(413)
@app.errorhandler(414)
@app.errorhandler(415)
@app.errorhandler(451)
def ehandler(e):
    try:
        return render_template(
            f"{e.code}.html",
            id=id,
            description=getattr(e, "description", ""),
        ), e.code
    except TemplateNotFound:
        return "Segmentation fault\n", e.code
