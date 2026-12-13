"""
Base Django settings shared between development and production.

Environment-specific settings live in development.py and production.py.
"""

import os
from pathlib import Path

# Build paths inside the project like this: BASE_DIR / 'subdir'.
# BASE_DIR points to the project root (one level above attendance_project/)
BASE_DIR = Path(__file__).resolve().parent.parent.parent

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'attendance',
    'payroll',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'attendance_project.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'attendance.context_processors.pending_requests_processor',
                'attendance.context_processors.nav_sections_processor',
                'attendance.context_processors.global_period_processor',
                'attendance.context_processors.mark_approvals_processor',
                'attendance.context_processors.hr_requests_processor',
                'attendance.context_processors.inbox_processor',
            ],
        },
    },
]

WSGI_APPLICATION = 'attendance_project.wsgi.application'

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Dubai'
USE_I18N = True
USE_TZ = True

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/report/'
LOGOUT_REDIRECT_URL = '/login/'

# Session security
SESSION_COOKIE_AGE = 28800  # 8 hours
SESSION_COOKIE_HTTPONLY = True
SESSION_EXPIRE_AT_BROWSER_CLOSE = False

# File upload limits
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024  # 10 MB
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024  # 10 MB

# Logging configuration
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {message}',
            'style': '{',
        },
        'simple': {
            'format': '{levelname} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
        'file': {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': BASE_DIR / 'logs' / 'attendance.log',
            'maxBytes': 5 * 1024 * 1024,  # 5 MB
            'backupCount': 5,
            'formatter': 'verbose',
        },
    },
    'loggers': {
        'attendance': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
            'propagate': False,
        },
        'payroll': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
            'propagate': False,
        },
        'django': {
            'handlers': ['console'],
            'level': 'WARNING',
            'propagate': False,
        },
        'django.request': {
            'handlers': ['console', 'file'],
            'level': 'ERROR',
            'propagate': False,
        },
    },
}

# Submission Tracker API (phase 4, 12 Dec 2026). Set both in the server's .env;
# never commit the key. Empty = the import is switched off.
#   SUBMISSION_TRACKER_URL=https://tracker.example/            (base URL)
#   SUBMISSION_TRACKER_API_KEY=...                              (sent as a Bearer token)
#   SUBMISSION_TRACKER_COUNTS_PATH=api/bank-counts              (optional)
SUBMISSION_TRACKER_URL = os.environ.get('SUBMISSION_TRACKER_URL', '')
SUBMISSION_TRACKER_API_KEY = os.environ.get('SUBMISSION_TRACKER_API_KEY', '')
SUBMISSION_TRACKER_COUNTS_PATH = os.environ.get('SUBMISSION_TRACKER_COUNTS_PATH', 'api/bank-counts')
# Approved / funded cases for the commission engine (13 Dec 2026).
SUBMISSION_TRACKER_CASES_PATH = os.environ.get('SUBMISSION_TRACKER_CASES_PATH', 'api/cases')
# Commission cases come from the Submission Tracker API (bhoopal, 13 Dec
# 2026). A CSV/XLSX upload of cases is offered only until the tracker is
# connected, unless this is set to 1.
COMMISSION_CASE_FILE_UPLOAD = os.environ.get('COMMISSION_CASE_FILE_UPLOAD', '') in ('1', 'true', 'yes')

# WPS salary file (payroll/services_wps_sif.py). The employer's 13-digit MOHRE
# establishment ID (used when neither the employee nor their company has one)
# and the 9-digit routing code of the bank that sends the file.
WPS_EMPLOYER_ID = os.environ.get('WPS_EMPLOYER_ID', '')
WPS_EMPLOYER_BANK_ROUTING = os.environ.get('WPS_EMPLOYER_BANK_ROUTING', '')
# Separate WPS file per visa provider (bhoopal, 13 Dec 2026): the provider's
# 13-digit establishment ID (used when the employee has none of their own)
# and the 9-digit routing code of the bank that sends that file.
WPS_JUMBO_EMPLOYER_ID = os.environ.get('WPS_JUMBO_EMPLOYER_ID', '')
WPS_JUMBO_BANK_ROUTING = os.environ.get('WPS_JUMBO_BANK_ROUTING', '')
WPS_ONTIME_EMPLOYER_ID = os.environ.get('WPS_ONTIME_EMPLOYER_ID', '')
WPS_ONTIME_BANK_ROUTING = os.environ.get('WPS_ONTIME_BANK_ROUTING', '')

# Pay terms check and cutoff (payroll/services_pay_terms.py). Who gets the
# monthly list of pay-term changes (comma-separated; kept in .env, not in the
# repository), and the day of the following month after which a payroll month
# needs an admin or super admin for any change.
PAYROLL_CHANGES_EMAIL_TO = os.environ.get('PAYROLL_CHANGES_EMAIL_TO', '')
PAYROLL_CUTOFF_DAY = int(os.environ.get('PAYROLL_CUTOFF_DAY', '7') or 7)

# Outgoing mail (SMTP). Off until EMAIL_HOST is set; the password stays in .env.
EMAIL_HOST = os.environ.get('EMAIL_HOST', '')
EMAIL_PORT = int(os.environ.get('EMAIL_PORT', '587') or 587)
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = os.environ.get('EMAIL_USE_TLS', 'true').lower() in ('1', 'true', 'yes')
DEFAULT_FROM_EMAIL = os.environ.get('DEFAULT_FROM_EMAIL', EMAIL_HOST_USER or 'webmaster@localhost')
