## Benchmark chunkingu (DOCX, BM25, top 3; rozpočet 1200 tokenů)

| Konfigurace | Úseků | Ø tokenů | Useknuté věty | Zdroj@k | MRR | Fakta | Úplné odpovědi | Ø tokenů kontextu | Fakta @rozpočet | Úplné @rozpočet |
|---|---|---|---|---|---|---|---|---|---|---|
| fixed-2000 | 14 | 660 | 21% | 100% | 0.95 | 100% | **100%** | 2145 | 90% | 90% |
| fixed-1000 | 25 | 377 | 28% | 100% | 0.95 | 96% | **94%** (-6 b.) | 1230 | 96% | 94% |
| tokens-512 | 25 | 426 | 48% | 100% | 0.95 | 100% | **100%** (+0 b.) | 1396 | 98% | 97% |
| sentences-1200 | 19 | 481 | 5% | 100% | 0.95 | 98% | **94%** (-6 b.) | 1487 | 96% | 90% |
| recursive-1200 | 20 | 461 | 20% | 100% | 0.97 | 96% | **90%** (-10 b.) | 1465 | 94% | 87% |
| headings-1500 | 17 | 585 | 0% | 100% | 0.97 | 100% | **100%** (+0 b.) | 1814 | 94% | 94% |
| structure-1500 | 55 | 177 | 2% | 100% | 0.95 | 98% | **97%** (-3 b.) | 610 | 100% | 100% |
| structure-1500-bez-kontextu | 55 | 177 | 2% | 100% | 0.94 | 96% | **94%** (-6 b.) | 623 | 100% | 100% |
| structure_parent-600 | 65 | 157 | 5% | 100% | 0.95 | 98% | **97%** (-3 b.) | 585 | 100% | 100% |
| hierarchical-600 | 120 | 166 | 3% | 97% | 0.92 | 89% | **87%** (-13 b.) | 460 | 100% | 100% |
| structure-1500+odkazy | 55 | 177 | 2% | 100% | 0.95 | 100% | **100%** (+0 b.) | 658 | 100% | 100% |
| structure_parent-600+odkazy | 65 | 157 | 5% | 100% | 0.95 | 100% | **100%** (+0 b.) | 639 | 100% | 100% |
| fixed-2000+sousedé±1 | 14 | 660 | 21% | 100% | 0.95 | 100% | **100%** (+0 b.) | 2772 | 81% | 81% |
| fixed-1000+sousedé±1 | 25 | 377 | 28% | 100% | 0.95 | 100% | **100%** (+0 b.) | 2107 | 91% | 87% |
| tokens-512+sousedé±1 | 25 | 426 | 48% | 100% | 0.95 | 100% | **100%** (+0 b.) | 2283 | 93% | 90% |
| sentences-1200+sousedé±1 | 19 | 481 | 5% | 100% | 0.95 | 100% | **100%** (+0 b.) | 2313 | 89% | 87% |
| recursive-1200+sousedé±1 | 20 | 461 | 20% | 100% | 0.97 | 100% | **100%** (+0 b.) | 2283 | 90% | 87% |
| structure-1500+sousedé±1 | 55 | 177 | 2% | 100% | 0.95 | 98% | **97%** (-3 b.) | 1496 | 98% | 97% |
| structure-1500+odkazy+sousedé±1 | 55 | 177 | 2% | 100% | 0.95 | 100% | **100%** (+0 b.) | 1563 | 98% | 97% |

Top 5: fixed-2000 100%, fixed-1000 97%, tokens-512 100%, sentences-1200 97%, recursive-1200 97%, headings-1500 100%, structure-1500 97%, structure-1500-bez-kontextu 97%, structure_parent-600 97%, hierarchical-600 97%, structure-1500+odkazy 100%, structure_parent-600+odkazy 100%, fixed-2000+sousedé±1 100%, fixed-1000+sousedé±1 100%, tokens-512+sousedé±1 100%, sentences-1200+sousedé±1 100%, recursive-1200+sousedé±1 100%, structure-1500+sousedé±1 97%, structure-1500+odkazy+sousedé±1 100%

### Podíl nalezených faktů podle typu otázky (top 3)

| Konfigurace | fakt | postup | tabulka | výjimka | záměna |
|---|---|---|---|---|---|
| fixed-2000 | 100% | 100% | 100% | 100% | 100% |
| fixed-1000 | 100% | 78% | 100% | 100% | 100% |
| tokens-512 | 100% | 100% | 100% | 100% | 100% |
| sentences-1200 | 100% | 87% | 100% | 100% | 100% |
| recursive-1200 | 100% | 75% | 100% | 100% | 100% |
| headings-1500 | 100% | 100% | 100% | 100% | 100% |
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
