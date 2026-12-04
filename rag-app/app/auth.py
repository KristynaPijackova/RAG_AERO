"""
Přihlášení a role uživatelů.

Režimy (env AUTH_MODE):
  entra – přihlášení přes Microsoft Entra ID přímo v aplikaci (knihovna MSAL, OpenID Connect,
          authorization code flow s PKCE). Konfigurace z env proměnných (v Container App odkazy na Key Vault):
            SSO_CLIENT_ID      – Application (client) ID app registrace
            SSO_TENANT_ID      – Directory (tenant) ID
            SSO_CLIENT_SECRET  – client secret app registrace
            SSO_REDIRECT_URI   – volitelné; výchozí https://<adresa aplikace>/auth/callback
            SESSION_SECRET     – volitelné; klíč pro podpis cookie. Bez něj se odvodí ze SSO_CLIENT_SECRET
                                 (nový client secret pak všechny odhlásí, což nevadí).
            SESSION_HOURS      – jak dlouho platí přihlášení (výchozí 8 h), pak se přihlásí znovu (většinou bez hesla, SSO)
            SSO_LOGOUT         – app (výchozí): „Odhlásit“ smaže jen cookie aplikace, účet Microsoft zůstane přihlášený
                                 a v app registraci stačí redirect URI /auth/callback;
                                 microsoft: odhlásí i z účtu Microsoft a vrátí na /auth/odhlaseno
                                 (to pak musí být v app registraci jako další redirect URI)
          Po přihlášení si aplikace uloží do podepsané cookie (HttpOnly, Secure, SameSite=Lax) jen object ID,
          jméno a roli – žádné tokeny. Cookie nejde změnit bez znalosti klíče.
          Role se určí z claimů `roles` (app role), `groups` (object ID skupin) a `oid` (object ID uživatele)
          v ID tokenu:
            AUTH_ADMIN – hodnoty pro roli Admin   (výchozí "Admin")
            AUTH_USER  – hodnoty pro roli Uživatel (výchozí "Uzivatel")
          Obojí je seznam oddělený čárkami a může obsahovat názvy app rolí, object ID skupin i object ID
          konkrétních uživatelů, např. AUTH_ADMIN="Admin,1b2c...-group-id,9f8e...-user-oid".
          Admin má přednost před Uživatelem. Kdo nemá ani jednu roli, dostane 403.
          Změna role se projeví po novém přihlášení (/auth/logout).
  basic – jedno společné jméno a heslo (APP_USER / APP_PASSWORD), všichni jsou Admin. Původní chování.
  off   – bez přihlášení (lokální vývoj), všichni jsou Admin.
Bez AUTH_MODE: basic, pokud je nastavené APP_PASSWORD, jinak off.

Co smí jen Admin, je označené u endpointů v main.py závislostí `ADMIN` (require_admin).

📖 MSAL Python: https://learn.microsoft.com/entra/msal/python/
📖 Authorization code flow: https://learn.microsoft.com/entra/identity-platform/v2-oauth2-auth-code-flow
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import logging
import os
import secrets
import threading
import time
import warnings
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

log = logging.getLogger("rag.auth")

ADMIN, USER = "admin", "user"
ROLE_LABELS = {ADMIN: "Admin", USER: "Uživatel"}

APP_USER = os.getenv("APP_USER", "hackathon")
APP_PASSWORD = os.getenv("APP_PASSWORD", "")
MODE = (os.getenv("AUTH_MODE") or ("basic" if APP_PASSWORD else "off")).strip().lower()
if MODE not in ("entra", "basic", "off"):
    raise RuntimeError(f"Neznámý AUTH_MODE={MODE!r} (povolené: entra, basic, off)")


def _values(name: str, default: str) -> set[str]:
    return {v.strip().lower() for v in os.getenv(name, default).split(",") if v.strip()}


ADMIN_VALUES = _values("AUTH_ADMIN", "Admin")
USER_VALUES = _values("AUTH_USER", "Uzivatel")

# --- Konfigurace Entra ID (jen pro AUTH_MODE=entra) -----------------------------------
SSO_CLIENT_ID = os.getenv("SSO_CLIENT_ID", "").strip()
SSO_TENANT_ID = os.getenv("SSO_TENANT_ID", "").strip()
SSO_CLIENT_SECRET = os.getenv("SSO_CLIENT_SECRET", "").strip()
SSO_REDIRECT_URI = os.getenv("SSO_REDIRECT_URI", "").strip()
SESSION_HOURS = float(os.getenv("SESSION_HOURS", "8"))
SSO_LOGOUT = os.getenv("SSO_LOGOUT", "app").strip().lower()
if SSO_LOGOUT not in ("app", "microsoft"):
    raise RuntimeError(f"Neznámý SSO_LOGOUT={SSO_LOGOUT!r} (povolené: app, microsoft)")
_SESSION_SECRET = os.getenv("SESSION_SECRET", "").strip() or (
    hmac.new(SSO_CLIENT_SECRET.encode(), b"rag-session-cookie", hashlib.sha256).hexdigest() if SSO_CLIENT_SECRET else "")

SESSION_COOKIE = "rag_session"      # přihlášený uživatel
LOGIN_COOKIE = "rag_login"          # rozpracované přihlášení (state, nonce, PKCE) – max. 10 min
LOGIN_MAX_AGE = 600
CALLBACK_PATH = "/auth/callback"
LOGGED_OUT_PATH = "/auth/odhlaseno"
OPEN_PATHS = {"/auth/login", CALLBACK_PATH, "/auth/logout", LOGGED_OUT_PATH}

if MODE == "entra":
    missing = [n for n, v in (("SSO_CLIENT_ID", SSO_CLIENT_ID), ("SSO_TENANT_ID", SSO_TENANT_ID),
                              ("SSO_CLIENT_SECRET", SSO_CLIENT_SECRET)) if not v]
    if missing:
        raise RuntimeError("AUTH_MODE=entra vyžaduje env proměnné: " + ", ".join(missing))
    log.info("AUTH entra (MSAL): tenant %s, client %s, Admin=%s, Uživatel=%s",
             SSO_TENANT_ID, SSO_CLIENT_ID, sorted(ADMIN_VALUES), sorted(USER_VALUES))

# Typy claimů, ve kterých hledáme role, skupiny a object ID uživatele (oid)
_ROLE_CLAIMS = ("roles", "groups", "oid")


# --- Basic --------------------------------------------------------------------------

def basic_ok(header: str) -> bool:
    if not header.lower().startswith("basic "):
        return False
    try:
        user, _, password = base64.b64decode(header[6:]).decode("utf-8").partition(":")
    except Exception:
        return False
    user_ok = secrets.compare_digest(user.encode(), APP_USER.encode())
    password_ok = secrets.compare_digest(password.encode(), APP_PASSWORD.encode())
    return user_ok and password_ok


# --- Podepsaná cookie ------------------------------------------------------------------

def _serializer(salt: str):
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(_SESSION_SECRET, salt=salt)


def _load(request: Request, name: str, max_age: float) -> dict | None:
    raw = request.cookies.get(name)
    if not raw:
        return None
    from itsdangerous import BadSignature
    try:
        data = _serializer(name).loads(raw, max_age=max_age)
    except BadSignature:                  # vypršelá, upravená nebo podepsaná jiným klíčem
        return None
    return data if isinstance(data, dict) else None


def _store(response: Response, request: Request, name: str, data: dict, max_age: int) -> None:
    response.set_cookie(name, _serializer(name).dumps(data), max_age=max_age, path="/", httponly=True,
                        secure=request.url.scheme == "https", samesite="lax")


def session(request: Request) -> dict | None:
    """Přihlášený uživatel {oid, name, role, iat} z cookie, nebo None (nepřihlášen / vypršelo)."""
    return _load(request, SESSION_COOKIE, SESSION_HOURS * 3600)


# --- Entra ID (MSAL) ---------------------------------------------------------------------

_msal_app = None
_msal_lock = threading.Lock()


def _msal():
    global _msal_app
    with _msal_lock:
        if _msal_app is None:
            import msal
            _msal_app = msal.ConfidentialClientApplication(
                SSO_CLIENT_ID, client_credential=SSO_CLIENT_SECRET,
                authority=f"https://login.microsoftonline.com/{SSO_TENANT_ID}")
        return _msal_app


def _base_url(request: Request) -> str:
    # uvicorn běží s --proxy-headers → scheme je https i za ingressem Container Apps
    return str(request.base_url).rstrip("/")


def redirect_uri(request: Request) -> str:
    return SSO_REDIRECT_URI or _base_url(request) + CALLBACK_PATH


def safe_next(value: str | None) -> str:
    """Kam se vrátit po přihlášení – jen relativní cesta v této aplikaci (ochrana proti open redirect)."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value or "\n" in value or "\r" in value:
        return "/"
    return value


def entra_role(claims: dict) -> str | None:
    vals: set[str] = set()
    for name in _ROLE_CLAIMS:
        v = claims.get(name) or []
        vals |= {str(x).strip().lower() for x in (v if isinstance(v, list) else [v])}
    if vals & ADMIN_VALUES:
        return ADMIN
    if vals & USER_VALUES:
        return USER
    if "groups" in str(claims.get("_claim_names", "")):
        # Group overage: uživatel je ve víc než 200 skupinách, token skupiny neobsahuje → použijte app role
        log.warning("AUTH token bez skupin (group overage) – nastavte app role místo skupin")
    return None


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><body style="font:16px/1.6 system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 16px">
<h1 style="font-size:22px">{title}</h1>{body}</body>""", status_code=status)


router = APIRouter()


@router.get("/auth/login", include_in_schema=False)
def login(request: Request, next: str | None = None):
    if MODE != "entra":
        return RedirectResponse("/", status_code=302)
    # response_mode=query (výchozí): návrat z Entra je GET, takže prohlížeč pošle i cookie rag_login se SameSite=Lax.
    # form_post (cross-site POST) by ji neposlal. Kód chrání PKCE + state, ID token se bere přímo z token endpointu.
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="response_mode='form_post' is recommended")
        flow = _msal().initiate_auth_code_flow(scopes=[], redirect_uri=redirect_uri(request))
    response = RedirectResponse(flow["auth_uri"], status_code=302)
    _store(response, request, LOGIN_COOKIE, {"flow": flow, "next": safe_next(next)}, LOGIN_MAX_AGE)
    return response


@router.get(CALLBACK_PATH, include_in_schema=False)
def callback(request: Request):
    if MODE != "entra":
        return RedirectResponse("/", status_code=302)
    pending = _load(request, LOGIN_COOKIE, LOGIN_MAX_AGE)
    params = dict(request.query_params)
    if not pending:
        # Vypršelo (> 10 min) nebo jiný prohlížeč / blokované cookies → začít znovu
        log.info("AUTH callback bez rozpracovaného přihlášení")
        return RedirectResponse("/auth/login", status_code=302)
    try:
        result = _msal().acquire_token_by_auth_code_flow(pending["flow"], params)
    except ValueError:                    # nesedí state (podvržený nebo starý odkaz)
        log.warning("AUTH callback: neplatný state")
        result = {"error": "invalid_state", "error_description": "Neplatný nebo starý přihlašovací odkaz."}
    if "error" in result or not result.get("id_token_claims"):
        log.warning("AUTH přihlášení selhalo: %s %s", result.get("error"), result.get("error_description"))
        response = _page("Přihlášení se nepovedlo",
                         f"<p>{html.escape(str(result.get('error_description') or result.get('error') or 'Neznámá chyba'))}</p>"
                         '<p><a href="/auth/login">Zkusit znovu</a></p>', status=401)
        response.delete_cookie(LOGIN_COOKIE, path="/")
        return response

    claims = result["id_token_claims"]
    oid = str(claims.get("oid") or "").strip().lower()
    name = claims.get("preferred_username") or claims.get("upn") or claims.get("email") or claims.get("name") or oid
    user = {"oid": oid, "name": name, "role": entra_role(claims), "iat": int(time.time()),
            "grants": _grant_claims(claims)}
    log.info("AUTH přihlášen %s (%s) role %s | roles=%s groups=%s", name, oid, user["role"],
             claims.get("roles") or [], claims.get("groups") or [])
    response = RedirectResponse(pending.get("next") or "/", status_code=302)
    response.delete_cookie(LOGIN_COOKIE, path="/")
    _store(response, request, SESSION_COOKIE, user, int(SESSION_HOURS * 3600))
    return response


@router.get("/auth/logout", include_in_schema=False)
def logout(request: Request):
    """Smaže cookie aplikace. Výchozí (SSO_LOGOUT=app) rovnou ukáže stránku Odhlášeno – účet Microsoft zůstane
    přihlášený (další přihlášení většinou bez hesla) a Entra ID žádnou další redirect URI nepotřebuje.
    SSO_LOGOUT=microsoft odhlásí i z účtu Microsoft a ten vrátí uživatele na /auth/odhlaseno."""
    if MODE == "basic":
        # sdílené jméno a heslo si pamatuje prohlížeč – aplikace ho smazat neumí
        return _page("Odhlášení", "<p>Aplikace používá společné jméno a heslo, které si pamatuje prohlížeč. "
                     "Odhlásíte se zavřením všech oken prohlížeče.</p><p><a href=\"/\">Zpět do aplikace</a></p>")
    if MODE == "off":
        return _page("Odhlášení", "<p>Přihlášení je v této instalaci vypnuté (AUTH_MODE=off), "
                     "takže není z čeho se odhlásit.</p><p><a href=\"/\">Zpět do aplikace</a></p>")
    if SSO_LOGOUT == "microsoft":
        query = urlencode({"post_logout_redirect_uri": _base_url(request) + LOGGED_OUT_PATH})
        response = RedirectResponse(f"https://login.microsoftonline.com/{SSO_TENANT_ID}/oauth2/v2.0/logout?{query}",
                                    status_code=302)
    else:
        response = RedirectResponse(LOGGED_OUT_PATH, status_code=302)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(LOGIN_COOKIE, path="/")
    return response


@router.get(LOGGED_OUT_PATH, include_in_schema=False)
def logged_out():
    note = ("" if SSO_LOGOUT == "microsoft" else
            "<p>Účet Microsoft v prohlížeči zůstává přihlášený, proto vás další přihlášení většinou pustí bez hesla. "
            "Na sdíleném počítači se odhlaste i z účtu Microsoft (nebo zavřete prohlížeč).</p>")
    return _page("Odhlášeno", f'<p>Byli jste odhlášeni z aplikace.</p>{note}<p><a href="/auth/login">Přihlásit se znovu</a></p>')


# --- Společné -----------------------------------------------------------------------

def _user(request: Request) -> dict:
    return getattr(request.state, "user", None) or {}


def user_name(request: Request) -> str | None:
    """Čitelné jméno (UPN / e-mail) přihlášeného uživatele – jen pro zobrazení a dohledání, ne jako klíč."""
    return _user(request).get("name") if MODE == "entra" else None


def user_id(request: Request) -> str | None:
    """Stálé ID přihlášeného uživatele (Entra object ID, claim oid). Jen v režimu entra, jinak None."""
    return (_user(request).get("oid") or None) if MODE == "entra" else None


def role(request: Request) -> str | None:
    """Role nastavená middlewarem (main.auth_middleware)."""
    return getattr(request.state, "role", None)


MAX_GRANTS = 60      # cookie má limit ~4 kB; víc skupin → přístup k indexům raději přes app role


def _grant_claims(claims: dict) -> list[str]:
    """App role a skupiny z ID tokenu – podle nich se rozhoduje o přístupu k dalším indexům (app/indexy.py)."""
    vals: list[str] = []
    for name in ("roles", "groups"):
        v = claims.get(name) or []
        vals += [str(x).strip().lower() for x in (v if isinstance(v, list) else [v]) if str(x).strip()]
    vals = list(dict.fromkeys(vals))
    if len(vals) > MAX_GRANTS:
        log.warning("AUTH %d rolí/skupin – pro přístup k indexům se použije prvních %d (použijte app role)",
                    len(vals), MAX_GRANTS)
    return vals[:MAX_GRANTS]


def grants(request: Request) -> set[str]:
    """Hodnoty, podle kterých se povoluje přístup k indexům: app role, skupiny, object ID a UPN uživatele."""
    u = _user(request)
    out = {str(g).lower() for g in u.get("grants") or []}
    for k in ("oid", "name"):
        if u.get(k):
            out.add(str(u[k]).strip().lower())
    return out


def is_admin(request: Request) -> bool:
    return role(request) == ADMIN


def require_admin(request: Request) -> None:
    """FastAPI závislost: endpoint jen pro roli Admin."""
    if role(request) != ADMIN:
        log.info("AUTH zakázáno (role %s) %s %s %s", role(request), user_name(request), request.method, request.url.path)
        raise HTTPException(403, "Tuto akci smí provést jen správce (role Admin).")
