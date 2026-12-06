"""Bootstrap configuration from the environment.

Everything else -- UniFi connection, timezone, calendars, users -- is stored
in the database and edited in the web UI.

  DATABASE_PATH   SQLite file (default /data/app.db)
  COOKIE_SECURE   "1"/"true": mark the session cookie Secure (HTTPS only).
                  Set this whenever users reach the app over HTTPS (e.g.
                  through a reverse proxy); the cookie is then never sent
                  over plain HTTP.
  ALLOW_PLAIN_HTTP  "1": allow sign-in and other form posts over plain
                  HTTP when the browser isn't on this machine (off by default;
                  without it such posts are refused, see README "HTTPS").
  TRUSTED_PROXY   Comma-separated IP addresses of reverse proxies whose
                  X-Forwarded-For / X-Forwarded-Proto headers are believed
                  (client IP for login rate limiting, and the scheme).
                  Unset (default): those headers are ignored, so nobody
                  can spoof them.
  INTERNAL_API_KEY  Enables the internal JSON API under /internal/v1 for
                  other programs, which send this value in the
                  X-Internal-Api-Key header. Unset or empty (default): the
                  API isn't mounted (404). Read at startup.
  CF_ACCESS_TEAM_DOMAIN, CF_ACCESS_AUD  Both set: trust a valid Cloudflare
                  Access JWT as a login (README, "Cloudflare Access"). Off
                  unless both are set.
  CF_ACCESS_ALLOWED_EMAIL_DOMAINS  Optional comma list; only these email
                  domains are accepted.

The directory that holds the database also holds two generated files:

  secret_key   signs session cookies
  fernet.key   encrypts stored secrets (UniFi token, Google key JSON,
               ICS feed URLs)

Both are created with mode 0600 the first time the app starts. Back them up
together with app.db: without fernet.key the stored secrets can't be read.
A backup of the data directory is therefore itself a secret.
"""

import os

DEFAULT_DATABASE_PATH = "/data/app.db"


def database_path() -> str:
    return os.environ.get("DATABASE_PATH", "").strip() or DEFAULT_DATABASE_PATH


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def cookie_secure() -> bool:
    return _flag("COOKIE_SECURE")


def allow_plain_http() -> bool:
    """ALLOW_PLAIN_HTTP=1: accept form posts (logins, tokens) over plain
    HTTP from other machines. Off by default; use HTTPS instead."""
    return _flag("ALLOW_PLAIN_HTTP")


def internal_api_key() -> str:
    """INTERNAL_API_KEY: the shared secret for the internal JSON API
    (/internal/v1, header X-Internal-Api-Key). Empty (default) means the API
    is disabled and not mounted."""
    return os.environ.get("INTERNAL_API_KEY", "").strip()


def cf_access_team_domain() -> str:
    """CF_ACCESS_TEAM_DOMAIN, e.g. myteam.cloudflareaccess.com (no scheme)."""
    value = os.environ.get("CF_ACCESS_TEAM_DOMAIN", "").strip().lower()
    return value.removeprefix("https://").rstrip("/")


def cf_access_aud() -> str:
    """CF_ACCESS_AUD: the Access application's AUD tag."""
    return os.environ.get("CF_ACCESS_AUD", "").strip()


def cf_access_allowed_email_domains() -> set[str]:
    raw = os.environ.get("CF_ACCESS_ALLOWED_EMAIL_DOMAINS", "")
    return {d.strip().lower().lstrip("@") for d in raw.split(",") if d.strip()}


def cf_access_enabled() -> bool:
    """Cloudflare Access trusted login is on only with both team domain and AUD."""
    return bool(cf_access_team_domain() and cf_access_aud())


def trusted_proxies() -> list[str]:
    raw = os.environ.get("TRUSTED_PROXY", "").strip()
    return [p.strip() for p in raw.split(",") if p.strip()]
