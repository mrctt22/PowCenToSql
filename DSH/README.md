# DSH — area di lavoro per pc2sql

Questa cartella raccoglie materiale di supporto (note, test, output temporanei) per il progetto **pc2sql**.
Non fa parte del pacchetto Python: il codice vero e proprio resta in `../pc2sql/` e la CLI in `../run_pc2sql.py`.

## Struttura

| Percorso | Contenuto |
|---|---|
| `notes/workspace-analysis.md` | Analisi della workspace: architettura, convenzioni, esempi, limiti noti |
| `tests/smoke_convert.py` | Smoke test: converte tutti gli XML campione e riassume CTE/warning/errori |
| `tests/test_expressions.py` | Test di regressione per `EXTRACT`, `TO_DECIMAL` e IIF con commenti |
| `out/` | Output generati dagli esperimenti (gli `*.sql` sono ignorati da git) |
| `scratch/` | Appunti e file temporanei |

## Comandi utili

Dalla root del repository (`pc2sql/`):

```bash
# conversione standard
python run_pc2sql.py CAR_FUG_ST_FASCIA_2017.xml -o DSH/out/CAR_FUG_ST_FASCIA_2017.sql

# test di regressione delle espressioni
python DSH/tests/test_expressions.py

# smoke test su tutti gli XML della root
python DSH/tests/smoke_convert.py

# test su un singolo file o includendo oldfiles/
python DSH/tests/smoke_convert.py --file EG_FUG_REP_1016_V2.xml
python DSH/tests/smoke_convert.py --include-oldfiles
```

Per una conversione senza scrivere file, si può usare la libreria:

```python
from pc2sql import convert
sql = convert("EG_FUG_REP_1016_V2.xml")
```
