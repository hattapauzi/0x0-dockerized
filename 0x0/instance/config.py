import math
import os

_db_uri = os.getenv("DATABASE_URI")
if _db_uri and _db_uri.startswith("postgresql://"):
    try:
        import psycopg
    except ImportError:
        try:
            import psycopg2
            _db_uri = _db_uri.replace("postgresql://", "postgresql+psycopg2://", 1)
        except ImportError:
            pass

SQLALCHEMY_DATABASE_URI = _db_uri

if os.getenv("MAX_SIZE"):
    MAX_CONTENT_LENGTH = int(os.getenv("MAX_SIZE")) * 1024 * 1024

FHOST_LINK_SECRET = os.getenv("FHOST_LINK_SECRET")


def _env_str(name):
    val = os.getenv(name)
    if val is None:
        return None
    stripped = val.strip()
    return stripped or None


def _env_int(name, min_value=None):
    raw = _env_str(name)
    if raw is None:
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    if min_value is not None and val < min_value:
        return None
    return val


def _env_float(name, min_exclusive=None):
    raw = _env_str(name)
    if raw is None:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    if min_exclusive is not None and val <= min_exclusive:
        return None
    return val


_site_name = _env_str("FHOST_SITE_NAME")
if _site_name is not None:
    FHOST_SITE_NAME = _site_name

_embed_color = _env_str("FHOST_EMBED_COLOR")
if _embed_color is not None:
    FHOST_EMBED_COLOR = _embed_color

_video_concurrency = _env_int("FHOST_VIDEO_EXTRACT_CONCURRENCY", min_value=1)
if _video_concurrency is not None:
    FHOST_VIDEO_EXTRACT_CONCURRENCY = _video_concurrency

_video_budget = _env_float("FHOST_VIDEO_EXTRACT_BUDGET", min_exclusive=0.0)
if _video_budget is not None:
    FHOST_VIDEO_EXTRACT_BUDGET = _video_budget

_video_max_memory_mb = _env_int("FHOST_VIDEO_MAX_MEMORY_MB", min_value=0)
if _video_max_memory_mb is not None:
    FHOST_VIDEO_MAX_MEMORY_MB = _video_max_memory_mb

_video_retry_cooldown = _env_int("FHOST_VIDEO_RETRY_COOLDOWN", min_value=0)
if _video_retry_cooldown is not None:
    FHOST_VIDEO_RETRY_COOLDOWN = _video_retry_cooldown

# Force HTTPS for generated URLs
PREFERRED_URL_SCHEME = "https"

# WSGI middleware to override request scheme for url_for
class ForceSchemeMiddleware:
    def __init__(self, app, scheme='https'):
        self.app = app
        self.scheme = scheme

    def __call__(self, environ, start_response):
        environ['wsgi.url_scheme'] = self.scheme
        return self.app(environ, start_response)
