# Analisi della workspace pc2sql

Data analisi: 2026-12-16

## In sintesi

`pc2sql` converte un'esportazione XML di repository **Informatica PowerCenter** in uno script
**T-SQL per SQL Server**. Ogni oggetto PowerCenter diventa una CTE (o un blocco SQL) con un
banner di commento; l'ordine è quello del flusso dati, non una singola `SELECT` fusa.

Stato git: branch pulito, ultimo commit `3f2a618` (`docs: add README describing pc2sql pipeline and usage`).
Nessun test automatico presente nel repository. Python disponibile: 3.13.12.
La conversione di `CAR_FUG_ST_FASCIA_2017.xml` è stata provata con successo.

## Struttura del repository

| Percorso | Ruolo |
|---|---|
| `run_pc2sql.py` | CLI: `python run_pc2sql.py <mapping.xml> [-o output.sql]` |
| `pc2sql/__init__.py` | API pubblica: `convert`, `parse`, `emit`, `ir`, `expressions` |
| `pc2sql/parser.py` | XML PowerCenter → IR |
| `pc2sql/ir.py` | Classi IR: `Mapping`, `Node`, `Edge`, `Port`, `Group`, `MappingVariable` |
| `pc2sql/expressions.py` | Traduzione espressioni PowerCenter → T-SQL |
| `pc2sql/emitter.py` | IR → script T-SQL |
| `*.xml` / `*.sql` (root) | Esempi di mapping e relativi output (ignorati da git) |
| `oldfiles/` | Esempi/output di versioni precedenti (ignorati da git) |
| `.gitignore` | Ignora `*.sql`, `*.xml`, `_test_*` |

Nessuna dipendenza esterna: solo libreria standard (`xml.etree.ElementTree`, `re`, `pathlib`).

## Pipeline

```
XML PowerCenter -> parser -> IR (Mapping) -> emitter -> T-SQL
                               ^
                         expressions
```

### Parser (`pc2sql/parser.py`)

- Legge il layout `POWERMART/REPOSITORY/FOLDER`.
- Gestisce `SOURCE`/`TARGET` riutilizzabili, `TRANSFORMATION` (anche a livello folder, es. lookup `LKP_*`;
  una definizione locale al mapping vince su quella di folder), `INSTANCE`, `CONNECTOR`, `MAPPINGVARIABLE`.
- Arricchisce gli elementi group-based (Router, Union, Joiner) con `GROUP`, `FIELDDEPENDENCY`,
  attributi `GROUP`/`REF_FIELD`/`OUTPUTGROUP`/`ISSORTKEY`/`SORTDIRECTION` e `TEMPLATENAME`.
- Topological sort delle istanze; oggetti sconnessi accodati in ordine di inserimento.
- Robustezza su XML malformati da browser/re-save: scarta testo prima del primo `<`, ripara `<`, `&`, `"`
  non escapati negli attributi, gestisce virgolette interne alle espressioni con uno scanner dedicato.

### IR (`pc2sql/ir.py`)

- `Port`: tipo (INPUT/OUTPUT/INPUT-OUTPUT/LOCAL VARIABLE), espressione, tipo dati, attributi specifici
  (gruppo, `REF_FIELD`, `OUTPUTGROUP`, sort key, chiave primaria).
- `Group`: gruppi input/output/default con espressione di filtro.
- `Node`: istanza con porte, `TABLEATTRIBUTE`, definizione di riferimento, gruppo/dipendenze, `templatename`,
  riconoscimento della Union.
- `Edge`: collegamento campo-origine → campo-destinazione.
- `MappingVariable`: `$$NOME` (con `reference_name` senza `$$`), tipo, default, descrizione.
- `Mapping`: nodi, archi, ordine topologico, variabili e helper per sorgenti/target.

### Espressioni (`pc2sql/expressions.py`)

Traduzione best-effort, estensibile (casi in `_translate_scalars`). Copre:

- `IIF` → `CASE WHEN`, `DECODE` → `CASE`, anche annidati;
- `ISNULL`/`NOT ISNULL` → `IS NULL`/`IS NOT NULL`, `ZEROIFNULL`/`NVL` → `COALESCE`;
- `SUBSTR` → `SUBSTRING`, `REPLACESTR` → `REPLACE`, `CHR` → `CHAR`, `||` → `+`;
- `TO_CHAR`/`TO_DATE`/`TO_INTEGER`/`TO_DECIMAL`, `EXTRACT` → `YEAR`/`MONTH`/`DAY`/`DATEPART`, `GET_DATE_PART`, `DATE_DIFF` → `DATEDIFF`, `TRUNC`,
  `ADD_MONTHS` → `DATEADD`, `DATE 'x'`, `SYSDATE`/`CURRENT_DATE` → `GETDATE()`;
- `IN(...)`/`NOT IN(...)`, operatori logici maiuscoli, aggregati condizionali `FN(valore, condizione)`
  → `FN(CASE WHEN ... END)`, `NOT x = y` → `x <> y`;
- variabili mapping `$$DATA_ELAB` → `@DATA_ELAB`;
- commenti `--` e `/* ... */`, con reflow quando l'export ha appiattito tutto su una riga.

Le funzioni non riconosciute producono `-- WARNING: untranslated function: NOME(...)`.
Le `Sql Query` override dei Source Qualifier passano da `translate_sql` (dialetto Oracle/Teradata → T-SQL).

### Emitter (`pc2sql/emitter.py`)

Genera `DECLARE` variabili, poi `WITH` di CTE in ordine di flusso, poi `INSERT` finale verso il target.

| Oggetto PowerCenter | Resa T-SQL |
|---|---|
| Source Qualifier | CTE sulla tabella sorgente; `Source Filter` → `WHERE`; `Sql Query` override ha precedenza |
| Expression | CTE di rinomina/calcolo; `LOCAL VARIABLE` → catena di `CROSS APPLY` |
| Aggregator | CTE con `GROUP BY` su porte `GROUPBY` + aggregazioni |
| Filter | CTE con `WHERE` dalla *Filter Condition* |
| Router | una CTE per gruppo `<router>__<group>`; `DEFAULT` = negazione degli altri filtri |
| Joiner | CTE con `JOIN` master/detail secondo il tipo configurato |
| Union | Custom Transformation con template *Union Transformation* → CTE `UNION ALL`, mapping via connettori/`FIELDDEPENDENCY`, porte non collegate = `NULL` |
| Sorter | passthrough (`SELECT DISTINCT` se configurato); chiavi di ordinamento solo commentate (una CTE non garantisce ordine) |
| Lookup | `LEFT JOIN` su sorgente lookup (`Lookup Sql Override` o tabella + filter); chiamate `:LKP.NOME(...)` → sottoquery scalari correlate |
| Update Strategy | `INSERT`/`UPDATE`/`DELETE`/`MERGE` sul target secondo l'espressione |
| Target Definition | `INSERT ... SELECT` finale |
| Mapping variables | `DECLARE @NOME <tipo> = <valore>;` prima della `WITH` |
| Variabili locali ricorrenti `IIF(cond, seed, prev)` | finestre (`LAG`/window) |

Identificatori quotati con `[...]`, nomi qualificati quotati parte per parte
(`SCHEMA.TABELLA` → `[SCHEMA].[TABELLA]`).

## Esempi presenti

- Root: varianti `CAR_FUG_ST_EG_*_2017` (aggr, dett, stima uscite), `CAR_FUG_ST_FASCIA_2017`,
  `CAR_MD_MODELLI`, `CAR_MD_TIMING`, `EG_FUG_REP_1016_V2` (+ `_TEMP`), `UPD_FUG_ST_EG_*`,
  e un piccolo `NUOVE TAB PROD.SQL`.
- `oldfiles/`: molti altri mapping (es. `08_EG_FUG_L2_RTT_2016`, `CAR_EG_RENDICONTO_FUG_*`,
  `cbi*`, `tassi`, `provv_fact`, `demo_untranslated`).
- Gli XML sono esportazioni/ri-esportazioni con possibili difetti di formato; gli `.sql` sono output
  generati da versioni precedenti e possono differire dall'output attuale: usarli come riferimento
  qualitativo, non come golden file.

## Limiti e cose da tenere a mente

- Traduzione espressioni best-effort: le funzioni non riconosciute sono segnalate con WARNING, non perse.
- L'ordine delle righe in una CTE non è garantito: il sort dei Sorter è documentale, salvo dove
  alimenta finestre/righe precedenti.
- Grafi sconnessi/parziali non danno errore: gli oggetti vengono accodati.
- La CLI non valida la presenza del valore dopo `-o` (se manca, `IndexError`).
- Non ci sono test nel repo: eventuali regressioni vanno verificate con i test in `DSH/tests/` e confrontando gli output campione.
- `TO_CHAR` gestisce i formati data completi e le parti data `YYYY`/`YY`/... , `MM`, `DD`, `HH24`, `HH12`/`HH`, `MI`, `SS` (due cifre, con zeri iniziali); altri formati (es. `'MONTH'`) ricadono su `CAST(x AS VARCHAR(255))`.
- `*.sql` e `*.xml` sono ignorati da git: attenzione a non aspettarsi che i campioni siano versionati.

## Cosa è stato creato in DSH

- `DSH/README.md` — orientamento e comandi.
- `DSH/notes/workspace-analysis.md` — questo documento.
- `DSH/tests/smoke_convert.py` — smoke test su tutti gli XML (opzioni `--file`, `--include-oldfiles`).
- `DSH/tests/test_expressions.py` — test di regressione per `EXTRACT`, `TO_DECIMAL` e per l'IIF con argomento commentato.
- `DSH/out/` — output degli esperimenti.
- `DSH/scratch/` — appunti temporanei.
