## Benchmark chunkingu (DOCX, BM25, top 3; rozpočet 1200 tokenů)

| Konfigurace | Úseků | Ø tokenů | Useknuté věty | Zdroj@k | MRR | Fakta | Úplné odpovědi | Ø tokenů kontextu | Fakta @rozpočet | Úplné @rozpočet |
|---|---|---|---|---|---|---|---|---|---|---|
| fixed-2000 | 14 | 669 | 29% | 100% | 0.95 | 100% | **100%** | 2129 | 90% | 90% |
| fixed-1000 | 25 | 389 | 24% | 100% | 0.95 | 96% | **94%** (-6 b.) | 1255 | 96% | 94% |
| tokens-512 | 25 | 426 | 48% | 100% | 0.95 | 100% | **100%** (+0 b.) | 1396 | 98% | 97% |
| sentences-1200 | 19 | 481 | 5% | 100% | 0.95 | 98% | **94%** (-6 b.) | 1487 | 96% | 90% |
| recursive-1200 | 20 | 461 | 20% | 100% | 0.97 | 97% | **94%** (-6 b.) | 1461 | 95% | 90% |
| headings-1500 | 17 | 494 | 0% | 100% | 0.95 | 100% | **100%** (+0 b.) | 1633 | 95% | 94% |
| structure-1500 | 56 | 149 | 2% | 100% | 0.94 | 92% | **90%** (-10 b.) | 522 | 100% | 100% |
| structure-1500-bez-kontextu | 56 | 149 | 2% | 100% | 0.94 | 92% | **90%** (-10 b.) | 508 | 99% | 97% |
| structure_parent-600 | 65 | 131 | 5% | 100% | 0.93 | 95% | **94%** (-6 b.) | 470 | 100% | 100% |
| hierarchical-600 | 121 | 139 | 3% | 97% | 0.90 | 89% | **87%** (-13 b.) | 380 | 100% | 100% |
| structure-1500+odkazy | 56 | 149 | 2% | 100% | 0.94 | 95% | **94%** (-6 b.) | 552 | 100% | 100% |
| structure_parent-600+odkazy | 65 | 131 | 5% | 100% | 0.93 | 97% | **97%** (-3 b.) | 518 | 100% | 100% |

Top 5: fixed-2000 100%, fixed-1000 97%, tokens-512 100%, sentences-1200 97%, recursive-1200 100%, headings-1500 100%, structure-1500 97%, structure-1500-bez-kontextu 94%, structure_parent-600 97%, hierarchical-600 94%, structure-1500+odkazy 100%, structure_parent-600+odkazy 100%

### Podíl nalezených faktů podle typu otázky (top 3)

| Konfigurace | fakt | postup | tabulka | výjimka | záměna |
|---|---|---|---|---|---|
| fixed-2000 | 100% | 100% | 100% | 100% | 100% |
| fixed-1000 | 100% | 78% | 100% | 100% | 100% |
| tokens-512 | 100% | 100% | 100% | 100% | 100% |
| sentences-1200 | 100% | 87% | 100% | 100% | 100% |
| recursive-1200 | 100% | 82% | 100% | 100% | 100% |
| headings-1500 | 100% | 100% | 100% | 100% | 100% |
| structure-1500 | 94% | 80% | 100% | 78% | 100% |
| structure-1500-bez-kontextu | 94% | 100% | 86% | 78% | 100% |
| structure_parent-600 | 92% | 100% | 100% | 78% | 100% |
| hierarchical-600 | 86% | 100% | 100% | 78% | 75% |
| structure-1500+odkazy | 94% | 80% | 100% | 100% | 100% |
| structure_parent-600+odkazy | 92% | 100% | 100% | 100% | 100% |
