import pytest
import tempfile
import os
import sys
import importlib
import json
import re
import errno
import shutil
import subprocess
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urlparse
from werkzeug.http import parse_options_header
from zipfile import ZipFile
from flask_migrate import upgrade as db_upgrade
from io import BytesIO
from pathlib import Path

app = None
db = None
url_for = None
File = None
URL = None
TOKEN_RE = re.compile(r"^https://localhost/[A-Za-z0-9_-]{12}(?:\.[A-Za-z0-9._-]+)?\n$")
LINK_RE = re.compile(r"^https://localhost/[0-9a-f]{64}(?:\.[A-Za-z0-9._-]+)?\n$")


def get_uploaded_path(response):
    return response.data.decode().removeprefix("https://localhost/").strip()


def get_download_path(html):
    match = re.search(r'href="([^"]+)"', html)
    assert match is not None
    return urlparse(match.group(1)).path


def get_csv_cfg(html):
    match = re.search(r"const CFG = (\{.*?\});", html, re.DOTALL)
    assert match is not None
    return json.loads(match.group(1))

@pytest.fixture
def client():
    global app, db, url_for, File, URL

    with tempfile.TemporaryDirectory() as tmpdir:
        os.environ["DATABASE_URI"] = f"sqlite:///{tmpdir}/db.sqlite"
        os.environ["FHOST_LINK_SECRET"] = "test-secret-value-32-chars-long"

        if "fhost" in sys.modules:
            fhost = importlib.reload(sys.modules["fhost"])
        else:
            fhost = importlib.import_module("fhost")

        app = fhost.app
        db = fhost.db
        url_for = fhost.url_for
        File = fhost.File
        URL = fhost.URL
        app.config["FHOST_STORAGE_PATH"] = os.path.join(tmpdir, "up")
        os.makedirs(app.config["FHOST_STORAGE_PATH"], exist_ok=True)
        app.config["TESTING"] = True

        with app.test_client() as client:
            with app.app_context():
                db_upgrade()
            yield client


def test_missing_link_secret_raises_outside_testing():
    old_secret = os.environ.get("FHOST_LINK_SECRET")
    old_uri = os.environ.get("DATABASE_URI")
    try:
        if "FHOST_LINK_SECRET" in os.environ:
            del os.environ["FHOST_LINK_SECRET"]
        os.environ["DATABASE_URI"] = "sqlite:///:memory:"
        if "fhost" in sys.modules:
            sys.modules["fhost"].app.config["TESTING"] = False
            with pytest.raises(RuntimeError, match="FHOST_LINK_SECRET is required"):
                importlib.reload(sys.modules["fhost"])
        else:
            with pytest.raises(RuntimeError, match="FHOST_LINK_SECRET is required"):
                importlib.import_module("fhost")
    finally:
        if old_secret is not None:
            os.environ["FHOST_LINK_SECRET"] = old_secret
        if old_uri is not None:
            os.environ["DATABASE_URI"] = old_uri
        if "fhost" in sys.modules:
            sys.modules["fhost"].app.config["TESTING"] = True


def test_models_have_link_and_file_audit(client):
    import fhost
    File = fhost.File
    FileAudit = fhost.FileAudit
    assert hasattr(File, "link")
    assert File.token.property.columns[0].nullable is True
    assert FileAudit.__tablename__ == "file_audit"

    with app.app_context():
        audit = FileAudit(sha256="test-sha", link="test-link", action="TEST_ACTION")
        db.session.add(audit)
        db.session.commit()
        assert audit.id is not None
        assert audit.created_at is not None


@pytest.mark.parametrize('path, status', [('/', 200), ('/missing.txt', 404)])
def test_html_theme(client, path, status):
    response = client.get(path)
    assert response.status_code == status
    html = response.get_data(as_text=True)
    assert 'prefers-color-scheme: dark' in html
    assert '<pre tabindex="0"' in html
    if path == '/':
        assert 'THE NULL POINTER' in html
        assert 'FILE RETENTION PERIOD' in html


def test_client(client):
    payloads = [
        ({ "file" : (BytesIO(b"hello"), "hello.txt") }, 200),
        ({ "file" : (BytesIO(b"hello"), "hello.ignorethis") }, 200),
        ({ "file" : (BytesIO(b"bye"), "bye.truncatethis") }, 200),
        ({ "file" : (BytesIO(b"hi"), "hi.tar.gz") }, 200),
        ({ "file" : (BytesIO(b"lea!"), "lea!") }, 200),
        ({ "file" : (BytesIO(b"why?"), "balls", "application/x-dosexec") }, 200),
        ({}, 400),
    ]

    paths = []
    for p, s in payloads:
        rv = client.post("/", buffered=True,
                        content_type="multipart/form-data",
                        data=p)
        assert rv.status_code == s
        if rv.status_code == 200:
            location = rv.data.decode()
            assert LINK_RE.match(location)
            paths.append(location.removeprefix("https://localhost/").strip())

    assert paths[0] != paths[1]
    assert paths[0].endswith(".txt")
    assert paths[2].endswith(".truncate")
    assert paths[3].endswith(".tar.gz")
    assert paths[4].endswith(".txt")

    f = File.query.get(3)
    f.removed = True
    db.session.add(f)
    db.session.commit()

    rq = [
        (200, [
            "/",
            "robots.txt",
            paths[0],
            f"{paths[0]}/test",
            f"{paths[0]}/test.py",
            paths[4],
            paths[3],
        ]),
        (404, [
            paths[0].split(".", 1)[0],
            f"{paths[0].split('.', 1)[0]}/test",
            f"{paths[0].split('.', 1)[0]}/test.bin",
            "test.bin",
            "test.bin/test",
            "test.bin/test.py",
            "test",
            "test/test",
            "test.bin/test.py",
            f"{paths[0].split('.', 1)[0]}.bin",
        ]),
        (451, [
            paths[2],
        ]),
    ]

    for code, paths in rq:
        for p in paths:
            app.logger.info(f"GET {p}")
            rv = client.get(p)
            assert rv.status_code == code


def test_rejects_remote_url_import(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"url": "https://example.com/file.txt"},
    )
    assert rv.status_code == 400


@pytest.mark.parametrize("x_accel", [False, True])
@pytest.mark.parametrize("filename,payload", [
    ("index.html", b"<!doctype html><html><script>alert(1)</script></html>"),
    ("logo.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
    ("data.xml", b'<?xml version="1.0"?><root>hello</root>'),
    ("app.js", b"function x(){return 1;}\n"),
    ("app.mjs", b"function x(){return 1;}\n"),
    ("app.cjs", b"function x(){return 1;}\n"),
    ("page.mhtml", b"MIME-Version: 1.0\nContent-Type: multipart/related; boundary=x\n"),
    ("page.mht", b"MIME-Version: 1.0\nContent-Type: multipart/related; boundary=x\n"),
    ("misnamed.png", b"<!doctype html><html><script>alert(1)</script></html>"),
])
def test_active_web_upload_is_download_only(client, filename, payload, x_accel):
    app.config["FHOST_USE_X_ACCEL_REDIRECT"] = x_accel
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(payload), filename)},
    )
    assert rv.status_code == 200
    path = get_uploaded_path(rv)

    for endpoint in (f"/{path}", f"/download/{path}"):
        response = client.get(endpoint)
        assert response.status_code == 200
        assert response.mimetype == "application/octet-stream"
        assert response.headers["Content-Disposition"] == f'attachment; filename="{filename}"'
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Content-Security-Policy"] == (
            "sandbox; default-src 'none'; base-uri 'none'; form-action 'none'"
        )
        assert response.content_length == len(payload)
        if x_accel:
            assert response.headers["X-Accel-Redirect"]
            assert response.get_data() == b""
        else:
            assert response.get_data() == payload

    assert client.get(f"/raw/{path}").status_code == 404


@pytest.mark.parametrize("payload", [
    b"<html><body><h1>not markdown</h1></body></html>",
    b"\xef\xbb\xbf<!doctype html><html><script>alert(1)</script></html>",
    b"<!--x--><html><script>alert(1)</script></html>",
    b"<!--x-->\n<!--y-->\n<html><script>alert(1)</script></html>",
    b"<script>alert(1)</script>",
    b"\xc2\xa0<html><script>alert(1)</script></html>",
    b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><h1>x</h1></html>',
])
def test_html_named_as_markdown_is_not_previewed(client, payload):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(payload), "readme.md", "text/html")},
    )
    assert rv.status_code == 200
    path = get_uploaded_path(rv)

    for endpoint in (f"/{path}", f"/download/{path}"):
        response = client.get(endpoint)
        assert response.status_code == 200
        assert response.get_data() == payload
        assert response.mimetype == "application/octet-stream"
        assert response.headers["Content-Disposition"] == 'attachment; filename="readme.md"'
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Content-Security-Policy"] == (
            "sandbox; default-src 'none'; base-uri 'none'; form-action 'none'"
        )
    assert client.get(f"/raw/{path}").status_code == 404


@pytest.mark.parametrize("filename", ["setup.exe", "renamed.txt", "extensionless", "SETUP.EXE"])
def test_windows_executable_upload_is_rejected_with_explanation(client, filename):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"MZ" + b"\x00" * 64), filename)},
    )
    body = rv.get_data(as_text=True)
    assert rv.status_code == 415
    assert "executable" in body.lower()
    assert "Segmentation fault" not in body
    assert "application/x-dosexec" in body


def test_plain_text_with_executable_extension_is_rejected(client):
    rv = client.post("/", data={"file": (BytesIO(b"hello"), "setup.exe")})
    assert rv.status_code == 415
    assert "executable" in rv.get_data(as_text=True).lower()


def test_java_archive_mime_is_rejected_without_jar_extension(client, monkeypatch):
    import fhost

    payload = BytesIO()
    with ZipFile(payload, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        archive.writestr("Main.class", b"\xca\xfe\xba\xbe\x00\x00\x00\x34" + b"\x00" * 32)
    payload.seek(0)
    # libmagic versions disagree between application/zip and application/java-archive.
    monkeypatch.setattr(fhost.mimedetect, "from_buffer", lambda data: "application/java-archive")
    rv = client.post("/", data={"file": (payload, "renamed.zip")})
    assert rv.status_code == 415
    assert "application/java-archive" in rv.get_data(as_text=True)


def test_java_class_upload_is_rejected(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(bytes([0xCA, 0xFE, 0xBA, 0xBE, 0, 0, 0, 0x34]) + b"\x00" * 32), "Main.class")},
    )
    body = rv.get_data(as_text=True)
    assert rv.status_code == 415
    assert "executable" in body.lower()
    assert "Segmentation fault" not in body


def test_jar_upload_is_rejected(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"PK\x03\x04" + b"\x00" * 26), "app.jar")},
    )
    assert rv.status_code == 415
    assert "executable" in rv.get_data(as_text=True).lower()


def test_rejects_generic_url_shortening(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"shorten": "https://example.com"},
    )
    assert rv.status_code == 400


def assert_preview_header(html, filename, size):
    assert html.count('>Download</a>') == 1
    assert '<header>' in html
    header = html.split('<header>')[1].split('</header>')[0]
    assert 'prefers-color-scheme: dark' in html
    assert f'<h1 tabindex="0">{filename}</h1>' in header
    assert size in header
    assert '>Download</a>' in header


def test_randomized_links_render_text_preview_with_download_link(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"line one\nline two\n"), "preview.txt")},
    )

    preview_path = get_uploaded_path(rv)
    preview = client.get(preview_path)
    preview_html = preview.get_data(as_text=True)

    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    assert '<a href="/download/' in preview_html
    assert_preview_header(preview_html, 'preview.txt', '18 B')
    assert '<pre tabindex="0"' in preview_html
    assert "line one" in preview_html
    assert "line two" in preview_html
    assert client.get(f"/raw/{preview_path}").status_code == 404

    download = client.get(get_download_path(preview_html))

    assert download.status_code == 200
    assert download.headers["Content-Disposition"] == 'attachment; filename="preview.txt"'


def test_text_preview_escapes_html_like_content(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"<b>bold</b>\n"), "escaped.txt")},
    )

    preview = client.get(get_uploaded_path(rv))
    preview_html = preview.get_data(as_text=True)

    assert preview.status_code == 200
    assert "&lt;b&gt;bold&lt;/b&gt;" in preview_html
    assert "<b>bold</b>" not in preview_html


PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc``\x00\x00\x00\x02"
    b"\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_mobile_preview_fits_portrait_below_long_filename(client):
    from playwright.sync_api import sync_playwright

    name = 'W' * 240 + '.png'
    rv = client.post('/', data={'file': (BytesIO(PNG_1X1), name)})
    path = get_uploaded_path(rv)
    html = client.get(path).get_data(as_text=True)
    with sync_playwright() as playwright:
        with playwright.chromium.launch(
            channel='chromium', executable_path=os.environ.get('CHROMIUM_EXECUTABLE_PATH'),
        ) as browser:
            page = browser.new_page(viewport={'width': 375, 'height': 750})
            portrait = page.evaluate('''() => {
                const canvas = document.createElement('canvas');
                canvas.width = 720;
                canvas.height = 1280;
                return canvas.toDataURL();
            }''')
            page.set_content(html.replace(f'/raw/{path}', portrait))
            assert '720×1280' in page.locator('header').inner_text()
            for width, height in [(375, 750), (568, 260)]:
                page.set_viewport_size({'width': width, 'height': height})
                assert page.locator('header a').evaluate('a => a.getBoundingClientRect().right <= innerWidth')
                assert page.locator('img').evaluate('''img => {
                    const box = img.getBoundingClientRect();
                    return box.height > 0 && box.bottom <= innerHeight;
                }''')


def test_png_upload_renders_image_preview_with_download_link(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(PNG_1X1), "image.png", "image/png")},
    )

    file_path = get_uploaded_path(rv)
    preview = client.get(file_path)

    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    preview_html = preview.get_data(as_text=True)
    assert preview.headers["X-Content-Type-Options"] == "nosniff"
    assert '<a href="/download/' in preview_html
    assert_preview_header(preview_html, 'image.png', '68 B')
    assert "<img" in preview_html
    assert f'src="/raw/{file_path}"' in preview_html

    download = client.get(get_download_path(preview_html))
    assert download.status_code == 200
    assert download.mimetype == "image/png"
    assert download.headers["Content-Disposition"] == 'attachment; filename="image.png"'
    assert download.get_data() == PNG_1X1

    media = client.get(f"/raw/{file_path}")
    assert media.status_code == 200
    assert media.mimetype == "image/png"
    assert media.headers["Content-Disposition"] == 'inline; filename="image.png"'
    assert media.get_data() == PNG_1X1


@pytest.mark.parametrize("x_accel", [False, True])
@pytest.mark.parametrize("filename", ['quote".png', 'foo"; filename=evil.png', 'back\\slash.png', 'café.png', '画像.png'])
def test_download_filename_is_safely_encoded(client, filename, x_accel):
    app.config["FHOST_USE_X_ACCEL_REDIRECT"] = x_accel
    # The test client's tuple shorthand does not escape multipart filenames.
    upload_name = filename.replace("\\", "\\\\").replace('"', '\\"')
    multipart = (
        f'--boundary\r\nContent-Disposition: form-data; name="file"; filename="{upload_name}"\r\n'
        'Content-Type: image/png\r\n\r\n'
    ).encode("utf-8") + PNG_1X1 + b"\r\n--boundary--\r\n"
    rv = client.post("/", data=multipart, content_type="multipart/form-data; boundary=boundary")
    assert rv.status_code == 200
    path = get_uploaded_path(rv)

    for endpoint, disposition in ((f"/download/{path}", "attachment"), (f"/raw/{path}", "inline")):
        response = client.get(endpoint)
        assert response.status_code == 200
        header = response.headers["Content-Disposition"]
        assert header.isascii()
        kind, options = parse_options_header(header)
        assert kind == disposition
        assert options == {"filename": filename}
        assert response.mimetype == "image/png"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        if not x_accel:
            assert response.get_data() == PNG_1X1


def test_legacy_filename_cannot_inject_header_lines(client):
    rv = client.post("/", data={"file": (BytesIO(PNG_1X1), "image.png")})
    assert rv.status_code == 200
    path = get_uploaded_path(rv)
    with app.app_context():
        f = File.query.filter_by(link=path.split(".", 1)[0]).one()
        f.original_name = "line\r\nbreak.png"
        db.session.commit()

    for endpoint in (f"/download/{path}", f"/raw/{path}"):
        response = client.get(endpoint)
        assert response.status_code == 200
        _, options = parse_options_header(response.headers["Content-Disposition"])
        assert options == {"filename": "linebreak.png"}
        assert response.get_data() == PNG_1X1


MINIMAL_PDF = (
    b"%PDF-1.1\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF\n"
)


def _make_valid_pdf(num_pages=2):
    """Build a minimal valid multi-page PDF that poppler (pdfinfo/pdftoppm) parses."""
    objs = []
    # 1: Catalog
    objs.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    # 2: Pages
    kids = " ".join(f"{3 + i} 0 R" for i in range(num_pages)).encode("ascii")
    objs.append(
        b"2 0 obj\n<< /Type /Pages /Kids [ " + kids + b" ] /Count "
        + str(num_pages).encode("ascii") + b" >>\nendobj\n"
    )
    # 3..: Page objects
    for i in range(num_pages):
        objs.append(
            f"{3 + i} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>\nendobj\n".encode("ascii")
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def test_pdf_upload_renders_preview_with_embed_and_raw_inline(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(MINIMAL_PDF), "doc.pdf")},
    )

    file_path = get_uploaded_path(rv)
    preview = client.get(file_path)

    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    assert preview.headers["X-Content-Type-Options"] == "nosniff"
    assert preview.headers["X-Robots-Tag"] == "noindex"
    html = preview.get_data(as_text=True)
    assert f'<iframe src="/raw/{file_path}"' in html
    assert f'href="/raw/{file_path}"' in html
    assert f'href="/download/{file_path}"' in html
    assert 'property="og:title" content="doc.pdf"' in html
    assert 'name="twitter:card" content="summary"' in html
    assert "PDF · " in html

    raw = client.get(f"/raw/{file_path}")
    assert raw.status_code == 200
    assert raw.mimetype == "application/pdf"
    assert raw.headers["Content-Disposition"] == 'inline; filename="doc.pdf"'
    assert raw.get_data() == MINIMAL_PDF

    download = client.get(f"/download/{file_path}")
    assert download.status_code == 200
    assert download.mimetype == "application/pdf"
    assert download.headers["Content-Disposition"] == 'attachment; filename="doc.pdf"'
    assert download.get_data() == MINIMAL_PDF

    # Broken/minimal PDF without valid pages falls back cleanly with no thumbnail
    assert client.get(f"/thumb/{file_path}/poster.jpg").status_code == 404


def test_randomized_links_preserve_uploaded_filename_on_download(client):
    first = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"same-bytes"), "first-name.txt")},
    )
    second = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"same-bytes"), "second name.txt")},
    )

    first_path = get_uploaded_path(first)
    second_path = get_uploaded_path(second)

    assert first_path != second_path

    first_preview = client.get(first_path)
    second_preview = client.get(second_path)

    assert first_preview.status_code == 200
    assert second_preview.status_code == 200

    first_download = client.get(get_download_path(first_preview.get_data(as_text=True)))
    second_download = client.get(get_download_path(second_preview.get_data(as_text=True)))

    assert first_download.headers["Content-Disposition"] == 'attachment; filename="first-name.txt"'
    assert second_download.headers["Content-Disposition"] == 'attachment; filename="second name.txt"'


def test_uploaded_file_urls_use_64_hex_hmac(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"hmac-content"), "sample.txt")},
    )
    assert rv.status_code == 200
    assert LINK_RE.match(rv.data.decode())


def test_upload_deduplication_same_bytes_and_name(client):
    rv1 = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"identical-bytes"), "same.txt")},
    )
    rv2 = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"identical-bytes"), "same.txt")},
    )
    assert rv1.data == rv2.data
    link_val = rv1.data.decode().removeprefix("https://localhost/").split(".")[0]
    with app.app_context():
        assert File.query.filter_by(link=link_val).count() == 1


def test_upload_different_filename_different_link(client):
    rv1 = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"same-bytes-diff-name"), "first.txt")},
    )
    rv2 = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"same-bytes-diff-name"), "second.txt")},
    )
    assert rv1.data != rv2.data


def test_reupload_of_removed_file_returns_451(client):
    rv1 = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"moderated-bytes"), "bad.txt")},
    )
    link_val = rv1.data.decode().removeprefix("https://localhost/").split(".")[0]
    with app.app_context():
        f = File.query.filter_by(link=link_val).first()
        f.removed = True
        db.session.commit()

    rv2 = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"moderated-bytes"), "bad.txt")},
    )
    assert rv2.status_code == 451


def test_canonical_link_returns_200_without_redirect(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"test-content"), "canon.txt")},
    )
    path = get_uploaded_path(rv)
    resp = client.get(path)
    assert resp.status_code == 200


def test_legacy_token_301_redirects_to_canonical_link(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"legacy-content"), "leg.txt")},
    )
    link_val = rv.data.decode().removeprefix("https://localhost/").split(".")[0]
    with app.app_context():
        f = File.query.filter_by(link=link_val).first()
        f.token = "1234567890ab"
        db.session.commit()
        token = f.token
        link = f.link

    resp = client.get(f"/{token}.txt?foo=bar")
    assert resp.status_code == 301
    assert resp.headers["Location"].endswith(f"/{link}.txt?foo=bar")

    dl_resp = client.get(f"/download/{token}.txt")
    assert dl_resp.status_code == 301
    assert dl_resp.headers["Location"].endswith(f"/download/{link}.txt")


def test_legacy_token_removed_returns_451_before_redirect(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"legacy-removed"), "bad.txt")},
    )
    link_val = rv.data.decode().removeprefix("https://localhost/").split(".")[0]
    with app.app_context():
        f = File.query.filter_by(link=link_val).first()
        f.token = "legacyrem001"
        f.removed = True
        db.session.commit()

    resp = client.get("/legacyrem001.txt")
    assert resp.status_code == 451
    assert "Location" not in resp.headers


def test_legacy_token_missing_storage_returns_404_before_redirect(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"legacy-missing"), "gone.txt")},
    )
    link_val = rv.data.decode().removeprefix("https://localhost/").split(".")[0]
    with app.app_context():
        f = File.query.filter_by(link=link_val).first()
        f.token = "legacymiss01"
        db.session.commit()
        storage_file = Path(app.config["FHOST_STORAGE_PATH"]) / f.sha256
        if storage_file.exists():
            storage_file.unlink()

    resp = client.get("/legacymiss01.txt")
    assert resp.status_code == 404
    assert "Location" not in resp.headers


def test_multiple_legacy_duplicates_451_if_any_removed(client):
    from fhost import make_link
    with app.app_context():
        link_shared = make_link("dup-sha", ".txt", "dup.txt")
        f1 = File("dup-sha", "token1111111", ".txt", "text/plain", "127.0.0.1", "dup.txt", link=link_shared)
        f2 = File("dup-sha", "token2222222", ".txt", "text/plain", "127.0.0.1", "dup.txt", link=link_shared)
        f2.removed = True
        storage_file = Path(app.config["FHOST_STORAGE_PATH"]) / "dup-sha"
        storage_file.write_bytes(b"content")
        db.session.add_all([f1, f2])
        db.session.commit()

    resp = client.get(f"/{link_shared}.txt")
    assert resp.status_code == 451


def test_uploaded_file_urls_use_long_random_tokens(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"randomized"), "sample.txt")},
    )

    assert rv.status_code == 200
    assert LINK_RE.match(rv.data.decode())


def test_dotted_filenames_keep_real_file_extension_in_public_url(client):
    pdf = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={
            "file": (
                BytesIO(b"%PDF-1.4 dummy receipt"),
                "cepat.smartselangor.com.my_fpx-receipt.pdf",
            )
        },
    )
    video = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={
            "file": (
                BytesIO(b"\x00\x00\x00\x18ftypmp42"),
                "Sophia_Xing_-_The_AI_labs_finally_made_peace._Jensen_brought_the_chips._created_in_b5xhFt.mp4",
            )
        },
    )

    pdf_path = get_uploaded_path(pdf)
    video_path = get_uploaded_path(video)

    assert pdf.status_code == 200
    assert video.status_code == 200
    assert pdf_path.endswith(".pdf")
    assert not pdf_path.endswith(".my_fpx-r")
    assert video_path.endswith(".mp4")
    assert not video_path.endswith("._created")
    assert LINK_RE.match(pdf.data.decode())
    assert LINK_RE.match(video.data.decode())

    pdf_download = client.get(f"/download/{pdf_path}")
    video_download = client.get(f"/download/{video_path}")

    assert pdf_download.status_code == 200
    assert video_download.status_code == 200
    assert pdf_download.headers["Content-Disposition"] == (
        'attachment; filename="cepat.smartselangor.com.my_fpx-receipt.pdf"'
    )
    assert video_download.headers["Content-Disposition"] == (
        'attachment; filename="Sophia_Xing_-_The_AI_labs_finally_made_peace._Jensen_brought_the_chips._created_in_b5xhFt.mp4"'
    )


def test_uploaded_file_response_sets_nosniff(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"hello"), "hello.txt")},
    )

    preview = client.get(get_uploaded_path(rv))
    download = client.get(get_download_path(preview.get_data(as_text=True)))

    assert download.status_code == 200
    assert download.headers["X-Content-Type-Options"] == "nosniff"


def test_markdown_upload_returns_md_url(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"# Title\n"), "README.md")},
    )

    assert rv.status_code == 200
    assert get_uploaded_path(rv).endswith(".md")
    assert LINK_RE.match(rv.data.decode())


def test_markdown_preview_renders_common_markdown(client):
    content = b"""# Heading

Paragraph with [link](https://example.com).

- one
- two

> quoted

```python
print('<safe>')
```
"""
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(content), "doc.md")},
    )

    preview = client.get(get_uploaded_path(rv))
    html = preview.get_data(as_text=True)

    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    assert "<h1>Heading</h1>" in html
    assert '<p>Paragraph with <a href="https://example.com">link</a>.</p>' in html
    assert "<ul>" in html
    assert "<li>one</li>" in html
    assert "<blockquote>" in html
    assert "<pre><code" in html
    assert "&lt;safe&gt;" in html


def test_markdown_preview_renders_tables(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"| A | B |\n|---|---|\n| 1 | 2 |\n"), "table.md")},
    )

    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)

    assert "<table>" in html
    assert "<thead>" in html
    assert "<tbody>" in html
    assert "<tr>" in html
    assert "<th>A</th>" in html
    assert "<td>1</td>" in html


def test_markdown_preview_download_link_preserves_filename(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"# Download me\n"), "original name.md")},
    )

    preview = client.get(get_uploaded_path(rv))
    html = preview.get_data(as_text=True)
    download = client.get(get_download_path(html))

    assert '<a href="/download/' in html
    assert_preview_header(html, 'original name.md', '14 B')
    assert download.status_code == 200
    assert download.headers["Content-Disposition"] == 'attachment; filename="original name.md"'


def test_markdown_preview_renders_mermaid_container(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"```mermaid\ngraph TD\n  A-->B\n```\n"), "diagram.md")},
    )

    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)

    assert '<div class="mermaid">' in html
    assert "graph TD" in html
    assert "A--&gt;B" in html
    assert "mermaid@10.9.1" in html
    assert "mermaid.initialize" in html


def test_markdown_preview_keeps_non_mermaid_code_as_code(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"```python\nprint('hello')\n```\n"), "code.md")},
    )

    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)

    assert '<div class="mermaid">' not in html
    assert "<pre><code" in html
    assert "print('hello')" in html


def test_plain_text_preview_does_not_include_mermaid(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"```mermaid\ngraph TD\n```\n"), "plain.txt")},
    )

    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)

    assert "mermaid@10.9.1" not in html
    assert "mermaid.initialize" not in html
    assert "```mermaid" in html


@pytest.mark.parametrize("prefix", [b"", b"<!-- Markdown comment -->\n\n"])
def test_markdown_preview_sanitizes_script_tags(client, prefix):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(prefix + b"# Safe\n\nRegular Markdown paragraph before raw HTML.\n\n<script>alert('x')</script>\n"), "unsafe.md")},
    )
    assert rv.status_code == 200
    path = get_uploaded_path(rv)
    preview = client.get(path)
    html = preview.get_data(as_text=True)

    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    assert "<h1>Safe</h1>" in html
    assert "<script>alert('x')</script>" not in html
    with app.app_context():
        assert File.query.filter_by(link=path.split(".", 1)[0]).one().mime == "text/plain; charset=utf-8"


def test_markdown_preview_sanitizes_inline_event_attributes(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"<img src='https://example.com/x.png' onerror='alert(1)' onclick='alert(2)'>"), "events.md")},
    )

    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)

    assert "onerror" not in html
    assert "onclick" not in html
    assert "onload" not in html


def test_markdown_preview_sanitizes_javascript_urls(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"[bad](javascript:alert('x'))"), "link.md")},
    )

    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)

    assert "javascript:" not in html


def test_text_with_markdown_content_remains_plain_text(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"# Not rendered\n\n| A | B |\n|---|---|\n"), "markdown-looking.txt")},
    )

    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)

    assert '<pre tabindex="0"' in html
    assert "# Not rendered" in html
    assert "<h1>Not rendered</h1>" not in html
    assert "<table>" not in html


def test_video_upload_renders_player_preview_with_download_link(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"\x00\x00\x00\x18ftypmp42"), "clip.mp4")},
    )

    preview_path = get_uploaded_path(rv)
    preview = client.get(preview_path)
    preview_html = preview.get_data(as_text=True)

    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    assert preview.headers["X-Content-Type-Options"] == "nosniff"
    assert '<a href="/download/' in preview_html
    assert_preview_header(preview_html, 'clip.mp4', '12 B')
    assert "<video controls" in preview_html
    assert '<source src="/raw/' in preview_html
    assert 'type="video/mp4"' in preview_html

    download = client.get(get_download_path(preview_html))

    assert download.status_code == 200
    assert download.mimetype == "video/mp4"
    assert download.headers["Content-Disposition"] == 'attachment; filename="clip.mp4"'


def test_webm_upload_renders_player_preview(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"\x1a\x45\xdf\xa3\x93\x42\x82\x84webm"), "clip.webm")},
    )

    preview = client.get(get_uploaded_path(rv))
    preview_html = preview.get_data(as_text=True)

    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    assert "<video controls" in preview_html
    assert 'type="video/webm"' in preview_html


def test_csv_upload_renders_table_preview_with_download_link(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"a,b\n1,2\n"), "sheet.csv")},
    )
    preview_path = get_uploaded_path(rv)
    preview = client.get(preview_path)
    html = preview.get_data(as_text=True)

    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    assert preview.headers["X-Content-Type-Options"] == "nosniff"
    assert '<a href="/download/' in html
    assert_preview_header(html, 'sheet.csv', '8 B')
    assert '2 rows' in html and '2 columns' in html
    assert "<pre>a,b" not in html

    download = client.get(get_download_path(html))
    assert download.status_code == 200
    assert download.headers["Content-Disposition"] == 'attachment; filename="sheet.csv"'
    assert download.get_data() == b"a,b\n1,2\n"


def test_csv_with_html_mime_keeps_table_preview(client):
    payload = b"col\n<!doctype html><html>x</html>\n"
    rv = client.post("/", data={"file": (BytesIO(payload), "pages.csv")})
    assert rv.status_code == 200
    path = get_uploaded_path(rv)
    with app.app_context():
        assert File.query.filter_by(link=path.split(".", 1)[0]).one().mime.startswith("text/html")

    preview = client.get(path)
    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    cfg = get_csv_cfg(preview.get_data(as_text=True))
    assert cfg["rows"] == 2
    assert cfg["cols"] == 1
    tile = client.get(f"/csv/{path}?rb=0&cb=0")
    assert tile.status_code == 200
    assert tile.get_json() == {"rows": [["col"], ["<!doctype html><html>x</html>"]]}
    download = client.get(f"/download/{path}")
    assert download.mimetype == "application/octet-stream"
    assert download.get_data() == payload
    assert client.get(f"/raw/{path}").status_code == 404


def test_compound_csv_extension_gets_table_preview(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"a,b\n"), "report.2024.csv")},
    )
    preview = client.get(get_uploaded_path(rv))
    html = preview.get_data(as_text=True)
    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    assert ">Download</a>" in html
    assert "<pre>a,b" not in html


def test_txt_with_commas_stays_plain_text_preview(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"a,b\n1,2\n"), "notes.txt")},
    )
    preview = client.get(get_uploaded_path(rv))
    html = preview.get_data(as_text=True)
    assert '<pre tabindex="0"' in html
    assert "a,b" in html
    assert "const CFG" not in html


def test_csv_preview_empty_file_message(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b""), "empty.csv")},
    )
    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)
    assert "Empty file." in html
    assert "Couldn't read past row" not in html
    assert 'class="scrollbox"' not in html
    assert 'type="number"' not in html
    cfg = get_csv_cfg(html)
    assert cfg["rows"] == 0
    assert cfg["cols"] == 0


def test_csv_preview_bom_only_is_empty(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"\xef\xbb\xbf"), "bom.csv")},
    )
    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)
    assert "Empty file." in html
    assert get_csv_cfg(html)["rows"] == 0


def test_csv_preview_crlf_only_is_one_empty_row(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"\r\n"), "crlf.csv")},
    )
    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)
    assert "Empty file." not in html
    assert get_csv_cfg(html)["rows"] == 1


def test_csv_preview_bom_plus_newline_is_one_row(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"\xef\xbb\xbf\n"), "bomnl.csv")},
    )
    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)
    assert "Empty file." not in html
    assert get_csv_cfg(html)["rows"] == 1


def test_csv_preview_cr_only_stops_at_row_zero(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"\r"), "mac.csv")},
    )
    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)
    assert "Couldn't read past row 0." in html
    assert "Empty file." not in html
    assert 'class="scrollbox"' not in html
    assert get_csv_cfg(html)["rows"] == 0


def test_csv_preview_huge_field_keeps_prior_rows(client):
    payload = b"a\nb\n" + b"x" * 131073 + b"\n"
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(payload), "widefield.csv")},
    )
    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)
    assert "Couldn't read past row 2." in html
    assert get_csv_cfg(html)["rows"] == 2


def test_csv_preview_overlong_line_stops_at_row_zero(client):
    payload = b"x" * (4 * 1024 * 1024 + 1)
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(payload), "longline.csv")},
    )
    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)
    assert "Couldn't read past row 0." in html
    assert get_csv_cfg(html)["rows"] == 0


def test_csv_preview_grid_chrome_when_rows_exist(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"a,b\n1,2\n"), "grid.csv")},
    )
    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)
    cfg = get_csv_cfg(html)
    assert cfg["rows"] == 2
    assert cfg["cols"] == 2
    assert cfg["dataUrl"].startswith("/csv/")
    assert 'class="scrollbox"' in html
    assert 'class="sizer"' in html
    assert "<dialog" in html
    assert 'id="goto"' in html
    assert 'id="gotocol"' in html
    assert "Couldn't read past row" not in html


def test_csv_preview_no_grid_when_empty(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b""), "nogrid.csv")},
    )
    html = client.get(get_uploaded_path(rv)).get_data(as_text=True)
    assert 'class="scrollbox"' not in html
    assert "<dialog" not in html


@pytest.mark.parametrize('width, font_size, row_height', [(240, 20, 28), (900, 16, 28), (900, 24, 31)])
def test_csv_preview_adapts_columns_and_preserves_horizontal_scroll(client, width, font_size, row_height):
    from playwright.sync_api import sync_playwright

    filename = 'W' * 240 + '.csv' if width == 240 else 'wide.csv'
    long_cell = "BEGIN_" + "W" * 200 + "_employees"
    rv = client.post(
        "/",
        content_type="multipart/form-data",
        data={"file": (BytesIO((
            "Id,Number of employees,Details\n1,1234," + long_cell + "\n"
        ).encode()), filename)},
    )
    path = get_uploaded_path(rv)
    responses = {
        "/" + path: client.get(path),
        "/csv/" + path + "?rb=0&cb=0": client.get(
            "/csv/" + path, query_string={"rb": "0", "cb": "0"},
        ),
        "/csv/" + path + "?r=1&c=2": client.get(
            "/csv/" + path, query_string={"r": "1", "c": "2"},
        ),
    }

    # Apply the default before the viewer measures columns on first load.
    preview = responses['/' + path]
    style = f'<style>:root {{ font-size: {font_size}px }}</style>'.encode()
    preview.set_data(preview.data.replace(b'</head>', style + b'</head>'))

    def serve(route):
        url = urlparse(route.request.url)
        response = responses[url.path + ("?" + url.query if url.query else "")]
        route.fulfill(
            status=response.status_code,
            headers=dict(response.headers),
            body=response.data,
        )

    with sync_playwright() as playwright:
        with playwright.chromium.launch(
            channel="chromium",
            executable_path=os.environ.get("CHROMIUM_EXECUTABLE_PATH"),
        ) as browser:
            page = browser.new_page(viewport={"width": width, "height": 300})
            page.set_default_timeout(5000)
            page.route("http://localhost/**", serve)
            page.goto("http://localhost/" + path)
            page.wait_for_function("document.querySelector('tbody td').textContent.length > 0")
            assert page.locator('.scrollbox').evaluate('box => box.clientHeight') >= row_height * 2
            assert page.locator('tbody tr').first.evaluate('row => row.offsetHeight') == row_height
            dimensions = page.evaluate("""() => {
                const box = document.querySelector('.scrollbox');
                const cells = document.querySelector('tbody tr').cells;
                return [...cells].map(cell => cell.offsetWidth);
            }""")
            assert dimensions[0] == 80
            assert dimensions[1] < dimensions[2] < dimensions[3]
            label = page.locator('tbody tr').first.locator('td').nth(1)
            assert label.text_content() == "Number of employees"
            assert label.evaluate("cell => cell.scrollWidth === cell.clientWidth")
            detail = page.locator('tbody tr').nth(1).locator('td').nth(2)
            assert detail.text_content().startswith("BEGIN_")
            assert detail.text_content().endswith("_employees")
            assert "…" in detail.text_content()

            page.evaluate("document.querySelector('.scrollbox').scrollLeft = 50")
            page.wait_for_function("document.querySelector('tbody td').getBoundingClientRect().x === 30")
            assert page.locator('tbody th').first.bounding_box()["x"] == 0
            assert page.locator('thead .cell').first.bounding_box()["x"] == 30
            page.evaluate("document.querySelector('.scrollbox').scrollLeft = 1000000")
            page.wait_for_function("""() => {
                const cell = [...document.querySelectorAll('thead .cell')].find(cell => cell.textContent === 'C');
                return cell && cell.getBoundingClientRect().right <= innerWidth;
            }""")
            page.locator('tbody tr').nth(1).locator('td:visible').last.click()
            page.wait_for_function("document.querySelector('dialog pre').textContent.endsWith('_employees')")
            assert page.locator('dialog pre').text_content() == long_cell


def test_csv_preview_scaled_wheel_advances_variable_width_columns(client):
    from playwright.sync_api import sync_playwright

    rv = client.post(
        "/",
        content_type="multipart/form-data",
        data={"file": (BytesIO((",".join(["x"] * 100000) + "\n").encode()), "scaled.csv")},
    )
    path = get_uploaded_path(rv)
    html = client.get(path)
    tile = client.get("/csv/" + path, query_string={"rb": "0", "cb": "0"})

    def serve(route):
        response = tile if urlparse(route.request.url).path.startswith("/csv/") else html
        route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.data)

    with sync_playwright() as playwright:
        with playwright.chromium.launch(
            channel="chromium",
            executable_path=os.environ.get("CHROMIUM_EXECUTABLE_PATH"),
        ) as browser:
            page = browser.new_page(viewport={"width": 900, "height": 300})
            page.set_default_timeout(5000)
            page.route("http://localhost/**", serve)
            page.goto("http://localhost/" + path)
            page.wait_for_function("document.querySelector('tbody td').textContent === 'x'")
            page.mouse.move(450, 150)
            for label in ["B", "C", "D"]:
                page.mouse.wheel(1, 0)
                page.wait_for_function(
                    "label => document.querySelector('thead .cell').textContent === label", arg=label,
                )
            page.mouse.wheel(-1, 0)
            page.wait_for_function("document.querySelector('thead .cell').textContent === 'C'")


def test_csv_preview_column_finder_jumps_to_column(client):
    from playwright.sync_api import sync_playwright

    header = ",".join([f"col_{i+1}" for i in range(54)]) + "\n"
    row = ",".join([f"val_{i+1}" for i in range(54)]) + "\n"
    rv = client.post(
        "/",
        content_type="multipart/form-data",
        data={"file": (BytesIO((header + row).encode()), "finder.csv")},
    )
    path = get_uploaded_path(rv)
    html = client.get(path)
    assert 'id="gotocol"' in html.get_data(as_text=True)

    responses = {
        "/" + path: html,
        "/csv/" + path + "?rb=0&cb=0": client.get("/csv/" + path, query_string={"rb": "0", "cb": "0"}),
        "/csv/" + path + "?rb=0&cb=1": client.get("/csv/" + path, query_string={"rb": "0", "cb": "1"}),
    }

    def serve(route):
        url = urlparse(route.request.url)
        response = responses.get(url.path + ("?" + url.query if url.query else ""), html)
        route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.data)

    with sync_playwright() as playwright:
        with playwright.chromium.launch(
            channel="chromium",
            executable_path=os.environ.get("CHROMIUM_EXECUTABLE_PATH"),
        ) as browser:
            page = browser.new_page(viewport={"width": 600, "height": 400})
            page.set_default_timeout(5000)
            page.route("http://localhost/**", serve)
            page.goto("http://localhost/" + path)
            page.wait_for_function("document.querySelector('tbody td').textContent.length > 0")

            assert page.locator("thead .cell").first.text_content() == "A"

            col_input = page.locator("#gotocol")
            col_input.fill("AA")
            col_input.press("Enter")
            page.wait_for_function("document.querySelector('thead .cell').textContent === 'AA'")
            assert col_input.input_value() == "AA"

            col_input.fill("28")
            col_input.press("Enter")
            page.wait_for_function("document.querySelector('thead .cell').textContent === 'AB'")
            assert col_input.input_value() == "AB"

            col_input.fill("bb")
            col_input.press("Enter")
            page.wait_for_function("""() => {
                const cell = [...document.querySelectorAll('thead .cell')].find(c => c.textContent === 'BB');
                return cell && cell.style.visibility !== 'hidden';
            }""")
            assert col_input.input_value() == "BB"


def test_csv_index_is_reused_on_second_get(client, monkeypatch):
    fhost = sys.modules["fhost"]
    calls = {"n": 0}
    real = fhost._scan_csv_file

    def wrapped(fpath):
        calls["n"] += 1
        return real(fpath)

    monkeypatch.setattr(fhost, "_scan_csv_file", wrapped)
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"a,b\n1,2\n"), "reuse.csv")},
    )
    path = get_uploaded_path(rv)
    client.get(path)
    client.get(path)
    assert calls["n"] == 1


def test_csv_truncated_index_rescans_instead_of_500(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"a,b\n1,2\n"), "truncidx.csv")},
    )
    path = get_uploaded_path(rv)
    preview = client.get(path)
    assert preview.status_code == 200
    assert get_csv_cfg(preview.get_data(as_text=True))["rows"] == 2
    storage = Path(app.config["FHOST_STORAGE_PATH"])
    index = next(p for p in (storage / ".csv-index").iterdir() if p.is_file())
    index.write_bytes(index.read_bytes()[:10])
    preview = client.get(path)
    assert preview.status_code == 200
    assert get_csv_cfg(preview.get_data(as_text=True))["rows"] == 2
    tile = client.get("/csv/" + path, query_string={"rb": "0", "cb": "0"})
    assert tile.status_code == 200
    assert tile.get_json()["rows"][0] == ["a", "b"]


def test_csv_tile_does_not_load_whole_index(client, monkeypatch):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"a,b\n1,2\n"), "seek.csv")},
    )
    path = get_uploaded_path(rv)
    client.get(path)

    def boom(self):
        raise AssertionError("whole index loaded")

    monkeypatch.setattr(Path, "read_bytes", boom)
    assert client.get(path).status_code == 200
    assert client.get("/csv/" + path, query_string={"rb": "0", "cb": "0"}).status_code == 200
    assert client.get("/csv/" + path, query_string={"r": "0", "c": "0"}).status_code == 200


def test_csv_tile_parses_quoted_fields_and_escapes(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(
            b'\xef\xbb\xbfname,note\n'
            b'Ada,"hello, world"\n'
            b'Bea,"line1\nline2"\n'
            b'Cal,"a""b"\n'
            b'\n'
            b'1\n'
            b'<b>,x\n'
            b'bad,\xff\n'
        ), "edges.csv")},
    )
    path = get_uploaded_path(rv)
    tile = client.get("/csv/" + path, query_string={"rb": "0", "cb": "0"})
    assert tile.status_code == 200
    assert tile.mimetype == "application/json"
    assert tile.headers["X-Content-Type-Options"] == "nosniff"
    rows = tile.get_json()["rows"]
    assert rows[0] == ["name", "note"]
    assert rows[1] == ["Ada", "hello, world"]
    assert rows[2] == ["Bea", "line1\nline2"]
    assert rows[3] == ["Cal", 'a"b']
    assert rows[4] == []
    assert rows[5] == ["1"]
    assert rows[6] == ["<b>", "x"]
    assert rows[7] == ["bad", "\ufffd"]


def test_csv_tile_straddling_quoted_newline_at_block_boundary(client):
    lines = [b"h\n"]
    # rows 1..199 ordinary; row 200 (0-based) starts with a quoted newline so block 1 must resume mid-record
    lines.extend(b"%d\n" % i for i in range(1, 200))
    lines.append(b'"a\nb"\n')
    payload = b"".join(lines)
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(payload), "span.csv")},
    )
    path = get_uploaded_path(rv)
    assert get_csv_cfg(client.get(path).get_data(as_text=True))["rows"] == 201
    tile = client.get("/csv/" + path, query_string={"rb": "1", "cb": "0"})
    assert tile.get_json()["rows"] == [["a\nb"]]


def test_csv_cell_returns_full_text_tile_truncates_in_middle(client):
    cell = "begin_" + "x" * 60 + "_employees"
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(("a\n" + cell + "\n").encode()), "long.csv")},
    )
    path = get_uploaded_path(rv)
    tile = client.get("/csv/" + path, query_string={"rb": "0", "cb": "0"}).get_json()
    assert tile["rows"][1] == ["begin_" + "x" * 18 + "…" + "x" * 15 + "_employees"]
    full = client.get("/csv/" + path, query_string={"r": "1", "c": "0"}).get_json()
    assert full["text"] == cell


def test_csv_tile_bounds_and_bad_params(client):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"a,b\n1,2\n"), "bounds.csv")},
    )
    path = get_uploaded_path(rv)
    client.get(path)
    base = "/csv/" + path
    assert client.get(base, query_string={"rb": "1", "cb": "0"}).get_json() == {"rows": []}
    assert client.get(base, query_string={"rb": "0", "cb": "1"}).get_json() == {"rows": [[], []]}
    assert client.get(base, query_string={"r": "9", "c": "0"}).get_json() == {"text": ""}
    assert client.get(base, query_string={"r": "0", "c": "9"}).get_json() == {"text": ""}
    assert client.get(base, query_string={"rb": "0"}).status_code == 400
    assert client.get(base, query_string={"rb": "-1", "cb": "0"}).status_code == 400
    assert client.get(base).status_code == 400


def test_csv_data_rejects_non_csv_and_removed(client):
    txt = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"hello\n"), "plain.txt")},
    )
    assert client.get("/csv/" + get_uploaded_path(txt), query_string={"rb": "0", "cb": "0"}).status_code == 404

    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"a\n"), "gone.csv")},
    )
    path = get_uploaded_path(rv)
    link = path[:-4]
    f = File.query.filter_by(link=link).first()
    f.removed = True
    db.session.commit()
    assert client.get("/csv/" + path, query_string={"rb": "0", "cb": "0"}).status_code == 451


def test_cleanup_skips_csv_index_dir_and_missing_dir(client):
    import cleanup as cleanup_mod
    storage = app.config["FHOST_STORAGE_PATH"]
    Path(storage, ".csv-index").mkdir()
    cleanup_mod.cleanup_expired(storage, app.config["MAX_CONTENT_LENGTH"])
    assert Path(storage, ".csv-index").is_dir()
    import shutil
    shutil.rmtree(Path(storage, ".csv-index"))
    cleanup_mod.cleanup_expired(storage, app.config["MAX_CONTENT_LENGTH"])


def test_cleanup_deletes_orphan_csv_index(client):
    import cleanup as cleanup_mod
    storage = Path(app.config["FHOST_STORAGE_PATH"])
    index_dir = storage / ".csv-index"
    index_dir.mkdir()
    orphan = index_dir / "deadbeef"
    tmp = index_dir / "deadbeef.tmp-1-2"
    orphan.write_bytes(b"x")
    tmp.write_bytes(b"y")
    stale = time.time() - 1000
    os.utime(tmp, (stale, stale))
    cleanup_mod.cleanup_expired(str(storage), app.config["MAX_CONTENT_LENGTH"])
    assert not orphan.exists()
    assert not tmp.exists()


def test_cleanup_keeps_index_for_live_csv_and_drops_it_after_expiry(client):
    import cleanup as cleanup_mod
    import time
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(b"a,b\n"), "keep.csv")},
    )
    client.get(get_uploaded_path(rv))
    fhost = sys.modules["fhost"]
    storage = Path(app.config["FHOST_STORAGE_PATH"])
    sha = next(p.name for p in storage.iterdir() if p.is_file())
    index = storage / ".csv-index" / sha
    assert index.is_file()
    cleanup_mod.cleanup_expired(str(storage), app.config["MAX_CONTENT_LENGTH"])
    assert index.is_file()
    old = time.time() - 400 * 86400
    os.utime(storage / sha, (old, old))
    cleanup_mod.cleanup_expired(str(storage), app.config["MAX_CONTENT_LENGTH"])
    assert not (storage / sha).exists()
    assert not index.exists()


def test_prune_rows_deletes_expired_active_records_and_logs_audit(client):
    import cleanup as cleanup_mod
    from fhost import FileAudit

    # 1. Active file that has expired (file deleted on disk)
    rv1 = client.post("/", buffered=True, content_type="multipart/form-data", data={"file": (BytesIO(b"active-expired"), "f1.txt")})
    link1 = rv1.data.decode().removeprefix("https://localhost/").split(".")[0]
    with app.app_context():
        f1 = File.query.filter_by(link=link1).first()
        sha1 = f1.sha256
    storage_file1 = Path(app.config["FHOST_STORAGE_PATH"]) / sha1
    storage_file1.unlink()

    # 2. Active file that has NOT expired (file exists on disk)
    rv2 = client.post("/", buffered=True, content_type="multipart/form-data", data={"file": (BytesIO(b"active-not-expired"), "f2.txt")})
    link2 = rv2.data.decode().removeprefix("https://localhost/").split(".")[0]

    # 3. Moderated file that has expired (file deleted on disk) with IP set
    rv3 = client.post("/", buffered=True, content_type="multipart/form-data", data={"file": (BytesIO(b"moderated-expired"), "f3.txt")})
    link3 = rv3.data.decode().removeprefix("https://localhost/").split(".")[0]
    with app.app_context():
        f3 = File.query.filter_by(link=link3).first()
        f3.removed = True
        f3.addr = "192.168.1.100"
        sha3 = f3.sha256
        db.session.commit()
    storage_file3 = Path(app.config["FHOST_STORAGE_PATH"]) / sha3
    storage_file3.unlink()

    cleanup_mod.prune_rows(app.config["FHOST_STORAGE_PATH"])

    with app.app_context():
        # Verify f1 (active expired) was deleted
        assert File.query.filter_by(link=link1).first() is None
        audit1 = FileAudit.query.filter_by(sha256=sha1, action="PRUNED_EXPIRED").first()
        assert audit1 is not None
        assert audit1.link == link1

        # Verify f2 (active not expired) was kept
        assert File.query.filter_by(link=link2).first() is not None

        # Verify f3 (moderated expired) was kept but addr scrubbed to None
        f3_post = File.query.filter_by(link=link3).first()
        assert f3_post is not None
        assert f3_post.addr is None
        audit3 = FileAudit.query.filter_by(sha256=sha3, action="MODERATED_ADDR_SCRUBBED").first()
        assert audit3 is not None

        # Verify zero PII in audit table
        assert not hasattr(FileAudit, "addr")


def test_store_mixed_legacy_duplicates_451_not_bypassed(client):
    content = b"mixed-legacy-duplicate-content"
    # Seed active row (id=1) and removed row (id=2) with the exact same link and name
    rv1 = client.post("/", buffered=True, content_type="multipart/form-data", data={"file": (BytesIO(content), "mixed.txt")})
    assert rv1.status_code == 200
    link = rv1.data.decode().removeprefix("https://localhost/").split(".")[0]

    with app.app_context():
        # First row is active
        f1 = File.query.filter_by(link=link).first()
        assert f1.removed is False

        # Add second legacy row with different token, same link, but removed=True
        f2 = File(
            sha256=f1.sha256,
            token="leg_tok_mixed",
            ext=".txt",
            mime="text/plain",
            addr="10.0.0.99",
            original_name="mixed.txt",
            link=link
        )
        f2.removed = True
        db.session.add(f2)
        db.session.commit()

    # Attempt re-upload of the file. It must abort with 451, not return 200!
    rv_reupload = client.post("/", buffered=True, content_type="multipart/form-data", data={"file": (BytesIO(content), "mixed.txt")})
    assert rv_reupload.status_code == 451


def test_token_model_unique_flag():
    # Verify model token column has unique=True to match migrated database uq_file_token
    assert File.token.property.columns[0].unique is True


def test_legacy_redirect_respects_preferred_url_scheme(client):
    orig = app.config.get("PREFERRED_URL_SCHEME")
    try:
        app.config["PREFERRED_URL_SCHEME"] = "http"
        # Seed file
        rv = client.post("/", buffered=True, content_type="multipart/form-data", data={"file": (BytesIO(b"scheme-test"), "scheme.txt")})
        canonical_link = rv.data.decode().removeprefix("http://localhost/").split(".")[0]

        with app.app_context():
            f = File.query.filter_by(link=canonical_link).first()
            f.token = "tok_scheme01"
            db.session.commit()

        res = client.get("/tok_scheme01.txt?foo=bar")
        assert res.status_code == 301
        assert res.headers["Location"].startswith("http://localhost/")
        assert res.headers["Location"].endswith(f"/{canonical_link}.txt?foo=bar")
    finally:
        app.config["PREFERRED_URL_SCHEME"] = orig


def test_migration_fail_closed_without_secret():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "migration_b2c",
        Path(__file__).parent.parent / "migrations/versions/b2c3d4e5f6a7_hmac_links_and_audit.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # In non-testing context with no secret, upgrade() must raise RuntimeError
    orig_secret = app.config.get("FHOST_LINK_SECRET")
    orig_env = os.environ.get("FHOST_LINK_SECRET")
    orig_testing = app.config.get("TESTING")
    try:
        app.config["FHOST_LINK_SECRET"] = None
        app.config["TESTING"] = False
        if "FHOST_LINK_SECRET" in os.environ:
            del os.environ["FHOST_LINK_SECRET"]

        with app.app_context():
            with pytest.raises(RuntimeError, match="FHOST_LINK_SECRET is required to backfill links"):
                mod.upgrade()
    finally:
        app.config["FHOST_LINK_SECRET"] = orig_secret
        if orig_env is not None:
            os.environ["FHOST_LINK_SECRET"] = orig_env
        app.config["TESTING"] = orig_testing





# =============================================================================
# Video Embed Preview (Rev 2) Acceptance Tests
# =============================================================================


class _MetaTagParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.all_meta = []
        self.title = ""
        self._in_title = False
        self.h1 = ""
        self._in_h1 = False
        self.video_attrs = None
        self.source_attrs = None

    def handle_starttag(self, tag, attrs):
        attrs_d = dict(attrs)
        if tag == "meta":
            key = attrs_d.get("property") or attrs_d.get("name")
            val = attrs_d.get("content")
            if key is not None:
                self.meta[key] = val
                self.all_meta.append((key, val))
        elif tag == "title":
            self._in_title = True
        elif tag == "h1":
            self._in_h1 = True
        elif tag == "video":
            self.video_attrs = attrs_d
        elif tag == "source" and self.source_attrs is None:
            self.source_attrs = attrs_d

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "h1":
            self._in_h1 = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._in_h1:
            self.h1 += data


def _parse_video_html(html):
    parser = _MetaTagParser()
    parser.feed(html)
    return parser


def _make_minimal_jpeg(width, height, total_size=None, sof_marker=0xC0, ff_fill=0):
    import struct

    sof_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    sof_seg = b"\xff" + (b"\xff" * ff_fill) + bytes([sof_marker]) + struct.pack(">H", len(sof_payload) + 2) + sof_payload
    sos_seg = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
    data = b"\xff\xd8" + sof_seg + sos_seg + b"\x00\xff\xd9"
    if total_size is not None and len(data) < total_size:
        pad_len = total_size - len(data)
        data = b"\xff\xd8" + sof_seg + sos_seg + (b"\x00" * (pad_len + 1)) + b"\xff\xd9"
    return data


def _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42", filename="clip.mp4"):
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(data), filename)},
    )
    assert rv.status_code == 200
    preview_path = get_uploaded_path(rv)
    link = preview_path.split(".", 1)[0]
    with app.app_context():
        f = File.query.filter_by(link=link).one()
        sha = f.sha256
    return preview_path, link, sha


def _make_ffprobe_json(width=1920, height=1080, duration=42.3, sar="1:1", rotation=None, tag_rotate=None):
    stream = {
        "width": width,
        "height": height,
        "sample_aspect_ratio": sar,
        "duration": str(duration),
    }
    if rotation is not None:
        stream["side_data_list"] = [{"rotation": rotation}]
    if tag_rotate is not None:
        stream["tags"] = {"rotate": str(tag_rotate)}
    return json.dumps({"streams": [stream], "format": {"duration": str(duration)}})


def _mock_video_subprocess(monkeypatch, probe_stdout=None, probe_rc=0, thumb_bytes=None, on_ffprobe=None, on_ffmpeg=None):
    import fhost

    if probe_stdout is None:
        probe_stdout = _make_ffprobe_json()
    if thumb_bytes is None:
        thumb_bytes = _make_minimal_jpeg(1280, 720)

    def fake_run(cmd, **kwargs):
        exe = os.path.basename(cmd[0])
        if exe == "ffprobe":
            if on_ffprobe:
                res = on_ffprobe(cmd, kwargs)
                if res is not None:
                    return res
            return subprocess.CompletedProcess(cmd, probe_rc, stdout=probe_stdout, stderr="")
        if exe == "ffmpeg":
            if on_ffmpeg:
                res = on_ffmpeg(cmd, kwargs)
                if res is not None:
                    return res
            Path(cmd[-1]).write_bytes(thumb_bytes)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(fhost.subprocess, "run", fake_run)


# --- 1. OG / Twitter tags, XSS, embed color, runtime None config ---


def test_video_preview_og_twitter_tags_with_poster(client, monkeypatch):
    payload = b"\x00\x00\x00\x18ftypmp42" + b"A" * 2048
    preview_path, _link, _sha = _upload_video(client, data=payload, filename="demo.mp4")
    _mock_video_subprocess(
        monkeypatch,
        probe_stdout=_make_ffprobe_json(width=1920, height=1080, duration=42.3),
        thumb_bytes=_make_minimal_jpeg(1280, 720),
    )

    resp = client.get(preview_path)
    assert resp.status_code == 200
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Robots-Tag"] == "noindex"

    parsed = _parse_video_html(resp.get_data(as_text=True))
    meta = parsed.meta

    assert meta["og:type"] == "video.other"
    assert meta["og:site_name"] == "localhost"
    assert meta["og:url"] == f"https://localhost/{preview_path}"
    assert meta["og:title"] == "demo.mp4"
    assert meta["og:description"] == "2.0 KB \u00b7 0:42 \u00b7 1920\u00d71080"
    assert meta["theme-color"] == "#1d9bf0"

    assert meta["og:video"] == f"https://localhost/raw/{preview_path}"
    assert meta["og:video:url"] == f"https://localhost/raw/{preview_path}"
    assert meta["og:video:secure_url"] == f"https://localhost/raw/{preview_path}"
    assert meta["og:video:type"] == "video/mp4"
    assert meta["og:video:width"] == "1920"
    assert meta["og:video:height"] == "1080"

    assert meta["og:image"] == f"https://localhost/thumb/{preview_path}/poster.jpg"
    assert meta["og:image:type"] == "image/jpeg"
    assert meta["og:image:width"] == "1280"
    assert meta["og:image:height"] == "720"

    assert meta["twitter:card"] == "summary_large_image"
    assert meta["twitter:image"] == f"https://localhost/thumb/{preview_path}/poster.jpg"
    assert meta["twitter:title"] == "demo.mp4"
    assert meta["twitter:description"] == "2.0 KB \u00b7 0:42 \u00b7 1920\u00d71080"
    assert "twitter:player" not in meta

    # All OG/Twitter URLs are absolute https:// while video/poster elements are relative
    for url_key in ("og:url", "og:video", "og:video:url", "og:video:secure_url", "og:image", "twitter:image"):
        assert meta[url_key].startswith("https://"), f"{url_key} not https: {meta[url_key]}"
    assert parsed.source_attrs["src"] == f"/raw/{preview_path}"
    assert parsed.video_attrs["poster"] == f"/thumb/{preview_path}/poster.jpg"


@pytest.mark.parametrize("mode", ["partial", "failed", "unavailable"])
def test_video_preview_without_poster_uses_summary_card(client, monkeypatch, mode):
    preview_path, _link, _sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42" + mode.encode())

    if mode == "partial":
        def thumb_timeout(cmd, kwargs):
            raise subprocess.TimeoutExpired(cmd, timeout=1.0)
        _mock_video_subprocess(
            monkeypatch,
            probe_stdout=_make_ffprobe_json(width=1280, height=720, duration=15.0),
            on_ffmpeg=thumb_timeout,
        )
    elif mode == "failed":
        _mock_video_subprocess(monkeypatch, probe_rc=1, probe_stdout="")
    else:
        def missing(cmd, kwargs):
            raise FileNotFoundError("ffprobe")
        _mock_video_subprocess(monkeypatch, on_ffprobe=missing)

    resp = client.get(preview_path)
    assert resp.status_code == 200
    parsed = _parse_video_html(resp.get_data(as_text=True))
    meta = parsed.meta

    assert meta["twitter:card"] == "summary"
    assert "og:image" not in meta
    assert "twitter:image" not in meta
    assert "poster" not in parsed.video_attrs
    if mode == "partial":
        assert meta["og:video:width"] == "1280"
        assert meta["og:video:height"] == "720"
        assert "0:15" in meta["og:description"]
        assert "1280\u00d7720" in meta["og:description"]


def test_video_preview_escapes_xss_filename(client, monkeypatch):
    evil_name = '"><script>alert(1)</script>.mp4'
    preview_path, link, _sha = _upload_video(client, filename="safe.mp4")
    with app.app_context():
        f = File.query.filter_by(link=link).one()
        f.original_name = evil_name
        db.session.commit()
    _mock_video_subprocess(monkeypatch)

    resp = client.get(preview_path)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    assert "<script>alert(1)</script>" not in html
    escaped = "&#34;&gt;&lt;script&gt;alert(1)&lt;/script&gt;.mp4"
    assert f"<title>{escaped}</title>" in html
    assert f'<meta property="og:title" content="{escaped}">' in html
    assert f'<meta name="twitter:title" content="{escaped}">' in html
    assert f'<h1 tabindex="0">{escaped}</h1>' in html

    # Also test full upload path with a quote-free/slash-free XSS payload
    upload_evil = "<img src=x onerror=alert(1)>.mp4"
    up_path, _up_link, _up_sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42xss", filename=upload_evil)
    up_resp = client.get(up_path)
    assert up_resp.status_code == 200
    up_html = up_resp.get_data(as_text=True)
    assert "<img src=x" not in up_html
    up_escaped = "&lt;img src=x onerror=alert(1)&gt;.mp4"
    assert f"<title>{up_escaped}</title>" in up_html
    assert f'<meta property="og:title" content="{up_escaped}">' in up_html
    assert f'<meta name="twitter:title" content="{up_escaped}">' in up_html
    assert f'<h1 tabindex="0">{up_escaped}</h1>' in up_html


@pytest.mark.parametrize(
    "configured,expected",
    [
        ("#1d9bf0\n", "#1d9bf0"),
        ("red", "#1d9bf0"),
        (None, "#1d9bf0"),
        ("#12345", "#1d9bf0"),
        ("#gggggg", "#1d9bf0"),
        ("", "#1d9bf0"),
        ("#ff00aa", "#ff00aa"),
    ],
)
def test_video_preview_embed_color_validation_and_site_name(client, monkeypatch, configured, expected):
    preview_path, _link, _sha = _upload_video(client)
    _mock_video_subprocess(monkeypatch)
    app.config["FHOST_EMBED_COLOR"] = configured
    app.config["FHOST_SITE_NAME"] = "My Drop Box"

    resp = client.get(preview_path)
    assert resp.status_code == 200
    parsed = _parse_video_html(resp.get_data(as_text=True))
    assert parsed.meta["theme-color"] == expected
    assert parsed.meta["og:site_name"] == "My Drop Box"


def test_video_preview_none_runtime_config_does_not_500(client, monkeypatch):
    preview_path, _link, _sha = _upload_video(client)
    _mock_video_subprocess(monkeypatch)
    app.config["FHOST_VIDEO_EXTRACT_CONCURRENCY"] = None
    app.config["FHOST_VIDEO_EXTRACT_BUDGET"] = None
    app.config["FHOST_VIDEO_RETRY_COOLDOWN"] = None

    resp = client.get(preview_path)
    assert resp.status_code == 200
    parsed = _parse_video_html(resp.get_data(as_text=True))
    assert parsed.meta["og:image"].endswith("/poster.jpg")


# --- 2. Mobile & browser usability ---


def test_video_preview_mobile_usability_markup(client, monkeypatch):
    preview_path, _link, _sha = _upload_video(client, filename="portrait.mp4")
    _mock_video_subprocess(monkeypatch)

    resp = client.get(preview_path)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    assert "playsinline" in html
    assert "object-fit: contain" in html
    assert html.count(f'href="/download/{preview_path}"') == 1
    assert "Can't play this video?" not in html
    assert_preview_header(html, 'portrait.mp4', '12 B')


# --- 3. Concurrency (real threads + real fcntl.flock) ---


def test_video_concurrent_requests_single_video_extracts_once(client, monkeypatch):
    preview_path, _link, _sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42conc1")
    count_lock = threading.Lock()
    extraction_count = 0
    in_flight = threading.Event()
    release = threading.Event()

    def on_ffprobe(cmd, kwargs):
        nonlocal extraction_count
        with count_lock:
            extraction_count += 1
        in_flight.set()
        release.wait(timeout=5.0)
        return subprocess.CompletedProcess(cmd, 0, stdout=_make_ffprobe_json(), stderr="")

    _mock_video_subprocess(monkeypatch, on_ffprobe=on_ffprobe)

    results = {}

    def fetch(idx):
        with app.test_client() as c:
            r = c.get(preview_path)
            results[idx] = (r.status_code, r.get_data(as_text=True))

    t0 = threading.Thread(target=fetch, args=(0,))
    t0.start()
    assert in_flight.wait(timeout=5.0), "First request did not enter ffprobe"

    others = [threading.Thread(target=fetch, args=(i,)) for i in range(1, 8)]
    for t in others:
        t.start()
    for t in others:
        t.join(timeout=3.0)
        assert not t.is_alive(), "Concurrent request blocked on lock!"

    release.set()
    t0.join(timeout=5.0)
    assert not t0.is_alive()

    assert extraction_count == 1
    assert len(results) == 8
    for idx in range(8):
        status, html = results[idx]
        assert status == 200
        parsed = _parse_video_html(html)
        if idx == 0:
            assert "og:image" in parsed.meta
        else:
            assert "og:image" not in parsed.meta
            assert parsed.meta["twitter:card"] == "summary"


def test_video_concurrent_requests_respect_slot_cap(client, monkeypatch):
    app.config["FHOST_VIDEO_EXTRACT_CONCURRENCY"] = 2
    vids = [_upload_video(client, data=b"\x00\x00\x00\x18ftypmp42slot" + str(i).encode()) for i in range(4)]

    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    both_busy = threading.Event()
    release = threading.Event()

    def on_ffprobe(cmd, kwargs):
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            if in_flight > max_in_flight:
                max_in_flight = in_flight
            if in_flight >= 2:
                both_busy.set()
        try:
            release.wait(timeout=5.0)
        finally:
            with lock:
                in_flight -= 1
        return subprocess.CompletedProcess(cmd, 0, stdout=_make_ffprobe_json(), stderr="")

    _mock_video_subprocess(monkeypatch, on_ffprobe=on_ffprobe)

    holders = []
    holder_statuses = {}

    def hold_slot(idx, path):
        with app.test_client() as c:
            holder_statuses[idx] = c.get(path).status_code

    for i in range(2):
        t = threading.Thread(target=hold_slot, args=(i, vids[i][0]))
        holders.append(t)
        t.start()

    assert both_busy.wait(timeout=5.0), "Failed to fill both extraction slots"

    # Overflow preview returns 200 basic preview immediately
    with app.test_client() as c:
        overflow_preview = c.get(vids[2][0])
        assert overflow_preview.status_code == 200
        parsed = _parse_video_html(overflow_preview.get_data(as_text=True))
        assert "og:image" not in parsed.meta

        # Overflow /thumb/ returns 503 with Retry-After: 5 and Cache-Control: no-store
        overflow_thumb = c.get(f"/thumb/{vids[3][0]}/poster.jpg")
        assert overflow_thumb.status_code == 503
        assert overflow_thumb.headers["Retry-After"] == "5"
        assert overflow_thumb.headers["Cache-Control"] == "no-store"

    release.set()
    for t in holders:
        t.join(timeout=5.0)
        assert not t.is_alive()

    assert holder_statuses == {0: 200, 1: 200}
    assert max_in_flight == 2


# --- 4. Failure modes & caching ---


def test_video_probe_timeout_caches_retry_cooldown(client, monkeypatch):
    preview_path, _link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42timeout")
    calls = {"probe": 0}
    should_timeout = {"v": True}

    def on_ffprobe(cmd, kwargs):
        calls["probe"] += 1
        if should_timeout["v"]:
            raise subprocess.TimeoutExpired(cmd, timeout=2.0)
        return subprocess.CompletedProcess(cmd, 0, stdout=_make_ffprobe_json(), stderr="")

    _mock_video_subprocess(monkeypatch, on_ffprobe=on_ffprobe)

    r1 = client.get(preview_path)
    assert r1.status_code == 200
    assert "og:image" not in _parse_video_html(r1.get_data(as_text=True)).meta
    assert calls["probe"] == 1

    meta_json = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta" / f"{sha}.json"
    cached = json.loads(meta_json.read_text(encoding="utf-8"))
    assert cached["status"] == "retry"
    assert cached["has_thumb"] is False
    assert cached["retry_after"] > time.time()

    # Within cooldown -> skips ffprobe
    r2 = client.get(preview_path)
    assert r2.status_code == 200
    assert calls["probe"] == 1

    # Expire cooldown -> re-extraction runs and succeeds
    cached["retry_after"] = time.time() - 10
    meta_json.write_text(json.dumps(cached), encoding="utf-8")
    should_timeout["v"] = False

    r3 = client.get(preview_path)
    assert r3.status_code == 200
    assert calls["probe"] == 2
    assert "og:image" in _parse_video_html(r3.get_data(as_text=True)).meta


def test_video_probe_ok_thumb_timeout_caches_partial(client, monkeypatch):
    preview_path, _link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42ttimeout")

    def on_ffmpeg(cmd, kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout=2.5)

    _mock_video_subprocess(
        monkeypatch,
        probe_stdout=_make_ffprobe_json(width=1280, height=720, duration=95.0),
        on_ffmpeg=on_ffmpeg,
    )

    resp = client.get(preview_path)
    assert resp.status_code == 200
    parsed = _parse_video_html(resp.get_data(as_text=True))
    assert parsed.meta["og:video:width"] == "1280"
    assert parsed.meta["og:video:height"] == "720"
    assert "1:35" in parsed.meta["og:description"]
    assert "1280\u00d7720" in parsed.meta["og:description"]
    assert "og:image" not in parsed.meta
    assert parsed.meta["twitter:card"] == "summary"

    meta_json = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta" / f"{sha}.json"
    cached = json.loads(meta_json.read_text(encoding="utf-8"))
    assert cached["status"] == "partial"
    assert cached["has_thumb"] is False
    assert cached["retry_after"] > time.time()


def test_video_corrupt_media_caches_failed(client, monkeypatch):
    preview_path, _link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42corrupt")
    calls = {"probe": 0}

    def on_ffprobe(cmd, kwargs):
        calls["probe"] += 1
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Invalid data")

    _mock_video_subprocess(monkeypatch, on_ffprobe=on_ffprobe)

    r1 = client.get(preview_path)
    assert r1.status_code == 200
    assert calls["probe"] == 1
    meta_json = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta" / f"{sha}.json"
    cached = json.loads(meta_json.read_text(encoding="utf-8"))
    assert cached["status"] == "failed"
    assert cached["has_thumb"] is False
    assert "retry_after" not in cached

    r2 = client.get(preview_path)
    assert r2.status_code == 200
    assert calls["probe"] == 1
    assert client.get(f"/thumb/{preview_path}/poster.jpg").status_code == 404


def test_video_missing_ffmpeg_does_not_cache(client, monkeypatch):
    preview_path, _link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42missing")

    def on_ffprobe(cmd, kwargs):
        raise FileNotFoundError("ffprobe")

    _mock_video_subprocess(monkeypatch, on_ffprobe=on_ffprobe)

    resp = client.get(preview_path)
    assert resp.status_code == 200
    meta_json = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta" / f"{sha}.json"
    assert not meta_json.exists()


def test_video_unwritable_cache_dir_graceful(client, monkeypatch):
    preview_path, _link, _sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42ro")
    meta_dir = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    _mock_video_subprocess(monkeypatch)

    orig_mkdir = Path.mkdir
    chmod_applied = False
    try:
        if os.geteuid() == 0:
            def deny_mkdir(self, *args, **kwargs):
                if ".video-meta" in str(self):
                    raise PermissionError(errno.EACCES, "Permission denied")
                return orig_mkdir(self, *args, **kwargs)
            monkeypatch.setattr(Path, "mkdir", deny_mkdir)
        else:
            os.chmod(meta_dir, 0o555)
            chmod_applied = True

        resp = client.get(preview_path)
        assert resp.status_code == 200
        assert client.get(f"/download/{preview_path}").status_code == 200
        assert client.get(f"/raw/{preview_path}").status_code == 200
    finally:
        if chmod_applied:
            os.chmod(meta_dir, 0o755)


def test_video_enospc_during_poster_creation(client, monkeypatch):
    preview_path, _link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42enospc")

    def on_ffmpeg(cmd, kwargs):
        Path(cmd[-1]).write_bytes(b"partial")
        raise OSError(errno.ENOSPC, "No space left on device")

    _mock_video_subprocess(monkeypatch, on_ffmpeg=on_ffmpeg)

    resp = client.get(preview_path)
    assert resp.status_code == 200
    meta_dir = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta"
    assert not (meta_dir / f"{sha}.json").exists()
    assert not list(meta_dir.glob("*.tmp-*"))
    assert client.get(f"/raw/{preview_path}").status_code == 200
    assert client.get(f"/download/{preview_path}").status_code == 200


def test_video_deleted_mid_extraction_returns_404(client, monkeypatch):
    import fhost

    preview_path, _link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42del1")

    def deleting_probe(fpath, timeout, preexec_fn):
        fpath.unlink()
        return "ok", {"width": 640, "height": 480, "raw_width": 640, "raw_height": 480, "duration": 2.0}

    monkeypatch.setattr(fhost, "_probe_video", deleting_probe)
    assert client.get(preview_path).status_code == 404
    assert not (Path(app.config["FHOST_STORAGE_PATH"]) / sha).exists()

    preview_path2, _link2, sha2 = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42del2")
    assert client.get(f"/thumb/{preview_path2}/poster.jpg").status_code == 404
    assert not (Path(app.config["FHOST_STORAGE_PATH"]) / sha2).exists()


def test_video_corrupt_cache_json_regenerated(client, monkeypatch):
    preview_path, _link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42badjson")
    meta_dir = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    meta_json = meta_dir / f"{sha}.json"
    meta_json.write_text("{not valid json", encoding="utf-8")

    _mock_video_subprocess(monkeypatch)
    resp = client.get(preview_path)
    assert resp.status_code == 200
    parsed = _parse_video_html(resp.get_data(as_text=True))
    assert "og:image" in parsed.meta
    data = json.loads(meta_json.read_text(encoding="utf-8"))
    assert data["status"] == "ok"
    assert data["has_thumb"] is True


@pytest.mark.parametrize("raw_w,raw_h", [(8193, 1080), (1080, 8193), (6000, 6000)])
def test_video_oversized_skips_ffmpeg_permanent_partial(client, monkeypatch, raw_w, raw_h):
    preview_path, _link, sha = _upload_video(
        client, data=b"\x00\x00\x00\x18ftypmp42big" + f"{raw_w}x{raw_h}".encode(),
    )
    ffmpeg_called = {"n": 0}

    def on_ffmpeg(cmd, kwargs):
        ffmpeg_called["n"] += 1
        raise AssertionError("ffmpeg must not be called for oversized input")

    _mock_video_subprocess(
        monkeypatch,
        probe_stdout=_make_ffprobe_json(width=raw_w, height=raw_h, duration=5.0),
        on_ffmpeg=on_ffmpeg,
    )

    resp = client.get(preview_path)
    assert resp.status_code == 200
    assert ffmpeg_called["n"] == 0
    meta_json = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta" / f"{sha}.json"
    cached = json.loads(meta_json.read_text(encoding="utf-8"))
    assert cached["status"] == "partial"
    assert cached["has_thumb"] is False
    assert cached["width"] == raw_w
    assert cached["height"] == raw_h
    assert "retry_after" not in cached


def test_video_whatsapp_size_cap_reencode_success(client, monkeypatch):
    preview_path, _link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42wacap1")
    ffmpeg_cmds = []

    def on_ffmpeg(cmd, kwargs):
        ffmpeg_cmds.append(list(cmd))
        size = 500_000 if len(ffmpeg_cmds) == 1 else 200_000
        Path(cmd[-1]).write_bytes(_make_minimal_jpeg(960 if len(ffmpeg_cmds) > 1 else 1280, 720, total_size=size))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    _mock_video_subprocess(monkeypatch, on_ffmpeg=on_ffmpeg)
    resp = client.get(preview_path)
    assert resp.status_code == 200
    assert len(ffmpeg_cmds) == 2
    assert "min(960,iw)" in " ".join(ffmpeg_cmds[1])
    assert "-q:v" in ffmpeg_cmds[1] and ffmpeg_cmds[1][ffmpeg_cmds[1].index("-q:v") + 1] == "8"

    thumb_file = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta" / f"{sha}.jpg"
    assert thumb_file.is_file()
    assert thumb_file.stat().st_size == 200_000
    thumb_resp = client.get(f"/thumb/{preview_path}/poster.jpg")
    assert thumb_resp.status_code == 200
    assert len(thumb_resp.get_data()) == 200_000


def test_video_whatsapp_reencode_failure_keeps_under_hard_max(client, monkeypatch):
    preview_path, _link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42wacap2")
    calls = {"n": 0}

    def on_ffmpeg(cmd, kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            Path(cmd[-1]).write_bytes(_make_minimal_jpeg(1280, 720, total_size=500_000))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise OSError(errno.ENOMEM, "boom")

    _mock_video_subprocess(monkeypatch, on_ffmpeg=on_ffmpeg)
    resp = client.get(preview_path)
    assert resp.status_code == 200
    assert calls["n"] == 2
    meta_dir = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta"
    cached = json.loads((meta_dir / f"{sha}.json").read_text(encoding="utf-8"))
    assert cached["status"] == "ok"
    assert cached["has_thumb"] is True
    assert (meta_dir / f"{sha}.jpg").stat().st_size == 500_000


def test_video_whatsapp_over_hard_max_discarded(client, monkeypatch):
    preview_path, _link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42wacap3")
    calls = {"n": 0}

    def on_ffmpeg(cmd, kwargs):
        calls["n"] += 1
        size = 600_000 if calls["n"] == 1 else 590_000
        Path(cmd[-1]).write_bytes(_make_minimal_jpeg(1280, 720, total_size=size))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    _mock_video_subprocess(monkeypatch, on_ffmpeg=on_ffmpeg)
    resp = client.get(preview_path)
    assert resp.status_code == 200
    assert calls["n"] == 2
    meta_dir = Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta"
    assert not (meta_dir / f"{sha}.jpg").exists()
    cached = json.loads((meta_dir / f"{sha}.json").read_text(encoding="utf-8"))
    assert cached["status"] == "partial"
    assert cached["has_thumb"] is False
    assert "retry_after" not in cached


def test_probe_video_rotation_and_sar_parsing(client, monkeypatch, tmp_path):
    import fhost

    dummy = tmp_path / "dummy.mp4"
    dummy.write_bytes(b"mp4")

    cases = [
        (_make_ffprobe_json(width=1920, height=1080, rotation=90), (1080, 1920)),
        (_make_ffprobe_json(width=1920, height=1080, rotation=-90), (1080, 1920)),
        (_make_ffprobe_json(width=1920, height=1080, tag_rotate="270"), (1080, 1920)),
        (_make_ffprobe_json(width=720, height=576, sar="64:45"), (1024, 576)),
        (_make_ffprobe_json(width=1920, height=1080, rotation="inf"), (1920, 1080)),
    ]
    for stdout, expected_dims in cases:
        _mock_video_subprocess(monkeypatch, probe_stdout=stdout)
        status, info = fhost._probe_video(dummy, 2.0, None)
        assert status == "ok"
        assert (info["width"], info["height"]) == expected_dims


def test_parse_jpeg_dimensions(client, tmp_path):
    import fhost

    valid = tmp_path / "valid.jpg"
    valid.write_bytes(_make_minimal_jpeg(640, 360, ff_fill=4))
    assert fhost._parse_jpeg_dimensions(valid) == (640, 360)

    truncated = tmp_path / "trunc.jpg"
    truncated.write_bytes(b"\xff\xd8\xff\xc0\x00\x04")
    assert fhost._parse_jpeg_dimensions(truncated) == (None, None)

    non_jpeg = tmp_path / "not.jpg"
    non_jpeg.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    assert fhost._parse_jpeg_dimensions(non_jpeg) == (None, None)

    bad_sof = tmp_path / "badsof.jpg"
    bad_sof.write_bytes(b"\xff\xd8\xff\xc0\x00\x05\x08\x00\x10")
    assert fhost._parse_jpeg_dimensions(bad_sof) == (None, None)


# --- 5. Moderation, /thumb/, and /raw/ HTTP semantics ---


def test_moderated_video_with_poster_returns_451_everywhere(client, monkeypatch):
    preview_path, link, sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42mod")
    _mock_video_subprocess(monkeypatch)
    assert client.get(f"/thumb/{preview_path}/poster.jpg").status_code == 200
    assert (Path(app.config["FHOST_STORAGE_PATH"]) / ".video-meta" / f"{sha}.jpg").is_file()

    with app.app_context():
        f = File.query.filter_by(link=link).one()
        f.removed = True
        db.session.commit()

    for url in (
        f"/{preview_path}",
        f"/raw/{preview_path}",
        f"/thumb/{preview_path}/poster.jpg",
        f"/download/{preview_path}",
    ):
        resp = client.get(url)
        assert resp.status_code == 451, f"Expected 451 on {url}, got {resp.status_code}"
        assert resp.mimetype != "image/jpeg"


def test_thumb_headers_and_conditional_etag_304(client, monkeypatch):
    preview_path, _link, _sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42etag")
    thumb_bytes = _make_minimal_jpeg(1280, 720)
    _mock_video_subprocess(monkeypatch, thumb_bytes=thumb_bytes)

    r1 = client.get(f"/thumb/{preview_path}/poster.jpg")
    assert r1.status_code == 200
    assert r1.mimetype == "image/jpeg"
    assert r1.headers["Content-Disposition"] == 'inline; filename="poster.jpg"'
    assert r1.headers["Cache-Control"] == "public, no-cache"
    assert r1.headers["X-Content-Type-Options"] == "nosniff"
    assert r1.headers["X-Robots-Tag"] == "noindex"
    assert r1.get_data() == thumb_bytes
    etag = r1.headers.get("ETag")
    assert etag

    r2 = client.get(f"/thumb/{preview_path}/poster.jpg", headers={"If-None-Match": etag})
    assert r2.status_code == 304
    assert r2.headers["Cache-Control"] == "public, no-cache"
    assert r2.headers["X-Content-Type-Options"] == "nosniff"
    assert r2.headers["X-Robots-Tag"] == "noindex"


def test_thumb_legacy_redirects_and_invalid_paths(client, monkeypatch):
    preview_path, link, _sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42legacy")
    _mock_video_subprocess(monkeypatch)
    with app.app_context():
        f = File.query.filter_by(link=link).one()
        f.token = "tok_vid00001"
        db.session.commit()

    r1 = client.get("/thumb/tok_vid00001.mp4")
    assert r1.status_code == 301
    assert r1.headers["Location"] == f"https://localhost/thumb/{preview_path}/poster.jpg"

    r2 = client.get("/thumb/tok_vid00001.mp4/poster.jpg")
    assert r2.status_code == 301
    assert r2.headers["Location"] == f"https://localhost/thumb/{preview_path}/poster.jpg"

    assert client.get(f"/thumb/{preview_path}/other.jpg").status_code == 404
    assert client.get("/thumb/tok_vid00001.mp4/other.jpg").status_code == 404

    txt_rv = client.post("/", data={"file": (BytesIO(b"hello text"), "note.txt")})
    txt_path = get_uploaded_path(txt_rv)
    assert client.get(f"/thumb/{txt_path}/poster.jpg").status_code == 404


def test_raw_video_head_range_and_exclusions(client, monkeypatch):
    import fhost

    payload = b"\x00\x00\x00\x18ftypmp420123456789abcdef"
    preview_path, _link, _sha = _upload_video(client, data=payload, filename="stream.mp4")

    def forbid_video_meta(*args, **kwargs):
        raise AssertionError("video_meta must not be called for /raw/ or /download/")

    monkeypatch.setattr(fhost, "video_meta", forbid_video_meta)

    head = client.head(f"/raw/{preview_path}")
    assert head.status_code == 200
    assert head.mimetype == "video/mp4"
    assert head.headers["Content-Disposition"].startswith("inline;")
    assert head.headers["Accept-Ranges"] == "bytes"
    assert head.headers["X-Robots-Tag"] == "noindex"
    assert head.get_data() == b""

    part = client.get(f"/raw/{preview_path}", headers={"Range": "bytes=0-3"})
    assert part.status_code == 206
    assert part.get_data() == b"\x00\x00\x00\x18"

    bad_range = client.get(f"/raw/{preview_path}", headers={"Range": "bytes=99999-100000"})
    assert bad_range.status_code == 416

    dl = client.get(f"/download/{preview_path}")
    assert dl.status_code == 200
    assert dl.headers["Content-Disposition"] == 'attachment; filename="stream.mp4"'
    assert dl.get_data() == payload

    html_rv = client.post("/", data={"file": (BytesIO(b"<!doctype html><h1>x</h1>"), "page.html")})
    assert client.get(f"/raw/{get_uploaded_path(html_rv)}").status_code == 404

    svg_rv = client.post("/", data={"file": (BytesIO(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'), "pic.svg")})
    assert client.get(f"/raw/{get_uploaded_path(svg_rv)}").status_code == 404

    txt_rv = client.post("/", data={"file": (BytesIO(b"plain text"), "plain.txt")})
    assert client.get(f"/raw/{get_uploaded_path(txt_rv)}").status_code == 404


# --- 6. Cleanup race & grace period ---


def test_cleanup_video_meta_orphans_slots_and_temp_grace(client):
    import cleanup as cleanup_mod

    storage = Path(app.config["FHOST_STORAGE_PATH"])
    meta_dir = storage / ".video-meta"
    slots_dir = meta_dir / ".slots"
    slots_dir.mkdir(parents=True)

    slot0 = slots_dir / "slot-0"
    slot0.write_bytes(b"")
    orphan_json = meta_dir / "deadbeef.json"
    orphan_jpg = meta_dir / "deadbeef.jpg"
    fresh_tmp = meta_dir / "deadbeef.tmp-1-2.jpg"
    stale_tmp = meta_dir / "deadbeef.tmp-3-4.jpg"

    orphan_json.write_text("{}", encoding="utf-8")
    orphan_jpg.write_bytes(b"jpg")
    fresh_tmp.write_bytes(b"fresh")
    stale_tmp.write_bytes(b"stale")
    stale_mtime = time.time() - 1000
    os.utime(stale_tmp, (stale_mtime, stale_mtime))

    cleanup_mod.cleanup_expired(str(storage), app.config["MAX_CONTENT_LENGTH"])

    assert not orphan_json.exists()
    assert not orphan_jpg.exists()
    assert not stale_tmp.exists()
    assert fresh_tmp.exists()
    assert slots_dir.is_dir()
    assert slot0.is_file()


def test_cleanup_live_recheck_keeps_newly_uploaded_cache(client, monkeypatch):
    import cleanup as cleanup_mod

    storage = Path(app.config["FHOST_STORAGE_PATH"])
    meta_dir = storage / ".video-meta"
    meta_dir.mkdir(parents=True)
    new_sha = "a" * 64
    cache_json = meta_dir / f"{new_sha}.json"
    cache_jpg = meta_dir / f"{new_sha}.jpg"
    cache_json.write_text("{}", encoding="utf-8")
    cache_jpg.write_bytes(b"jpg")

    real_listdir = os.listdir
    triggered = {"done": False}

    def wrapped_listdir(path):
        entries = real_listdir(path)
        if not triggered["done"] and os.path.samefile(path, meta_dir):
            triggered["done"] = True
            # Simulate a new upload landing after the initial storage snapshot
            (storage / new_sha).write_bytes(b"new video payload")
        return entries

    monkeypatch.setattr(os, "listdir", wrapped_listdir)
    cleanup_mod.cleanup_expired(str(storage), app.config["MAX_CONTENT_LENGTH"])

    assert triggered["done"] is True
    assert cache_json.exists()
    assert cache_jpg.exists()


# --- 7. robots.txt & X-Robots-Tag ---


def test_robots_txt_policy(client):
    resp = client.get("/robots.txt")
    assert resp.status_code == 200
    assert resp.content_type.startswith("text/plain")
    body = resp.get_data(as_text=True)

    for bot in (
        "Discordbot",
        "WhatsApp",
        "TelegramBot",
        "Twitterbot",
        "facebookexternalhit",
        "LinkedInBot",
        "Embedly",
    ):
        assert f"User-agent: {bot}\nAllow: /" in body

    assert "Applebot" not in body
    assert "Slackbot-LinkExpanding" not in body
    assert "User-agent: *\nDisallow: /" in body


def test_x_robots_tag_noindex_on_public_responses(client, monkeypatch):
    _mock_video_subprocess(monkeypatch)

    vid_path, _link, _sha = _upload_video(client, data=b"\x00\x00\x00\x18ftypmp42robots")
    txt_path = get_uploaded_path(client.post("/", data={"file": (BytesIO(b"hello"), "a.txt")}))
    md_path = get_uploaded_path(client.post("/", data={"file": (BytesIO(b"# Hi\n"), "a.md")}))
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    png_path = get_uploaded_path(client.post("/", data={"file": (BytesIO(png_bytes), "a.png")}))
    csv_path = get_uploaded_path(client.post("/", data={"file": (BytesIO(b"a,b\n1,2\n"), "a.csv")}))

    for url in (
        f"/{vid_path}",
        f"/raw/{vid_path}",
        f"/thumb/{vid_path}/poster.jpg",
        f"/download/{vid_path}",
        f"/{txt_path}",
        f"/{md_path}",
        f"/{png_path}",
        f"/{csv_path}",
    ):
        resp = client.get(url)
        assert resp.status_code == 200, f"Unexpected {resp.status_code} on {url}"
        assert resp.headers.get("X-Robots-Tag") == "noindex", f"Missing noindex on {url}"


# --- 8. Real ffmpeg integration tests ---

_HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _ffmpeg_make(args, out_path):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args, str(out_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, f"ffmpeg failed: {proc.stderr}"
    return out_path.read_bytes()


def _assert_whatsapp_thumb_ok(client, preview_path):
    import fhost

    thumb = client.get(f"/thumb/{preview_path}/poster.jpg")
    assert thumb.status_code == 200
    assert thumb.mimetype == "image/jpeg"
    data = thumb.get_data()
    assert 0 < len(data) < 580_000

    tmp_jpg = Path(app.config["FHOST_STORAGE_PATH"]) / ".check-thumb.jpg"
    tmp_jpg.write_bytes(data)
    try:
        tw, th = fhost._parse_jpeg_dimensions(tmp_jpg)
    finally:
        tmp_jpg.unlink(missing_ok=True)
    assert tw is not None and th is not None
    assert tw >= 300
    assert (tw / th) <= 4.0 + 1e-6
    return tw, th, len(data)


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg not installed")
def test_ffmpeg_integration_landscape_1280x720(client, tmp_path):
    data = _ffmpeg_make(
        [
            "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10:duration=2.5",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        ],
        tmp_path / "landscape.mp4",
    )
    preview_path, _link, _sha = _upload_video(client, data=data, filename="landscape.mp4")
    resp = client.get(preview_path)
    assert resp.status_code == 200
    parsed = _parse_video_html(resp.get_data(as_text=True))
    assert parsed.meta["og:video:width"] == "1280"
    assert parsed.meta["og:video:height"] == "720"
    tw, th, _ = _assert_whatsapp_thumb_ok(client, preview_path)
    assert tw == 1280 and th == 720


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg not installed")
def test_ffmpeg_integration_rotated_portrait(client, tmp_path):
    out = tmp_path / "rotated.mp4"
    proc = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-display_rotation:v:0", "90",
            "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(out),
        ],
        capture_output=True, text=True,
    )
    # Check whether the generated file carries rotation metadata via ffprobe
    has_rot = False
    if proc.returncode == 0:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "V:0",
             "-show_entries", "stream_side_data=rotation:stream_tags=rotate",
             "-of", "json", str(out)],
            capture_output=True, text=True,
        )
        pjson = json.loads(probe.stdout)
        stream0 = pjson["streams"][0]
        has_rot = bool(
            any("rotation" in sd for sd in stream0.get("side_data_list", []))
            or "rotate" in (stream0.get("tags") or {})
        )
    if not has_rot:
        # Input-side display_rotation didn't emit metadata; apply output metadata fallback
        _ffmpeg_make(
            [
                "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-metadata:s:v:0", "rotate=90",
            ],
            out,
        )
        # Re-verify; if still stripped by newer ffmpeg muxer, apply display_rotation via remux
        probe2 = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "V:0",
             "-show_entries", "stream_side_data=rotation:stream_tags=rotate",
             "-of", "json", str(out)],
            capture_output=True, text=True,
        )
        stream0 = json.loads(probe2.stdout)["streams"][0]
        has_rot = bool(
            any("rotation" in sd for sd in stream0.get("side_data_list", []))
            or "rotate" in (stream0.get("tags") or {})
        )
        if not has_rot:
            raw_out = tmp_path / "rotated_raw.mp4"
            _ffmpeg_make(
                [
                    "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10:duration=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                ],
                raw_out,
            )
            _ffmpeg_make(["-display_rotation:v:0", "90", "-i", str(raw_out), "-c", "copy"], out)

    data = out.read_bytes()
    preview_path, _link, _sha = _upload_video(client, data=data, filename="rotated.mp4")
    resp = client.get(preview_path)
    assert resp.status_code == 200
    parsed = _parse_video_html(resp.get_data(as_text=True))
    assert int(parsed.meta["og:video:width"]) == 360
    assert int(parsed.meta["og:video:height"]) == 640
    tw, th, _ = _assert_whatsapp_thumb_ok(client, preview_path)
    assert tw < th


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg not installed")
def test_ffmpeg_integration_narrow_portrait_240x426(client, tmp_path):
    data = _ffmpeg_make(
        [
            "-f", "lavfi", "-i", "testsrc=size=240x426:rate=10:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
        ],
        tmp_path / "narrow.mp4",
    )
    preview_path, _link, _sha = _upload_video(client, data=data, filename="narrow.mp4")
    assert client.get(preview_path).status_code == 200
    tw, th, _ = _assert_whatsapp_thumb_ok(client, preview_path)
    assert tw >= 300
    assert th > tw


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg not installed")
def test_ffmpeg_integration_anamorphic_720x576_sar_64_45(client, tmp_path):
    data = _ffmpeg_make(
        [
            "-f", "lavfi", "-i", "testsrc=size=720x576:rate=10:duration=2",
            "-vf", "setsar=64/45",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
        ],
        tmp_path / "anamorphic.mp4",
    )
    preview_path, _link, _sha = _upload_video(client, data=data, filename="anamorphic.mp4")
    resp = client.get(preview_path)
    assert resp.status_code == 200
    parsed = _parse_video_html(resp.get_data(as_text=True))
    assert parsed.meta["og:video:width"] == "1024"
    assert parsed.meta["og:video:height"] == "576"
    tw, th, _ = _assert_whatsapp_thumb_ok(client, preview_path)
    assert abs((tw / th) - (16 / 9)) < 0.05


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg not installed")
def test_ffmpeg_integration_ultrawide_2000x200(client, tmp_path):
    data = _ffmpeg_make(
        [
            "-f", "lavfi", "-i", "testsrc=size=2000x200:rate=10:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
        ],
        tmp_path / "ultrawide.mp4",
    )
    preview_path, _link, _sha = _upload_video(client, data=data, filename="ultrawide.mp4")
    assert client.get(preview_path).status_code == 200
    tw, th, _ = _assert_whatsapp_thumb_ok(client, preview_path)
    assert tw >= 300
    assert (tw / th) <= 4.0 + 1e-6


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg not installed")
def test_ffmpeg_integration_two_track_uses_v0(client, tmp_path):
    data = _ffmpeg_make(
        [
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=2",
            "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10:duration=2",
            "-map", "0:v", "-map", "1:v",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
        ],
        tmp_path / "twotrack.mp4",
    )
    preview_path, _link, _sha = _upload_video(client, data=data, filename="twotrack.mp4")
    resp = client.get(preview_path)
    assert resp.status_code == 200
    parsed = _parse_video_html(resp.get_data(as_text=True))
    assert parsed.meta["og:video:width"] == "320"
    assert parsed.meta["og:video:height"] == "240"
    tw, th, _ = _assert_whatsapp_thumb_ok(client, preview_path)
    assert abs((tw / th) - (4 / 3)) < 0.05


_HAS_POPPLER = bool(shutil.which("pdfinfo") and shutil.which("pdftoppm"))


@pytest.mark.skipif(not _HAS_POPPLER, reason="poppler-utils not installed")
def test_pdf_integration_generates_og_embed_and_page1_thumbnail(client):
    pdf_bytes = _make_valid_pdf(num_pages=3)
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(pdf_bytes), "2026 Company Profile.pdf")},
    )
    assert rv.status_code == 200
    file_path = get_uploaded_path(rv)

    preview = client.get(file_path)
    assert preview.status_code == 200
    assert preview.mimetype == "text/html"
    parsed = _parse_video_html(preview.get_data(as_text=True))
    assert parsed.meta["og:type"] == "website"
    assert parsed.meta["og:title"] == "2026 Company Profile.pdf"
    assert "PDF · " in parsed.meta["og:description"]
    assert "3 pages" in parsed.meta["og:description"]
    assert parsed.meta["twitter:card"] == "summary_large_image"
    assert parsed.meta["og:image"].endswith(f"/thumb/{file_path}/poster.jpg")
    assert parsed.meta["og:image:type"] == "image/jpeg"
    assert int(parsed.meta["og:image:width"]) > 0
    assert int(parsed.meta["og:image:height"]) > 0

    thumb = client.get(f"/thumb/{file_path}/poster.jpg")
    assert thumb.status_code == 200
    assert thumb.mimetype == "image/jpeg"
    assert thumb.headers["Content-Disposition"] == 'inline; filename="poster.jpg"'
    assert thumb.headers["X-Content-Type-Options"] == "nosniff"
    assert thumb.get_data()[:2] == b"\xff\xd8"

    # Cleanup removes orphaned .pdf-meta files when the PDF is removed
    from cleanup import cleanup_expired

    storage = Path(app.config["FHOST_STORAGE_PATH"])
    pdf_meta_dir = storage / ".pdf-meta"
    assert list(pdf_meta_dir.glob("*.jpg"))
    assert list(pdf_meta_dir.glob("*.json"))
    for item in storage.iterdir():
        if item.is_file():
            item.unlink()
    cleanup_expired(str(storage), app.config["MAX_CONTENT_LENGTH"])
    assert not list(pdf_meta_dir.glob("*.jpg"))
    assert not list(pdf_meta_dir.glob("*.json"))


def _make_tiny_jpeg_bytes(width=640, height=480, pad_bytes=0):
    """Build a minimal valid JPEG header with SOF0 dimensions for unit tests."""
    import struct
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    payload = b"\xff\xd8" + sof0 + b"\xff\xda" + (b"\x00" * pad_bytes) + b"\xff\xd9"
    return payload


def test_format_pdf_description_variants():
    fhost = sys.modules["fhost"]
    assert fhost.format_pdf_description(1024, None) == "PDF · 1.0 KB"
    assert fhost.format_pdf_description(2048, {"pages": 1}) == "PDF · 2.0 KB · 1 page"
    assert fhost.format_pdf_description(2048, {"pages": 25}) == "PDF · 2.0 KB · 25 pages"
    assert fhost.format_pdf_description(2048, {"pages": True}) == "PDF · 2.0 KB"
    assert fhost.format_pdf_description(2048, {"pages": 0}) == "PDF · 2.0 KB"


def test_pdf_probe_handles_non_utf8_output(monkeypatch, tmp_path):
    fhost = sys.modules["fhost"]
    pdf_file = tmp_path / "latin1.pdf"
    pdf_file.write_bytes(MINIMAL_PDF)

    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors") == "replace"
        # Run python3 to emit raw non-UTF-8 Latin-1 bytes + valid Pages line
        return real_run(
            [
                sys.executable,
                "-c",
                r"import sys; sys.stdout.buffer.write(b'Title: Caf\xe9\nPages:          4\n')",
            ],
            **kwargs,
        )

    monkeypatch.setattr(fhost.subprocess, "run", fake_run)
    status, info = fhost._probe_pdf(pdf_file, 2.0, None)
    assert status == "ok"
    assert info == {"pages": 4}


def test_pdf_meta_states_unavailable_timeout_partial_sizecap_and_corrupt(client, monkeypatch):
    fhost = sys.modules["fhost"]
    storage = Path(app.config["FHOST_STORAGE_PATH"])
    pdf_meta_dir = storage / ".pdf-meta"

    def _upload(name, suffix_byte):
        rv = client.post(
            "/",
            buffered=True,
            content_type="multipart/form-data",
            data={"file": (BytesIO(MINIMAL_PDF + suffix_byte), name)},
        )
        assert rv.status_code == 200
        path = get_uploaded_path(rv)
        link = path.split(".", 1)[0]
        rec = File.query.filter_by(link=link).first()
        return path, rec.sha256

    # 1. Unavailable (pdfinfo missing) -> degraded 200, no cache written
    path1, sha1 = _upload("unavail.pdf", b"%1")
    monkeypatch.setattr(
        fhost.subprocess, "run",
        lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("pdfinfo")),
    )
    resp = client.get(path1)
    assert resp.status_code == 200
    assert not (pdf_meta_dir / f"{sha1}.json").exists()
    assert client.get(f"/thumb/{path1}/poster.jpg").status_code == 404

    # 2. Timeout -> cached as retry with retry_after
    path2, sha2 = _upload("timeout.pdf", b"%2")
    monkeypatch.setattr(
        fhost.subprocess, "run",
        lambda *a, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired("pdfinfo", 2.0)),
    )
    assert client.get(path2).status_code == 200
    cached = json.loads((pdf_meta_dir / f"{sha2}.json").read_text())
    assert cached["status"] == "retry"
    assert cached["retry_after"] > time.time()

    # 3. Probe OK + pdftoppm fails -> partial with page count, summary card, 404 thumb
    path3, sha3 = _upload("partial.pdf", b"%3")

    def run_partial(cmd, **kw):
        if cmd[0] == "pdfinfo":
            return subprocess.CompletedProcess(cmd, 0, stdout="Pages: 7\n", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="render error")

    monkeypatch.setattr(fhost.subprocess, "run", run_partial)
    resp3 = client.get(path3)
    assert resp3.status_code == 200
    parsed3 = _parse_video_html(resp3.get_data(as_text=True))
    assert "7 pages" in parsed3.meta["og:description"]
    assert parsed3.meta["twitter:card"] == "summary"
    assert "og:image" not in parsed3.meta
    assert client.get(f"/thumb/{path3}/poster.jpg").status_code == 404

    # 4. Size cap re-encode (> 450 KB -> re-encoded smaller -> ok)
    path4, sha4 = _upload("reencode.pdf", b"%4")
    calls4 = []

    def run_reencode(cmd, **kw):
        if cmd[0] == "pdfinfo":
            return subprocess.CompletedProcess(cmd, 0, stdout="Pages: 1\n", stderr="")
        calls4.append(cmd)
        out_jpg = Path(cmd[-1] + ".jpg")
        if len(calls4) == 1:
            out_jpg.write_bytes(_make_tiny_jpeg_bytes(1280, 960, pad_bytes=460_000))
        else:
            out_jpg.write_bytes(_make_tiny_jpeg_bytes(960, 720, pad_bytes=10_000))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(fhost.subprocess, "run", run_reencode)
    resp4 = client.get(path4)
    assert resp4.status_code == 200
    assert len(calls4) == 2
    assert "-cropbox" in calls4[0]
    parsed4 = _parse_video_html(resp4.get_data(as_text=True))
    assert "1 page" in parsed4.meta["og:description"]
    assert parsed4.meta["og:image:width"] == "960"
    assert parsed4.meta["og:image:height"] == "720"

    # 5. Hard size cap (>= 580 KB even after re-encode -> permanent partial, no retry_after)
    path5, sha5 = _upload("toobig.pdf", b"%5")

    def run_toobig(cmd, **kw):
        if cmd[0] == "pdfinfo":
            return subprocess.CompletedProcess(cmd, 0, stdout="Pages: 2\n", stderr="")
        Path(cmd[-1] + ".jpg").write_bytes(_make_tiny_jpeg_bytes(960, 720, pad_bytes=590_000))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(fhost.subprocess, "run", run_toobig)
    assert client.get(path5).status_code == 200
    cached5 = json.loads((pdf_meta_dir / f"{sha5}.json").read_text())
    assert cached5["status"] == "partial"
    assert cached5["has_thumb"] is False
    assert "retry_after" not in cached5

    # 6. Corrupt JSON cache is unlinked and recovered
    monkeypatch.setattr(fhost.subprocess, "run", run_reencode)
    (pdf_meta_dir / f"{sha4}.json").write_text("{corrupt", encoding="utf-8")
    calls4.clear()
    assert client.get(path4).status_code == 200
    assert len(calls4) == 2


def test_pdf_shared_slots_busy_and_security_routes(client, monkeypatch):
    import fcntl
    from cleanup import cleanup_expired

    fhost = sys.modules["fhost"]
    storage = Path(app.config["FHOST_STORAGE_PATH"])

    # XSS filename + valid upload
    rv = client.post(
        "/",
        buffered=True,
        content_type="multipart/form-data",
        data={"file": (BytesIO(MINIMAL_PDF + b"%sec"), "report.pdf")},
    )
    assert rv.status_code == 200
    path = get_uploaded_path(rv)
    link = path.split(".", 1)[0]
    rec = File.query.filter_by(link=link).first()
    sha = rec.sha256
    rec.original_name = 'report"><script>alert(1)</script>.pdf'
    db.session.commit()

    # Hold all shared extraction slots in .video-meta/.slots -> PDF gets busy (200 preview, 503 thumb)
    app.config["FHOST_VIDEO_EXTRACT_CONCURRENCY"] = 1
    slots_dir = storage / ".video-meta" / ".slots"
    slots_dir.mkdir(parents=True, exist_ok=True)
    lock_fh = open(slots_dir / "slot-0", "a+")
    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        resp = client.get(path)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html

        busy_thumb = client.get(f"/thumb/{path}/poster.jpg")
        assert busy_thumb.status_code == 503
        assert busy_thumb.headers["Retry-After"] == "5"
    finally:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        lock_fh.close()

    # X-Accel-Redirect on /thumb/ when cached
    pdf_meta_dir = storage / ".pdf-meta"
    pdf_meta_dir.mkdir(parents=True, exist_ok=True)
    (pdf_meta_dir / f"{sha}.jpg").write_bytes(_make_tiny_jpeg_bytes(400, 300))
    (pdf_meta_dir / f"{sha}.json").write_text(
        json.dumps({"v": 1, "status": "ok", "pages": 2, "thumb_width": 400, "thumb_height": 300, "has_thumb": True}),
        encoding="utf-8",
    )
    app.config["FHOST_USE_X_ACCEL_REDIRECT"] = True
    try:
        accel = client.get(f"/thumb/{path}/poster.jpg")
        assert accel.status_code == 200
        assert accel.headers["X-Accel-Redirect"].endswith(f"/.pdf-meta/{sha}.jpg")
    finally:
        app.config["FHOST_USE_X_ACCEL_REDIRECT"] = False

    # Legacy token 301 redirects for /raw/ and /thumb/
    rec = File.query.filter_by(link=link).first()
    rec.token = "legacypdf123"
    db.session.commit()
    raw_redir = client.get("/raw/legacypdf123.pdf")
    assert raw_redir.status_code == 301
    assert raw_redir.headers["Location"].endswith(f"/raw/{path}")
    thumb_redir = client.get("/thumb/legacypdf123.pdf/poster.jpg")
    assert thumb_redir.status_code == 301
    assert thumb_redir.headers["Location"].endswith(f"/thumb/{path}/poster.jpg")

    # Moderated PDF returns 451 on /, /raw/, and /thumb/
    rec = File.query.filter_by(link=link).first()
    rec.removed = True
    db.session.commit()
    assert client.get(path).status_code == 451
    assert client.get(f"/raw/{path}").status_code == 451
    assert client.get(f"/thumb/{path}/poster.jpg").status_code == 451

    # cleanup_expired respects temp_grace_seconds for .pdf-meta temp files
    fresh_tmp = pdf_meta_dir / "deadbeef.tmp-1-1.jpg"
    fresh_tmp.write_bytes(b"in-flight")
    cleanup_expired(str(storage), app.config["MAX_CONTENT_LENGTH"], temp_grace_seconds=900)
    assert fresh_tmp.is_file()
    cleanup_expired(str(storage), app.config["MAX_CONTENT_LENGTH"], temp_grace_seconds=0)
    assert not fresh_tmp.exists()
