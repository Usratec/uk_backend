"""Settings shared by every environment.

Environment modules (local, test, production) star-import this module and then define what must
differ per environment: ``SECRET_KEY``, ``DATABASES`` and any security hardening. Nothing here reads
a ``.env`` file; ``manage.py`` loads one for local convenience, deployed environments inject real
environment variables.
"""

from datetime import timedelta
from pathlib import Path

import environ
from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parents[2]

env = environ.Env()


def with_trailing_slash(url: str) -> str:
    """Normalise a base URL so call sites can append a path directly (``f"{base}auth/..."``)."""
    return url.rstrip("/") + "/"


def database(url: str) -> dict:
    """Build the default database config from a ``postgres://`` URL."""
    config = env.db_url_config(url)
    config["CONN_MAX_AGE"] = env.int("DB_CONN_MAX_AGE", default=60)
    config["CONN_HEALTH_CHECKS"] = True
    return config


# --- Core ----------------------------------------------------------------------------------------

DEBUG = False
ENVIRONMENT = env.str("ENVIRONMENT", default="local")

ALLOWED_HOSTS: list[str] = env.list("ALLOWED_HOSTS", default=[])

TRUSTED_PROXY_COUNT = env.int("TRUSTED_PROXY_COUNT", default=0)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "%(asctime)s %(levelname)s %(name)s [pid=%(process)d tid=%(thread)d] %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
        "django.server": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

INSTALLED_APPS = [
    # Before django.contrib.admin, because it replaces the admin's templates.
    "jazzmin",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sitemaps",
    # Third party
    "corsheaders",
    "constance",
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    # Ships the Swagger UI and ReDoc bundles as static files, so the docs pages do not pull
    # unpinned scripts from a CDN into our own origin.
    "drf_spectacular_sidecar",
    "django_ckeditor_5",
    "anymail",
    # Local
    "apps.core",
    "apps.accounts",
    "apps.catalog",
    "apps.billing",
    "apps.entitlements",
    "apps.staff",
    "apps.crm",
    "apps.learning",
    "apps.content",
    "apps.legal",
    "apps.landing",
    "apps.blog",
    "apps.analytics",
    "apps.notifications",
]

AUTH_USER_MODEL = "accounts.User"

MIDDLEWARE = [
    # Outermost, so the policy also reaches the responses that are returned before the rest of the
    # stack runs: SecurityMiddleware's HTTPS redirect and the health probe's short circuit.
    "apps.core.middleware.ContentSecurityPolicyMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "apps.core.middleware.HealthCheckMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # Reads Accept-Language for the learning endpoints. Innermost, so it is in force for the view
    # and unset again before anything outside it runs; see apps/learning/middleware.py.
    "apps.learning.middleware.ContentLanguageMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# --- Internationalisation ------------------------------------------------------------------------

LANGUAGE_CODE = "en-gb"
TIME_ZONE = "Europe/London"
USE_I18N = True
USE_TZ = True

# --- REST API ------------------------------------------------------------------------------------

REST_FRAMEWORK = {
    # Clients authenticate with `Authorization: Bearer <access token>`.
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework_simplejwt.authentication.JWTAuthentication"],
    # Endpoints require a logged-in user unless they set permission_classes = [AllowAny].
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    # Swagger shows a padlock only where a token is really needed; see apps/core/schema.py.
    "DEFAULT_SCHEMA_CLASS": "apps.core.schema.SecurityAwareAutoSchema",
    "EXCEPTION_HANDLER": "apps.core.errors.exception_handler",
    "NUM_PROXIES": TRUSTED_PROXY_COUNT,
    # Views pick a scope by name, e.g. throttle_scope / a throttle class with scope = "auth_anon".
    "DEFAULT_THROTTLE_RATES": {
        "auth_anon": "10/minute",
        "auth_user": "30/minute",
        "password_reset": "5/hour",
        "email_resend": "5/hour",
        "profile_photo": "20/hour",
        "checkout": "30/hour",
        "payment_intent": "60/hour",
        "promo_code": "60/hour",
        "order_status": "60/hour",
        "ebook_sample_request": "10/hour",
        "trial_start": "20/hour",
        "trial_email": "10/hour",
        "contact_anon": "5/hour",
        "contact_user": "10/hour",
        "app_version": "120/minute",
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=5),
    # The lifetime for "remember me" logins. Without it, login issues a 24-hour token instead.
    "REFRESH_TOKEN_LIFETIME": timedelta(days=30),
    # Refreshing returns a new refresh token and blacklists the old one, so a stolen
    # refresh token stops working as soon as the real user refreshes.
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
}

REFRESH_REPLAY_GRACE_SECONDS = env.int("REFRESH_REPLAY_GRACE_SECONDS", default=15)

SPECTACULAR_SETTINGS = {
    "TITLE": "1Theory UK API",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    # Both exams and question media have a field called `kind`, but they use different values.
    # Using the exam's own type to name its components keeps the names consistent and predictable.
    "ENUM_NAME_OVERRIDES": {
        "ExamKindEnum": "apps.learning.models.ExamKind.choices",
        "QuestionTypeEnum": "apps.learning.models.QuestionType.choices",
        "OrderStatusEnum": "apps.billing.models.OrderStatus.choices",
        "VideoProcessingStatusEnum": "apps.learning.models.VideoProcessingStatus.choices",
        "TrialStatusEnum": "apps.entitlements.models.TRIAL_STATUS_CHOICES",
    },
    # Serve the UI bundles from our own static files instead of jsDelivr's `@latest`, which would
    # run whatever those packages happened to publish inside our origin.
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
}

# --- Cache ---------------------------------------------------------------------------------------
# Used for API throttling and login lockouts, so the counters must be shared by all web processes.

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": env.str("REDIS_URL", default="redis://localhost:6379/0"),
    }
}

# --- Email ---------------------------------------------------------------------------------------

DEFAULT_FROM_EMAIL = env.str("DEFAULT_FROM_EMAIL", default="1Theory <info@1theory.co.uk>")

# Django passes this straight to smtplib, and without it a socket can wait indefinitely. Sending
# happens in a worker now, but a worker stuck forever on one message stops sending every other
# one, so the wait is bounded wherever it happens.
EMAIL_TIMEOUT = env.int("EMAIL_TIMEOUT", default=10)

SUPPORT_EMAIL = env.str("SUPPORT_EMAIL", default="support@1theory.co.uk")

# --- Background work -----------------------------------------------------------------------------
# Local Redis uses a separate database for Celery. Deployed environments can use a dedicated broker.
CELERY_BROKER_URL = env.str("CELERY_BROKER_URL", default="redis://localhost:6379/1")
if CELERY_BROKER_URL.startswith("amqps://"):
    # Kombu fills in the current broker hostname for TLS verification.
    CELERY_BROKER_USE_SSL = {"server_hostname": None}
    CELERY_TASK_DEFAULT_QUEUE_TYPE = "quorum"
    CELERY_TASK_CREATE_MISSING_QUEUE_TYPE = "quorum"
CELERY_TASK_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TIMEZONE = TIME_ZONE
# Only acknowledge a task once it finishes, so work is retried if a worker is killed mid-task.
# Safe because the tasks here can be repeated without doing anything twice.
CELERY_TASK_ACKS_LATE = True

CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = env.int("CELERY_WORKER_PREFETCH_MULTIPLIER", default=1)
CELERY_WORKER_HIJACK_ROOT_LOGGER = False

VIDEO_TASK_QUEUE = env.str("VIDEO_TASK_QUEUE", default="video")
CELERY_TASK_DEFAULT_QUEUE = env.str("CELERY_TASK_DEFAULT_QUEUE", default="celery")
CELERY_TASK_ROUTES = {"apps.learning.tasks.transcode_video": {"queue": VIDEO_TASK_QUEUE}}

CELERY_BEAT_SCHEDULE = {
    "deliver-mobile-push": {
        "task": "apps.notifications.tasks.deliver_pending_push",
        "schedule": crontab(minute="*"),
    },
    "send-expiry-reminders": {
        "task": "apps.entitlements.tasks.send_expiry_reminders",
        "schedule": crontab(hour="9", minute="0"),
    },
    "expire-accounts": {
        "task": "apps.entitlements.tasks.expire_accounts",
        "schedule": crontab(hour="0", minute="30"),
    },
    # Often, because what it catches is somebody who has paid and been given nothing. It is one
    # indexed query when there is nothing to do.
    "fulfil-unfulfilled-orders": {
        "task": "apps.billing.tasks.fulfil_unfulfilled_orders",
        "schedule": crontab(minute="*/10"),
    },
    "send-pending-confirmation-emails": {
        "task": "apps.billing.tasks.send_pending_confirmation_emails",
        "schedule": crontab(minute="35"),
    },
    "send-pending-ga4-purchases": {
        "task": "apps.billing.tasks.send_pending_ga4_purchases",
        "schedule": crontab(minute="50"),
    },
    "notify-pending-access-grants": {
        "task": "apps.crm.tasks.notify_pending_access_grants",
        "schedule": crontab(minute="15"),
    },
    "notify-expired-packages": {
        "task": "apps.notifications.tasks.notify_expired_packages",
        "schedule": crontab(hour="9", minute="30"),
    },
    # Daily is enough: these orders are kept for days, and the query is empty when there is
    # nothing old enough to remove.
    "delete-unfinished-orders": {
        "task": "apps.billing.tasks.delete_unfinished_orders",
        "schedule": crontab(hour="1", minute="0"),
    },
    "sweep-embedded-payments": {
        "task": "apps.billing.tasks.sweep_embedded_payments",
        "schedule": crontab(minute="*/5"),
    },
    "publish-scheduled-blog-posts": {
        "task": "apps.blog.tasks.publish_scheduled_posts",
        "schedule": crontab(minute="*/5"),
    },
    "deliver-pending-contact-messages": {
        "task": "apps.content.tasks.deliver_pending_contact_messages",
        "schedule": crontab(minute="*/5"),
    },
    "sweep-abandoned-video-uploads": {
        "task": "apps.learning.tasks.sweep_abandoned_uploads",
        "schedule": crontab(minute="*/15"),
    },
}

# --- Payments ------------------------------------------------------------------------------------
# The webhook secret is what proves a webhook came from Stripe; without it no payment is accepted.

STRIPE_SECRET_KEY = env.str("STRIPE_SECRET_KEY", default="")
STRIPE_WEBHOOK_SECRET = env.str("STRIPE_WEBHOOK_SECRET", default="")

# Versioned legal wording supplied by the business. An empty registry disables new purchases.
PURCHASE_CONSENT_VERSIONS = env.json("PURCHASE_CONSENT_VERSIONS", default={})

GA4_MEASUREMENT_ID = env.str("GA4_MEASUREMENT_ID", default="")
GA4_API_SECRET = env.str("GA4_API_SECRET", default="")

# --- Browser Web Push ----------------------------------------------------------------------------
# Empty keys disable push until each deployment has its own stable VAPID pair.
WEB_PUSH_VAPID_PUBLIC_KEY = env.str("WEB_PUSH_VAPID_PUBLIC_KEY", default="")
WEB_PUSH_VAPID_PRIVATE_KEY = env.str("WEB_PUSH_VAPID_PRIVATE_KEY", default="")
WEB_PUSH_VAPID_SUBJECT = env.str("WEB_PUSH_VAPID_SUBJECT", default="mailto:info@1theory.co.uk")

# --- Google sign-in ------------------------------------------------------------------------------
# Every OAuth client id the frontends use (web, and a mobile app later). A Google ID token is only
# accepted if it was issued for one of these, so tokens for other apps cannot be replayed here.

GOOGLE_CLIENT_IDS: list[str] = env.list("GOOGLE_CLIENT_IDS", default=[])

# Apple identifiers must belong to the company's registered apps / Services IDs.
APPLE_CLIENT_IDS: list[str] = env.list("APPLE_CLIENT_IDS", default=[])
APPLE_TEAM_ID = env.str("APPLE_TEAM_ID", default="")
APPLE_KEY_ID = env.str("APPLE_KEY_ID", default="")
APPLE_PRIVATE_KEY = env.str("APPLE_PRIVATE_KEY", default="").replace("\\n", "\n")

# Enable deletion only after the documented payment-data retention policy is approved.
ACCOUNT_DELETION_ENABLED = env.bool("ACCOUNT_DELETION_ENABLED", default=False)

# Firebase uses Application Default Credentials, supplied through the environment / secret mount.
FIREBASE_PROJECT_ID = env.str("FIREBASE_PROJECT_ID", default="")
FIREBASE_PUSH_ENABLED = env.bool("FIREBASE_PUSH_ENABLED", default=False)

# --- Static files --------------------------------------------------------------------------------

STATIC_URL = "/api/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

STORAGES: dict[str, dict] = {
    "default": {"BACKEND": "apps.core.storage.SafeFileSystemStorage"},
    # WhiteNoise serves static files from the app itself and stores a gzipped copy of each file
    # next to it during `collectstatic`. The same backend is used in every environment, so the
    # files collected when the Docker image is built are exactly what a deployed container serves.
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

# --- Uploaded files ------------------------------------------------------------------------------
#
# Videos, documents and images staff upload go to an S3-compatible bucket rather than the disk,
# because the container's filesystem does not survive a deploy. The settings are the generic S3
# ones, so the same code runs against Cloudflare R2 and against AWS S3:
#
#   R2      S3_ENDPOINT_URL=https://<account>.r2.cloudflarestorage.com, S3_REGION=auto, and a
#           pair of R2 API keys. R2 has no regions, hence `auto`.
#   AWS S3  leave S3_ENDPOINT_URL empty so boto3 derives it, set S3_REGION to the real region
#           (eu-west-2), and leave the keys empty when the ECS task role grants the access.
#
# Without a bucket configured, uploads fall back to the local filesystem. That keeps the test
# suite and a fresh checkout working with no credentials and no network.

S3_BUCKET_NAME = env.str("S3_BUCKET_NAME", default="")
S3_ENDPOINT_URL = env.str("S3_ENDPOINT_URL", default="")
S3_ACCESS_KEY_ID = env.str("S3_ACCESS_KEY_ID", default="")
S3_SECRET_ACCESS_KEY = env.str("S3_SECRET_ACCESS_KEY", default="")
S3_REGION = env.str("S3_REGION", default="auto")
S3_URL_EXPIRY_SECONDS = env.int("S3_URL_EXPIRY_SECONDS", default=3600)
MEDIA_URL = "/api/media/"
MEDIA_ROOT = BASE_DIR / "media"


S3_USES_AWS_ROLE = any(
    env.str(name, default="")
    for name in (
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
    )
)
S3_HAS_STATIC_KEYS = bool(S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY)

# A bucket plus some way of signing for it. Reading the credentials without a default used to
# raise while settings were being imported, which stops Django starting rather than stopping
# uploads: a half-configured bucket took the whole site down, including signing in and paying,
# neither of which needs one. Uploads are worth less than the site being up, so a missing
# credential falls back to the disk and says so loudly in the logs.
S3_CONFIGURED = bool(S3_BUCKET_NAME) and (S3_HAS_STATIC_KEYS or S3_USES_AWS_ROLE)

if S3_BUCKET_NAME and not S3_CONFIGURED:
    import warnings

    warnings.warn(
        "S3_BUCKET_NAME is set but nothing can sign for it — set S3_ACCESS_KEY_ID and "
        "S3_SECRET_ACCESS_KEY, or run the container with an AWS task role — so uploads are being "
        "stored on the local disk and will be lost on the next deploy.",
        stacklevel=1,
    )

# Signing against AWS needs the bucket's real region: a presigned URL signed for the wrong one is
# rejected, and `auto` is an R2 convention that means nothing to AWS.
if S3_CONFIGURED and not S3_ENDPOINT_URL and S3_REGION in ("", "auto"):
    import warnings

    warnings.warn(
        "S3_ENDPOINT_URL is empty, so the bucket is treated as AWS S3, but S3_REGION is "
        f"{S3_REGION or 'empty'}. Set it to the bucket's region (for example eu-west-2) or every "
        "signature will be rejected.",
        stacklevel=1,
    )

if S3_CONFIGURED:
    _s3_options: dict = {
        "bucket_name": S3_BUCKET_NAME,
        "region_name": S3_REGION,
        # Every URL is signed and short-lived, so the bucket stays private and a link that
        # leaks stops working. The backend checks entitlements before it signs one.
        "querystring_auth": True,
        "querystring_expire": S3_URL_EXPIRY_SECONDS,
        # Refuse to overwrite: two files of the same name are two files.
        "file_overwrite": False,
        # R2 does not support these, and sending them fails the upload.
        "object_parameters": {},
    }
    if S3_ENDPOINT_URL:
        _s3_options["endpoint_url"] = S3_ENDPOINT_URL
    if S3_HAS_STATIC_KEYS:
        _s3_options["access_key"] = S3_ACCESS_KEY_ID
        _s3_options["secret_key"] = S3_SECRET_ACCESS_KEY
    if S3_ENDPOINT_URL:
        # Uploads are never world-readable, whatever the bucket's own default is. Only sent to an
        # S3-compatible endpoint: AWS buckets with ACLs disabled refuse the header outright.
        _s3_options["default_acl"] = "private"

    STORAGES["default"] = {"BACKEND": "apps.core.storage.SafeS3Storage", "OPTIONS": _s3_options}


# Direct video uploads may use their own private bucket without moving existing media.
# A dedicated bucket always uses the AWS task role, never legacy R2/S3 static keys.
VIDEO_S3_BUCKET_NAME = env.str("VIDEO_S3_BUCKET_NAME", default="")
VIDEO_S3_REGION = env.str("VIDEO_S3_REGION", default=S3_REGION)

VIDEO_UPLOAD_PREFIX = env.str("VIDEO_UPLOAD_PREFIX", default="learning/video-source")
VIDEO_HLS_PREFIX = env.str("VIDEO_HLS_PREFIX", default="learning/video-hls")

VIDEO_MAX_UPLOAD_BYTES = env.int("VIDEO_MAX_UPLOAD_BYTES", default=2 * 1024**3)
VIDEO_MAX_DURATION_SECONDS = env.int("VIDEO_MAX_DURATION_SECONDS", default=3 * 60 * 60)

VIDEO_UPLOAD_URL_EXPIRY_SECONDS = env.int("VIDEO_UPLOAD_URL_EXPIRY_SECONDS", default=900)
VIDEO_UPLOAD_SESSION_TTL_SECONDS = env.int("VIDEO_UPLOAD_SESSION_TTL_SECONDS", default=24 * 60 * 60)

VIDEO_MULTIPART_THRESHOLD_BYTES = env.int("VIDEO_MULTIPART_THRESHOLD_BYTES", default=100 * 1024**2)
VIDEO_MULTIPART_PART_BYTES = env.int("VIDEO_MULTIPART_PART_BYTES", default=16 * 1024**2)

VIDEO_TRANSCODING_ENABLED = env.bool("VIDEO_TRANSCODING_ENABLED", default=True)
FFMPEG_PATH = env.str("FFMPEG_PATH", default="ffmpeg")
FFPROBE_PATH = env.str("FFPROBE_PATH", default="ffprobe")
VIDEO_FFMPEG_PRESET = env.str("VIDEO_FFMPEG_PRESET", default="veryfast")

VIDEO_FFMPEG_THREADS = env.int("VIDEO_FFMPEG_THREADS", default=0)
VIDEO_HLS_SEGMENT_SECONDS = env.int("VIDEO_HLS_SEGMENT_SECONDS", default=4)
VIDEO_PROBE_TIMEOUT_SECONDS = env.int("VIDEO_PROBE_TIMEOUT_SECONDS", default=120)
VIDEO_TRANSCODE_TIMEOUT_SECONDS = env.int("VIDEO_TRANSCODE_TIMEOUT_SECONDS", default=3 * 60 * 60)
VIDEO_PROCESSING_MAX_ATTEMPTS = env.int("VIDEO_PROCESSING_MAX_ATTEMPTS", default=3)

VIDEO_MIN_FRAME_RATE = env.float("VIDEO_MIN_FRAME_RATE", default=10.0)
VIDEO_MAX_FRAME_RATE = env.float("VIDEO_MAX_FRAME_RATE", default=60.0)

VIDEO_HLS_ENCRYPTION_ENABLED = env.bool("VIDEO_HLS_ENCRYPTION_ENABLED", default=True)

VIDEO_WORKSPACE_DIR = env.str("VIDEO_WORKSPACE_DIR", default="")
VIDEO_WORKSPACE_HEADROOM_FACTOR = env.float("VIDEO_WORKSPACE_HEADROOM_FACTOR", default=3.5)

VIDEO_HEARTBEAT_SECONDS = env.int("VIDEO_HEARTBEAT_SECONDS", default=60)
VIDEO_HEARTBEAT_GRACE_SECONDS = env.int("VIDEO_HEARTBEAT_GRACE_SECONDS", default=5 * 60)

VIDEO_STALE_PROCESSING_SECONDS = env.int(
    "VIDEO_STALE_PROCESSING_SECONDS", default=VIDEO_TRANSCODE_TIMEOUT_SECONDS + 30 * 60
)


CELERY_BROKER_TRANSPORT_OPTIONS = {
    "visibility_timeout": env.int(
        "CELERY_VISIBILITY_TIMEOUT_SECONDS", default=VIDEO_TRANSCODE_TIMEOUT_SECONDS + 60 * 60
    )
}
if CELERY_BROKER_URL.startswith("amqps://"):
    CELERY_BROKER_TRANSPORT_OPTIONS["confirm_publish"] = True


if VIDEO_MULTIPART_PART_BYTES < 5 * 1024**2:
    import warnings

    warnings.warn(
        "VIDEO_MULTIPART_PART_BYTES is below the 5 MiB minimum S3 accepts for a part, so "
        "multipart uploads of more than one part will be refused by the bucket.",
        stacklevel=1,
    )

CLOUDFRONT_DOMAIN = env.str("CLOUDFRONT_DOMAIN", default="")
CLOUDFRONT_KEY_PAIR_ID = env.str("CLOUDFRONT_KEY_PAIR_ID", default="")
CLOUDFRONT_PRIVATE_KEY = env.str("CLOUDFRONT_PRIVATE_KEY", default="")

CLOUDFRONT_SIGNED_TTL_SECONDS = env.int("CLOUDFRONT_SIGNED_TTL_SECONDS", default=4 * 60 * 60)

VIDEO_ALLOW_UNSIGNED_PLAYBACK = env.bool("VIDEO_ALLOW_UNSIGNED_PLAYBACK", default=False)

# --- URLs ----------------------------------------------------------------------------------------

# Path the Django admin is mounted on, without a leading slash.
ADMIN_URL = with_trailing_slash(env.str("ADMIN_URL", default="api/admin/"))
LOGIN_REDIRECT_URL = f"/{ADMIN_URL}"

# Storefront/cabinet frontend. Used to build links in emails and Stripe redirect URLs.
FRONTEND_BASE_URL = with_trailing_slash(env.str("FRONTEND_BASE_URL", default="http://localhost:3000/"))
BACKEND_BASE_URL = with_trailing_slash(env.str("BACKEND_BASE_URL", default="http://localhost:8000/"))

# --- Security ------------------------------------------------------------------------------------

MOBILE_APP_ORIGINS = ["capacitor://localhost", "https://localhost"]

CORS_ALLOWED_ORIGINS: list[str] = [*env.list("CORS_ALLOWED_ORIGINS", default=[]), *MOBILE_APP_ORIGINS]
CORS_URLS_REGEX = r"^/api/.*$"
CORS_ALLOW_METHODS = ["GET", "POST", "PATCH", "DELETE", "OPTIONS"]
CORS_ALLOW_HEADERS = ["authorization", "content-type", "x-guest-token"]
CORS_EXPOSE_HEADERS = ["Retry-After"]
# Video playback no longer needs this: it is authorized by the URLs themselves, and the endpoint
# sets no cookie at all. Left on only because a browser rejects the whole response when a request
# asks for credentials and the answer does not allow them, and the storefront has not been
# confirmed to have stopped asking. Safe meanwhile because the origins are an explicit list and
# never `*`, and the admin session cookie is SameSite=Lax, so it is still not sent cross-site.
# The bucket needs its own CORS rule exposing ETag, because the part uploads do not come here.
CORS_ALLOW_CREDENTIALS = True
CSRF_TRUSTED_ORIGINS: list[str] = env.list("CSRF_TRUSTED_ORIGINS", default=[])

X_FRAME_OPTIONS = "DENY"
SESSION_COOKIE_HTTPONLY = True

# --- Rich text -----------------------------------------------------------------------------------
# The toolbar staff get when writing lessons and e-book chapters. Deliberately short: every button
# here is something the student page must be able to render, and whatever the editor produces is
# cleaned on save against the list in apps/learning/html.py.

# Only staff may reach the editor's upload endpoint.
CKEDITOR_5_FILE_UPLOAD_PERMISSION = "staff"
CK_EDITOR_5_UPLOAD_FILE_VIEW_NAME = "learning-media-upload"
CKEDITOR_5_UPLOAD_FILE_TYPES = ["jpg", "jpeg", "png", "webp", "gif"]

CKEDITOR_5_CONFIGS = {
    "default": {
        "toolbar": [
            "heading",
            "|",
            "bold",
            "italic",
            "link",
            "bulletedList",
            "numberedList",
            "|",
            "blockQuote",
            "insertTable",
            "insertImage",
            "|",
            "undo",
            "redo",
        ],
        # The page supplies the h1, so content starts at h2.
        "heading": {
            "options": [
                {"model": "paragraph", "title": "Paragraph", "class": "ck-heading_paragraph"},
                {"model": "heading2", "view": "h2", "title": "Heading", "class": "ck-heading_heading2"},
                {"model": "heading3", "view": "h3", "title": "Subheading", "class": "ck-heading_heading3"},
            ]
        },
        "table": {"contentToolbar": ["tableColumn", "tableRow", "mergeTableCells"]},
        "removePlugins": ["ImageToolbar", "ImageResize"],
        "language": "en-gb",
    },
    "blog": {
        "toolbar": [
            "heading",
            "|",
            "bold",
            "italic",
            "link",
            "bulletedList",
            "numberedList",
            "|",
            "blockQuote",
            "insertTable",
            "insertImage",
            "|",
            "sourceEditing",
            "|",
            "undo",
            "redo",
        ],
        "heading": {
            "options": [
                {"model": "paragraph", "title": "Paragraph", "class": "ck-heading_paragraph"},
                {"model": "heading2", "view": "h2", "title": "Heading 2", "class": "ck-heading_heading2"},
                {"model": "heading3", "view": "h3", "title": "Heading 3", "class": "ck-heading_heading3"},
                {"model": "heading4", "view": "h4", "title": "Heading 4", "class": "ck-heading_heading4"},
                {"model": "heading5", "view": "h5", "title": "Heading 5", "class": "ck-heading_heading5"},
                {"model": "heading6", "view": "h6", "title": "Heading 6", "class": "ck-heading_heading6"},
            ]
        },
        "table": {"contentToolbar": ["tableColumn", "tableRow", "mergeTableCells"]},
        "removePlugins": ["ImageToolbar", "ImageResize"],
        "language": "en-gb",
    },
}

# --- Back office ---------------------------------------------------------------------------------
# Jazzmin themes the Django admin. Everything here is presentation: what a staff member may see or
# do is decided by permissions in apps/staff, never by this configuration.

JAZZMIN_SETTINGS = {
    "site_title": "CRM Administration",
    "site_header": "CRM Administration",
    "site_brand": "CRM Administration",
    "site_logo": "back_office/img/logo.svg",
    "site_logo_classes": "adm-brand-logo",
    "login_logo": "back_office/img/logo.svg",
    "site_icon": "back_office/img/logo.svg",
    "welcome_sign": "Sign in to CRM Administration",
    "custom_css": "back_office/css/theme.css",
    "custom_js": "back_office/js/shell.js",
    "show_ui_builder": False,
    "show_sidebar": True,
    "navigation_expanded": True,
    "topmenu_links": [],
    "usermenu_links": [],
    # Customers first: it is what support staff open all day.
    "order_with_respect_to": [
        "analytics",
        "crm",
        "support",
        "learning",
        "catalog",
        "content",
        "landing",
        "blog",
        "billing",
        "entitlements",
        "accounts",
        "auth",
        "constance",
    ],
    "icons": {
        "analytics": "fas fa-chart-column",
        "analytics.Dashboard": "fas fa-chart-column",
        "crm": "fas fa-address-book",
        "crm.Candidate": "fas fa-user-graduate",
        "accounts": "fas fa-users",
        "accounts.User": "fas fa-user",
        "accounts.SecurityToken": "fas fa-key",
        "accounts.GuestSession": "fas fa-user-clock",
        "catalog": "fas fa-box",
        "catalog.Package": "fas fa-box",
        "billing": "fas fa-credit-card",
        "billing.Order": "fas fa-receipt",
        "billing.PromoCode": "fas fa-tags",
        "billing.StripeEvent": "fas fa-exchange-alt",
        "entitlements": "fas fa-id-card",
        "entitlements.Subscription": "fas fa-id-card",
        "entitlements.Trial": "fas fa-hourglass-half",
        # Every Learning model is listed. Anything missing falls through to a plain dot, which
        # tells staff nothing and makes a sidebar of a dozen entries hard to scan.
        "learning": "fas fa-graduation-cap",
        "learning.Chapter": "fas fa-bookmark",
        "learning.Subchapter": "fas fa-book-open",
        "learning.LearningContent": "fas fa-file-lines",
        "learning.Sign": "fas fa-sign",
        "learning.Question": "fas fa-circle-question",
        "learning.PracticeExam": "fas fa-list-check",
        "learning.MediaAsset": "fas fa-photo-film",
        "learning.HazardClip": "fas fa-video",
        "learning.Ebook": "fas fa-book",
        "learning.EbookSection": "fas fa-file-lines",
        "learning.EbookSampleRequest": "fas fa-envelope-open-text",
        "learning.QuestionOption": "fas fa-list-ul",
        "learning.QuestionOptionTranslation": "fas fa-language",
        # What students have done, as opposed to what staff have written.
        "learning.HazardAttempt": "fas fa-triangle-exclamation",
        "learning.QuestionAttempt": "fas fa-pen-to-square",
        "learning.MockAttempt": "fas fa-clipboard-check",
        "learning.LessonProgress": "fas fa-chart-line",
        "learning.VideoProgress": "fas fa-circle-play",
        "learning.SavedQuestion": "fas fa-bookmark",
        "learning.EbookSectionProgress": "fas fa-bookmark",
        # The copy on the public pages, as opposed to the material students work through.
        "content": "fas fa-pen-nib",
        "content.SitePage": "fas fa-file-lines",
        "content.FAQ": "fas fa-circle-question",
        "content.Testimonial": "fas fa-quote-right",
        "content.ContactSubmission": "fas fa-envelope-open-text",
        "blog": "fas fa-newspaper",
        "blog.BlogPost": "fas fa-file-lines",
        "blog.BlogCategory": "fas fa-folder-open",
        "blog.BlogImage": "fas fa-image",
        "blog.BlogPostRedirect": "fas fa-arrow-right-arrow-left",
        "landing": "fas fa-bullhorn",
        "landing.LandingText": "fas fa-font",
        "landing.LandingMedia": "fas fa-images",
        "core.AuditEvent": "fas fa-clipboard-list",
        "core.AppVersion": "fas fa-mobile-screen",
        "constance": "fas fa-sliders",
        "constance.Config": "fas fa-sliders",
        "auth": "fas fa-users-cog",
        "auth.Group": "fas fa-users-cog",
    },
    "default_icon_parents": "fas fa-chevron-circle-right",
    "default_icon_children": "fas fa-circle",
    # Related records open as full pages rather than modals, so their own permissions apply.
    "related_modal_active": False,
    "changeform_format": "single",
}

JAZZMIN_UI_TWEAKS = {
    "navbar": "navbar-dark",
    "no_navbar_border": True,
    "navbar_fixed": True,
    "sidebar": "sidebar-dark-primary",
    "sidebar_fixed": True,
    "sidebar_nav_flat_style": True,
    "sidebar_nav_child_indent": True,
    "accent": "accent-primary",
    "theme": "default",
    "default_theme_mode": "light",
    "actions_sticky_top": True,
    "button_classes": {
        "primary": "btn-primary",
        "secondary": "btn-secondary",
        "info": "btn-secondary",
        "warning": "btn-warning",
        "danger": "btn-danger",
        "success": "btn-primary",
    },
}

# --- Runtime configuration (editable by superusers in admin) -------------------------------------

CONSTANCE_BACKEND = "constance.backends.database.DatabaseBackend"
CONSTANCE_CONFIG = {
    "ACCOUNT_LIFETIME_COEFFICIENT": (
        1.5,
        "Account lifetime as a multiple of the package duration (1.5 = account stays open 50% longer "
        "than learning access). Applies to purchases made after the change.",
        float,
    ),
    "SUPPORT_EMAIL": (
        SUPPORT_EMAIL,
        "Where contact form messages are delivered. Leave empty to fall back to the SUPPORT_EMAIL "
        "environment variable. Applies to messages sent after the change; one address only.",
        str,
    ),
}

# Preserve the original storage for images, documents and legacy video paths.
if VIDEO_S3_BUCKET_NAME:
    STORAGES["legacy"] = STORAGES["default"]
    STORAGES["default"] = {"BACKEND": "apps.integrations.video_storage.VideoStorage"}
