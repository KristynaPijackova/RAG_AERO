"""
SharePoint → Blob Storage: zkopíruje soubory z vybraných SharePoint lokalit a složek do Blob Storage
i s metadaty. Index pak srovná stávající synchronizace (app/sync.py) – kopírování ji umí rovnou spustit.

    SharePoint (lokalita / knihovna / složka)
        │  Microsoft Graph, app-only token (client ID + client secret)
        ▼
    Blob Storage  kontejner <zdroj>: <cesta v knihovně>/soubor.pdf                  ← originál, metadata blobu sp_*
                                     <cesta v knihovně>/soubor.pdf.sharepoint.json  ← všechna metadata (sloupce…)
        │  app/sync.py (nové / změněné / smazané podle ETagu blobu)
        ▼
    AI Search index <zdroj>  (stejný název jako kontejner, v registru indexů app/indexy.py)

Každý zdroj z YAML má vlastní kontejner a vlastní index se stejným názvem. Název se odvodí z `name`
(nebo z `container`, je-li uvedený) a normalizuje: malá písmena bez diakritiky, číslice a pomlčky
(„Provoz Směrnice“ → provoz-smernice), 3–63 znaků – to splňuje pravidla kontejneru i indexu.
Kontejner a index se založí při prvním kopírování; index se zapíše do registru indexů s vlastníkem
`sharepoint` = název zdroje (cizí index se stejným názvem scraper nepřevezme). Kdo index v chatu vidí,
určuje `allow` (jako na stránce Indexy; prázdné = jen správci).

Proč Microsoft Graph a ne CSOM / SharePoint REST: SharePoint Online přijímá app-only tokeny z Entra ID
jen s certifikátem, s client secretem je odmítne („Unsupported app only token“). Graph client secret
přijímá. App registrace proto potřebuje **Microsoft Graph → Application permission Sites.Selected**
(+ admin consent); oprávnění Read na lokalitu udělené přes Grant-PnPAzureADAppSitePermission platí
pro Graph i SharePoint.

Konfigurace (které lokality a složky): YAML, viz app/sharepoint.example.yaml. Edituje se na stránce
/sharepoint a ukládá do Blob Storage (_sharepoint/config.yaml). Přístupové údaje jsou v env:
SP_TENANT_ID, SP_CLIENT_ID, SP_CLIENT_SECRET (v Azure z Key Vaultu, infra/modules/app.bicep).

Změny se poznají podle cTag (obsah) a eTag (obsah i metadata) položky na SharePointu, uložených ve stavu
_sharepoint/state.json. Nezměněný soubor se znovu nestahuje; změní-li se jen metadata, přepíše se jen
.sharepoint.json (originál a jeho ETag zůstanou → žádné zbytečné přeindexování).
Mazání: soubor, který z SharePointu zmizel, se smaže z Blob Storage jen tehdy, když se celý zdroj
podařilo projít bez chyby (výpadek nebo chybějící oprávnění tedy nesmaže všechno). Smazat se dají jen
soubory, které scraper sám nahrál (jsou ve stavu) – ručně nahrané dokumenty ve stejné složce zůstanou.

Spouští se: stránka /sharepoint, `python -m scripts.sharepoint`, případně plánovaný Container Apps Job.

📖 Sites.Selected: https://learn.microsoft.com/graph/permissions-selected-overview
📖 driveItem: https://learn.microsoft.com/graph/api/resources/driveitem
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urlparse

from . import azure_clients as az

log = logging.getLogger("rag.sharepoint")

GRAPH = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
TENANT_ID = os.getenv("SP_TENANT_ID", "").strip()
CLIENT_ID = os.getenv("SP_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("SP_CLIENT_SECRET", "").strip()

CONFIG_BLOB = os.getenv("SP_CONFIG_BLOB", "_sharepoint/config.yaml")
CONFIG_FILE = os.getenv("SP_CONFIG_FILE", "").strip()          # lokální YAML (CLI), když v blobu konfigurace není
EXAMPLE_FILE = Path(__file__).parent / "sharepoint.example.yaml"
STATE_BLOB = "_sharepoint/state.json"
RUN_BLOB = "_sharepoint/last_run.json"
META_SUFFIX = ".sharepoint.json"
DOWNLOAD_TIMEOUT = 300
REPORT_LIST_MAX = 300                                           # kolik názvů souborů držet v hlášení na seznam

DEFAULTS = {"library": None, "folders": ["/"], "recursive": True, "extensions": [], "exclude": [],
            "delete_removed": True, "max_file_mb": 200, "metadata_sidecar": True, "doctype": None, "enabled": True,
            "label": None, "allow": None}
NAME_MAX = 60


def slugify(text: str) -> str:
    """Název kontejneru / indexu: malá písmena bez diakritiky, číslice, jednotlivé pomlčky, max 63 znaků."""
    s = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s[:63].rstrip("-")


def _reserved_names() -> set[str]:
    """Kontejnery a indexy, které používá aplikace sama – zdroj SharePointu je nesmí dostat."""
    from . import config as cfg
    names = {az.BLOB_CONTAINER, az.SEARCH_INDEX, cfg.EVAL_CONTAINER, cfg.SETTINGS_CONTAINER,
             os.getenv("RAG_TRAINING_INDEX", "trenink-knihy")}
    return {n for n in names if n}


def configured() -> bool:
    return bool(TENANT_ID and CLIENT_ID and CLIENT_SECRET)


def settings() -> dict:
    """Co je nastavené v env (bez hodnoty secretu) – pro stránku /sharepoint."""
    return {"configured": configured(), "tenant_id": TENANT_ID, "client_id": CLIENT_ID,
            "client_secret": bool(CLIENT_SECRET), "config_blob": CONFIG_BLOB}


# --- Konfigurace (YAML) -----------------------------------------------------------------

def load_config_text() -> tuple[str, str]:
    """(YAML, odkud): blob → SP_CONFIG_FILE → vzor."""
    try:
        data, _, _ = az.download_blob(CONFIG_BLOB)
        return data.decode("utf-8"), "blob"
    except Exception as e:
        if not (getattr(e, "status", None) == 404 or isinstance(e, KeyError)):   # KeyError = testovací maketa
            raise
    if CONFIG_FILE and Path(CONFIG_FILE).is_file():
        return Path(CONFIG_FILE).read_text(encoding="utf-8"), "file"
    return EXAMPLE_FILE.read_text(encoding="utf-8"), "example"


def save_config_text(text: str) -> dict:
    """Ověří a uloží YAML do Blob Storage. Vrací rozparsovanou konfiguraci (ValueError = chyba v YAML)."""
    conf = parse_config(text)
    az.upload_blob(CONFIG_BLOB, text.encode("utf-8"), "application/yaml")
    return conf


def _clean_path(p: str) -> str:
    p = str(p or "").replace("\\", "/").strip().strip("/")
    if any(part in ("..", ".") for part in p.split("/")):
        raise ValueError(f"cesta nesmí obsahovat „..“ ani „.“: {p}")
    return re.sub(r"/{2,}", "/", p)


def parse_config(text: str) -> dict:
    """YAML → {"defaults": {...}, "sources": [zdroj s doplněnými výchozími hodnotami]}. Chyby jako ValueError."""
    import yaml
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"Neplatný YAML: {e}") from None
    if not isinstance(raw, dict):
        raise ValueError("Kořen YAML musí být objekt s klíči defaults a sources.")
    unknown = set(raw) - {"defaults", "sources"}
    if unknown:
        raise ValueError(f"Neznámé klíče v kořeni: {', '.join(sorted(unknown))} (povolené: defaults, sources)")
    defaults = {**DEFAULTS, **(raw.get("defaults") or {})}
    bad = set(defaults) - set(DEFAULTS)
    if bad:
        raise ValueError(f"Neznámé klíče v defaults: {', '.join(sorted(bad))}")
    sources_raw = raw.get("sources") or []
    if not isinstance(sources_raw, list):
        raise ValueError("sources musí být seznam zdrojů (položky začínají „- name: …“).")
    sources, names, conts, errors = [], set(), {}, []
    allowed = set(DEFAULTS) | {"name", "site", "container"}
    reserved = _reserved_names()
    for i, s in enumerate(sources_raw, 1):
        where = f"zdroj č. {i}"
        try:
            if not isinstance(s, dict):
                raise ValueError("musí být objekt (name, site, folders…)")
            where = f"zdroj „{s.get('name') or i}“"
            if "target" in s:
                raise ValueError("target se už nepoužívá – každý zdroj má vlastní kontejner a index; název se odvodí"
                                 " z name, jiný lze zadat klíčem container")
            bad = set(s) - allowed
            if bad:
                raise ValueError(f"neznámé klíče {', '.join(sorted(bad))} (povolené: {', '.join(sorted(allowed))})")
            src = {**defaults, **s}
            name = str(src.get("name") or "").strip()
            if not name or len(name) > NAME_MAX:
                raise ValueError(f"name je povinné (max {NAME_MAX} znaků)")
            if name in names:
                raise ValueError("name se opakuje")
            names.add(name)
            container = slugify(src.get("container") or name)
            if len(container) < 3:
                raise ValueError(f"z {'container' if src.get('container') else 'name'} vychází název kontejneru"
                                 f" „{container}“ – potřeba aspoň 3 písmena nebo číslice")
            if container in reserved:
                raise ValueError(f"kontejner / index „{container}“ používá aplikace sama – zvolte jiné name nebo container")
            if container in conts:
                raise ValueError(f"kontejner / index „{container}“ už má zdroj „{conts[container]}“ – zvolte jiný container")
            conts[container] = name
            allow = src.get("allow")
            if allow is not None:
                allow = [allow] if isinstance(allow, str) else allow
                if not isinstance(allow, list):
                    raise ValueError('allow musí být seznam (app role, object ID skupiny / uživatele, UPN, "*")')
                allow = [str(a).strip() for a in allow if str(a).strip()]
            site = str(src.get("site") or "").strip().rstrip("/")
            u = urlparse(site)
            if u.scheme != "https" or not u.hostname or not u.hostname.endswith(".sharepoint.com"):
                raise ValueError("site musí být URL lokality, např. https://tenant.sharepoint.com/sites/Nazev")
            folders = src.get("folders")
            folders = [folders] if isinstance(folders, str) else (folders or ["/"])
            folders = sorted({_clean_path(f) for f in folders})
            exts = src.get("extensions") or []
            exts = [exts] if isinstance(exts, str) else exts
            exts = sorted({("." + str(e).lower().lstrip(".")) for e in exts if str(e).strip()})
            exclude = src.get("exclude") or []
            exclude = [exclude] if isinstance(exclude, str) else [str(x) for x in exclude]
            try:
                max_mb = float(src.get("max_file_mb") or DEFAULTS["max_file_mb"])
            except (TypeError, ValueError):
                raise ValueError("max_file_mb musí být číslo") from None
            sources.append({
                "name": name, "site": site, "library": (str(src["library"]).strip() or None) if src.get("library") else None,
                "folders": folders, "container": container, "index": container,
                "label": (str(src["label"]).strip() or None) if src.get("label") else None, "allow": allow,
                "recursive": bool(src.get("recursive")),
                "extensions": exts, "exclude": exclude, "delete_removed": bool(src.get("delete_removed")),
                "max_file_mb": max_mb, "metadata_sidecar": bool(src.get("metadata_sidecar")),
                "doctype": (str(src["doctype"]).strip() or None) if src.get("doctype") else None,
                "enabled": bool(src.get("enabled", True)),
            })
        except ValueError as e:
            errors.append(f"{where}: {e}")
    if errors:
        raise ValueError("\n".join(errors))
    return {"defaults": defaults, "sources": sources}


def load_config() -> dict:
    text, origin = load_config_text()
    return parse_config(text) | {"origin": origin}


# --- Microsoft Graph ----------------------------------------------------------------------

_credential = None
_token: tuple[str, float] | None = None
_token_lock = threading.Lock()


def _graph_headers() -> dict[str, str]:
    global _credential, _token
    if not configured():
        raise RuntimeError("SharePoint není nastavený: chybí SP_TENANT_ID, SP_CLIENT_ID nebo SP_CLIENT_SECRET.")
    with _token_lock:
        if _token is None or _token[1] - time.time() < 300:
            if _credential is None:
                from azure.identity import ClientSecretCredential
                _credential = ClientSecretCredential(TENANT_ID, CLIENT_ID, CLIENT_SECRET)
            t = _credential.get_token(GRAPH_SCOPE)
            _token = (t.token, t.expires_on)
    return {"Authorization": f"Bearer {_token[0]}"}


class GraphError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _token_claims() -> dict:
    """Payload aktuálního tokenu (bez ověření podpisu) – jen pro diagnostiku."""
    import base64
    try:
        payload = _token[0].split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception:
        return {}


def _hint_401() -> str:
    # Token jsme od Entra ID dostali (špatný secret / tenant / client ID by selhal už v get_token),
    # Graph ho ale odmítl. Typicky v něm chybí application permission (claim roles).
    c = _token_claims()
    if not c:
        return " – Graph token odmítl: chybí application permission Sites.Selected (Microsoft Graph) s admin consentem?"
    roles = c.get("roles") or []
    info = f" [token: tid={c.get('tid', '?')}, appid={c.get('appid', '?')}, roles={', '.join(roles) or '—'}]"
    if not roles:
        return (" – Graph token odmítl: neobsahuje žádné application permission (roles je prázdné). Přidejte app registraci"
                " Microsoft Graph → Application permission Sites.Selected a udělte admin consent"
                " (Grant admin consent v tenantu, kde je SharePoint). Pozor: Sites.Selected pod „SharePoint“ nestačí,"
                " a Delegated permission také ne." + info)
    return (" – Graph token odmítl: zkontrolujte, že SP_TENANT_ID je tenant, kde je SharePoint, a že je app registrace"
            " v tomto tenantu nainstalovaná (enterprise application / admin consent)." + info)


def _hint(status: int) -> str:
    if status == 401:
        return _hint_401()
    if status == 403:
        return (" – přístup odepřen: app registrace potřebuje Microsoft Graph → Application permission Sites.Selected"
                " s admin consentem a na této lokalitě udělené oprávnění Read (Grant-PnPAzureADAppSitePermission).")
    if status == 404:
        return " – nenalezeno: zkontrolujte URL lokality, název knihovny a cestu ke složce."
    return ""


def _graph(path_or_url: str, params: dict | None = None, *, stream: bool = False, timeout: int = az.TIMEOUT):
    url = path_or_url if path_or_url.startswith("https://") else GRAPH + path_or_url
    r = az._request("Graph", "GET", url, _graph_headers, params=params, timeout=timeout, stream=stream)
    if not r.ok:
        try:
            msg = r.json().get("error", {}).get("message") or r.text[:300]
        except ValueError:
            msg = r.text[:300]
        raise GraphError(r.status_code, f"Graph HTTP {r.status_code}: {msg}{_hint(r.status_code)}")
    return r


def _paged(path: str, params: dict | None = None):
    url, p = path, params
    while url:
        data = _graph(url, p).json()
        yield from data.get("value", [])
        url, p = data.get("@odata.nextLink"), None          # nextLink už parametry obsahuje


def resolve_site(site_url: str) -> dict:
    """URL lokality → {id, name, displayName, webUrl}."""
    u = urlparse(site_url)
    path = unquote(u.path).strip("/")
    ref = f"/sites/{u.hostname}:/{quote(path)}" if path else f"/sites/{u.hostname}"
    return _graph(ref, {"$select": "id,name,displayName,webUrl"}).json()


def resolve_drive(site_id: str, library: str | None) -> dict:
    """Knihovna dokumentů podle zobrazovaného názvu („Dokumenty“) nebo názvu v URL („Shared Documents“)."""
    if not library:
        return _graph(f"/sites/{site_id}/drive", {"$select": "id,name,webUrl,driveType"}).json()
    drives = list(_paged(f"/sites/{site_id}/drives", {"$select": "id,name,webUrl,driveType"}))
    want = library.strip().lower()
    for d in drives:
        url_name = unquote(urlparse(d.get("webUrl", "")).path.rstrip("/").rsplit("/", 1)[-1]).lower()
        if want in ((d.get("name") or "").lower(), url_name):
            return d
    raise GraphError(404, f"Knihovna „{library}“ na lokalitě není. Dostupné: "
                          + ", ".join(d.get("name", "?") for d in drives))


def get_folder(drive_id: str, folder: str) -> dict:
    ref = f"/drives/{drive_id}/root" if not folder else f"/drives/{drive_id}/root:/{quote(folder)}"
    item = _graph(ref, {"$select": "id,name,folder,file,webUrl"}).json()
    if "folder" not in item:
        raise GraphError(400, f"„{folder}“ není složka.")
    return item


def walk(drive_id: str, folder_id: str, folder_path: str, recursive: bool):
    """Soubory ve složce (a podsložkách): (cesta v knihovně, driveItem)."""
    stack = [(folder_id, folder_path)]
    while stack:
        fid, fpath = stack.pop()
        for it in _paged(f"/drives/{drive_id}/items/{fid}/children", {"$top": "999"}):
            path = f"{fpath}/{it['name']}" if fpath else it["name"]
            if "folder" in it:
                if recursive:
                    stack.append((it["id"], path))
            elif "file" in it:
                yield path, it


def item_with_fields(drive_id: str, item_id: str) -> dict:
    """driveItem včetně listItem.fields (sloupce knihovny, i vlastní)."""
    return _graph(f"/drives/{drive_id}/items/{item_id}", {"$expand": "listItem($expand=fields)"}).json()


def download(drive_id: str, item_id: str) -> bytes:
    # /content vrací 302 na předem podepsanou URL (*.sharepoint.com); requests při změně hostitele
    # hlavičku Authorization zahodí, takže token neodchází jinam.
    return _graph(f"/drives/{drive_id}/items/{item_id}/content", timeout=DOWNLOAD_TIMEOUT).content


# --- Metadata ------------------------------------------------------------------------------

def _who(identity_set: dict | None) -> str:
    u = (identity_set or {}).get("user") or {}
    return u.get("email") or u.get("displayName") or ""


def blob_metadata(src: dict, site: dict, drive: dict, path: str, item: dict) -> dict[str, str]:
    """Krátká metadata k blobu (x-ms-meta-*, celkem max. 8 kB). Všechno ostatní je v .sharepoint.json."""
    meta = {
        "sp_source": src["name"], "sp_site": site.get("webUrl", src["site"]), "sp_library": drive.get("name", ""),
        "sp_path": path, "sp_drive_id": drive["id"], "sp_item_id": item["id"],
        "sp_etag": item.get("eTag", ""), "sp_ctag": item.get("cTag", ""), "sp_url": item.get("webUrl", ""),
        "sp_created": item.get("createdDateTime", ""), "sp_modified": item.get("lastModifiedDateTime", ""),
        "sp_created_by": _who(item.get("createdBy")), "sp_modified_by": _who(item.get("lastModifiedBy")),
    }
    if src.get("doctype"):
        meta["doctype"] = src["doctype"]                 # app/sync.py → rag.ingest(doc_type=…)
    return {k: str(v)[:1000] for k, v in meta.items() if v}


def sidecar(src: dict, site: dict, drive: dict, path: str, item: dict, blob_name: str) -> dict:
    """Všechna dostupná metadata: driveItem (bez dočasné URL ke stažení) + sloupce knihovny."""
    clean = {k: v for k, v in item.items() if not k.startswith("@microsoft.graph.downloadUrl") and k != "listItem"}
    li = item.get("listItem") or {}
    fields = {k: v for k, v in (li.get("fields") or {}).items() if not k.startswith("@odata")}
    return {
        "blob": blob_name, "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": src["name"],
        "site": {k: site.get(k) for k in ("id", "name", "displayName", "webUrl")},
        "library": {k: drive.get(k) for k in ("id", "name", "webUrl", "driveType")},
        "path": path, "item": clean,
        "list_item": {k: li.get(k) for k in ("id", "eTag", "webUrl", "contentType", "createdDateTime",
                                              "lastModifiedDateTime", "createdBy", "lastModifiedBy") if k in li},
        "fields": fields,
    }


# --- Stav a hlášení ------------------------------------------------------------------------

def _load_json(name: str) -> dict:
    try:
        data, _, _ = az.download_blob(name)
        return json.loads(data or b"{}")
    except Exception:
        return {}


def _save_json(name: str, data: dict) -> None:
    az.upload_blob(name, json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"), "application/json")


def _matches(path: str, src: dict) -> str | None:
    """Důvod přeskočení podle filtrů, None = brát."""
    if src["extensions"] and PurePosixPath(path).suffix.lower() not in src["extensions"]:
        return "přípona"
    for pat in src["exclude"]:
        if fnmatch.fnmatch(path, pat) or fnmatch.fnmatch(PurePosixPath(path).name, pat):
            return f"exclude {pat}"
    return None


def _cap(report: dict) -> dict:
    """Seznamy souborů v hlášení oříznout (počty zůstanou)."""
    for s in report.get("sources", []):
        for k in ("new", "updated", "meta_only", "deleted", "skipped", "errors"):
            if isinstance(s.get(k), list) and len(s[k]) > REPORT_LIST_MAX:
                s[f"{k}_more"] = len(s[k]) - REPORT_LIST_MAX
                s[k] = s[k][:REPORT_LIST_MAX]
    return report


# --- Kopírování ------------------------------------------------------------------------------

_run_lock = threading.Lock()
_progress: dict = {"running": False}


def _copy_source(src: dict, state: dict, dry_run: bool) -> dict:
    rep = {"name": src["name"], "site": src["site"], "container": src["container"], "index": src["index"],
           "files": 0, "unchanged": 0,
           "new": [], "updated": [], "meta_only": [], "deleted": [], "skipped": [], "errors": []}
    complete = True
    seen: set[str] = set()
    try:
        site = resolve_site(src["site"])
        drive = resolve_drive(site["id"], src["library"])
    except Exception as e:
        rep["errors"].append({"where": "lokalita/knihovna", "error": str(e)[:500]})
        return rep
    for folder in src["folders"]:
        try:
            f = get_folder(drive["id"], folder)
            files = list(walk(drive["id"], f["id"], folder, src["recursive"]))
        except Exception as e:
            complete = False
            rep["errors"].append({"where": f"složka /{folder}", "error": str(e)[:500]})
            continue
        for path, it in files:
            rep["files"] += 1
            blob = az.make_source(src["container"], path)       # "<kontejner>::<cesta>"
            _progress.update(current=blob, done=_progress.get("done", 0) + 1)
            why = _matches(path, src)
            if why:
                rep["skipped"].append({"file": path, "reason": why})
                continue
            seen.add(blob)
            size_mb = (it.get("size") or 0) / 1_048_576
            if size_mb > src["max_file_mb"]:
                rep["skipped"].append({"file": path, "reason": f"{size_mb:.0f} MB > max_file_mb {src['max_file_mb']:g}"})
                continue
            prev = state.get(blob) or {}
            same_content = prev.get("ctag") == it.get("cTag") and prev.get("item_id") == it["id"]
            if same_content and prev.get("etag") == it.get("eTag"):
                rep["unchanged"] += 1
                continue
            kind = "meta_only" if same_content else ("updated" if prev else "new")
            if dry_run:
                rep[kind].append(path)
                continue
            try:
                full = item_with_fields(drive["id"], it["id"])
                if kind != "meta_only":
                    data = download(drive["id"], it["id"])
                    mime = (full.get("file") or {}).get("mimeType") or "application/octet-stream"
                    az.upload_blob(blob, data, mime, metadata=blob_metadata(src, site, drive, path, full))
                if src["metadata_sidecar"]:
                    _save_json(blob + META_SUFFIX, sidecar(src, site, drive, path, full, blob))
                state[blob] = {"source": src["name"], "drive_id": drive["id"], "item_id": it["id"],
                               "etag": full.get("eTag"), "ctag": full.get("cTag"), "size": full.get("size"),
                               "modified": full.get("lastModifiedDateTime"), "url": full.get("webUrl")}
                rep[kind].append(path)
            except Exception as e:
                log.exception("sharepoint %s", blob)
                rep["errors"].append({"where": path, "error": str(e)[:500]})
    # Smazané na SharePointu (jen soubory tohoto zdroje, jen po úplném průchodu)
    mine = [b for b, v in state.items() if v.get("source") == src["name"] and b not in seen]
    if mine and src["delete_removed"]:
        if not complete:
            rep["errors"].append({"where": "mazání", "error": f"{len(mine)} souborů k odstranění, ale zdroj se nepodařilo "
                                                          "projít celý – nic se nemaže."})
        else:
            for b in mine:
                if not dry_run:
                    try:
                        az.delete_blob(b)
                        az.delete_blob(b + META_SUFFIX)
                        state.pop(b, None)
                    except Exception as e:
                        rep["errors"].append({"where": b, "error": str(e)[:500]})
                        continue
                rep["deleted"].append(az.split_source(b)[1])
    return rep


def ensure_target(src: dict) -> dict:
    """Založí kontejner a index zdroje (pokud nejsou) a zapíše index do registru (app/indexy.py).
    Index, který v registru je a nezaložil ho scraper, nepřevezme (ValueError)."""
    from . import indexy
    name = src["container"]
    created = []
    if name not in indexy.containers():
        created.append("kontejner")
    indexy.create_container(name)                        # PUT kontejneru je idempotentní
    info = indexy.load(force=True)["indexes"].get(name)
    if info is None:
        r = indexy.create(name, label=src["label"] or src["name"], allow=src["allow"] or [],
                          containers=[name], user=f"sharepoint:{src['name']}")
        created.append("index (převzat ze služby)" if r.get("existed") else "index")
    elif not info.get("sharepoint"):
        raise ValueError(f"Index {name} už v aplikaci je a nezaložil ho SharePoint scraper – zvolte zdroji jiný"
                         " container (nebo index odeberte na stránce Indexy).")

    def fn(reg):
        i = reg["indexes"][name]
        i["sharepoint"] = src["name"]
        if name not in i.setdefault("containers", []):
            i["containers"].append(name)
        if src["label"]:
            i["label"] = src["label"]
        if src["allow"] is not None:
            i["allow"] = list(src["allow"])
    indexy._edit(fn)
    if created:
        log.info("SHAREPOINT zdroj %s: založeno %s (%s)", src["name"], ", ".join(created), name)
    return {"created": created}


def _target_exists(src: dict) -> dict:
    """Pro plán nanečisto a test: existuje kontejner / index zdroje, a patří scraperu?"""
    from . import indexy
    try:
        reg = indexy.load()
        info = reg["indexes"].get(src["index"])
        return {"container_exists": src["container"] in reg["containers"], "index_exists": info is not None,
                "index_foreign": bool(info is not None and not info.get("sharepoint"))}
    except Exception as e:
        return {"target_error": str(e)[:300]}


def run(dry_run: bool = False, only: list[str] | None = None, then_sync: bool = False) -> dict:
    """Projde všechny zapnuté zdroje (nebo jen `only`) a zkopíruje změny. dry_run = jen plán."""
    if not _run_lock.acquire(blocking=False):
        raise RuntimeError("Kopírování ze SharePointu už běží.")
    t0 = time.time()
    try:
        _progress.clear()
        _progress.update(running=True, dry_run=dry_run, started=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                         done=0, current="", source="")
        conf = load_config()
        state = _load_json(STATE_BLOB)
        report = {"started": _progress["started"], "dry_run": dry_run, "config_origin": conf["origin"], "sources": []}
        for src in conf["sources"]:
            if not src["enabled"] or (only and src["name"] not in only):
                continue
            _progress["source"] = src["name"]
            if dry_run:
                target = _target_exists(src)
            else:
                try:
                    target = ensure_target(src)
                except Exception as e:
                    log.exception("sharepoint %s: kontejner / index", src["name"])
                    report["sources"].append({"name": src["name"], "site": src["site"], "container": src["container"],
                                              "index": src["index"], "files": 0, "unchanged": 0, "new": [], "updated": [],
                                              "meta_only": [], "deleted": [], "skipped": [],
                                              "errors": [{"where": "kontejner / index", "error": str(e)[:500]}]})
                    continue
            report["sources"].append(_copy_source(src, state, dry_run) | target)
            if not dry_run:
                _save_json(STATE_BLOB, state)               # průběžně, ať se při pádu neztratí hotová práce
        known = {s["name"] for s in conf["sources"]}
        orphans: dict[str, int] = {}
        for v in state.values():
            if v.get("source") not in known:
                orphans[v.get("source")] = orphans.get(v.get("source"), 0) + 1
        report["orphaned"] = orphans                        # zdroje odebrané z konfigurace – soubory v úložišti zůstaly
        changed = sum(len(s["new"]) + len(s["updated"]) + len(s["deleted"]) for s in report["sources"])
        report["changed"] = changed
        to_sync = [s["index"] for s in report["sources"] if s["new"] or s["updated"] or s["deleted"]]
        if then_sync and not dry_run and to_sync:
            report["sync"] = _sync_indexes(to_sync)
        report["seconds"] = round(time.time() - t0, 1)
        report["finished"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        report = _cap(report)
        if not dry_run:
            try:
                _save_json(RUN_BLOB, report)
            except Exception:
                log.exception("uložení hlášení")
        log.info("SHAREPOINT %s", json.dumps({"dry_run": dry_run, "changed": changed, "seconds": report["seconds"],
                                               "errors": sum(len(s["errors"]) for s in report["sources"])}))
        _progress["last"] = report
        return report
    finally:
        _progress["running"] = False
        _run_lock.release()


def _sync_indexes(names: list[str]) -> dict:
    """Synchronizace jen indexů zdrojů, ve kterých se něco změnilo. Součty + rozpad by_index."""
    from . import sync
    out: dict = {"add": 0, "update": 0, "delete": 0, "errors": [], "by_index": {}}
    for name in names:
        _progress["source"], _progress["current"] = name, f"synchronizace indexu {name}"
        try:
            r = sync.sync(index=name)
            counts = {k: len(r.get(k) or []) for k in ("add", "update", "delete", "adopt", "skipped")}
            out["by_index"][name] = counts
            for k in ("add", "update", "delete"):
                out[k] += counts[k]
            out["errors"] += [{**e, "index": name} for e in r.get("errors", [])]
        except Exception as e:
            log.exception("sharepoint → sync %s", name)
            out["by_index"][name] = {"error": str(e)[:500]}
            out["errors"].append({"index": name, "file": "", "error": str(e)[:500]})
    out["errors"] = out["errors"][:50]
    return out


def start_background(dry_run: bool = False, only: list[str] | None = None, then_sync: bool = False) -> None:
    """Spustí run() ve vlákně (kopírování může trvat dlouho). Stav: status()."""
    if _run_lock.locked():
        raise RuntimeError("Kopírování ze SharePointu už běží.")

    def _target():
        try:
            run(dry_run=dry_run, only=only, then_sync=then_sync)
        except Exception as e:
            log.exception("sharepoint run")
            _progress["last"] = {"error": str(e)[:500], "dry_run": dry_run,
                                 "finished": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    _progress.update(running=True)
    threading.Thread(target=_target, name="sharepoint-copy", daemon=True).start()


def status() -> dict:
    """Běží-li kopírování, jeho průběh; jinak poslední hlášení (z paměti, nebo z Blob Storage)."""
    st = {k: v for k, v in _progress.items() if k != "last"}
    st["running"] = bool(_progress.get("running"))
    st["last"] = _progress.get("last") or _load_json(RUN_BLOB) or None
    return st


def test_connection() -> list[dict]:
    """Pro každý zdroj: najde lokalitu, knihovnu a složky (nic nekopíruje)."""
    out = []
    for src in load_config()["sources"]:
        r = {"name": src["name"], "site": src["site"], "enabled": src["enabled"], "ok": False, "folders": [],
             "container": src["container"], "index": src["index"], **_target_exists(src)}
        try:
            site = resolve_site(src["site"])
            r["site_title"] = site.get("displayName")
            drive = resolve_drive(site["id"], src["library"])
            r["library"] = drive.get("name")
            ok = True
            for folder in src["folders"]:
                try:
                    get_folder(drive["id"], folder)
                    r["folders"].append({"folder": "/" + folder, "ok": True})
                except Exception as e:
                    ok = False
                    r["folders"].append({"folder": "/" + folder, "ok": False, "error": str(e)[:300]})
            r["ok"] = ok
        except Exception as e:
            r["error"] = str(e)[:500]
        out.append(r)
    return out


# --- API pro stránku /sharepoint (jen Admin) --------------------------------------------------

# Importy pro API na úrovni modulu: s `from __future__ import annotations` FastAPI typy hledá v globálech modulu.
from fastapi import APIRouter, Depends, HTTPException, Request  # noqa: E402
from pydantic import BaseModel  # noqa: E402


class ConfigBody(BaseModel):
    yaml: str


class RunBody(BaseModel):
    dry_run: bool = False
    then_sync: bool = True
    only: list[str] | None = None


def _router():
    from . import auth

    router = APIRouter(prefix="/api/sharepoint", dependencies=[Depends(auth.require_admin)])

    @router.get("/config")
    def get_config():
        text, origin = load_config_text()
        try:
            parsed, error = parse_config(text), None
        except ValueError as e:
            parsed, error = None, str(e)
        return {"yaml": text, "origin": origin, "parsed": parsed, "error": error, "settings": settings()}

    @router.post("/config/validate")
    def validate(body: ConfigBody):
        try:
            return {"ok": True, "parsed": parse_config(body.yaml)}
        except ValueError as e:
            return {"ok": False, "error": str(e)}

    @router.put("/config")
    def put_config(body: ConfigBody, request: Request):
        try:
            parsed = save_config_text(body.yaml)
        except ValueError as e:
            raise HTTPException(422, str(e))
        log.info("SHAREPOINT config uložil %s (%d zdrojů)", auth.user_name(request), len(parsed["sources"]))
        return {"ok": True, "parsed": parsed}

    @router.post("/test")
    def test():
        if not configured():
            raise HTTPException(400, "Chybí SP_TENANT_ID, SP_CLIENT_ID nebo SP_CLIENT_SECRET.")
        try:
            return test_connection()
        except ValueError as e:
            raise HTTPException(422, str(e))

    @router.post("/run")
    def start(body: RunBody, request: Request):
        if not configured():
            raise HTTPException(400, "Chybí SP_TENANT_ID, SP_CLIENT_ID nebo SP_CLIENT_SECRET.")
        try:
            load_config()                                   # chyba v YAML hned, ne až ve vlákně
            start_background(dry_run=body.dry_run, only=body.only, then_sync=body.then_sync)
        except ValueError as e:
            raise HTTPException(422, str(e))
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        log.info("SHAREPOINT spustil %s %s", auth.user_name(request), body.model_dump())
        return {"started": True}

    @router.get("/status")
    def get_status():
        return status()

    return router


router = _router()
