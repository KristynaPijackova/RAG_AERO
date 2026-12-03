"""Nejčastější slova v úsecích jednoho dokumentu v indexu.  python -m top_terms <název souboru>"""
import collections
import re
import sys

from app import azure_clients as az

source = sys.argv[1]
res = az.search({"search": "*", "filter": f"source eq '{source}'", "select": "content", "top": 1000})
words = collections.Counter(w for h in res["value"] for w in re.findall(r"\w{5,}", h["content"].lower()))
print(f"{len(res['value'])} úseků v indexu {az.SEARCH_INDEX}")
for w, n in words.most_common(20):
    print(f"{n:>4}  {w}")