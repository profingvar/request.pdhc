import os
import sys
from datetime import timedelta


def _session_cookie_secure(production: bool) -> bool:
    """#816 — mark the session cookie Secure so it never travels in clear.

    This cookie carries the SSO token and the access blob. nginx terminates
    TLS and proxies plain HTTP to gunicorn, so Flask sees an http request and
    cannot infer the flag; it has to be set deliberately.

    The vhost's `return 301 https://` does not make it unnecessary: a browser
    holding a non-Secure cookie attaches it to the cleartext request and only
    THEN receives the redirect, so the token is already on the wire. HSTS is
    what prevents that first request, and it is absent on 9 of 11 vhosts
    (operator-only, #816 Part B).

    Off outside production, where the service is plain http://localhost and a
    Secure cookie would simply never be stored.

    Overridable, because the flag has one real cost: production reached
    directly on 127.0.0.1:<port> through an ssh forward is plain HTTP, so a
    logged-in page cannot be debugged that way while this is on. An EMPTY
    value counts as unset rather than false — reading `FOO=` as false would
    silently disable it in production.
    """
    raw = os.environ.get('SESSION_COOKIE_SECURE', '').strip()
    if raw:
        return raw.lower() in ('1', 'true', 'yes')
    return production


def _eps_env(name: str, default: str = '') -> str:
    """#1023 (epic #1015): ips.pdhc is becoming eps.pdhc. Read EPS_<name>
    first and fall back to the deprecated IPS_<name>, so a deployment that
    carries only the old name behaves exactly as before.

    An EMPTY EPS_<name> counts as unset and falls through to IPS_<name>.
    The IPS_ branch is os.environ.get unchanged: an empty IPS_<name> still
    reads as empty, and both absent gives `default` — the same value the
    old single read gave. No new default is invented here (#833).

    The config KEYS stay IPS_BASE_URL / IPS_API_KEY; only the environment
    names change. The IPS_ fallback is removed in phase 4 of #1015."""
    new = os.environ.get(f'EPS_{name}')
    if new:
        return new
    return os.environ.get(f'IPS_{name}', default)


class Config:
    SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL', '')
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    SECRET_KEY = os.environ.get('FLASK_SECRET_KEY', '')
    JWT_SECRET_KEY = os.environ.get('JWT_SECRET_KEY', '')
    JWT_ACCESS_TOKEN_EXPIRES = timedelta(hours=1)

    FLASK_ENV = os.environ.get('FLASK_ENV', 'development')
    DEBUG = FLASK_ENV == 'development'

    # When True, all auth checks are bypassed (local dev/debug mode).
    # Defaults to False — must be explicitly enabled.
    # Ticket #91: refuse to honor AUTH_DISABLED outside FLASK_ENV=development
    # so a stale dev template can never silently open a prod deployment to
    # anonymous patient-data reads.
    AUTH_DISABLED = os.environ.get('AUTH_DISABLED', 'false').lower() in ('true', '1', 'yes')
    if AUTH_DISABLED and FLASK_ENV != 'development':
        sys.stderr.write(
            "FATAL: AUTH_DISABLED=true requires FLASK_ENV=development. "
            "Refusing to start with auth bypassed in a non-dev environment "
            f"(FLASK_ENV={FLASK_ENV!r}).\n"
        )
        sys.exit(1)

    # ---- #816: session cookie hardening ------------------------------
    SESSION_COOKIE_SECURE = _session_cookie_secure(not AUTH_DISABLED)
    # No script should read this cookie. Flask already defaults it True;
    # stated so a future edit argues with a line, not an absence.
    SESSION_COOKIE_HTTPONLY = True
    # 'Lax', NOT 'Strict', and load-bearing: SSO login finishes with a
    # top-level GET redirect from sso.pdhc.se back to this service's
    # callback. Lax sends the cookie on a top-level navigation; Strict
    # withholds it and breaks login with no error anyone can read.
    SESSION_COOKIE_SAMESITE = 'Lax'

    # Upstream service URLs
    # EPS_BASE_URL / EPS_API_KEY, with IPS_* as the deprecated fallback (#1023).
    IPS_BASE_URL = _eps_env('BASE_URL', 'https://eps.pdhc.se')
    IPS_API_KEY = _eps_env('API_KEY', '')
    PLAN_BASE_URL = os.environ.get('PLAN_BASE_URL', 'https://plan.pdhc.se')
    PLAN_API_KEY = os.environ.get('PLAN_API_KEY', '')
    # #931: read_only service key plan.pdhc issues to this service. Unset =
    # reads go out unauthenticated, exactly as before #931.
    PLAN_SERVICE_KEY = os.environ.get('PLAN_SERVICE_KEY', '')
    PLAN_SOURCE_SERVICE = os.environ.get('PLAN_SOURCE_SERVICE', 'request.pdhc')
    SSO_BASE_URL = os.environ.get('SSO_BASE_URL', 'https://sso.pdhc.se')
    SSO_INTERNAL_URL = os.environ.get('SSO_INTERNAL_URL', os.environ.get('SSO_BASE_URL', 'https://sso.pdhc.se'))
    SSO_CLIENT_ID = os.environ.get('SSO_CLIENT_ID', '')
    SSO_CLIENT_SECRET = os.environ.get('SSO_CLIENT_SECRET', '')
    SSO_CALLBACK_URL = os.environ.get('SSO_CALLBACK_URL', 'http://localhost:9060/api/v1/auth/callback')
    CONTRACT_BASE_URL = os.environ.get('CONTRACT_BASE_URL', 'https://contract.pdhc.se')

    # Forms delivery to 1177
    FORMS_1177_WEBHOOK_URL = os.environ.get('FORMS_1177_WEBHOOK_URL', 'https://1177.pdhc.se/api/webhook/inbound')
    FORMS_1177_API_KEY = os.environ.get('FORMS_1177_API_KEY', '')
    FORMS_1177_ORG_GUID = os.environ.get('FORMS_1177_ORG_GUID', '14b25a1f-63b4-4369-810b-15388d22947b')

    # Internal service-to-service auth (gateway.pdhc calls these endpoints)
    INTERNAL_SERVICE_KEY = os.environ.get('INTERNAL_SERVICE_KEY', '')

    # #984: icd11.pdhc — the clinician's diagnosis-review session lives there.
    # Work link = <ICD11_BASE_URL>/session/<service_request_guid>.
    ICD11_BASE_URL = os.environ.get('ICD11_BASE_URL', 'https://icd11.pdhc.se')
    # icd11.pdhc's own service key INTO request.pdhc (X-Source-Service:
    # icd11.pdhc + X-Service-Key). Unset = the identity admits nobody.
    ICD11_PDHC_SERVICE_KEY = os.environ.get('ICD11_PDHC_SERVICE_KEY', '')

    # #1068: "Tillbaka till patienten" on an order's page links to the
    # patient's page in dashboard.pdhc: <DASHBOARD_BASE_URL>/dashboard/view/<guid>.
    # A LINK for the browser, built only from this value and the order's own
    # patient guid -- never from the query string (open redirect). NO default:
    # unset means the link is absent, not guessed. Production value:
    # https://dashboard.pdhc.se
    DASHBOARD_BASE_URL = (os.environ.get('DASHBOARD_BASE_URL') or '').strip()

    # Provider delivery
    HMAC_SECRET = os.environ.get('HMAC_SECRET', SECRET_KEY)
    PAT_DEFAULT_EXPIRY_DAYS = int(os.environ.get('PAT_DEFAULT_EXPIRY_DAYS', '365'))
    PROVIDER_GRANT_EXPIRY_HOURS = int(os.environ.get('PROVIDER_GRANT_EXPIRY_HOURS', '72'))
    PROVIDER_GRANT_MAX_USES = os.environ.get('PROVIDER_GRANT_MAX_USES')
    PUSH_TIMEOUT_SECONDS = int(os.environ.get('PUSH_TIMEOUT_SECONDS', '30'))

    # Rate limiting
    RATELIMIT_DEFAULT = os.environ.get('RATELIMIT_DEFAULT', '200 per minute')
    RATELIMIT_STORAGE_URI = os.environ.get('RATELIMIT_STORAGE_URI', 'memory://')
    RATELIMIT_HEADERS_ENABLED = True

    # Session
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
