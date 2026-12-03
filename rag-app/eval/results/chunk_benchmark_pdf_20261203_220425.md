## Benchmark chunkingu (PDF, BM25, top 3; rozpočet 1200 tokenů)

| Konfigurace | Úseků | Ø tokenů | Useknuté věty | Zdroj@k | MRR | Fakta | Úplné odpovědi | Ø tokenů kontextu | Fakta @rozpočet | Úplné @rozpočet |
|---|---|---|---|---|---|---|---|---|---|---|
| fixed-2000 | 15 | 576 | 7% | 100% | 0.95 | 99% | **97%** | 1868 | 84% | 81% |
| fixed-1000 | 25 | 367 | 16% | 100% | 0.95 | 94% | **90%** (-6 b.) | 1207 | 91% | 87% |
| tokens-512 | 24 | 407 | 25% | 100% | 0.94 | 96% | **94%** (-3 b.) | 1325 | 94% | 90% |
| sentences-1200 | 22 | 410 | 5% | 100% | 0.95 | 98% | **94%** (-3 b.) | 1383 | 94% | 87% |
| recursive-1200 | 22 | 413 | 18% | 100% | 0.95 | 98% | **94%** (-3 b.) | 1402 | 95% | 90% |
| headings-1500 | 20 | 447 | 15% | 100% | 0.95 | 97% | **94%** (-3 b.) | 1671 | 88% | 84% |
| structure-1500 | 56 | 169 | 2% | 100% | 0.97 | 98% | **97%** (+0 b.) | 589 | 100% | 100% |
| structure-1500-bez-kontextu | 56 | 169 | 2% | 100% | 0.94 | 96% | **94%** (-3 b.) | 606 | 100% | 100% |
| structure_parent-600 | 64 | 153 | 3% | 100% | 0.96 | 98% | **97%** (+0 b.) | 558 | 100% | 100% |
| hierarchical-600 | 120 | 160 | 2% | 97% | 0.92 | 89% | **87%** (-10 b.) | 441 | 100% | 100% |
| structure-1500+odkazy | 56 | 169 | 2% | 100% | 0.97 | 100% | **100%** (+3 b.) | 636 | 100% | 100% |
| structure_parent-600+odkazy | 64 | 153 | 3% | 100% | 0.96 | 100% | **100%** (+3 b.) | 610 | 100% | 100% |
| fixed-2000+sousedé±1 | 15 | 576 | 7% | 100% | 0.95 | 100% | **100%** (+3 b.) | 2558 | 69% | 68% |
| fixed-1000+sousedé±1 | 25 | 367 | 16% | 100% | 0.95 | 100% | **100%** (+3 b.) | 2059 | 89% | 87% |
| tokens-512+sousedé±1 | 24 | 407 | 25% | 100% | 0.94 | 100% | **100%** (+3 b.) | 2210 | 88% | 84% |
| sentences-1200+sousedé±1 | 22 | 410 | 5% | 100% | 0.95 | 100% | **100%** (+3 b.) | 2119 | 88% | 84% |
| recursive-1200+sousedé±1 | 22 | 413 | 18% | 100% | 0.95 | 100% | **100%** (+3 b.) | 2110 | 90% | 87% |
| structure-1500+sousedé±1 | 56 | 169 | 2% | 100% | 0.97 | 98% | **97%** (+0 b.) | 1468 | 98% | 97% |
| structure-1500+odkazy+sousedé±1 | 56 | 169 | 2% | 100% | 0.97 | 100% | **100%** (+3 b.) | 1535 | 98% | 97% |

Top 5: fixed-2000 100%, fixed-1000 94%, tokens-512 97%, sentences-1200 97%, recursive-1200 97%, headings-1500 97%, structure-1500 97%, structure-1500-bez-kontextu 97%, structure_parent-600 97%, hierarchical-600 97%, structure-1500+odkazy 100%, structure_parent-600+odkazy 100%, fixed-2000+sousedé±1 100%, fixed-1000+sousedé±1 100%, tokens-512+sousedé±1 100%, sentences-1200+sousedé±1 100%, recursive-1200+sousedé±1 100%, structure-1500+sousedé±1 97%, structure-1500+odkazy+sousedé±1 100%

### Podíl nalezených faktů podle typu otázky (top 3)

| Konfigurace | fakt | postup | tabulka | výjimka | záměna |
|---|---|---|---|---|---|
| fixed-2000 | 100% | 91% | 100% | 100% | 100% |
| fixed-1000 | 100% | 78% | 100% | 78% | 100% |
| tokens-512 | 100% | 91% | 100% | 78% | 100% |
| sentences-1200 | 100% | 85% | 100% | 100% | 100% |
| recursive-1200 | 100% | 85% | 100% | 100% | 100% |
| headings-1500 | 100% | 91% | 93% | 100% | 100% |
| structure-1500 | 100% | 100% | 100% | 78% | 100% |
| structure-1500-bez-kontextu | 94% | 100% | 100% | 78% | 100% |
| structure_parent-600 | 100% | 100% | 100% | 78% | 100% |
| hierarchical-600 | 86% | 100% | 100% | 78% | 75% |
| structure-1500+odkazy | 100% | 100% | 100% | 100% | 100% |
| structure_parent-600+odkazy | 100% | 100% | 100% | 100% | 100% |
| fixed-2000+sousedé±1 | 100% | 100% | 100% | 100% | 100% |
| fixed-1000+sousedé±1 | 100% | 100% | 100% | 100% | 100% |
| tokens-512+sousedé±1 | 100% | 100% | 100% | 100% | 100% |
| sentences-1200+sousedé±1 | 100% | 100% | 100% | 100% | 100% |
| recursive-1200+sousedé±1 | 100% | 100% | 100% | 100% | 100% |
| structure-1500+sousedé±1 | 100% | 100% | 100% | 78% | 100% |
| structure-1500+odkazy+sousedé±1 | 100% | 100% | 100% | 100% | 100% |
