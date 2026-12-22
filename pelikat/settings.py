import logging
import os
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get('SECRET_KEY', 'django-insecure-change-this-in-production')

# M5: default OFF — an unset DEBUG env var must not enable debug mode in prod.
DEBUG = os.environ.get('DEBUG', 'False').lower() in ('1', 'true', 'yes')

# 'api' is the internal Docker hostname of this service in the staging stacks
# (pelikat-web staging calls us at http://api:8000). It is appended after the
# env passthrough so it survives both the unset case (compose default) and a
# Portainer override that doesn't list it; a duplicate entry is harmless
# because Django only does an exact-membership check.
ALLOWED_HOSTS = os.environ.get('ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',') + ['api']

INSTALLED_APPS = [
    'django.contrib.contenttypes',
    'django.contrib.auth',
    'rest_framework',
    'apps.ai_photos',
    'apps.qr_security',
    'apps.ecert',
    'apps.badges',
    'apps.documents',
    'apps.payments',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.common.CommonMiddleware',
    'pelikat.middleware.InternalKeyMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

# Explicit NFR04 header pins (SecurityMiddleware sets nosniff/referrer only if
# these are enabled; XFrameOptionsMiddleware adds X-Frame-Options).
# XFO pinned to DENY (Django 4.0+ default; stricter than SAMEORIGIN, pointless
# to loosen for a JSON API — no iframes expected).
X_FRAME_OPTIONS = 'DENY'
SECURE_CONTENT_TYPE_NOSNIFF = True
REFERRER_POLICY = 'same-origin'
# CSP + HSTS intentionally deferred: TLS terminates at the edge/infra, and this
# is an API-only service (CSP/HSTS recorded as infra follow-up).

ROOT_URLCONF = 'pelikat.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
            ],
        },
    },
]

WSGI_APPLICATION = 'pelikat.wsgi.application'

_database_url = os.environ.get('DATABASE_URL')
if not _database_url:
    # pytest-django probes DATABASES before conftest can set env, so under
    # pytest fall back to a harmless dummy config (tests never touch the DB).
    if 'pytest' in sys.modules:
        DATABASES = {
            'default': {
                'ENGINE': 'django.db.backends.sqlite3',
                'NAME': ':memory:',
            },
        }
    else:
        raise ImproperlyConfigured('DATABASE_URL must be set')
else:
    _url = urlparse(_database_url)
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': unquote(_url.path.lstrip('/')),
            'USER': unquote(_url.username or ''),
            'PASSWORD': unquote(_url.password or ''),
            'HOST': _url.hostname or '',
            'PORT': _url.port or '5432',
            'OPTIONS': {'sslmode': os.environ.get('DB_SSLMODE') or 'require'},
            'CONN_MAX_AGE': int(os.environ.get('DB_CONN_MAX_AGE') or '60'),
            'CONN_HEALTH_CHECKS': True,
            'AUTOCOMMIT': True,
        },
    }
    del _url

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [],
    'DEFAULT_PERMISSION_CLASSES': ['rest_framework.permissions.AllowAny'],
    # JSON always: even unhandled Exceptions render {"error": ...} for
    # /ai/* (and payments/*) callers — no Django HTML 500 page.
    'EXCEPTION_HANDLER': 'pelikat.exceptions.exception_handler',
    # Rates consumed by the view-level throttle classes (apps/documents).
    # ic_documents keys on the caller's user id; anon is a wider fallback
    # keyed on the request IP (all traffic arrives via the BFF host).
    'DEFAULT_THROTTLE_RATES': {
        'anon': '120/hour',
        'ic_doc_upload': '10/hour',
        'ic_doc_delete': '30/hour',
        'repc_proof_upload': '300/hour',
        'repc_proof_view': '600/hour',
        'bank_encrypt': '30/hour',
    },
}

# Multipart/body hard caps for the IC upload path (guardrails mirrored in
# apps/documents/views.py checks).
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024

HMAC_SECRET = os.environ.get('HMAC_SECRET', '')
SUPABASE_URL = os.environ.get('SUPABASE_URL', '')
SUPABASE_SERVICE_ROLE_KEY = os.environ.get('SUPABASE_SERVICE_ROLE_KEY', '')
# Fail-closed (Critical #5): an empty internal API key must never boot,
# even under DEBUG — an empty key would make the middleware pass everyone.
INTERNAL_API_KEY = os.environ.get('INTERNAL_API_KEY', '')
if not INTERNAL_API_KEY:
    raise ImproperlyConfigured(
        'INTERNAL_API_KEY must be set (empty keys are rejected in all modes)')
# Public pelikat-web origin (its NEXT_PUBLIC_APP_URL), printed on race photos as
# <origin>/events/<slug>. Unset: photos without their own link print none, since
# a wrong address can't be taken back once photos are shared.
PUBLIC_SITE_URL = os.environ.get('PUBLIC_SITE_URL', '').strip().rstrip('/')
DOCUMENT_ENCRYPTION_KEY = os.environ.get('DOCUMENT_ENCRYPTION_KEY', '')
HITPAY_API_URL = os.environ.get('HITPAY_API_URL', '')
HITPAY_API_KEY = os.environ.get('HITPAY_API_KEY', '')
HITPAY_WEBHOOK_SALT = os.environ.get('HITPAY_WEBHOOK_SALT', '')
# Optional: force-enable specific HitPay rails, comma-separated
# (e.g. grabpay_direct,shopee_pay,atome). Empty = let the merchant
# Dashboard's toggled-on rails govern (payment_methods omitted from payload).
HITPAY_PAYMENT_METHODS = os.environ.get('HITPAY_PAYMENT_METHODS', '')

_YOLO_MODEL_ENV = os.environ.get('AI_PHOTOS_YOLO_MODEL_PATH')
# YOLO bib detector: Ultralytics-export ONNX (see models/best.onnx; the
# .pt source is kept out of the runtime — ONNX Runtime needs no torch).
AI_PHOTOS_YOLO_MODEL_PATH = str(
    Path(_YOLO_MODEL_ENV)
    if _YOLO_MODEL_ENV and Path(_YOLO_MODEL_ENV).is_absolute()
    else BASE_DIR / (_YOLO_MODEL_ENV or 'models/best.onnx')
)
# Incident fallback (staging Portainer stale env): a stack env can still
# carry the legacy heavy-runtime value .../best.pt, which ONNX Runtime
# cannot parse (InvalidProtobuf crash-loop). Rather than require another
# Portainer wipe, auto-correct ONLY the legacy default basename — a
# deliberately custom .pt path (e.g. the master runtime with just best.pt
# and no .onnx next to it) is left untouched because models/best.onnx
# does not exist there; the is_file() guard keeps that configuration safe.
_ONNX_MODEL_DEFAULT = BASE_DIR / 'models/best.onnx'
if Path(AI_PHOTOS_YOLO_MODEL_PATH).name == 'best.pt' and _ONNX_MODEL_DEFAULT.is_file():
    logging.getLogger(__name__).warning(
        'AI_PHOTOS_YOLO_MODEL_PATH legacy value %s ignored — using ONNX '
        'runtime model %s instead (.pt is the heavy-runtime format; the '
        'staging image runs ONNX).',
        AI_PHOTOS_YOLO_MODEL_PATH, _ONNX_MODEL_DEFAULT,
    )
    AI_PHOTOS_YOLO_MODEL_PATH = str(_ONNX_MODEL_DEFAULT)
AI_PHOTOS_YOLO_CONF = float(os.environ.get('AI_PHOTOS_YOLO_CONF', '0.05'))
AI_PHOTOS_YOLO_IOU = float(os.environ.get('AI_PHOTOS_YOLO_IOU', '0.50'))
AI_PHOTOS_YOLO_MAX_DET = int(os.environ.get('AI_PHOTOS_YOLO_MAX_DET', '50'))
# Reference export size of the ONNX (letterbox uses the session's fixed
# input shape); overrides can't resize a baked square export.
AI_PHOTOS_YOLO_IMGSZ = int(os.environ.get('AI_PHOTOS_YOLO_IMGSZ', '1280'))
AI_PHOTOS_OCR_CONF = float(os.environ.get('AI_PHOTOS_OCR_CONF', '0.50'))
# Bib crops are upscaled + equalised before OCR (same as the Paddle path).
AI_PHOTOS_UPSCALE_FACTOR = int(os.environ.get('AI_PHOTOS_UPSCALE_FACTOR', '3'))
AI_PHOTOS_CROP_PADDING_RATIO = float(os.environ.get('AI_PHOTOS_CROP_PADDING_RATIO', '0.04'))
AI_PHOTOS_AUTO_CONFIDENCE = float(os.environ.get('AI_PHOTOS_AUTO_CONFIDENCE', '0.85'))
AI_PHOTOS_REVIEW_CONFIDENCE = float(os.environ.get('AI_PHOTOS_REVIEW_CONFIDENCE', '0.50'))
# RapidOCR PP-OCRv5 mobile ONNX models bundled in the repo; override
# values are passed through as-is (deployments supply absolute paths)
# while the defaults are BASE_DIR-anchored. det = RapidOCR's conversion of
# PP-OCRv5_mobile_det; rec = Paddle's own en_PP-OCRv5_mobile_rec (the model
# the PaddleOCR path used), converted with paddle2onnx 2.1.0 — RapidOCR
# ships no en PP-OCRv5 rec. The latin rec is kept as a fallback override.
AI_PHOTOS_OCR_DET_MODEL = os.environ.get(
    'AI_PHOTOS_OCR_DET_MODEL', str(BASE_DIR / 'models/rapidocr/ch_PP-OCRv5_mobile_det.onnx'))
AI_PHOTOS_OCR_REC_MODEL = os.environ.get(
    'AI_PHOTOS_OCR_REC_MODEL', str(BASE_DIR / 'models/rapidocr/en_PP-OCRv5_mobile_rec.onnx'))
AI_PHOTOS_OCR_REC_KEYS = os.environ.get(
    'AI_PHOTOS_OCR_REC_KEYS', str(BASE_DIR / 'models/rapidocr/ppocrv5_en_dict.txt'))

# Logging: console-first so `docker logs` shows everything, not just errors.
# Level is env-mediated (Portainer) and defaults to INFO — DEBUG stays an
# explicit opt-in (it is what turns on SQL query tracing, not the default).
LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO').upper()
LOGGING = {
    'version': 1,
    # Keep loggers other modules already tweaked (e.g. rapidocr in reader.py).
    'disable_existing_loggers': False,
    'formatters': {
        'console': {
            'format': '%(levelname)s %(asctime)s %(name)s %(message)s',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'stream': 'ext://sys.stdout',
            'formatter': 'console',
        },
    },
    # Root at LOG_LEVEL: app/service loggers (apps.* loggers.info/warning,
    # pelikat.exceptions) stream to `docker logs` at the configured level.
    'root': {'handlers': ['console'], 'level': LOG_LEVEL},
    'loggers': {
        # Request-path loggers at INFO (Django's default would gate them at
        # WARNING): 400s/403s/404s and allowed_hosts-misses are visible even
        # when gunicorn access logs would otherwise be the only per-request
        # line. Values are never logged on these paths — no tokens/PII.
        'django.request': {'level': 'INFO'},
        'django.server': {'level': 'INFO', 'handlers': ['console'], 'propagate': False},
        # SQL query records need BOTH prerequisites: this logger emitting
        # DEBUG events (LOG_LEVEL=debug — the INFO default rejects them and
        # keeps SQL silent) AND Django DEBUG=True. With the default
        # DEBUG=False, LOG_LEVEL=debug alone produces no query traces.
        'django.db.backends': {'level': LOG_LEVEL},
    },
}

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
