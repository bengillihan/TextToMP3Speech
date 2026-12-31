import os
import logging
from urllib.parse import urlparse
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect
from flask_login import LoginManager
from sqlalchemy.orm import DeclarativeBase


def _env_flag(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name, default, minimum=None, maximum=None):
    value = os.environ.get(name)
    if value is None:
        return default

    try:
        parsed = int(value)
    except ValueError:
        logging.getLogger(__name__).warning(
            "Ignoring invalid integer for %s: %r",
            name,
            value,
        )
        return default

    if minimum is not None and parsed < minimum:
        return minimum
    if maximum is not None and parsed > maximum:
        return maximum
    return parsed


def _normalize_domain(value):
    if not value:
        return ""
    parsed = urlparse(value if "://" in value else f"https://{value}")
    return (parsed.netloc or parsed.path).strip("/")


# Configure logging
log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=getattr(logging, log_level, logging.INFO))
logger = logging.getLogger(__name__)

# Create database base class
class Base(DeclarativeBase):
    pass

# Initialize extensions
db = SQLAlchemy(model_class=Base)
login_manager = LoginManager()

# Create the app
app = Flask(__name__)
app.secret_key = os.environ.get("SESSION_SECRET")
app.config["OAUTH_REDIRECT_DOMAIN"] = _normalize_domain(
    os.environ.get("OAUTH_REDIRECT_DOMAIN")
    or os.environ.get("RAILWAY_PUBLIC_DOMAIN")
    or os.environ.get("REPLIT_DOMAIN")
)
app.config["DIAGNOSTICS_ENABLED"] = _env_flag("DIAGNOSTICS_ENABLED", False)
app.config["DIAGNOSTIC_ADMIN_EMAILS"] = {
    email.strip().lower()
    for email in os.environ.get("DIAGNOSTIC_ADMIN_EMAILS", "").split(",")
    if email.strip()
}
auto_create_default = not bool(os.environ.get("RAILWAY_ENVIRONMENT"))
app.config["AUTO_CREATE_TABLES"] = _env_flag("AUTO_CREATE_TABLES", auto_create_default)

# Configure the database
_db_url = os.environ.get("DATABASE_URL")
if _db_url:
    # SQLAlchemy 2.1 defaults bare postgresql:// to psycopg3; we ship psycopg2
    if _db_url.startswith("postgres://"):
        _db_url = "postgresql://" + _db_url[len("postgres://"):]
    if _db_url.startswith("postgresql://"):
        _db_url = "postgresql+psycopg2://" + _db_url[len("postgresql://"):]
if not _db_url:
    raise RuntimeError("DATABASE_URL is not set or is empty")
try:
    from sqlalchemy.engine import make_url as _make_url
    _make_url(_db_url)
except Exception:
    # Never log credentials: only report shape of the value
    _scheme = _db_url.split("://", 1)[0] if "://" in _db_url else "<no scheme>"
    raise RuntimeError(
        f"DATABASE_URL is not a valid URL (length={len(_db_url)}, scheme={_scheme!r}, "
        f"starts_with_${{={_db_url.startswith('${')}, has_whitespace={_db_url != _db_url.strip()}, "
        f"has_quotes={_db_url[:1] in '\'\"'})"
    ) from None
app.config["SQLALCHEMY_DATABASE_URI"] = _db_url
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_recycle": 300,
    "pool_pre_ping": True,
}
if (app.config["SQLALCHEMY_DATABASE_URI"] or "").startswith("postgres"):
    # Keep Postgres connections low; one worker rarely needs more than a few
    app.config["SQLALCHEMY_ENGINE_OPTIONS"].update(
        pool_size=_env_int("DB_POOL_SIZE", 3, minimum=1),
        max_overflow=_env_int("DB_MAX_OVERFLOW", 2, minimum=0),
    )
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Configure file storage
app.config["AUDIO_STORAGE_PATH"] = os.path.expanduser("~/persistent_audio_files")
os.makedirs(app.config["AUDIO_STORAGE_PATH"], exist_ok=True)
app.config["CONVERSION_RETENTION_DAYS"] = _env_int("CONVERSION_RETENTION_DAYS", 90, minimum=1)
app.config["STUCK_CONVERSION_MINUTES"] = _env_int("STUCK_CONVERSION_MINUTES", 15, minimum=1)
app.config["RECOVER_STUCK_CONVERSIONS_ON_STARTUP"] = _env_flag(
    "RECOVER_STUCK_CONVERSIONS_ON_STARTUP",
    True,
)

# Configure OpenAI
app.config["OPENAI_API_KEY"] = os.environ.get("OPENAI_API_KEY")
app.config["TTS_MAX_PARALLEL_CHUNKS"] = _env_int(
    "TTS_MAX_PARALLEL_CHUNKS",
    3,
    minimum=1,
    maximum=4,
)

# Michael: a voice made on the owner's Mac mini. Off unless all four are set;
# only offered to the e-mail addresses listed in MAC_VOICE_EMAILS.
app.config["MAC_VOICE_URL"] = (os.environ.get("MAC_VOICE_URL") or "").strip().rstrip("/") or None
app.config["MAC_VOICE_KEY"] = os.environ.get("MAC_VOICE_KEY") or None
app.config["MAC_VOICE_CF_ID"] = os.environ.get("MAC_VOICE_CF_ID") or None
app.config["MAC_VOICE_CF_SECRET"] = os.environ.get("MAC_VOICE_CF_SECRET") or None
app.config["MAC_VOICE_EMAILS"] = {
    email.strip().lower()
    for email in os.environ.get("MAC_VOICE_EMAILS", "").split(",")
    if email.strip()
}

# Podcast publishing (R2 + PodcastPal). Everything is opt-in and off by default.
app.config["PODCAST_PUBLISHING_ENABLED"] = _env_flag("PODCAST_PUBLISHING_ENABLED", False)
app.config["PODCAST_BATCH_ENABLED"] = _env_flag("PODCAST_BATCH_ENABLED", False)
app.config["PODCAST_PUBLISHER_EMAILS"] = {
    email.strip().lower()
    for email in os.environ.get("PODCAST_PUBLISHER_EMAILS", "").split(",")
    if email.strip()
}
app.config["PODCASTPAL_BASE_URL"] = os.environ.get("PODCASTPAL_BASE_URL", "").strip().rstrip("/")
app.config["PODCASTPAL_API_TOKEN"] = os.environ.get("PODCASTPAL_API_TOKEN", "").strip()
app.config["R2_ACCOUNT_ID"] = os.environ.get("R2_ACCOUNT_ID", "").strip()
app.config["R2_ENDPOINT_URL"] = os.environ.get("R2_ENDPOINT_URL", "").strip().rstrip("/")
app.config["R2_ACCESS_KEY_ID"] = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
app.config["R2_SECRET_ACCESS_KEY"] = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
app.config["R2_BUCKET"] = os.environ.get("R2_BUCKET", "").strip()
app.config["R2_MEDIA_BASE_URL"] = os.environ.get("R2_MEDIA_BASE_URL", "").strip().rstrip("/")
app.config["R2_KEY_PREFIX"] = os.environ.get("R2_KEY_PREFIX", "podcasts").strip().strip("/") or "podcasts"

# Initialize the extensions with the app
db.init_app(app)
login_manager.init_app(app)
login_manager.login_view = 'google_auth.login'

if app.config["OAUTH_REDIRECT_DOMAIN"]:
    logger.info(
        "Google OAuth redirect URI: https://%s/google_login/callback",
        app.config["OAUTH_REDIRECT_DOMAIN"],
    )
else:
    logger.info("Set OAUTH_REDIRECT_DOMAIN to force a stable Google OAuth callback domain.")

# Import models (must be imported after db initialization)
with app.app_context():
    # Import models and routes
    from models import User, Conversion, ConversionMetrics, APILog
    import routes
    import podcast_batch
    import audio_cleanup
    from google_auth import google_auth
    
    # Register blueprints
    app.register_blueprint(google_auth, url_prefix='/google_login')
    
    if app.config["AUTO_CREATE_TABLES"]:
        db.create_all()
        logger.info("Database tables created")
    else:
        logger.info("Skipping db.create_all because AUTO_CREATE_TABLES is disabled")

    from utils import ensure_database_schema

    try:
        schema_result = ensure_database_schema()
        if schema_result["changes"]:
            logger.info(
                "Applied database schema updates: %s",
                ", ".join(schema_result["changes"]),
            )
    except Exception:
        db.session.rollback()
        logger.exception("Unable to ensure database schema")

    if app.config["RECOVER_STUCK_CONVERSIONS_ON_STARTUP"]:
        from utils import requeue_stale_processing_conversions

        try:
            if inspect(db.engine).has_table("conversion"):
                result = requeue_stale_processing_conversions(
                    stale_after_minutes=app.config["STUCK_CONVERSION_MINUTES"]
                )
                if result["conversions"]:
                    logger.info(
                        "Requeued %s stale processing conversions on startup",
                        result["conversions"],
                    )
            else:
                logger.info("Skipping stuck conversion recovery because tables do not exist")
        except Exception:
            db.session.rollback()
            logger.exception("Unable to requeue stale processing conversions on startup")
