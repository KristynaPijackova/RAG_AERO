## Benchmark chunkingu (DOCX, BM25, top 3; rozpočet 1200 tokenů)

| Konfigurace | Úseků | Ø tokenů | Useknuté věty | Zdroj@k | MRR | Fakta | Úplné odpovědi | Ø tokenů kontextu | Fakta @rozpočet | Úplné @rozpočet |
|---|---|---|---|---|---|---|---|---|---|---|
| fixed-2000 | 14 | 669 | 29% | 100% | 0.95 | 97% | **97%** | 2177 | 82% | 81% |
| fixed-1000 | 25 | 390 | 40% | 100% | 0.97 | 95% | **94%** (-3 b.) | 1233 | 94% | 94% |
| tokens-512 | 25 | 426 | 64% | 100% | 0.95 | 89% | **87%** (-10 b.) | 1372 | 87% | 84% |
| sentences-1200 | 19 | 484 | 11% | 100% | 0.97 | 94% | **87%** (-10 b.) | 1508 | 90% | 84% |
| recursive-1200 | 19 | 485 | 16% | 100% | 0.97 | 95% | **90%** (-6 b.) | 1491 | 92% | 87% |
| headings-1500 | 16 | 522 | 12% | 100% | 0.97 | 97% | **97%** (+0 b.) | 1652 | 90% | 90% |
| structure-1500 | 54 | 154 | 4% | 100% | 0.94 | 89% | **87%** (-10 b.) | 509 | 97% | 97% |
| structure-1500-bez-kontextu | 54 | 154 | 4% | 100% | 0.94 | 92% | **90%** (-6 b.) | 524 | 96% | 94% |
| structure_parent-600 | 61 | 138 | 3% | 100% | 0.93 | 89% | **87%** (-10 b.) | 493 | 97% | 97% |
| hierarchical-600 | 115 | 146 | 3% | 97% | 0.90 | 86% | **84%** (-13 b.) | 385 | 97% | 97% |
| structure-1500+odkazy | 54 | 154 | 4% | 100% | 0.94 | 91% | **90%** (-6 b.) | 535 | 97% | 97% |
| structure_parent-600+odkazy | 61 | 138 | 3% | 100% | 0.93 | 91% | **90%** (-6 b.) | 523 | 97% | 97% |

Top 5: fixed-2000 97%, fixed-1000 97%, tokens-512 97%, sentences-1200 94%, recursive-1200 97%, headings-1500 97%, structure-1500 94%, structure-1500-bez-kontextu 90%, structure_parent-600 94%, hierarchical-600 90%, structure-1500+odkazy 97%, structure_parent-600+odkazy 97%

### Podíl nalezených faktů podle typu otázky (top 3)

| Konfigurace | fakt | postup | tabulka | výjimka | záměna |
|---|---|---|---|---|---|
| fixed-2000 | 100% | 100% | 86% | 100% | 100% |
| fixed-1000 | 100% | 87% | 86% | 100% | 100% |
| tokens-512 | 92% | 100% | 79% | 100% | 75% |
| sentences-1200 | 100% | 81% | 86% | 100% | 100% |
| recursive-1200 | 100% | 90% | 86% | 100% | 100% |
| headings-1500 | 100% | 100% | 86% | 100% | 100% |
| structure-1500 | 94% | 80% | 86% | 78% | 100% |
| structure-1500-bez-kontextu | 94% | 100% | 86% | 78% | 100% |
| structure_parent-600 | 86% | 100% | 86% | 78% | 100% |
| hierarchical-600 | 86% | 100% | 86% | 78% | 75% |
| structure-1500+odkazy | 94% | 80% | 86% | 100% | 100% |
| structure_parent-600+odkazy | 86% | 100% | 86% | 100% | 100% |
