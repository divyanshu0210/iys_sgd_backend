
import os
from pathlib import Path
import dj_database_url
from decouple import config

import pymysql
pymysql.install_as_MySQLdb()


try:
    from decouple import config
except ImportError:
    import os
    config = os.environ.get

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config("SECRET_KEY")


# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = config("DEBUG", default=False, cast=bool)
IS_DEBUG = DEBUG is True

ALLOWED_HOSTS = config(
    "ALLOWED_HOSTS",
    default="*",
    cast=lambda v: [h.strip() for h in v.split(",")]
)


# Application definition

INSTALLED_APPS = [
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    
    'django.contrib.sites',

    'anymail',

    # REST framework + auth
    'rest_framework',
    'rest_framework.authtoken',
    'dj_rest_auth',
    'dj_rest_auth.registration',

        # Allauth core
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'allauth.socialaccount.providers.google',  # your provider
    'corsheaders', 
    'userProfile',
    'yatra_auth',
    'yatra',
    'yatra_registration',
    'payment',
    'storages',
    'yatra_substitution',
    'announcements',
    'learning_material',
]
SITE_ID = 1


REST_AUTH_REGISTER_SERIALIZERS = {
    'REGISTER_SERIALIZER': 'dj_rest_auth.registration.serializers.RegisterSerializer',
}
CORS_ALLOWED_ORIGINS = config(
    "CORS_ALLOWED_ORIGINS",
    default="http://localhost:5173",
    cast=lambda v: [o.strip() for o in v.split(",")]
)
CSRF_TRUSTED_ORIGINS = config(
    "CSRF_TRUSTED_ORIGINS",
    default="http://localhost:8000",
    cast=lambda v: [o.strip() for o in v.split(",")]
)


MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    "whitenoise.middleware.WhiteNoiseMiddleware",
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    # 👇 ADD THIS LINE (required for django-allauth)
    'allauth.account.middleware.AccountMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

# ROOT_URLCONF = 'iys_sgd_backend.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / "templates"],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]
DATA_UPLOAD_MAX_NUMBER_FIELDS = 10000

# WSGI_APPLICATION = 'iys_sgd_backend.wsgi.application'
DB_CONN_MAX_AGE = config("DB_CONN_MAX_AGE", default=300, cast=int)
DB_SSL_REQUIRE = config("DB_SSL_REQUIRE", default=True, cast=bool)
DATABASE_URL = config("DATABASE_URL", default=None)
LOCAL_DATABASE_URL = config("LOCAL_DATABASE_URL", default=None)

if DEBUG and LOCAL_DATABASE_URL:
    # Local development can use PostgreSQL without changing the production URL.
    DATABASES = {
        "default": dj_database_url.config(
            default=LOCAL_DATABASE_URL,
            conn_max_age=DB_CONN_MAX_AGE,
            conn_health_checks=True,
            ssl_require=False,
        )
    }
elif DEBUG:
    # Fall back to SQLite when no local PostgreSQL URL is configured.
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }
elif DATABASE_URL:
    # Production uses the existing DATABASE_URL, normally Supabase.
    DATABASES = {
        "default": dj_database_url.config(
            default=DATABASE_URL,
            conn_max_age=DB_CONN_MAX_AGE,
            conn_health_checks=True,
            ssl_require=DB_SSL_REQUIRE
        )
    }
else:
    raise RuntimeError("DATABASE_URL must be configured when DEBUG=False")


# Password validation
# https://docs.djangoproject.com/en/5.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/5.2/topics/i18n/

LANGUAGE_CODE = 'en-us'

# TIME_ZONE = 'UTC'
TIME_ZONE = "Asia/Kolkata"


USE_I18N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/5.2/howto/static-files/

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / "staticfiles"

if DEBUG:
    STATICFILES_STORAGE = "django.contrib.staticfiles.storage.StaticFilesStorage"
else:
    STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"
# Default primary key field type
# https://docs.djangoproject.com/en/5.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.TokenAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '100/day',
        'password_reset': '5/hour',
    },
}

REST_USE_JWT = True
JWT_AUTH_COOKIE = 'access'
JWT_AUTH_REFRESH_COOKIE = 'refresh'

# DEBUG=True + no EMAIL_PROVIDER  → Gmail
# DEBUG=False + no EMAIL_PROVIDER → Brevo
# DEBUG=False + EMAIL_PROVIDER=gmail → Gmail
# DEBUG=False + EMAIL_PROVIDER=brevo → Brevo

# Use Gmail by default for local development and Brevo by default in
# production. EMAIL_PROVIDER can explicitly override either default.
EMAIL_PROVIDER = config(
    'EMAIL_PROVIDER',
    default='gmail' if DEBUG else 'brevo',
).strip().lower()

if EMAIL_PROVIDER in {'gmail', 'smtp'}:
    EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
    EMAIL_HOST = config('EMAIL_HOST', default='smtp.gmail.com').strip()
    EMAIL_PORT = config('EMAIL_PORT', default=587, cast=int)
    EMAIL_USE_TLS = config('EMAIL_USE_TLS', default=True, cast=bool)
    EMAIL_USE_SSL = config('EMAIL_USE_SSL', default=False, cast=bool)
    EMAIL_TIMEOUT = config('EMAIL_TIMEOUT', default=20, cast=int)
    EMAIL_HOST_USER = config('EMAIL_HOST_USER').strip()
    EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD').strip()
    DEFAULT_FROM_EMAIL = config(
        'DEFAULT_FROM_EMAIL',
        default=f'IYS_sgd <{EMAIL_HOST_USER}>',
    )
else:
    EMAIL_BACKEND = 'anymail.backends.brevo.EmailBackend'
    ANYMAIL = {
        'RESEND_API_KEY': config('RESEND_API_KEY'),
        'BREVO_API_KEY': config('BREVO_API_KEY'),
    }
    DEFAULT_FROM_EMAIL = config(
        'DEFAULT_FROM_EMAIL',
        default='IYS_sgd <noreply@iys-sgd.in>',
    )
ACCOUNT_EMAIL_SUBJECT_PREFIX = ''

ACCOUNT_SIGNUP_FIELDS =[ 'email*', 'password1*', 'password2*']
ACCOUNT_LOGIN_METHODS ={ 'email'}
ACCOUNT_EMAIL_VERIFICATION = config("ACCOUNT_EMAIL_VERIFICATION")
ACCOUNT_CONFIRM_EMAIL_ON_GET = True


FRONTEND_BASE_URL = config("FRONTEND_BASE_URL")
PUBLIC_BACKEND_BASE_URL = config("PUBLIC_BACKEND_BASE_URL", default="").rstrip("/")

# RailKit PNR status integration. Keep the API key server-side only.
RAILKIT_API_KEY = config("RAILKIT_API_KEY", default="").strip()
RAILKIT_API_BASE_URL = config(
    "RAILKIT_API_BASE_URL",
    default="https://api.railkit.in",
).rstrip("/")
RAILKIT_API_TIMEOUT = config("RAILKIT_API_TIMEOUT", default=10, cast=int)
RAILKIT_USE_STATIC_TRAIN_INFO = config(
    "RAILKIT_USE_STATIC_TRAIN_INFO", default=False, cast=bool
)


ACCOUNT_EMAIL_CONFIRMATION_AUTHENTICATED_REDIRECT_URL = None

ACCOUNT_UNIQUE_EMAIL = True

from datetime import timedelta
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=60),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=1),
    'AUTH_HEADER_TYPES': ('Bearer',),
}
PASSWORD_RESET_USE_SITES_DOMAIN = True

AUTHENTICATION_BACKENDS = (
    'django.contrib.auth.backends.ModelBackend',
    'allauth.account.auth_backends.AuthenticationBackend',
)

SOCIALACCOUNT_ADAPTER = 'userProfile.adapters.MySocialAccountAdapter'



CLOUDFLARE_R2_BUCKET_ENDPOINT = config("CLOUDFLARE_R2_BUCKET_ENDPOINT")
CLOUDFLARE_R2_BUCKET = config("CLOUDFLARE_R2_BUCKET")
CLOUDFLARE_R2_ACCESS_KEY = config("CLOUDFLARE_R2_ACCESS_KEY")
CLOUDFLARE_R2_SECRET_KEY = config("CLOUDFLARE_R2_SECRET_KEY")


CLOUDFLARE_R2_CONFIG_OPTIONS = {
    "bucket_name": CLOUDFLARE_R2_BUCKET,
    "access_key": CLOUDFLARE_R2_ACCESS_KEY,
    "secret_key": CLOUDFLARE_R2_SECRET_KEY,
    "endpoint_url": CLOUDFLARE_R2_BUCKET_ENDPOINT,
    "default_acl": "public-read",  # or "private"
    "signature_version": "s3v4",
}

STORAGES = {
    "default": {  # MEDIA FILES → Cloudflare R2
        "BACKEND": "helpers.cloudflare.storages.MediaFileStorage",
        "OPTIONS": CLOUDFLARE_R2_CONFIG_OPTIONS,
    },

    "staticfiles": {  # STATIC FILES → local filesystem
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}
