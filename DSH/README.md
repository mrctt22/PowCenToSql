# DSH — area di lavoro per pc2sql

Questa cartella raccoglie materiale di supporto (note, test, output temporanei) per il progetto **pc2sql**.
Non fa parte dei pacchetti Python: la versione CTE resta in `../pc2sql_cte/` (CLI `../run_pc2sql_cte.py`), la versione TMP in `../pc2sql_tmp/` (CLI `../run_pc2sql_tmp.py`).

## Struttura

| Percorso | Contenuto |
|---|---|
| `notes/workspace-analysis.md` | Analisi della workspace: architettura, convenzioni, esempi, limiti noti |
| `tests/smoke_convert.py` | Smoke test: converte tutti gli XML campione e riassume relazioni/warning/errori (`--tmp` per le temp table) |
| `tests/test_expressions.py` | Test di regressione per `EXTRACT`, `TO_DECIMAL` e IIF con commenti |
| `tests/test_tmp_emitter.py` | Test TMP: naming temp, struttura script, multi-target, Update Strategy |
| `out/` | Output generati dagli esperimenti (gli `*.sql` sono ignorati da git) |
| `scratch/` | Appunti e file temporanei |

## Comandi utili

Dalla root del repository:

```bash
# conversione CTE
python run_pc2sql_cte.py CAR_FUG_ST_FASCIA_2017.xml -o DSH/out/CAR_FUG_ST_FASCIA_2017.sql

# conversione TMP (tabelle temporanee)
python run_pc2sql_tmp.py CAR_FUG_ST_FASCIA_2017.xml -o DSH/out/CAR_FUG_ST_FASCIA_2017_tmp.sql

# test di regressione delle espressioni e dell'emitter TMP
python DSH/tests/test_expressions.py
python DSH/tests/test_tmp_emitter.py

# smoke test su tutti gli XML della root (CTE e TMP)
python DSH/tests/smoke_convert.py
python DSH/tests/smoke_convert.py --tmp

# test su un singolo file o includendo oldfiles/
python DSH/tests/smoke_convert.py --file EG_FUG_REP_1016_V2.xml
python DSH/tests/smoke_convert.py --include-oldfiles
python DSH/tests/smoke_convert.py --tmp --include-oldfiles
```

Per una conversione senza scrivere file, si può usare la libreria:

```python
from pc2sql_cte import convert                # CTE
from pc2sql_tmp import convert as convert_tmp  # TMP, temp table

sql = convert("EG_FUG_REP_1016_V2.xml")
sql_tmp = convert_tmp("EG_FUG_REP_1016_V2.xml")
```
