# pc2sql — PowerCenter to SQL Server

**pc2sql** converte un'esportazione XML di repository Informatica PowerCenter in uno script T-SQL per Microsoft SQL Server.

Ogni oggetto PowerCenter (Source Definition, Target Definition, Source Qualifier, Expression, Aggregator, Filter, Router, Joiner, Union, Sorter, Lookup, Update Strategy, ...) viene tradotto in un oggetto SQL dedicato (una CTE o un blocco di istruzioni), mantenendo il nome originale come commento e concatenando gli oggetti nell'ordine del flusso dati. Le trasformazioni non vengono fuse in un'unica `SELECT`: lo script generato resta leggibile e tracciabile rispetto al mapping di partenza.

Sono disponibili due emettitori: **CTE** (`pc2sql_cte`, genera CTE) e **TMP** (`pc2sql_tmp`, genera tabelle temporanee locali). Il parser, l'IR e il traduttore di espressioni sono condivisi; i due package restano separati.

## Requisiti

- Python 3.10+ (sviluppato e testato con Python 3.13)
- Nessuna dipendenza esterna: usa solo la libreria standard (`xml.etree.ElementTree`, `re`, `pathlib`).

## Utilizzo

### Riga di comando

```bash
python run_pc2sql_cte.py <mapping.xml>
python run_pc2sql_cte.py <mapping.xml> -o output.sql
```

Senza `-o` lo script SQL viene stampato su standard output; con `-o` viene scritto sul file indicato.

È possibile eseguire anche il parser singolarmente per ispezionare il grafo del mapping:

```bash
python pc2sql_cte/parser.py <mapping.xml>
```

### Come libreria

```python
from pc2sql_cte import convert, parse, emit

sql = convert("mapping.xml")      # XML -> T-SQL
mapping = parse("mapping.xml")    # XML -> IR (ir.Mapping)
sql = emit(mapping)               # IR -> T-SQL (equivalente a convert)
```

### Versione TMP — tabelle temporanee

```bash
python run_pc2sql_tmp.py <mapping.xml>
python run_pc2sql_tmp.py <mapping.xml> -o output.sql
```

Come libreria:

```python
from pc2sql_tmp import convert
sql = convert("mapping.xml")
```

La TMP riusa parser, IR e traduzione espressioni della CTE; cambia solo l'emitter. Ogni oggetto intermedio diventa una **tabella temporanea locale** (`#nome`) invece di una CTE. Le differenze principali rispetto alla versione CTE:

- all'inizio dello script viene emesso il cleanup dei temp table (`IF OBJECT_ID(...) IS NOT NULL DROP TABLE ...`) per poter rieseguire lo script nella stessa sessione;
- ogni oggetto viene materializzato con `SELECT * INTO [#nome] FROM (...corpo...) AS src;`;
- tutte le materializzazioni precedono le scritture finali, quindi un mapping con più target (o con rami che convergono) riusa gli stessi risultati intermedi; con le CTE ogni target richiederebbe una catena separata;
- niente `GO` tra le istruzioni, così i `DECLARE @variabile` restano visibili per tutto il batch;
- nessuna transazione automatica: lo script è una sequenza di istruzioni; avvolgerlo in `BEGIN TRAN ... COMMIT` in ambienti critici è consigliato.

Richiede SQL Server 2012+ (il codice generato usa già `TRY_CAST`/`TRY_CONVERT`) e il permesso di creare tabelle in `tempdb`.

## CTE o TMP: confronto

Le due versioni condividono parser, IR e traduzione delle espressioni; cambia solo l'emitter. La CTE genera un unico blocco `WITH`, la TMP materializza ogni passo in una tabella temporanea locale.

| Aspetto | Versione CTE (`pc2sql_cte`) | Versione TMP (`pc2sql_tmp`) |
|---|---|---|
| Oggetto SQL per ogni oggetto PowerCenter | CTE `[nome] AS (...)` | tabella temporanea locale `[#nome]` |
| Visibilità | solo l'istruzione immediatamente successiva al `WITH` | tutto il batch/sessione |
| Mapping con più target | non supportati dall'emitter attuale: solo la prima scrittura finale vede le CTE, le successive falliscono (`Invalid object name`) | supportati: ogni scrittura finale legge gli stessi temp table |
| Condivisione dei risultati tra rami/target | possibile solo dentro il singolo statement; per più target bisognerebbe duplicare la catena `WITH` | ogni passo è calcolato una volta e riusato da tutti i rami |
| Materializzazione | nessuna: le CTE possono essere fuse/ottimizzate nello statement | ogni passo viene scritto in `tempdb` |
| Prestazioni | in genere migliori su mapping lineari con filtri selettivi (filter pushdown) | overhead di scrittura/lettura per passo e perdita di pushdown tra passi; può aiutare su piani complessi o con riuso |
| Statistiche/piani | l'ottimizzatore vede un unico statement | ogni temp table ha statistiche e un confine di piano; più statement da compilare |
| Riesecuzione nella stessa sessione | nessuna pulizia necessaria | cleanup iniziale con `IF OBJECT_ID(...) IS NOT NULL DROP TABLE ...` |
| Atomicità | la catena CTE e la scrittura finale sono un'unica istruzione (per target) | più istruzioni indipendenti: in autocommit non c'è atomicità tra passi/target; usare una transazione esplicita se serve |
| Permessi | SELECT sulle sorgenti e INSERT/UPDATE/DELETE sui target | anche CREATE TABLE in `tempdb` |
| Ispezione dei risultati intermedi | non disponibile dopo l'esecuzione | possibile in SSMS finché la sessione resta aperta |
| `GO` e variabili | niente `GO`: i `DECLARE` restano validi per il batch | niente `GO`: i `DECLARE` restano validi per il batch |
| Ordine delle righe | non garantito | non garantito |

Quando usare quale:

- **CTE**: mapping con un solo target, pipeline lineare, script più leggero e senza oggetti in `tempdb`; è la versione più vicina a un'unica query ottimizzabile.
- **TMP**: mapping con più target, diramazioni che convergono, necessità di condividere i risultati intermedi o di ispezionarli; è l'unica versione che oggi gestisce correttamente i mapping multi-target come `CAR_FUG_ST_EG_REP_STAT_AGGR_2017`, `CAR_FUG_ST_EG_REP_STAT_ANNO_CORR_2017` ed `EG_FUG_REP_1016_V2`.

## Architettura

La pipeline è composta da tre fasi:

```
XML PowerCenter  ->  parser  ->  IR (ir.Mapping)  ->  emitter  ->  T-SQL
                                  ^
                          expressions (traduzione
                          espressioni e SQL)
```

### `pc2sql_cte/parser.py` — XML → IR

Legge il layout standard `POWERMART/REPOSITORY/FOLDER`:

- **SOURCE / TARGET**: definizioni riutilizzabili a livello di folder.
- **TRANSFORMATION**: definizioni riutilizzabili (anche a livello di folder, es. i lookup `LKP_*`); una definizione locale al mapping ha precedenza su quella con lo stesso nome a livello di folder.
- **INSTANCE**: istanze degli oggetti; per le trasformazioni eredita porte, attributi, gruppi e dipendenze dalla definizione e conserva il nome dell'istanza.
- **CONNECTOR**: archi tra istanze (`Edge`) che collegano campo a campo.
- **MAPPINGVARIABLE**: variabili/parametri del mapping (`$$DATA_ELAB`, ...).

Gli elementi **group-based** (Router, Union, Joiner) vengono arricchiti con `<GROUP>` (inclusa l'espressione di filtro dei gruppi di output del Router), `<FIELDDEPENDENCY>` (per l'Union), attributi `GROUP` / `REF_FIELD` / `OUTPUTGROUP` / `ISSORTKEY` / `SORTDIRECTION` e `TEMPLATENAME` (identifica la Union come Custom Transformation con template `Union Transformation`).

Il parser esegue anche un **topological sort** delle istanze seguendo i connettori, così l'emitter le processa in ordine di flusso dati (gli oggetti sconnessi vengono accodati in ordine di inserimento).

#### Robustezza sull'input

Le esportazioni PowerCenter salvate da browser o ri-salvate contengono spesso difetti di formato:

- contenuto testuale prima del primo `<` (banner del browser) — viene scartato;
- `<`, `&` o `"` non escapati dentro i valori degli attributi (es. `<=`, letterali con virgolette) — vengono riparati prima del parsing;
- virgolette interne a un'espressione che sembrano chiudere l'attributo ma non lo fanno — gestite da uno scanner dedicato.

Per XML ben formati queste fasi non alterano nulla.

### `pc2sql_cte/ir.py` — Rappresentazione intermedia

L'IR è **oggetto-per-oggetto**, speculare al modello PowerCenter:

- `Port`: singola porta con tipo (`INPUT`, `OUTPUT`, `INPUT/OUTPUT`, `LOCAL VARIABLE`, ...), espressione, tipo dati e attributi specifici (gruppo, `REF_FIELD`, `OUTPUTGROUP`, sort key, chiave primaria).
- `Group`: elemento `<GROUP>` delle trasformazioni group-based (input/output/default, espressione di filtro).
- `Node`: un'istanza PowerCenter con porte, `TABLEATTRIBUTE`, definizione di riferimento, gruppo/dipendenze, `templatename`, proprietà per porte di input/output/variabili locali e riconoscimento della Union.
- `Edge`: connessione tra due istanze (campo di origine → campo di destinazione).
- `MappingVariable`: variabile di mapping (`$$NAME`, tipo, default, descrizione), con `reference_name` senza prefisso `$$`.
- `Mapping`: contiene nodi, archi, ordine topologico, variabili e helper per accedere a sorgenti/target.

### `pc2sql_cte/expressions.py` — Traduzione espressioni e SQL

Traduce le espressioni PowerCenter in sintassi T-SQL, con approccio estensibile e **best-effort**: ciò che non viene riconosciuto non viene perso silenziosamente.

Traduzioni principali:

- **Condizionali**: `IIF(...)` → `CASE WHEN ... THEN ... END` (anche annidati), `DECODE(...)` → `CASE ... END`.
- **NULL**: `ISNULL(x)` / `NOT ISNULL(x)` → predicati `IS NULL`/`IS NOT NULL`, `ZEROIFNULL(x)` → `COALESCE(x, 0)`, `NVL(a, b)` → `COALESCE(a, b)`.
- **Stringhe**: `SUBSTR` → `SUBSTRING`, `REPLACESTR` → `REPLACE`, `CHR` → `CHAR`, `||` → `+`.
- **Conversioni**: `TO_CHAR` → `CAST(... AS VARCHAR(...))` / `CONVERT` con stile per formati data riconosciuti / estrazione di anno e parti data (`MM`, `DD`, `HH24`, `HH12`/`HH`, `MI`, `SS`, sempre a due cifre); `TO_DATE` → `TRY_CONVERT(DATE, ...)`, `TO_INTEGER` → `TRY_CAST(... AS INT)`, `TO_DECIMAL(x, s)` → `TRY_CAST(x AS DECIMAL(38, s))`, `GET_DATE_PART(x, 'YYYY')` → estrazione con `YEAR`.
- **Date**: `DATE_DIFF` → `DATEDIFF`, `TRUNC` → `CAST(... AS DATE)` oppure `ROUND(..., 1)`, `ADD_MONTHS` → `DATEADD(MONTH, ...)`, `EXTRACT(unit FROM x)` → `YEAR(x)`/`MONTH(x)`/`DAY(x)` oppure `DATEPART(unit, x)`, `DATE 'x'` → `CAST('x' AS DATE)`, `SYSDATE`/`CURRENT_DATE` → `GETDATE()`.
- **Predicati e aggregati**: `IN(x, a, b)` / `NOT IN(...)` → `x IN (...)` / `x NOT IN (...)`, operatori logici in maiuscolo, aggregati condizionali `FN(valore, condizione)` → `FN(CASE WHEN condizione THEN valore END)`, `NOT x = y` → `x <> y` (dialetto Teradata).
- **Variabili di mapping**: `$$DATA_ELAB` → `@DATA_ELAB` (dichiarate dall'emitter).
- **Commenti**: gestione di commenti `--` e `/* ... */`, anche quando l'esportazione ha appiattito un'intera espressione su una riga, con reflow su più righe per evitare che un commento "inghiotta" il codice successivo.

Le funzioni non riconosciute vengono segnalate con un commento inline:

```sql
-- WARNING: untranslated function: NOME(...)
```

Le `Sql Query` override dei Source Qualifier passano da `translate_sql`, che converte i costrutti del dialetto sorgente (Oracle/Teradata) in T-SQL.

### `pc2sql_cte/emitter.py` — IR → T-SQL

Genera uno script con `WITH` di CTE concatenate in ordine di flusso, seguite dall'`INSERT` finale verso il target.

Regole e trasformazioni gestite:

- **Source Qualifier** → CTE sulla tabella sorgente associata; `Source Filter` diventa `WHERE`; una `Sql Query` override ha precedenza.
- **Expression** → CTE che rinomina/calcola le porte di output; le `LOCAL VARIABLE` diventano una catena di `CROSS APPLY` così gli aggregati possono riferirsi a variabili locali.
- **Aggregator** → CTE con `GROUP BY` sulle porte `GROUPBY` e funzioni di aggregazione sulle altre.
- **Filter** → CTE con `WHERE` dalla *Filter Condition*.
- **Router** → una CTE per ogni gruppo di output (`<router>__<group>`); il gruppo `DEFAULT` è calcolato come negazione degli altri filtri.
- **Joiner** → CTE con `JOIN` tra master e detail, direzione del join dal tipo configurato.
- **Union** (Custom Transformation con template *Union Transformation*) → CTE con `UNION ALL` tra gli input, mappando le colonne tramite i connettori e le `FIELDDEPENDENCY`; le porte di input non collegate valgono `NULL`.
- **Sorter** → CTE passthrough (`SELECT DISTINCT` se configurato); le chiavi di ordinamento sono documentate come commenti, perché una CTE T-SQL non ha ordinamento garantito. L'ordine del Sorter viene comunque usato per le finestre/righe precedenti nelle Expression.
- **Lookup Procedure (Lookup)** → CTE con `LEFT JOIN` sulla sorgente del lookup (`Lookup Sql Override` oppure `Lookup table name` + `Lookup Source Filter`) e condizione di correlazione tra le porte; comportamento passivo: le righe senza match mantengono i dati della pipeline con i campi lookup a `NULL`. Le chiamate a lookup non connessi (`:LKP.NOME(...)`) sono riscritte come sottoquery scalari correlate.
- **Update Strategy** → `INSERT` / `UPDATE` / `DELETE` / `MERGE` verso il target in base alla *Update Strategy Expression*.
- **Target Definition** → `INSERT ... SELECT` finale.
- **Variabili di mapping** → `DECLARE @NOME <tipo> = <valore>;` emessi prima della `WITH`.
- **Variabili locali ricorrenti** (`IIF(cond, seed, prev)`) → finestre (`LAG`/window function) ordinate secondo il flusso, invece di riferimenti in avanti.

Tutti gli identificatori sono quotati con parentesi quadre; nomi qualificati (`SCHEMA.TABELLA`) vengono quotati parte per parte. Ogni oggetto PowerCenter è preceduto da un banner di commento con tipo, nome e definizione di origine.

## Esempio

```bash
python run_pc2sql_cte.py CAR_FUG_ST_FASCIA_2017.xml -o CAR_FUG_ST_FASCIA_2017.sql
```

Lo script risultante contiene:

```sql
WITH
-- PowerCenter Source Qualifier: SQ_ST_FASCIA
[SQ_ST_FASCIA] AS (
    SELECT ...
    FROM [ST_FASCIA1]
),
-- PowerCenter Expression: EXPTRANS
[EXPTRANS] AS ( ... )
INSERT INTO [ST_FASCIA_2017] (...) SELECT ...
```

## Struttura del repository

| Percorso | Descrizione |
|---|---|
| `run_pc2sql_cte.py` | CLI di conversione (CTE) |
| `run_pc2sql_tmp.py` | CLI di conversione (TMP, tabelle temporanee) |
| `pc2sql_cte/parser.py` | Parser XML PowerCenter → IR |
| `pc2sql_cte/ir.py` | Classi della rappresentazione intermedia |
| `pc2sql_cte/expressions.py` | Traduttore espressioni/funzioni PowerCenter → T-SQL |
| `pc2sql_cte/emitter.py` | Generatore T-SQL dall'IR (CTE) |
| `pc2sql_tmp/emitter.py` | Generatore T-SQL dall'IR (temp table) |
| `DSH/` | Note, test e strumenti di supporto |
| `*.xml` / `*.sql` | Esempi di esportazioni PowerCenter e output generati (ignorati da git) |
| `oldfiles/` | Esempi e output di versioni precedenti (ignorati da git) |

## Note e limiti

- La traduzione delle espressioni è **best-effort ed estensibile**: si estende aggiungendo nuovi casi in `pc2sql_cte/expressions.py` (es. i passaggi di `_translate_scalars`).
- Le funzioni non riconosciute sono evidenziate con `-- WARNING: untranslated function: ...` per evitare di perdere logica di business.
- Una CTE T-SQL non garantisce l'ordine delle righe: le chiavi di ordinamento dei Sorter restano documentali, salvo dove servono a finestre/righe precedenti. Lo stesso vale per le tabelle temporanee della versione TMP.
- Gli oggetti sconnessi o grafi parziali non causano errori: vengono comunque accodati in ordine di inserimento.
- Nella TMP ogni passo intermedio viene materializzato in `tempdb`: a fronte di un maggiore uso di spazio e di possibili differenze nei piani di esecuzione (i filtri non vengono più spinti attraverso i passi), si guadagna la condivisione dei risultati tra più target.
