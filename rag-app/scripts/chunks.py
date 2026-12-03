"""
Náhled, jak se dokument rozdělí na úseky. Nic nezapisuje do indexu.

    python -m scripts.chunks /data/smernice.docx                       # lokální soubor (Azure netřeba)
    python -m scripts.chunks --blob smernice.docx --strategy sentences --size 1200 -n 10
    python -m scripts.chunks --blob smernice.docx --compare            # všechny strategie vedle sebe
    python -m scripts.chunks --blob smernice.docx --strategy parent_child --full -n 2

Na co se dívat:
  - počet a délky úseků (příliš krátké = málo kontextu, příliš dlouhé = rozmělněný význam),
  - tokeny: embedding model má limit 8 192 tokenů na úsek, cena se počítá v tokenech,
  - začátky a konce úseků: neřežou se věty, tabulky, odrážky v půlce?
"""
from __future__ import annotations

from app import chunkers, chunking, tokens
from scripts._common import add_chunk_args, setup


def _load(a) -> chunking.Document:
    if a.blob:
        from app import azure_clients as az
        data, _, meta = az.download_blob(a.file)
        return chunking.extract(a.file, data, doc_type=meta.get("doctype"))
    from pathlib import Path
    path = Path(a.file)
    return chunking.extract(path.name, path.read_bytes())


def _stats(chunks: list[chunking.Chunk]) -> str:
    if not chunks:
        return "0 úseků"
    chars = [len(c.text) for c in chunks]
    toks = [tokens.count(c.text) for c in chunks]
    return (f"{len(chunks):>4} úseků | znaky {min(chars):>5}/{sum(chars) // len(chars):>5}/{max(chars):>5} | "
            f"tokeny {min(toks):>4}/{sum(toks) // len(toks):>4}/{max(toks):>4}")


def main() -> None:
    p = setup(__doc__)
    p.add_argument("file", help="cesta k dokumentu, nebo s --blob jeho název v úložišti")
    p.add_argument("--blob", action="store_true", help="načíst originál z Blob Storage (název jako v seznamu dokumentů)")
    add_chunk_args(p)
    p.add_argument("-n", type=int, default=5, help="kolik úseků vypsat")
    p.add_argument("--full", action="store_true", help="vypsat celé texty úseků (u parent_child i rodiče)")
    p.add_argument("--compare", action="store_true", help="porovnat všechny strategie (semantic jen s --with-semantic)")
    p.add_argument("--with-semantic", action="store_true", help="v --compare spustit i semantic (volá embeddingy)")
    a = p.parse_args()

    doc = _load(a)
    print(f"Dokument: {doc.source} · {len(doc.pages)} str. · typ: {doc.doc_type or '-'} · datum: {doc.date or '-'}")
    print(f"Tokeny: {'přesně (tiktoken)' if tokens.exact() else 'odhad (znaky / 4)'}")

    if a.compare:
        print(f"\n{'strategie':<14} {'':>4}       min/prům/max            min/prům/max")
        for s in chunkers.STRATEGIES.values():
            if s.needs_azure and not a.with_semantic:
                print(f"{s.name:<14} (přeskočeno – přidejte --with-semantic, volá embeddingy)")
                continue
            try:
                print(f"{s.name:<14} {_stats(s.fn(doc, None, None))}")
            except Exception as e:
                print(f"{s.name:<14} chyba: {e}")
        print("\nVýchozí parametry z configu; jiné zkuste: --strategy <název> --size … --overlap …")
        return

    chunks = chunkers.enrich(doc, chunking.make_chunks(doc, a.strategy, a.size, a.overlap), a.enrich or "title")
    print(_stats(chunks))
    if a.full:
        for c in chunks[:a.n]:
            print(f"\n--- #{c.index} str. {c.page}, {len(c.text)} znaků, {tokens.count(c.text)} tokenů"
                  f"{(' [' + c.heading + ']') if c.heading else ''}")
            if c.meta.get("context"):
                print(f"[kontext] {c.meta['context']}")
            print(c.text)
            if c.meta.get("parent"):
                print(f"[rodič, {len(c.meta['parent'])} znaků] {c.meta['parent'][:500]}…")
    else:
        print(chunking.preview_chunks(chunks, a.n))


if __name__ == "__main__":
    main()
