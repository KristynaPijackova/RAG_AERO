"""
Přihlášení a role uživatelů.

Režimy (env AUTH_MODE):
  entra – přihlášení přes Microsoft Entra ID (Easy Auth v Container Apps). Easy Auth běží jako
          sidecar před aplikací, uživatele přihlásí a do požadavku vloží hlavičku X-MS-CLIENT-PRINCIPAL
          (base64 JSON s claimy z ID tokenu). Zvenku tyto hlavičky podvrhnout nejde – platforma je odstraní.
          Role se určí z claimů `roles` (app role) a `groups` (object ID skupin):
            AUTH_ADMIN – hodnoty pro roli Admin   (výchozí "Admin")
            AUTH_USER  – hodnoty pro roli Uživatel (výchozí "Uzivatel")
          Obojí je seznam oddělený čárkami a může obsahovat názvy app rolí i object ID skupin, např.
          AUTH_ADMIN="Admin,1b2c...-group-id". Kdo nemá ani jednu roli, dostane 403.
  basic – jedno společné jméno a heslo (APP_USER / APP_PASSWORD), všichni jsou Admin. Původní chování.
  off   – bez přihlášení (lokální vývoj), všichni jsou Admin.
Bez AUTH_MODE: basic, pokud je nastavené APP_PASSWORD, jinak off.

Co smí jen Admin, je označené u endpointů v main.py závislostí `ADMIN` (require_admin).
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import secrets

from fastapi import HTTPException, Request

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

# Typy claimů, ve kterých hledáme role a skupiny (Easy Auth je může předat zkrácené i jako URI)
_ROLE_CLAIMS = {"roles", "groups",
                "http://schemas.microsoft.com/ws/2008/06/identity/claims/role",
                "http://schemas.microsoft.com/ws/2008/06/identity/claims/groups"}

if MODE == "entra":
    log.info("AUTH entra: Admin=%s, Uživatel=%s", sorted(ADMIN_VALUES), sorted(USER_VALUES))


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


# --- Entra ID (Easy Auth) -------------------------------------------------------------

def principal(request: Request) -> dict | None:
    """Dekódovaná hlavička X-MS-CLIENT-PRINCIPAL, nebo None."""
    raw = request.headers.get("x-ms-client-principal")
    if not raw:
        return None
    try:
        return json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)))
    except (binascii.Error, ValueError):
        log.warning("AUTH neplatná hlavička X-MS-CLIENT-PRINCIPAL")
        return None


def claim_values(p: dict) -> set[str]:
    types = _ROLE_CLAIMS | ({p["role_typ"]} if p.get("role_typ") else set())
    return {str(c.get("val", "")).strip().lower() for c in p.get("claims", []) if c.get("typ") in types}


def entra_role(p: dict) -> str | None:
    vals = claim_values(p)
    if vals & ADMIN_VALUES:
        return ADMIN
    if vals & USER_VALUES:
        return USER
    if any(c.get("typ") == "_claim_names" and "groups" in str(c.get("val", "")) for c in p.get("claims", [])):
        # Group overage: uživatel je ve víc než 200 skupinách, token skupiny neobsahuje → použijte app role
        log.warning("AUTH token bez skupin (group overage) – nastavte app role místo skupin")
    return None


_OID_CLAIMS = ("http://schemas.microsoft.com/identity/claims/objectidentifier", "oid")


def object_id(p: dict) -> str | None:
    """Object ID uživatele v Entra (claim oid) – stálé, na rozdíl od UPN, které se může změnit."""
    for c in p.get("claims", []):
        if c.get("typ") in _OID_CLAIMS and c.get("val"):
            return str(c["val"]).strip().lower()
    return None


# --- Společné -----------------------------------------------------------------------

def user_name(request: Request) -> str | None:
    """Čitelné jméno (UPN / e-mail) přihlášeného uživatele – jen pro zobrazení a dohledání, ne jako klíč."""
    return request.headers.get("x-ms-client-principal-name") if MODE == "entra" else None


def user_id(request: Request) -> str | None:
    """Stálé ID přihlášeného uživatele (Entra object ID). Jen v režimu entra, jinak None.
    Bere se z X-MS-CLIENT-PRINCIPAL (claim oid), záložně z X-MS-CLIENT-PRINCIPAL-ID (Easy Auth do ní dává oid).
    Obě hlavičky nastavuje Easy Auth a zvenku je podvrhnout nejde."""
    if MODE != "entra":
        return None
    p = getattr(request.state, "principal", None) or principal(request)
    oid = object_id(p) if p else None
    return oid or (request.headers.get("x-ms-client-principal-id") or "").strip().lower() or None


def role(request: Request) -> str | None:
    """Role nastavená middlewarem (main.auth_middleware)."""
    return getattr(request.state, "role", None)


def require_admin(request: Request) -> None:
    """FastAPI závislost: endpoint jen pro roli Admin."""
    if role(request) != ADMIN:
        log.info("AUTH zakázáno (role %s) %s %s %s", role(request), user_name(request), request.method, request.url.path)
        raise HTTPException(403, "Tuto akci smí provést jen správce (role Admin).")
