"""
Historie konverzací: Azure Cosmos DB for NoSQL (serverless), bez nastavení jen v paměti aplikace.

Uživatel (userId = partition key, určuje main._history_user):
  AUTH_MODE=entra  – "entra:<object ID>" přihlášeného uživatele z Entra ID (stálé, z podepsané cookie – nejde podvrhnout).
                     Čitelné jméno (UPN) je v poli userName – jen pro dohledání, klíčem není.
  basic / off      – "client:<náhodné ID prohlížeče>" (hlavička X-Client-Id z localStorage). Každý vidí jen svou
                     historii, ale není to zabezpečení proti útoku – ID jde podvrhnout.

Kontejner `conversations`, partition key /userId, dva typy záznamů:
  conv  – souhrn pro seznam:  {id: <convId>, userId, userName, type: "conv", title, created, updated, turns}
  turn  – jedna otázka:       {id: <convId>-0001, userId, userName, type: "turn", convId, turn, ts, question, answer,
                               mode, citations, check, settings, rating}
Záznamy se mažou samy po RAG_HISTORY_TTL_DAYS (TTL kontejneru nastavuje infra/modules/cosmos.bicep).

📖 Python SDK: https://learn.microsoft.com/azure/cosmos-db/nosql/quickstart-python
📖 Entra ID místo klíčů: https://learn.microsoft.com/azure/cosmos-db/how-to-setup-rbac
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timezone

from . import config as cfg

log = logging.getLogger("rag")

CLIENT_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
CONV_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
MAX_TEXT = 4000            # celý text úryvku v citaci (pro náhled se zvýrazněním) – oříznutý kvůli velikosti záznamu
# Pole odpovědi pro statistiky (app/statistiky.py) – bez textů úryvků, ty jsou velké
STAT_FIELDS = ("id", "userId", "convId", "turn", "ts", "question", "mode", "settings", "rating", "rated",
               "reason", "reason_document", "comment", "eval", "usage", "timing", "no_answer")

# Odpověď typu „nevím“: model v úryvcích odpověď nenašel (systémový prompt mu to ukládá říct otevřeně).
# Hledá se jen na začátku odpovědi – věta „… údaj o X v dokumentech není“ na konci dlouhé odpovědi je jen doplněk.
_WHERE = r"(úryv\w*|dokument\w*|podklad\w*|zdroj\w*|předpis\w*|text\w*)"
NO_ANSWER = re.compile(
    r"\bnevím\b"
    r"|\bnemohu\b(\s+\S+){0,4}\s+odpovědět"
    r"|\bnemám\b(\s+\S+){0,3}\s+(informac|údaj|podklad)"
    r"|\b(nenašel|nenašla|nenašli|nenalezl\w*|nedohledal\w*)\b"
    r"|\bnelze\b(\s+\S+){0,4}\s+(najít|dohledat|zjistit|určit|odpovědět|říct)"
    r"|\b" + _WHERE + r"(\s+\S+){0,4}\s+(neobsahuj\w*|neuvád\w*|neřeš\w*)"
    r"|\b(informac\w*|odpověď|údaj\w*)\b(\s+\S+){0,5}\s+v\s+(\S+\s+){0,2}" + _WHERE + r"\s+(\S+\s+){0,2}(není|nejsou|chybí|nenacház\w*)"
    r"|\bv\s+(\S+\s+){0,2}" + _WHERE + r"\s+(\S+\s+){0,3}(není|nejsou|chybí|nenacház\w*)\b",
    re.IGNORECASE)
NO_ANSWER_HEAD = 250


def is_no_answer(answer: str | None, citations: list | None = None) -> bool:
    """Odpověď „nevím“ – bez zdrojů, nebo přiznání, že informace v úryvcích není (na začátku odpovědi)."""
    text = (answer or "").strip()
    if not text or not citations:
        return True
    return bool(NO_ANSWER.search(text[:NO_ANSWER_HEAD]))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# =============================================================================
# Úložiště
# =============================================================================

class MemoryStore:
    """Historie v paměti procesu (lokální vývoj, testy, prostředí bez Cosmos DB). Po restartu zmizí."""
    kind = "memory"

    def __init__(self):
        self._docs: dict[tuple[str, str], dict] = {}
        self._lock = threading.Lock()

    def get(self, user: str, doc_id: str) -> dict | None:
        d = self._docs.get((user, doc_id))
        return dict(d) if d else None

    def upsert(self, doc: dict) -> None:
        with self._lock:
            self._docs[(doc["userId"], doc["id"])] = dict(doc)

    def conversations(self, user: str, limit: int) -> list[dict]:
        out = [d for (u, _), d in self._docs.items() if u == user and d.get("type") == "conv"]
        return sorted(out, key=lambda d: d["updated"], reverse=True)[:limit]

    def turns(self, user: str, conv_id: str) -> list[dict]:
        out = [d for (u, _), d in self._docs.items() if u == user and d.get("type") == "turn" and d.get("convId") == conv_id]
        return sorted(out, key=lambda d: d["turn"])

    def delete(self, user: str, doc_id: str) -> None:
        with self._lock:
            self._docs.pop((user, doc_id), None)

    def rated(self, rating: str, limit: int) -> list[dict]:
        out = [d for d in self._docs.values() if d.get("type") == "turn" and d.get("rating") == rating]
        return sorted(out, key=lambda d: d.get("rated") or d.get("ts") or "", reverse=True)[:limit]

    def turns_since(self, since: str) -> list[dict]:
        out = []
        for d in self._docs.values():
            if d.get("type") == "turn" and (d.get("ts") or "") >= since:
                out.append({**{k: d.get(k) for k in STAT_FIELDS},
                            "sources": [c.get("source") for c in d.get("citations") or []],
                            "check_status": (d.get("check") or {}).get("status"),
                            "answer_len": len(d.get("answer") or ""),
                            "answer": d.get("answer") if d.get("rating") == "down" else None,
                            "follow_up": bool((d.get("query") or {}).get("follow_up")),
                            "standalone": (d.get("query") or {}).get("query")})
        return out


class CosmosStore:
    """Cosmos DB přes SDK azure-cosmos a managed identitu aplikace (DefaultAzureCredential, žádné klíče)."""
    kind = "cosmos"

    def __init__(self, endpoint: str):
        from azure.cosmos import CosmosClient
        from azure.identity import DefaultAzureCredential
        client = CosmosClient(endpoint, credential=DefaultAzureCredential())
        self._c = client.get_database_client(cfg.COSMOS_DATABASE).get_container_client(cfg.COSMOS_CONTAINER)

    def get(self, user: str, doc_id: str) -> dict | None:
        from azure.cosmos import exceptions
        try:
            return self._c.read_item(item=doc_id, partition_key=user)
        except exceptions.CosmosResourceNotFoundError:
            return None

    def upsert(self, doc: dict) -> None:
        self._c.upsert_item(doc)

    def conversations(self, user: str, limit: int) -> list[dict]:
        q = ("SELECT TOP @n c.id, c.title, c.created, c.updated, c.turns FROM c "
             "WHERE c.type = 'conv' ORDER BY c.updated DESC")
        return list(self._c.query_items(q, parameters=[{"name": "@n", "value": limit}], partition_key=user))

    def turns(self, user: str, conv_id: str) -> list[dict]:
        q = "SELECT * FROM c WHERE c.type = 'turn' AND c.convId = @id ORDER BY c.turn"
        return list(self._c.query_items(q, parameters=[{"name": "@id", "value": conv_id}], partition_key=user))

    def rated(self, rating: str, limit: int) -> list[dict]:
        """Hodnocené odpovědi všech uživatelů (dotaz přes partition – jen pro admina, řídce)."""
        q = ("SELECT TOP @n * FROM c WHERE c.type = 'turn' AND c.rating = @r ORDER BY c.ts DESC")
        return list(self._c.query_items(q, parameters=[{"name": "@n", "value": limit}, {"name": "@r", "value": rating}],
                                        enable_cross_partition_query=True))

    def turns_since(self, since: str) -> list[dict]:
        """Odpovědi všech uživatelů od `since` (ISO UTC) pro statistiky – jen potřebná pole, bez textů úryvků."""
        fields = ", ".join(f"c.{k}" for k in STAT_FIELDS)
        q = (f"SELECT {fields}, ARRAY(SELECT VALUE x.source FROM x IN c.citations) AS sources, "
             "c.check.status AS check_status, LENGTH(c.answer) AS answer_len, "
             "(c.rating = 'down' ? c.answer : null) AS answer, c.query.follow_up AS follow_up, c.query['query'] AS standalone "
             "FROM c WHERE c.type = 'turn' AND c.ts >= @since")
        return list(self._c.query_items(q, parameters=[{"name": "@since", "value": since}],
                                        enable_cross_partition_query=True))

    def delete(self, user: str, doc_id: str) -> None:
        from azure.cosmos import exceptions
        try:
            self._c.delete_item(item=doc_id, partition_key=user)
        except exceptions.CosmosResourceNotFoundError:
            pass


_store = None
_store_lock = threading.Lock()


def store():
    """Úložiště podle konfigurace: AZURE_COSMOS_ENDPOINT → Cosmos DB, jinak paměť."""
    global _store
    with _store_lock:
        if _store is None:
            if cfg.COSMOS_ENDPOINT:
                try:
                    _store = CosmosStore(cfg.COSMOS_ENDPOINT)
                    log.info("Historie konverzací: Cosmos DB %s", cfg.COSMOS_ENDPOINT)
                except Exception as e:                     # chybějící SDK / špatný endpoint → aplikace běží dál
                    log.warning("Cosmos DB nedostupná (%s), historie jen v paměti", e)
                    _store = MemoryStore()
            else:
                _store = MemoryStore()
        return _store


def backend() -> str:
    return store().kind


# =============================================================================
# Operace
# =============================================================================

def _citation(c: dict) -> dict:
    keep = {k: c.get(k) for k in ("n", "source", "page", "doc_type", "snippet", "score", "llm_score", "validity")}
    keep["text"] = (c.get("text") or "")[:MAX_TEXT]
    return keep


def save_turn(user: str, conv_id: str, question: str, result: dict, settings: dict | None = None,
              user_name: str | None = None) -> int:
    """Uloží otázku a odpověď (vč. zdrojů a výsledku kontroly). Vrací pořadí otázky v konverzaci (1, 2, …).
    user_name – čitelné jméno (UPN) pro dohledání v Cosmos DB; klíčem je `user`."""
    st = store()
    conv = st.get(user, conv_id) or {"id": conv_id, "userId": user, "type": "conv", "created": _now(), "turns": 0,
                                     "title": " ".join(question.split())[:80]}
    turn = int(conv.get("turns", 0)) + 1
    st.upsert({"id": f"{conv_id}-{turn:04d}", "userId": user, "userName": user_name, "type": "turn", "convId": conv_id,
               "turn": turn, "ts": _now(),
               "question": question, "answer": result.get("answer", ""), "mode": result.get("mode", ""),
               "citations": [_citation(c) for c in result.get("citations") or []],
               "check": result.get("check"), "query": result.get("query"), "followups": result.get("followups"), "settings": settings or {}, "rating": None,
               "no_answer": is_no_answer(result.get("answer"), result.get("citations")), **_ops(result.get("_ops"))})
    conv.update(turns=turn, updated=_now(), userName=user_name or conv.get("userName"))
    st.upsert(conv)
    return turn


def _ops(ops: dict | None) -> dict:
    """Provozní údaje odpovědi pro statistiky: tokeny podle modelu, latence v ms. Cena se neukládá – počítá se
    při zobrazení podle aktuálního ceníku (app/cenik.py), aby se oprava ceníku projevila i zpětně."""
    if not ops:
        return {}
    u = ops.get("usage") or {}
    usage = {k: u.get(k, 0) for k in ("prompt", "completion", "calls")}
    usage["models"] = {m: dict(v) for m, v in (u.get("models") or {}).items()}
    return {"usage": usage, "timing": dict(ops.get("timing") or {})}


def list_conversations(user: str, limit: int = 50) -> list[dict]:
    return [{k: c.get(k) for k in ("id", "title", "created", "updated", "turns")} for c in store().conversations(user, limit)]


def get_conversation(user: str, conv_id: str) -> dict | None:
    st = store()
    conv = st.get(user, conv_id)
    if not conv or conv.get("type") != "conv":
        return None
    turns = [{k: t.get(k) for k in ("turn", "ts", "question", "answer", "mode", "citations", "check", "query", "followups", "rating",
                                    "reason", "reason_document", "comment")}
             for t in st.turns(user, conv_id)]
    return {"id": conv_id, "title": conv.get("title"), "created": conv.get("created"), "updated": conv.get("updated"),
            "turns": turns}


def delete_conversation(user: str, conv_id: str) -> bool:
    st = store()
    if not st.get(user, conv_id):
        return False
    for t in st.turns(user, conv_id):
        st.delete(user, t["id"])
    st.delete(user, conv_id)
    return True


def set_rating(user: str, conv_id: str, turn: int, rating: str, comment: str | None = None,
               reason: str | None = None, document: str | None = None) -> bool:
    st = store()
    doc = st.get(user, f"{conv_id}-{turn:04d}")
    if not doc:
        return False
    doc.update(rating=rating, comment=comment, reason=reason, reason_document=document, rated=_now())
    st.upsert(doc)
    return True


# =============================================================================
# Zpětná vazba → evaluační sada (stránka /evaluace, jen admin)
# =============================================================================

REASONS = {"wrong_info": "správný dokument, špatná / neúplná informace", "wrong_doc": "špatný dokument",
           "missing": "odpověď chybí, i když v dokumentech je", "other": "jiné"}


def feedback_candidates(limit: int = 100) -> list[dict]:
    """Odpovědi hodnocené 👎 (nejnovější první) jako kandidáti na testovací scénáře. Jméno uživatele se nevrací;
    `key` = „userId|id záznamu“ pro mark_in_eval. U navazující otázky `standalone` = samostatný přepis otázky."""
    out = []
    for t in store().rated("down", limit):
        q = t.get("query") or {}
        cited = []
        for c in t.get("citations") or []:
            if c.get("source") and c["source"] not in cited:
                cited.append(c["source"])
        out.append({"key": f"{t.get('userId')}|{t.get('id')}", "ts": t.get("rated") or t.get("ts"),
                    "question": t.get("question") or "", "answer": t.get("answer") or "",
                    "standalone": q.get("query") if q.get("follow_up") else None, "turn": t.get("turn"),
                    "reason": t.get("reason"), "reason_label": REASONS.get(t.get("reason") or "", ""),
                    "document": t.get("reason_document"), "comment": t.get("comment"), "cited": cited[:5],
                    "eval": t.get("eval")})
    return out


def mark_in_eval(key: str, info: dict) -> bool:
    """Poznamená u záznamu odpovědi, do které sady a pod jakým číslem byla převzata."""
    user, _, doc_id = key.partition("|")
    st = store()
    doc = st.get(user, doc_id) if user and doc_id else None
    if not doc:
        return False
    doc["eval"] = info
    st.upsert(doc)
    return True
