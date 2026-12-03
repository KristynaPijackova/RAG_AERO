"""
Statistiky využívání (stránka /statistiky) – počítají se z historie konverzací (app/history.py: Cosmos DB, jinak paměť).

Dvě úrovně:
  summary(...)  – pro všechny přihlášené: jen souhrnná čísla (počty dotazů, aktivních uživatelů, spokojenost,
                  aktivita po dnech a hodinách, nejčastěji citované dokumenty) + „vaše aktivita“. Žádné texty otázek.
  detail(...)   – jen Admin: navíc anonymní přehled uživatelů (Uživatel 1, 2, … podle aktivity – bez jmen a ID,
                  pořadí se mezi obdobími nezachovává), odpovědi hodnocené 👎 s důvody, otázky bez nalezených zdrojů,
                  opakované otázky, nastavení vyhledávání, výsledky kontroly odpovědí, dokumenty u špatných odpovědí.

Provoz (Admin): latence (search_ms = zdroje nalezeny, first_ms = první text odpovědi, total_ms = hotovo), tokeny
a odhad ceny podle ceníku (app/cenik.py – počítá se při zobrazení, změna ceníku platí i zpětně), podíl odpovědí „nevím“ (history.is_no_answer – heuristika nad textem),
podíl 👎. Ukládá se ke každé odpovědi od nasazení této verze; starší záznamy tyto údaje nemají.
topics(...)     – nejčastější témata: shlukování otázek (embeddingy + k-means) a pojmenování shluků malým modelem.
                  Počítá se na vyžádání (tlačítko na stránce), výsledek se drží v paměti.

Omezení: počítají se jen otázky uložené do historie (chat s conversation_id). Smazaná konverzace ze statistik zmizí,
záznamy starší než RAG_HISTORY_TTL_DAYS také. V režimu basic / off je „uživatel“ = prohlížeč (X-Client-Id).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from . import cenik
from . import prompty
from . import history

log = logging.getLogger("rag")

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Prague")
except Exception:                                   # bez databáze časových pásem (balíček tzdata) → UTC
    TZ = timezone.utc

CACHE_SECONDS = 60
_cache: dict[int, tuple[float, list[dict]]] = {}
_lock = threading.Lock()


def _turns(days: int) -> list[dict]:
    """Odpovědi za posledních `days` dní; krátká cache, ať opakované načtení stránky nedělá dotaz přes všechny partition."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get(days)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    turns = history.store().turns_since(since)
    with _lock:
        _cache[days] = (now, turns)
    return turns


def _local(ts: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(ts).astimezone(TZ) if ts else None
    except ValueError:
        return None


def _norm(q: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[?!.,;:\"'„“]+", " ", (q or "").lower())).strip()


def _pct(a: int, b: int) -> float | None:
    return round(100 * a / b, 1) if b else None


def _no_answer(t: dict) -> bool:
    """„Nevím“ – u nových záznamů uložené při odpovědi, u starších aspoň odpověď bez zdrojů."""
    v = t.get("no_answer")
    return bool(v) if v is not None else not t.get("sources")


def _q(values: list[float], q: float) -> float | None:
    """Kvantil (lineární interpolace), zaokrouhlený na celé ms."""
    if not values:
        return None
    v = sorted(values)
    i = (len(v) - 1) * q
    lo, hi = int(i), min(int(i) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (i - lo))


def _days_axis(days: int) -> list[str]:
    today = datetime.now(TZ).date()
    return [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]


# =============================================================================
# Souhrn (všichni)
# =============================================================================

def summary(days: int, me: str | None = None) -> dict:
    turns = _turns(days)
    users = {t.get("userId") for t in turns if t.get("userId")}
    convs = {(t.get("userId"), t.get("convId")) for t in turns}
    up = sum(1 for t in turns if t.get("rating") == "up")
    down = sum(1 for t in turns if t.get("rating") == "down")

    per_day_q: Counter = Counter()
    per_day_u: dict[str, set] = defaultdict(set)
    hours = [0] * 24
    weekdays = [0] * 7
    sources: Counter = Counter()
    for t in turns:
        if (dt := _local(t.get("ts"))):
            d = dt.date().isoformat()
            per_day_q[d] += 1
            per_day_u[d].add(t.get("userId"))
            hours[dt.hour] += 1
            weekdays[dt.weekday()] += 1
        for s in dict.fromkeys(x for x in t.get("sources") or [] if x):    # dokument jednou za odpověď
            sources[s] += 1

    axis = _days_axis(days)
    mine = [t for t in turns if me and t.get("userId") == me]
    return {
        "days": days, "backend": history.backend(), "generated": datetime.now(TZ).isoformat(timespec="seconds"),
        "totals": {
            "questions": len(turns), "users": len(users), "conversations": len(convs),
            "per_user": round(len(turns) / len(users), 1) if users else None,
            "per_conversation": round(len(turns) / len(convs), 1) if convs else None,
            "rated": up + down, "up": up, "down": down,
            "satisfaction": _pct(up, up + down), "rated_share": _pct(up + down, len(turns)),
            "active_days": sum(1 for d in axis if per_day_q.get(d)),
        },
        "daily": [{"date": d, "questions": per_day_q.get(d, 0), "users": len(per_day_u.get(d, ()))} for d in axis],
        "hours": hours, "weekdays": weekdays,
        "top_documents": [{"source": s, "answers": n} for s, n in sources.most_common(10)],
        "me": {"questions": len(mine), "conversations": len({t.get("convId") for t in mine}),
               "up": sum(1 for t in mine if t.get("rating") == "up"),
               "down": sum(1 for t in mine if t.get("rating") == "down")} if me else None,
    }


# =============================================================================
# Podrobně (Admin)
# =============================================================================

def detail(days: int, limit: int = 200) -> dict:
    turns = _turns(days)

    # Uživatelé anonymně: pořadí podle počtu dotazů → „Uživatel 1“ je nejaktivnější
    by_user: dict[str, list[dict]] = defaultdict(list)
    for t in turns:
        by_user[t.get("userId") or "?"].append(t)
    ranked = sorted(by_user.items(), key=lambda kv: len(kv[1]), reverse=True)
    users = []
    for i, (_, ts) in enumerate(ranked, 1):
        local = [d for d in (_local(t.get("ts")) for t in ts) if d]
        users.append({"label": f"Uživatel {i}", "questions": len(ts),
                      "conversations": len({t.get("convId") for t in ts}),
                      "active_days": len({d.date() for d in local}),
                      "up": sum(1 for t in ts if t.get("rating") == "up"),
                      "down": sum(1 for t in ts if t.get("rating") == "down"),
                      "first": min(local).isoformat(timespec="minutes") if local else None,
                      "last": max(local).isoformat(timespec="minutes") if local else None})
    buckets = Counter("1" if u["questions"] == 1 else "2–5" if u["questions"] <= 5 else
                      "6–20" if u["questions"] <= 20 else "21+" for u in users)

    # Den v týdnu × hodina
    heat = [[0] * 24 for _ in range(7)]
    for t in turns:
        if (dt := _local(t.get("ts"))):
            heat[dt.weekday()][dt.hour] += 1

    # Nastavení a kvalita
    def count(key) -> list[dict]:
        c = Counter(key(t) or "výchozí" for t in turns)
        return [{"value": k, "count": n} for k, n in c.most_common()]

    reasons = Counter(t.get("reason") or "bez důvodu" for t in turns if t.get("rating") == "down")
    checks = Counter(t.get("check_status") or "nekontrolováno" for t in turns)

    # Dokumenty: kolikrát citované a kolikrát u odpovědi s 👎 (nebo označené jako správný dokument u 👎)
    docs: dict[str, dict] = defaultdict(lambda: {"answers": 0, "down": 0, "named_correct": 0})
    for t in turns:
        for s in dict.fromkeys(x for x in t.get("sources") or [] if x):
            docs[s]["answers"] += 1
            if t.get("rating") == "down":
                docs[s]["down"] += 1
        if t.get("rating") == "down" and t.get("reason_document"):
            docs[t["reason_document"]]["named_correct"] += 1
    doc_rows = sorted(({"source": s, **v, "down_share": _pct(v["down"], v["answers"])} for s, v in docs.items()),
                      key=lambda r: (r["down"] + r["named_correct"], r["answers"]), reverse=True)

    # Odpovědi s 👎 (bez jmen uživatelů)
    bad = sorted((t for t in turns if t.get("rating") == "down"), key=lambda t: t.get("rated") or t.get("ts") or "",
                 reverse=True)
    bad_rows = [{"ts": t.get("rated") or t.get("ts"), "question": t.get("question") or "", "answer": t.get("answer") or "",
                 "reason": t.get("reason"), "reason_label": history.REASONS.get(t.get("reason") or "", ""),
                 "document": t.get("reason_document"), "comment": t.get("comment"),
                 "cited": list(dict.fromkeys(x for x in t.get("sources") or [] if x))[:5],
                 "check": t.get("check_status"), "turn": t.get("turn"), "eval": t.get("eval")} for t in bad[:limit]]

    # Otázky bez nalezených zdrojů (model neměl z čeho odpovědět)
    no_src = sorted((t for t in turns if not t.get("sources")), key=lambda t: t.get("ts") or "", reverse=True)
    no_src_rows = [{"ts": t.get("ts"), "question": t.get("question") or "", "rating": t.get("rating")} for t in no_src[:limit]]

    # Problémy nalezené kontrolou odpovědi
    flagged = sorted((t for t in turns if t.get("check_status") == "problems"), key=lambda t: t.get("ts") or "", reverse=True)
    flagged_rows = [{"ts": t.get("ts"), "question": t.get("question") or "", "rating": t.get("rating")} for t in flagged[:limit]]

    # Opakované otázky (stejné znění po normalizaci, aspoň 2×)
    groups: dict[str, list[dict]] = defaultdict(list)
    for t in turns:
        if (k := _norm(t.get("question"))):
            groups[k].append(t)
    repeated = sorted(({"question": g[-1].get("question"), "count": len(g), "users": len({t.get("userId") for t in g}),
                        "down": sum(1 for t in g if t.get("rating") == "down")} for g in groups.values() if len(g) > 1),
                      key=lambda r: (r["count"], r["users"]), reverse=True)[:30]

    # Odpovědi „nevím“
    nevim = sorted((t for t in turns if _no_answer(t)), key=lambda t: t.get("ts") or "", reverse=True)
    nevim_rows = [{"ts": t.get("ts"), "question": t.get("question") or "", "rating": t.get("rating"),
                   "sources": len(t.get("sources") or [])} for t in nevim[:limit]]

    n = len(turns)
    return {
        "ops": ops(turns, days),
        "no_answer": nevim_rows,
        "users": users,
        "user_buckets": [{"bucket": b, "users": buckets.get(b, 0)} for b in ("1", "2–5", "6–20", "21+")],
        "heatmap": heat,
        "quality": {
            "no_answer": len(nevim), "no_answer_share": _pct(len(nevim), n),
            "down_share": _pct(sum(1 for t in turns if t.get("rating") == "down"), n),
            "follow_up_share": _pct(sum(1 for t in turns if t.get("follow_up")), n),
            "no_sources": len(no_src), "no_sources_share": _pct(len(no_src), n),
            "flagged": len(flagged), "flagged_share": _pct(len(flagged), n),
            "retry_share": _pct(sum(1 for t in turns if (t.get("settings") or {}).get("retry_of")), n),
            "doc_filter_share": _pct(sum(1 for t in turns if (t.get("settings") or {}).get("source")), n),
            "avg_answer_len": round(sum(t.get("answer_len") or 0 for t in turns) / n) if n else None,
            "in_eval": sum(1 for t in turns if t.get("eval")),
        },
        "reasons": [{"reason": r, "label": history.REASONS.get(r, r), "count": c} for r, c in reasons.most_common()],
        "checks": [{"status": s, "count": c} for s, c in checks.most_common()],
        "modes": count(lambda t: t.get("mode")),
        "depth": count(lambda t: (t.get("settings") or {}).get("depth")),
        "documents": doc_rows[:40],
        "bad": bad_rows, "no_sources": no_src_rows, "flagged": flagged_rows, "repeated": repeated,
    }


# =============================================================================
# Provoz (Admin): latence, tokeny, cena, „nevím“, 👎 po dnech
# =============================================================================

def _lat(key: str, turns: list[dict]) -> list[float]:
    return [float(t["timing"][key]) for t in turns if (t.get("timing") or {}).get(key) is not None]


def _cost(t: dict, table: dict) -> float:
    """Cena odpovědi v USD podle aktuálního ceníku z uložených tokenů podle modelu."""
    return cenik.cost_usd((t.get("usage") or {}).get("models") or {}, table)


def ops(turns: list[dict], days: int) -> dict:
    table, rate = cenik.prices(), cenik.usd_czk()
    timed = [t for t in turns if (t.get("timing") or {}).get("total_ms") is not None]
    metered = [t for t in turns if t.get("usage")]

    models: dict[str, dict] = defaultdict(lambda: {"prompt": 0, "completion": 0, "calls": 0})
    for t in metered:
        for m, u in (t["usage"].get("models") or {}).items():
            for k in ("prompt", "completion", "calls"):
                models[m][k] += int(u.get(k) or 0)
    model_rows = sorted(({"model": m, **u, "price": cenik.price(m, table), "cost_usd": cenik.cost_usd({m: u}, table)}
                         for m, u in models.items()), key=lambda r: r["cost_usd"] or 0, reverse=True)

    by_day: dict[str, list[dict]] = defaultdict(list)
    for t in turns:
        if (dt := _local(t.get("ts"))):
            by_day[dt.date().isoformat()].append(t)
    daily = []
    for d in _days_axis(days):
        ts = by_day.get(d, [])
        daily.append({"date": d, "questions": len(ts),
                      "p50_ms": _q(_lat("total_ms", ts), .5), "p95_ms": _q(_lat("total_ms", ts), .95),
                      "cost_usd": round(sum(_cost(t, table) for t in ts), 4),
                      "no_answer": sum(1 for t in ts if _no_answer(t)),
                      "down": sum(1 for t in ts if t.get("rating") == "down")})

    total = _lat("total_ms", timed)
    cost = sum(_cost(t, table) for t in metered)
    prompt = sum(m["prompt"] for m in models.values())
    completion = sum(m["completion"] for m in models.values())
    return {
        "measured": len(timed), "metered": len(metered), "questions": len(turns),
        "latency": {"avg_ms": round(sum(total) / len(total)) if total else None,
                    "p50_ms": _q(total, .5), "p95_ms": _q(total, .95), "max_ms": round(max(total)) if total else None,
                    "first_p50_ms": _q(_lat("first_ms", timed), .5), "first_p95_ms": _q(_lat("first_ms", timed), .95),
                    "search_p50_ms": _q(_lat("search_ms", timed), .5)},
        "latency_buckets": [{"bucket": b, "count": sum(1 for v in total if lo <= v < hi)}
                            for b, lo, hi in (("< 5 s", 0, 5000), ("5–10 s", 5000, 10000), ("10–20 s", 10000, 20000),
                                              ("20–40 s", 20000, 40000), ("≥ 40 s", 40000, float("inf")))],
        "tokens": {"prompt": prompt, "completion": completion,
                   "calls": sum(m["calls"] for m in models.values()),
                   "per_question": round((prompt + completion) / len(metered)) if metered else None},
        "cost": {"usd": round(cost, 4), "czk": round(cost * rate, 2), "usd_czk": rate,
                 "per_question_czk": round(cost * rate / len(metered), 3) if metered else None,
                 "per_month_czk": round(cost * rate * 30 / days) if metered else None,
                 "missing_prices": sorted(m for m in models if cenik.price(m, table) is None)},
        "models": model_rows,
        "daily": daily,
    }


# =============================================================================
# Nejčastější témata (Admin, na vyžádání)
# =============================================================================

TOPIC_DIMENSIONS = 256          # kratší embeddingy stačí na shlukování a jsou levnější na výpočet
TOPIC_MAX_QUESTIONS = 3000
_topics: dict[int, dict] = {}

TOPIC_PROMPT = """Dostaneš skupiny otázek zaměstnanců letiště na interní předpisy. Každou skupinu pojmenuj krátkým
tématem (2–5 slov, česky, bez uvozovek), které vystihuje, na co se lidé ptají – např. „Vstup do neveřejného prostoru“,
„Hlášení bezpečnostních událostí“. Vrať jen JSON objekt {"číslo skupiny": "téma", ...}."""


def topics_cached(days: int) -> dict | None:
    return _topics.get(days)


def _kmeans(x, k: int, iters: int = 30):
    """k-means++ nad normovanými vektory (kosinová podobnost); deterministické (pevné semínko)."""
    import numpy as np
    rng = np.random.default_rng(42)
    centers = [x[rng.integers(len(x))]]
    for _ in range(1, k):
        d = np.clip(1 - np.max(x @ np.array(centers).T, axis=1), 0, None) ** 2
        centers.append(x[rng.choice(len(x), p=d / d.sum())] if d.sum() > 0 else x[rng.integers(len(x))])
    c = np.array(centers)
    labels = None
    for _ in range(iters):
        new = np.argmax(x @ c.T, axis=1)
        if labels is not None and (new == labels).all():
            break
        labels = new
        for j in range(k):
            members = x[labels == j]
            if len(members):
                v = members.mean(axis=0)
                c[j] = v / (np.linalg.norm(v) or 1)
    return labels, c


def topics(days: int, k: int | None = None) -> dict:
    """Shlukne otázky za období do témat a pojmenuje je. U navazujících otázek se bere samostatný přepis
    (např. „a kdo to schvaluje?“ → „Kdo schvaluje výjimky z …“)."""
    import numpy as np
    from . import azure_clients as az

    turns = _turns(days)
    groups: dict[str, list[dict]] = defaultdict(list)          # stejné znění → jeden vektor
    texts: dict[str, str] = {}
    for t in turns:
        q = (t.get("standalone") if t.get("follow_up") else None) or t.get("question") or ""
        if (key := _norm(q)):
            groups[key].append(t)
            texts.setdefault(key, " ".join(q.split()))
    keys = sorted(groups, key=lambda g: len(groups[g]), reverse=True)[:TOPIC_MAX_QUESTIONS]
    if len(keys) < 6:
        raise ValueError(f"Na shlukování je málo různých otázek ({len(keys)}) – potřeba aspoň 6.")

    with az.usage_meter() as usage:
        try:
            vecs = az.embed([texts[g] for g in keys], dimensions=TOPIC_DIMENSIONS)
        except Exception as e:                                 # model bez parametru dimensions → plné vektory
            log.info("Embeddingy s dimensions=%s selhaly (%s), zkouším plné", TOPIC_DIMENSIONS, e)
            vecs = az.embed([texts[g] for g in keys])
        x = np.array(vecs, dtype=float)
        x /= np.linalg.norm(x, axis=1, keepdims=True) + 1e-12
        weights = np.array([len(groups[g]) for g in keys])
        k = max(2, min(k or round(len(keys) ** 0.5), k or 15, len(keys) // 2))   # auto: √(různých otázek), max 15
        labels, centers = _kmeans(x, k)

        clusters = []
        for j in range(k):
            idx = np.where(labels == j)[0]
            if not len(idx):
                continue
            sim = x[idx] @ centers[j]
            order = idx[np.argsort(-sim)]
            ts = [t for i in idx for t in groups[keys[i]]]
            docs = Counter(s for t in ts for s in dict.fromkeys(y for y in t.get("sources") or [] if y))
            clusters.append({
                "count": int(weights[idx].sum()), "unique": int(len(idx)), "users": len({t.get("userId") for t in ts}),
                "down": sum(1 for t in ts if t.get("rating") == "down"),
                "up": sum(1 for t in ts if t.get("rating") == "up"),
                "no_answer": sum(1 for t in ts if _no_answer(t)),
                "cohesion": round(float(sim.mean()), 3),
                "examples": [texts[keys[i]] for i in order[:6]],
                "documents": [{"source": s, "answers": c} for s, c in docs.most_common(3)],
            })
        clusters.sort(key=lambda c: c["count"], reverse=True)

        names: dict[str, str] = {}
        try:
            listing = "\n\n".join(f"Skupina {i}:\n" + "\n".join(f"- {q}" for q in c["examples"])
                                  for i, c in enumerate(clusters, 1))
            raw = az.chat([{"role": "system", "content": prompty.get("topics")}, {"role": "user", "content": listing}],
                          max_completion_tokens=1500, deployment=az.REWRITE_DEPLOYMENT or az.JUDGE_DEPLOYMENT or None)
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            names = {str(a): str(b).strip() for a, b in (json.loads(m.group(0)) if m else {}).items()}
        except Exception as e:
            log.warning("Pojmenování témat modelem selhalo, použiji nejtypičtější otázku: %s", e)

    n = sum(c["count"] for c in clusters)
    for i, c in enumerate(clusters, 1):
        c["name"] = names.get(str(i)) or c["examples"][0][:80]
        c["share"] = _pct(c["count"], n)
        c["down_share"] = _pct(c["down"], c["count"])
        c["no_answer_share"] = _pct(c["no_answer"], c["count"])
    result = {"days": days, "generated": datetime.now(TZ).isoformat(timespec="seconds"), "questions": n,
              "unique": len(keys), "k": len(clusters), "topics": clusters,
              "cost_usd": cenik.cost_usd(usage["models"]), "named": bool(names)}
    _topics[days] = result
    return result
