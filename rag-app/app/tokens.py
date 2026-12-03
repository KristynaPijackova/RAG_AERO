"""
Počítání a dělení textu po tokenech.

Proč tokeny a ne znaky: limity modelů (embedding max. 8 192 tokenů na vstup, kontext chat modelu)
i cena se počítají v tokenech. Čeština má na token méně znaků než angličtina (diakritika, skloňování),
takže „2 000 znaků“ je v češtině víc tokenů než v angličtině.

Používá knihovnu `tiktoken` (stejný tokenizér jako modely OpenAI). Když není k dispozici
(např. chybí stažený slovník v síti bez internetu), počítá se odhadem 1 token ≈ 4 znaky.

    >>> from app import tokens
    >>> tokens.count("Výjimky schvaluje vedoucí provozu.")
    >>> tokens.split("dlouhý text …", size=512, overlap=128)

📖 Limity embedding modelů: https://learn.microsoft.com/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure#embeddings
📖 Doporučená velikost úseku (512 tokenů, 25 % překryv): https://learn.microsoft.com/azure/search/vector-search-how-to-chunk-documents
"""
from __future__ import annotations

import logging

from . import config as cfg

log = logging.getLogger("rag.tokens")

CHARS_PER_TOKEN = 4        # hrubý odhad, když tiktoken není k dispozici
_encoding = None
_failed = False


def _enc():
    """Tokenizér načtený jednou. cl100k_base = tokenizér text-embedding-3-* modelů."""
    global _encoding, _failed
    if _encoding is None and not _failed:
        try:
            import tiktoken
            _encoding = tiktoken.get_encoding(cfg.TOKEN_ENCODING)
        except Exception as e:                      # chybí balíček nebo slovník → odhad
            _failed = True
            log.warning("tiktoken není k dispozici (%s), tokeny se odhadují jako znaky/%d", e, CHARS_PER_TOKEN)
    return _encoding


def exact() -> bool:
    """True = počty jsou přesné (tiktoken), False = odhad."""
    return _enc() is not None


def count(text: str) -> int:
    enc = _enc()
    if enc is None:
        return max(1, len(text) // CHARS_PER_TOKEN) if text else 0
    return len(enc.encode(text, disallowed_special=()))


def split(text: str, size: int, overlap: int) -> list[str]:
    """Okna po `size` tokenech, každé další začíná `overlap` tokenů před koncem předchozího.
    Řez je přesně na hranici tokenu – může padnout doprostřed slova (proto strategie `tokens`
    okno ještě zarovná na mezeru)."""
    if overlap >= size:
        raise ValueError("Překryv musí být menší než velikost úseku")
    enc = _enc()
    if enc is None:                                  # odhad: stejná logika nad znaky
        size_c, step_c = size * CHARS_PER_TOKEN, (size - overlap) * CHARS_PER_TOKEN
        return [text[i:i + size_c] for i in range(0, max(len(text) - overlap * CHARS_PER_TOKEN, 1), step_c)]
    ids = enc.encode(text, disallowed_special=())
    step = size - overlap
    return [enc.decode(ids[i:i + size]) for i in range(0, max(len(ids) - overlap, 1), step)]
