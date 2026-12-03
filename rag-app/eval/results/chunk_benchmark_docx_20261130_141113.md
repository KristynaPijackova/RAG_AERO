## Benchmark chunkingu (DOCX, BM25, top 3; rozpočet 1200 tokenů)

| Konfigurace | Úseků | Ø tokenů | Useknuté věty | Zdroj@k | MRR | Fakta | Úplné odpovědi | Ø tokenů kontextu | Fakta @rozpočet | Úplné @rozpočet |
|---|---|---|---|---|---|---|---|---|---|---|
| structure-1500 | 56 | 149 | 2% | 100% | 0.94 | 92% | **90%** | 522 | 100% | 100% |
| structure_parent-600+odkazy | 65 | 131 | 5% | 100% | 0.93 | 97% | **97%** (+6 b.) | 518 | 100% | 100% |

Top 5: structure-1500 97%, structure_parent-600+odkazy 100%

### Podíl nalezených faktů podle typu otázky (top 3)

| Konfigurace | fakt | postup | tabulka | výjimka | záměna |
|---|---|---|---|---|---|
| structure-1500 | 94% | 80% | 100% | 78% | 100% |
| structure_parent-600+odkazy | 92% | 100% | 100% | 100% | 100% |
