## Benchmark chunkingu (PDF, BM25, top 3; rozpočet 1200 tokenů)

| Konfigurace | Úseků | Ø tokenů | Useknuté věty | Zdroj@k | MRR | Fakta | Úplné odpovědi | Ø tokenů kontextu | Fakta @rozpočet | Úplné @rozpočet |
|---|---|---|---|---|---|---|---|---|---|---|
| fixed-2000 | 15 | 576 | 7% | 100% | 0.95 | 99% | **97%** | 1875 | 87% | 84% |
| fixed-1000 | 25 | 374 | 16% | 100% | 0.97 | 94% | **90%** (-6 b.) | 1254 | 92% | 87% |
| tokens-512 | 24 | 407 | 25% | 100% | 0.96 | 96% | **94%** (-3 b.) | 1346 | 90% | 87% |
| sentences-1200 | 22 | 410 | 5% | 100% | 0.95 | 99% | **97%** (+0 b.) | 1388 | 95% | 90% |
| recursive-1200 | 22 | 413 | 18% | 100% | 0.95 | 99% | **97%** (+0 b.) | 1410 | 96% | 94% |
| headings-1500 | 20 | 456 | 15% | 100% | 0.95 | 97% | **94%** (-3 b.) | 1685 | 88% | 84% |
| structure-1500 | 54 | 161 | 4% | 100% | 0.95 | 90% | **87%** (-10 b.) | 540 | 98% | 97% |
| structure-1500-bez-kontextu | 54 | 161 | 4% | 100% | 0.95 | 94% | **90%** (-6 b.) | 559 | 98% | 97% |
| structure_parent-600 | 62 | 142 | 5% | 100% | 0.94 | 90% | **87%** (-10 b.) | 493 | 94% | 90% |
| hierarchical-600 | 116 | 151 | 4% | 97% | 0.90 | 81% | **77%** (-19 b.) | 386 | 98% | 97% |

Top 5: fixed-2000 97%, fixed-1000 97%, tokens-512 97%, sentences-1200 97%, recursive-1200 97%, headings-1500 97%, structure-1500 97%, structure-1500-bez-kontextu 90%, structure_parent-600 90%, hierarchical-600 87%

### Podíl nalezených faktů podle typu otázky (top 3)

| Konfigurace | fakt | postup | tabulka | výjimka | záměna |
|---|---|---|---|---|---|
| fixed-2000 | 100% | 91% | 100% | 100% | 100% |
| fixed-1000 | 94% | 91% | 100% | 78% | 100% |
| tokens-512 | 100% | 91% | 100% | 78% | 100% |
| sentences-1200 | 100% | 91% | 100% | 100% | 100% |
| recursive-1200 | 100% | 91% | 100% | 100% | 100% |
| headings-1500 | 100% | 91% | 93% | 100% | 100% |
| structure-1500 | 92% | 93% | 86% | 78% | 100% |
| structure-1500-bez-kontextu | 92% | 93% | 100% | 78% | 100% |
| structure_parent-600 | 92% | 93% | 86% | 78% | 100% |
| hierarchical-600 | 83% | 73% | 86% | 78% | 75% |
