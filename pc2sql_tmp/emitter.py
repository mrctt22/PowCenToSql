"""Emitter tmp: IR (ir.Mapping) -> SQL Server (T-SQL) with temporary tables.

This is the temp-table output strategy.  ``pc2sql_cte.emitter`` stays untouched
and continues to generate CTEs; this module reuses the ``pc2sql_cte`` parser,
IR and expression translator and changes only how the pipeline relations are
materialised.

Design rule enforced here (mirrors the PowerCenter object model):

* one PowerCenter object  ->  one local temporary table (``#name``),
* every object keeps its PowerCenter name in a ``-- PowerCenter ...`` comment
  and in its temp-table name,
* transformations are NOT fused into a single SELECT: each expression /
  aggregator / source qualifier / filter / joiner / union is materialised in
  data-flow order and referenced by its temp-table name.

Why temp tables: a CTE is visible only to the single statement that follows
its ``WITH``, so a mapping with several targets needs one statement per target
and cannot share one CTE chain.  Local temp tables live for the whole batch,
so every branch is computed once and all target writes can read it.  They also
make intermediate results inspectable.

Group-based transformations are expanded into one temp table per output group:

* Filter           -> temp table with a WHERE (the ``Filter Condition``).
* Router           -> one temp table per ``<GROUP TYPE="OUTPUT">`` (and the
  DEFAULT group as the ``NOT(...)`` of the others), named
  ``#<router>__<group>``.
* Joiner           -> temp table with a JOIN (master = ``.../MASTER`` ports,
  detail = the other input group, direction from ``Join Type``).
* Union            -> temp table with ``UNION ALL`` of every input group.
* Sorter           -> passthrough temp table (``SELECT DISTINCT`` when
  ``Distinct=YES``); sort keys remain comments because a temp table has no
  guaranteed row order either.
* Lookup Procedure -> temp table with a ``LEFT JOIN`` against the lookup source
  (passive lookup; unconnected ``:LKP`` calls remain scalar subqueries).
* Update Strategy  -> an INSERT / UPDATE / DELETE / MERGE statement whose form
  follows ``Update Strategy Expression``; it reads the upstream temp table.

Per-object details worth knowing:

* Source Qualifier -> temp table over the associated source table (or its
  ``Sql Query`` override wrapped in a derived table).
* Expression / Aggregator -> ``LOCAL VARIABLE`` ports become a CROSS APPLY
  chain; previous-row variables become window-function layers.

Emission rules specific to this emitter:

* each relation is created with
  ``SELECT * INTO [#name] FROM (<select>) AS src;`` (the wrapper keeps the
  translation uniform for UNION, lookup joins, Source Qualifier overrides, ...);
* at the top of the script every temp table is dropped when it already exists,
  so the script can be re-run in the same SSMS session;
* there is no ``GO`` between statements, so ``DECLARE @variable`` issued for
  the mapping variables stays in scope for the whole batch;
* writes to targets happen only after every relation has been materialised.

``<MAPPINGVARIABLE>`` objects still become batch-scoped ``DECLARE`` statements
(``$$DATA_ELAB`` becomes ``@DATA_ELAB``) emitted before the temp tables.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from pc2sql_cte.expressions import has_flattened_comments, split_iif, translate, translate_sql
from pc2sql_cte.ir import Edge, Mapping, MappingVariable, Node, Port


def _ident(name: str) -> str:
    """T-SQL bracket-quoted identifier."""
    return "[" + name.replace("]", "]]") + "]"


def _qualified(name: str) -> str:
    """Bracket-quote a possibly schema-qualified name (``EQG.TABLE``)."""
    parts = [part.strip() for part in name.split(".") if part.strip()]
    return ".".join(_ident(part) for part in parts) if parts else _ident(name or "?")


# --- temp-table naming --------------------------------------------------------

# Local temporary table names are limited to 116 characters in SQL Server
# (the '#' prefix included).  A mapping object name longer than that is
# shortened with a deterministic hash suffix, so definition and references keep
# matching across runs.
_MAX_TEMP_NAME = 116


@dataclass(frozen=True)
class _TempName:
    """Raw (``#name``) and bracket-quoted form of one temp table."""
    raw: str
    ref: str


class _Names:
    """Allocate one unique local temp-table name per pipeline relation.

    Relations are keyed by the PowerCenter object (or Router group), not by the
    generated name, so every reference to an upstream object resolves to the
    same temp table.  Names are case-insensitively unique (SQL Server's usual
    default collation) and never start with ``##`` (which would be a global
    temp table).
    """

    def __init__(self) -> None:
        self._by_key: dict[tuple, _TempName] = {}
        self._used: dict[str, tuple] = {}
        self._order: list[_TempName] = []

    def _allocate(self, key: tuple, logical: str) -> _TempName:
        existing = self._by_key.get(key)
        if existing is not None:
            return existing
        base = logical or "relation"
        if base.startswith("#"):
            base = "_" + base.lstrip("#")
        candidate = "#" + base
        if len(candidate) > _MAX_TEMP_NAME or candidate.casefold() in self._used:
            digest = hashlib.sha1(repr(key).encode("utf-8")).hexdigest()
            for hash_len in (8, 12, 16, 40):
                suffix = "_" + digest[:hash_len]
                room = _MAX_TEMP_NAME - 1 - len(suffix)
                candidate = "#" + base[:room] + suffix
                if candidate.casefold() not in self._used:
                    break
            else:
                raise RuntimeError(f"cannot allocate a unique temp table for {logical!r}")
        temp = _TempName(raw=candidate, ref=_ident(candidate))
        self._by_key[key] = temp
        self._used[candidate.casefold()] = key
        self._order.append(temp)
        return temp

    def node(self, name: str) -> _TempName:
        """Temp table for a PowerCenter transformation instance."""
        return self._allocate(("node", name), name)

    def router_group(self, router_name: str, group_name: str) -> _TempName:
        """Temp table for one Router output group (``<router>__<group>``)."""
        return self._allocate(("router", router_name, group_name), f"{router_name}__{group_name}")

    def all(self) -> list[_TempName]:
        """Every allocated temp table, in creation order."""
        return list(self._order)


@dataclass
class _Relation:
    """One data-flow object ready to be materialised into a temp table."""
    temp: _TempName
    header: list[str]    # banner and notes, emitted as comments above the query
    body: str            # SELECT statement (no trailing semicolon)


def _drop_temp_statements(names: _Names) -> list[str]:
    """Cleanup block making the script re-runnable in the same SSMS session."""
    temps = names.all()
    if not temps:
        return []
    out = [
        "-- ==========================================================================",
        "-- Temp table cleanup (from a previous run in the same session, if any)",
        "-- ==========================================================================",
    ]
    for temp in temps:
        # OBJECT_ID works on SQL Server versions before DROP TABLE IF EXISTS
        # (the rest of the generated code targets SQL Server 2012+).
        literal = ("tempdb.." + temp.raw).replace("'", "''")
        out.append(f"IF OBJECT_ID(N'{literal}') IS NOT NULL DROP TABLE {temp.ref};")
    return out


def _materialize_relation(relation: _Relation) -> str:
    """``SELECT * INTO #temp FROM (body) AS src;`` for one relation.

    Wrapping the SELECT in a derived table keeps the translation uniform for
    every construct (UNION ALL, lookup LEFT JOIN, CROSS APPLY, source SQL
    override, ...) and preserves the column names/types inferred by the inner
    query, exactly as the CTE version did.
    """
    body = relation.body.strip()
    if body.endswith(";"):
        body = body[:-1].rstrip()
    indented = "\n".join(
        ("    " + line) if line.strip() else line for line in body.splitlines()
    )
    return "\n".join([
        f"SELECT * INTO {relation.temp.ref}",
        "FROM (",
        indented,
        ") AS src;",
    ])


def _banner(node: Node) -> str:
    return (
        f"-- ==========================================================================\n"
        f"-- PowerCenter {node.type}: {node.name}"
        + (f"   (definition: {node.definition})" if node.definition != node.name else "")
        + f"\n"
        f"-- =========================================================================="
    )


def _upstreams(m: Mapping, node: Node) -> list[str]:
    """Names of the instances that feed this node, deduplicated."""
    seen: list[str] = []
    for e in m.edges:
        if e.to_obj == node.name and e.from_obj not in seen:
            seen.append(e.from_obj)
    return seen


def _translate(expr: str, m: Mapping) -> str:
    """Translate a PowerCenter expression.

    Mapping variables are resolved and unconnected-lookup calls
    (``:LKP.<name>(...)``) become correlated scalar subqueries over the lookup
    source, so an expression can call a lookup that no connector feeds.
    """
    if _LOOKUP_CALL_RE.search(expr):
        expr = _rewrite_lookup_calls(expr, m)
    return translate(expr, m.variable_names)


def _input_map(m: Mapping, node: Node) -> dict[str, str]:
    """input port name -> upstream column name (from the connectors)."""
    return {e.to_field: e.from_field for e in m.edges if e.to_obj == node.name}


def _render_select_list(items: list[tuple[str, str]]) -> str:
    """Render SELECT items as ``code[,]  -- comment`` lines.

    ``items`` holds ``(code, comment)`` pairs.  A T-SQL ``--`` comment runs to
    the end of the line, so the separator comma belongs to the SQL item and
    must be emitted *before* the comment: ``expr AS [x],  -- x``.  Emitting
    ``expr AS [x]  -- x,`` would comment out the comma and leave the SELECT
    list unterminated.
    """
    out: list[str] = []
    last = len(items) - 1
    for idx, (code, comment) in enumerate(items):
        line = "        " + code
        if idx != last:
            line += ","
        if comment:
            line += f"  -- {comment}"
        out.append(line)
    return "\n".join(out)


def _substitute(expr: str, mapping: dict[str, str]) -> str:
    """Whole-word replacement of port/local-variable names (longest first).

    Two-phase: names are first replaced by unique placeholder tokens, then the
    tokens by their target values.  This avoids re-substituting the *replacement
    text* when two names share a prefix (e.g. ``ID_RAPPORTO`` and
    ``ID_RAPPORTO1``): a later, shorter name would otherwise match inside an
    already-emitted ``[ID_RAPPORTO]`` value.
    """
    names = sorted(mapping, key=len, reverse=True)
    tokens: list[tuple[str, str]] = []
    for i, name in enumerate(names):
        tok = f"\x00pc{i}\x00"
        expr = re.sub(r"\b" + re.escape(name) + r"\b", tok, expr)
        tokens.append((tok, mapping[name]))
    for tok, val in tokens:
        expr = expr.replace(tok, val)
    return expr


# --- upstream temp-table resolution ------------------------------------------

def _router_group_for_field(node: Node, field: str) -> str:
    """Name of the Router output group that owns ``field`` (or '')."""
    for p in node.ports:
        if p.name == field:
            return p.group or ""
    return ""


def _upstream_ref_for_edge(m: Mapping, names: _Names, edge: Edge) -> str:
    """Quoted temp table feeding ``edge`` (Router fields resolve to their group)."""
    up = m.nodes.get(edge.from_obj)
    if up is not None and up.type == "Router":
        group = _router_group_for_field(up, edge.from_field)
        return names.router_group(up.name, group).ref
    return names.node(edge.from_obj).ref


def _upstream_node_ref(
    m: Mapping, node: Node, up_name: str, names: _Names,
    to_fields: set[str] | None = None,
) -> str:
    """Quoted temp table of ``up_name`` as seen from ``node``.

    A Router has no base relation: it is split into one temp table per output
    group, so its reference is resolved from the connector field.  ``to_fields``
    optionally restricts the search to the connector fields of one side (Joiner
    master/detail).
    """
    for e in m.edges:
        if e.to_obj != node.name or e.from_obj != up_name:
            continue
        if to_fields is not None and e.to_field not in to_fields:
            continue
        return _upstream_ref_for_edge(m, names, e)
    return names.node(up_name).ref


def _upstream_refs(m: Mapping, node: Node, names: _Names) -> list[str]:
    """Temp-table references (already bracket-quoted) that feed this node.

    A Router upstream is split into one temp table per output group, so its
    reference is resolved per connector field back to the group temp table.
    """
    refs: list[str] = []
    for e in m.edges:
        if e.to_obj != node.name:
            continue
        up = m.nodes.get(e.from_obj)
        if up is not None and up.type == "Router":
            refs.append(names.router_group(
                up.name, _router_group_for_field(up, e.from_field)).ref)
        else:
            refs.append(names.node(e.from_obj).ref)
    seen: set[str] = set()
    out: list[str] = []
    for r in refs:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


# --- banner / source / target -------------------------------------------------

def _emit_source_def(node: Node) -> str:
    lines = [
        _banner(node),
        f"--   database : {node.dbdname or '(n/a)'}",
        f"--   owner    : {node.ownername or '(n/a)'}",
        f"--   columns  : {len(node.ports)}",
        "--   (physical read is performed by the Source Qualifier attached to it)",
    ]
    return "\n".join(lines)


def _emit_target_def(node: Node) -> str:
    return "\n".join([
        _banner(node),
        f"--   columns  : {len(node.ports)}",
    ])


# PowerCenter datatype -> T-SQL type used for the variable declarations.
_PC_TYPE_TO_SQL = {
    "string": "VARCHAR",
    "nstring": "NVARCHAR",
    "date/time": "DATETIME2",
    "date": "DATE",
    "decimal": "DECIMAL",
    "double": "FLOAT",
    "real": "REAL",
    "integer": "INT",
    "bigint": "BIGINT",
    "smallint": "SMALLINT",
    "tinyint": "TINYINT",
}
_STRING_TYPES = ("string", "nstring")
_TEMPORAL_TYPES = ("date/time", "date")


def _variable_declaration(v: MappingVariable) -> str:
    """``DECLARE @NAME <type> = <value>;`` for one mapping variable.

    T-SQL variables (rather than SQLCMD ``:setvar``) keep the script runnable
    in SSMS without SQLCMD mode.  The declaration carries no value when the
    PowerCenter variable has no default, so a forgotten setting cannot silently
    filter on an arbitrary date.
    """
    kind = (v.datatype or "").strip().lower()
    sql_type = _PC_TYPE_TO_SQL.get(kind, "VARCHAR(255)")
    if kind in _STRING_TYPES:
        limit = 4000 if kind == "nstring" else 8000
        precision = int(v.precision) if v.precision.isdigit() else 0
        sql_type = f"{sql_type}(MAX)" if not 0 < precision <= limit else f"{sql_type}({precision})"
    elif kind == "decimal":
        if v.precision.isdigit():
            sql_type = f"DECIMAL({v.precision}{', ' + v.scale if v.scale.isdigit() else ''})"
        else:
            sql_type = "DECIMAL(18, 2)"

    if not v.default:
        value = "NULL"
    elif kind in _STRING_TYPES or kind in _TEMPORAL_TYPES:
        value = "'" + v.default.replace("'", "''") + "'"
    else:
        value = v.default

    return f"DECLARE @{v.reference_name} {sql_type} = {value};"


def _emit_mapping_variables(m: Mapping) -> str:
    """MAPPINGVARIABLE objects -> batch-scoped DECLARE statements."""
    if not m.variables:
        return ""
    lines = [
        "-- ==========================================================================",
        "-- Mapping variables (PowerCenter MAPPINGVARIABLE)",
        "-- ==========================================================================",
    ]
    for v in m.variables:
        details = [v.type_text or "string"]
        if v.aggfunction:
            details.append(f"aggregate={v.aggfunction}")
        if v.isparam:
            details.append(f"parameter={v.isparam}")
        if v.description:
            details.append(v.description)
        lines.append(f"--   {v.name}  ({', '.join(details)})")
    lines.append("--   Set each value before running the script: a variable left NULL makes")
    lines.append("--   the date comparisons evaluate to NULL (no rows) instead of comparing")
    lines.append("--   against an arbitrary date.")
    for v in m.variables:
        lines.append(_variable_declaration(v))
    return "\n".join(lines)


def _emit_sq(node: Node, m: Mapping, names: _Names) -> _Relation:
    """Source Qualifier -> temp table selecting the source columns.

    The physical table is the *associated source definition* (the
    ASSOCIATED_SOURCE_INSTANCE on the SQ instance), not the SQ's own name, and
    its OWNERNAME is the schema: a mapping can read several sources, so the
    owner is resolved per Source Qualifier.  The ``Source Filter`` attribute is
    the row filter PowerCenter applies on the source read, so it becomes the
    WHERE clause (a ``Sql Query`` override replaces the whole read instead).
    """
    assoc = m.nodes.get(node.associated_source) if node.associated_source else None
    table_name = node.associated_source or node.definition or node.name
    owner = assoc.ownername if assoc is not None else ""
    table = _ident(table_name)
    if owner:
        table = f"{_ident(owner)}.{table}"

    cols = [p.name for p in node.output_ports]

    filter_attr = node.attributes.get("Source Filter", "").strip()
    query_attr = node.attributes.get("Sql Query", "").strip()

    header = [_banner(node)]
    if query_attr:
        # Custom SQL override: dialect functions are translated to T-SQL and
        # the query is materialised in a temp table so downstream references
        # resolve to a defined name.
        header.append("--   custom SQL override (source dialect translated, materialised as a temp table)")
        if has_flattened_comments(query_attr):
            header.append("--   the export had flattened this override onto one line: its '--'")
            header.append("--   comments are back on their own lines (verify their extent)")
        return _Relation(
            names.node(node.name),
            header,
            translate_sql(query_attr, m.variable_names),
        )

    body = ["    SELECT"]
    body.append("        " + ",\n        ".join(_ident(c) for c in cols))
    body.append(f"    FROM {table}")
    if filter_attr:
        # The Source Filter is the WHERE of the source read: translate it (it
        # is written in the source dialect and may use mapping variables) and
        # apply it, rather than keeping it as a comment.
        cond = translate_sql(filter_attr, m.variable_names)
        filter_body = "\n".join(
            line for line in cond.splitlines() if not line.lstrip().startswith("--")
        ).strip()
        if filter_body:
            if "\n" in cond:
                body.append("    WHERE")
                body.extend(
                    ("        " + line) if line.strip() else line
                    for line in cond.splitlines()
                )
            else:
                body.append(f"    WHERE {cond}")
        else:
            body.append("    -- Source Filter is fully commented out in the export:")
            body.append("    -- " + filter_attr)
    return _Relation(names.node(node.name), header, "\n".join(body))


# --- relational temp-table transformations -----------------------------------

def _referenced_names(expr: str, names: list[str]) -> list[str]:
    """The local-variable ``names`` used by ``expr``, in order of appearance."""
    hits: list[tuple[int, str]] = []
    for name in names:
        mo = re.search(r"\b" + re.escape(name) + r"\b", expr, re.IGNORECASE)
        if mo:
            hits.append((mo.start(), name))
    hits.sort()
    return [name for _, name in hits]


def _blank_names(expr: str, names: list[str]) -> str:
    """Replace the given port names with ``NULL`` (unsupported references)."""
    for name in names:
        expr = re.sub(r"\b" + re.escape(name) + r"\b", "NULL", expr, flags=re.IGNORECASE)
    return expr


def _window_order(node: Node, m: Mapping, in_map: dict[str, str]) -> list[str]:
    """``ORDER BY`` items describing the row order PowerCenter sees.

    Variable ports are evaluated row by row in pipeline order, which a Sorter
    directly upstream defines.  Returns ``[]`` when there is no Sorter, in
    which case the caller falls back to an arbitrary order (documented).
    """
    for up_name in _upstreams(m, node):
        up = m.nodes.get(up_name)
        if up is None or up.type != "Sorter":
            continue
        items: list[str] = []
        for p in up.ports:
            if (p.issortkey or "").strip().upper() != "YES":
                continue
            col = next((ip for ip, src in in_map.items() if src == p.name), None)
            if col is None:
                continue
            direction = "DESC" if (p.sortdirection or "").upper().startswith("DESC") else "ASC"
            items.append(f"{_ident(col)} {direction}")
        if items:
            return items
        break
    return []


def _local_variable_plan(
    node: Node, m: Mapping, order_items: list[str]
) -> tuple[list[tuple[str, list[str]]], list[str], dict[str, str], list[str]]:
    """Translate the ``LOCAL VARIABLE`` ports of an Expression / Aggregator.

    PowerCenter evaluates local variable ports in port order and keeps their
    value from the previous row, so a port that references itself or a variable
    declared *after* it is an accumulator: ``IIF(cond, seed, prev)``.  It cannot
    be a plain ``CROSS APPLY`` (the referenced column would not exist yet), so
    it becomes two window layers: a running count of the rows where ``cond``
    holds tags each seed row with a group number, and the seed value is spread
    over that group.

    Returns ``(layers, applies, alias, notes)``: ``layers`` are the subqueries
    to nest over the input, innermost first as ``(alias, body_lines)``;
    ``applies`` are the ``CROSS APPLY`` lines of the plain variables; ``alias``
    maps a variable name to the SQL reference of its value; ``notes`` are the
    comments that document what could not be translated exactly.
    """
    variables = node.local_variables
    names = [v.name for v in variables]
    position = {n.lower(): i for i, n in enumerate(names)}
    order = ", ".join(order_items) if order_items else "(SELECT NULL)"
    running = f"ORDER BY {order} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW"

    layers: list[tuple[str, list[str]]] = []
    applies: list[str] = []
    alias: dict[str, str] = {}
    notes: list[str] = []
    folded: set[str] = set()        # helper variables merged into an accumulator
    source = "src"
    seq = 0

    for pos, variable in enumerate(variables):
        if variable.name in folded:
            continue
        raw = (variable.expression or "").strip()
        forward = [n for n in _referenced_names(raw, names) if position[n.lower()] >= pos]

        holder = None
        if len(forward) == 1:
            if forward[0].lower() == variable.name.lower():
                holder = variable
            else:
                candidate = variables[position[forward[0].lower()]]
                if (candidate.expression or "").strip().lower() == variable.name.lower():
                    holder = candidate
        parts = split_iif(raw) if holder is not None else None
        if parts is None or parts[2].strip().lower() != holder.name.lower():
            if not forward:
                expr = _translate(_substitute(raw, alias), m)
                applies.append(f"    CROSS APPLY (SELECT {expr} AS {_ident(variable.name)}) lv{seq}")
            else:
                where = ", ".join(forward)
                notes.append(
                    f"--   NOTE: {variable.name} reads the previous-row value of {where} in a shape"
                    f" that cannot be translated; the reference is emitted as NULL"
                )
                expr = _translate(_substitute(_blank_names(raw, forward), alias), m)
                applies.append(f"    CROSS APPLY (SELECT {expr} AS {_ident(variable.name)}) lv{seq}")
            alias[variable.name] = f"lv{seq}.{_ident(variable.name)}"
            seq += 1
            continue

        cond = _translate(_substitute(parts[0], alias), m)
        seed = _translate(_substitute(parts[1], alias), m)
        group = f"__GRP_{variable.name}"
        group_alias = f"grp{seq}"
        seq += 1
        layers.append((group_alias, [
            "SELECT",
            f"    {source}.*,",
            f"    SUM(CASE WHEN {cond} THEN 1 ELSE 0 END) OVER ({running}) AS {_ident(group)}",
        ]))
        acc_alias = f"lv{seq}"
        seq += 1
        layers.append((acc_alias, [
            "SELECT",
            f"    {group_alias}.*,",
            f"    MAX(CASE WHEN {cond} THEN {seed} END)"
            f" OVER (PARTITION BY {group_alias}.{_ident(group)}) AS {_ident(variable.name)}",
        ]))
        source = acc_alias
        alias[variable.name] = f"{acc_alias}.{_ident(variable.name)}"
        if not order_items:
            notes.append(
                f"--   NOTE: {variable.name} accumulates the previous row; no Sorter is directly"
                f" upstream, so the row order is arbitrary"
            )
        if holder is not variable:
            folded.add(holder.name)
            skip = {variable.name.lower(), holder.name.lower()}
            used = any(
                re.search(r"\b" + re.escape(holder.name) + r"\b", p.expression or "", re.IGNORECASE)
                for p in node.ports if p.name.lower() not in skip
            )
            if used:
                lag_alias = f"lv{seq}"
                seq += 1
                layers.append((lag_alias, [
                    "SELECT",
                    f"    {acc_alias}.*,",
                    f"    LAG({acc_alias}.{_ident(variable.name)})"
                    f" OVER (ORDER BY {order}) AS {_ident(holder.name)}",
                ]))
                source = lag_alias
                alias[holder.name] = f"{lag_alias}.{_ident(holder.name)}"
        notes.append(
            f"--   previous-row variable: {variable.name} accumulates its own previous value"
            f" ({holder.name}); translated as a carry-forward over the sorted rows"
        )
    return layers, applies, alias, notes


def _indent_lines(lines: list[str], depth: int) -> list[str]:
    """Prefix every physical line with ``depth`` indentation levels."""
    pad = "    " * depth
    out: list[str] = []
    for line in lines:
        for physical in line.split("\n"):
            out.append(pad + physical)
    return out


def _nest_layers(
    layers: list[tuple[str, list[str]]], src_lines: list[str]
) -> list[str]:
    """Render ``src_lines`` nested inside ``layers`` (innermost first)."""
    out: list[str] = []
    depth = 1
    for _alias, body in reversed(layers):
        out.append("    " * depth + "FROM (")
        out.extend(_indent_lines(body, depth + 1))
        depth += 1
    out.append("    " * depth + "FROM (")
    out.extend(_indent_lines(src_lines, depth + 1))
    out.append("    " * depth + ") src")
    for alias, _body in layers:
        depth -= 1
        out.append("    " * depth + f") {alias}")
    return out


def _rename_columns(node: Node, in_map: dict[str, str]) -> list[str]:
    """Upstream columns renamed to this node's input port names."""
    cols: list[str] = []
    for inp in node.input_ports:
        if inp.name in in_map:
            src_col = in_map[inp.name]
            if src_col != inp.name:
                cols.append(f"{_ident(src_col)} AS {_ident(inp.name)}")
            else:
                cols.append(_ident(inp.name))
    return cols


def _emit_expression(node: Node, m: Mapping, names: _Names) -> _Relation:
    upstream = _upstream_refs(m, node, names)
    from_clause = f"FROM {upstream[0]}" if len(upstream) == 1 else \
        f"FROM {upstream[0]} /* + {len(upstream)-1} more inputs */"

    in_map = _input_map(m, node)
    layers, applies, lv_alias, notes = _local_variable_plan(
        node, m, _window_order(node, m, in_map)
    )
    rename_cols = _rename_columns(node, in_map)

    header = [_banner(node), *notes]

    select_lines: list[tuple[str, str]] = []
    for p in node.output_ports:
        if p in node.local_variables:
            continue
        is_passthrough = (p.expression or "").strip() == p.name or not (p.expression or "").strip()
        if is_passthrough:
            select_lines.append((_ident(p.name), ""))
        else:
            expr = _substitute(p.expression, lv_alias)
            expr = _translate(expr, m)
            select_lines.append((f"{expr} AS {_ident(p.name)}", p.name))

    # Always wrap the upstream in a rename subquery so this node's input-port
    # names (which may differ from the upstream column names) are available to
    # both the output expressions and any CROSS APPLY local variables.
    body = ["    SELECT", _render_select_list(select_lines)]
    src_items = rename_cols or ["*"]
    src_lines = ["SELECT " + src_items[0] + ("," if len(src_items) > 1 else "")]
    src_lines.extend(f"       {col}," for col in src_items[1:-1])
    if len(src_items) > 1:
        src_lines.append(f"       {src_items[-1]}")
    src_lines.append(from_clause)
    body.extend(_nest_layers(layers, src_lines))
    body.extend(applies)
    return _Relation(names.node(node.name), header, "\n".join(body))


def _emit_aggregator(node: Node, m: Mapping, names: _Names) -> _Relation:
    """Aggregator -> temp table with GROUP BY (``GROUPBY`` ports) and aggregates.

    ``LOCAL VARIABLE`` ports are resolved like in an Expression (CROSS APPLY),
    because an aggregate can reference them (``SUM(SALDO_CBI_IN)`` where the
    variable is 0): without them the aggregate would name a column that the
    input does not have.
    """
    upstream = _upstream_refs(m, node, names)
    from_clause = f"FROM {upstream[0]}" if len(upstream) == 1 else \
        f"FROM {upstream[0]} /* + {len(upstream)-1} more inputs */"
    in_map = _input_map(m, node)
    layers, applies, lv_alias, notes = _local_variable_plan(
        node, m, _window_order(node, m, in_map)
    )

    group_ports = [p for p in node.output_ports if (p.expressiontype or "").upper() == "GROUPBY"]
    agg_ports = [p for p in node.output_ports if (p.expressiontype or "").upper() != "GROUPBY"]

    rename_cols = _rename_columns(node, in_map)

    header = [_banner(node), *notes]

    select_lines: list[tuple[str, str]] = []
    for p in group_ports:
        select_lines.append((_ident(p.name), ""))
    for p in agg_ports:
        expr = _translate(_substitute(p.expression, lv_alias), m)
        select_lines.append((f"{expr} AS {_ident(p.name)}", p.name))

    body = ["    SELECT", _render_select_list(select_lines)]
    src_lines = [
        "SELECT " + (", ".join(rename_cols) or "*"),
        from_clause,
    ]
    body.extend(_nest_layers(layers, src_lines))
    body.extend(applies)
    if group_ports:
        body.append("    GROUP BY " + ", ".join(_ident(p.name) for p in group_ports))
    return _Relation(names.node(node.name), header, "\n".join(body))


def _emit_sorter(node: Node, m: Mapping, names: _Names) -> _Relation:
    """Sorter -> passthrough temp table, with the PowerCenter sort keys documented.

    A Sorter only orders rows (PowerCenter uses it to feed Sorted Input
    aggregators/joiners).  T-SQL has no ordered relation and the optimizer is
    free to discard an ORDER BY, so emitting one would falsely promise ordering:
    the temp table passes the rows through instead and records the keys as
    comments.  ``Distinct=YES`` is a real semantic (deduplication), so it is
    emitted as ``SELECT DISTINCT``.
    """
    upstream = _upstream_refs(m, node, names)
    from_ref = upstream[0] if upstream else "(none)"
    distinct = (node.attributes.get("Distinct", "") or "").strip().upper() == "YES"
    sort_keys = [
        (p.name, (p.sortdirection or "ASCENDING").upper())
        for p in node.ports
        if (p.issortkey or "").strip().upper() == "YES"
    ]
    cols = [p.name for p in node.output_ports] or [p.name for p in node.ports]

    header = [_banner(node)]
    header.append("--   sort keys : " + (
        ", ".join(f"{name} {direction}" for name, direction in sort_keys)
        if sort_keys else "(none)"
    ))
    header.append("--   (ordering is informational: T-SQL does not preserve temp table row order)")
    body = [
        "    SELECT" + (" DISTINCT" if distinct else ""),
        "        " + ",\n        ".join(_ident(c) for c in cols),
        f"    FROM {from_ref}",
    ]
    return _Relation(names.node(node.name), header, "\n".join(body))


def _emit_filter(node: Node, m: Mapping, names: _Names) -> _Relation:
    """Filter -> temp table that passes the input columns through a WHERE clause."""
    in_map = _input_map(m, node)
    upstream = _upstream_refs(m, node, names)
    from_ref = upstream[0] if upstream else "(none)"

    cond = _translate(node.attributes.get("Filter Condition", ""), m)
    cond = _substitute(cond, in_map)

    select_lines = []
    for p in node.ports:
        if "OUTPUT" in (p.porttype or ""):
            src_col = in_map.get(p.name, p.name)
            select_lines.append(f"{_ident(src_col)} AS {_ident(p.name)}")

    header = [_banner(node)]
    body = [
        "    SELECT",
        "        " + ",\n        ".join(select_lines),
        f"    FROM {from_ref}",
        f"    WHERE {cond}",
    ]
    return _Relation(names.node(node.name), header, "\n".join(body))


def _emit_router(node: Node, m: Mapping, names: _Names) -> list[_Relation]:
    """Router -> one temp table per output group (plus the DEFAULT group).

    Output group fields are passthroughs of their ``REF_FIELD`` (a Router
    input field); the group's filter ``EXPRESSION`` becomes the WHERE clause.
    The ``OUTPUT/DEFAULT`` group takes the negation of every other group.
    """
    in_map = _input_map(m, node)                 # router input field -> upstream col
    upstream = _upstream_refs(m, node, names)
    from_ref = upstream[0] if upstream else "(none)"

    output_groups = [g for g in node.groups if g.type in ("OUTPUT", "OUTPUT/DEFAULT")]

    non_default_conds: list[str] = []
    for g in output_groups:
        if g.type == "OUTPUT":
            non_default_conds.append(_translate(_substitute(g.expression, in_map), m))

    blocks: list[str] = []
    for g in output_groups:
        out_fields = [p for p in node.ports
                      if p.group == g.name and "OUTPUT" in (p.porttype or "")]
        select_lines = [
            f"{_ident(in_map.get(f.ref_field, f.ref_field))} AS {_ident(f.name)}"
            for f in out_fields
        ]

        if g.type == "OUTPUT":
            where = _translate(_substitute(g.expression, in_map), m)
        else:
            parts = [f"NOT ({c})" for c in non_default_conds]
            where = " AND ".join(parts) if parts else "1 = 0"

        header = [_banner(node) + f"\n--   group     : {g.name}"]
        body = "\n".join([
            "    SELECT",
            "        " + ",\n        ".join(select_lines),
            f"    FROM {from_ref}",
            f"    WHERE {where}",
        ])
        blocks.append(_Relation(names.router_group(node.name, g.name), header, body))

    return blocks


# PowerCenter join type -> T-SQL, with the MASTER instance emitted on the left.
# PowerCenter keeps the rows of the *other* side for its outer joins:
#   Detail Outer Join -> all master rows + matching detail rows -> LEFT JOIN,
#   Master Outer Join -> all detail rows + matching master rows -> RIGHT JOIN.
_JOIN_TYPE_MAP = {
    "Normal Join": "INNER JOIN",
    "Master Outer Join": "RIGHT OUTER JOIN",
    "Detail Outer Join": "LEFT OUTER JOIN",
    "Full Outer Join": "FULL OUTER JOIN",
}


def _emit_joiner(node: Node, m: Mapping, names: _Names) -> _Relation:
    """Joiner -> temp table with a JOIN between the master and detail inputs.

    Master ports are those whose PORTTYPE ends in ``/MASTER``; the other input
    group is the detail side.  ``Join Type`` (PowerCenter) maps to the SQL
    Server join direction; ``Join Condition`` is translated and its port names
    are qualified with ``m.`` / ``d.``.
    """
    in_map = _input_map(m, node)

    master_ports = [p for p in node.ports if "MASTER" in (p.porttype or "")]
    detail_ports = [p for p in node.ports
                    if "INPUT" in (p.porttype or "") and "MASTER" not in (p.porttype or "")]

    master_name_set = {p.name for p in master_ports}
    master_up = None
    detail_up = None
    for up_name in _upstreams(m, node):
        feeds_master = any(
            e.from_obj == up_name and e.to_obj == node.name and e.to_field in master_name_set
            for e in m.edges
        )
        if feeds_master:
            master_up = up_name
        else:
            detail_up = up_name

    join_kw = _JOIN_TYPE_MAP.get(node.attributes.get("Join Type", ""), "INNER JOIN")

    cond = _translate(node.attributes.get("Join Condition", ""), m)
    master_subst = {p.name: f"m.{_ident(in_map.get(p.name, p.name))}" for p in master_ports}
    detail_subst = {p.name: f"d.{_ident(in_map.get(p.name, p.name))}" for p in detail_ports}
    cond = _substitute(cond, {**master_subst, **detail_subst})

    select_lines = []
    for p in node.ports:
        if "INPUT" not in (p.porttype or ""):
            continue
        side = "m" if "MASTER" in (p.porttype or "") else "d"
        col = in_map.get(p.name, p.name)
        select_lines.append(f"{side}.{_ident(col)} AS {_ident(p.name)}")

    header = [_banner(node)]
    join_type = node.attributes.get("Join Type", "")
    header.append(f"--   join type : {join_type}" + (f"  ->  {join_kw}" if join_type else ""))
    header.append(f"--   master    : {master_up or '(n/a)'}   detail: {detail_up or '(n/a)'}")
    master_ref = _upstream_node_ref(
        m, node, master_up, names, master_name_set
    ) if master_up else _ident("(master)")
    detail_ref = _upstream_node_ref(
        m, node, detail_up, names, {p.name for p in detail_ports}
    ) if detail_up else _ident("(detail)")
    body = [
        "    SELECT",
        "        " + ",\n        ".join(select_lines),
        f"    FROM {master_ref} m",
        f"    {join_kw} {detail_ref} d",
        f"        ON {cond}",
    ]
    return _Relation(names.node(node.name), header, "\n".join(body))


def _emit_union(node: Node, m: Mapping, names: _Names) -> _Relation:
    """Union (Custom Transformation, template "Union Transformation") -> temp table.

    One ``UNION ALL`` branch per ``<GROUP TYPE="INPUT">``.  A connector carries
    the upstream column name to the Union's input field name (they rarely
    coincide: ``IMPORTO_ENTRATEL_AG`` -> ``IMPORTO_ENTRATEL11``), and
    ``FIELDDEPENDENCY`` maps each input field to the output field, so a branch
    selects ``<upstream column> AS <output field>``.
    """
    out_group_name = next(
        (g.name for g in node.groups if g.type == "OUTPUT"), "OUTPUT"
    )
    input_groups = [g for g in node.groups if g.type == "INPUT"]
    dep = dict(node.field_dependencies)          # inputfield -> outputfield
    # (upstream instance, input field) -> upstream column
    conn = {(e.from_obj, e.to_field): e.from_field
            for e in m.edges if e.to_obj == node.name}

    out_fields = [p for p in node.ports if p.group == out_group_name]

    branches: list[tuple[str, Edge | None, list[tuple[str, str]]]] = []
    for g in input_groups:
        # upstream instance feeding this input group
        up_name = None
        up_edge = None
        for e in m.edges:
            if e.to_obj != node.name:
                continue
            p = node.port(e.to_field)
            if p is not None and p.group == g.name:
                up_name = e.from_obj
                up_edge = e
                break

        select_lines: list[tuple[str, str]] = []
        for out_p in out_fields:
            in_p = next((p for p in node.ports
                         if p.group == g.name and dep.get(p.name) == out_p.name), None)
            if in_p is None:
                select_lines.append((
                    f"NULL AS {_ident(out_p.name)}",
                    f"WARNING: group {g.name} has no input field for {out_p.name}",
                ))
                continue
            src_col = conn.get((up_name, in_p.name))
            if src_col is None:
                up_node = m.nodes.get(up_name) if up_name else None
                if up_node is not None and up_node.port(in_p.name) is not None:
                    src_col = in_p.name
                else:
                    # An unconnected union input port contributes NULL rows.
                    select_lines.append((
                        f"NULL AS {_ident(out_p.name)}",
                        f"WARNING: input field {in_p.name} is not connected "
                        f"(group {g.name})",
                    ))
                    continue
            select_lines.append((f"{_ident(src_col)} AS {_ident(out_p.name)}", ""))
        branches.append((up_name or "", up_edge, select_lines))

    header = [
        _banner(node),
        "--   groups    : " + ", ".join(g.name for g in input_groups),
    ]
    body: list[str] = []
    for idx, (up_name, up_edge, select_lines) in enumerate(branches):
        if idx > 0:
            body.append("    UNION ALL")
        body.append("    SELECT")
        body.append(_render_select_list(select_lines))
        if up_edge is not None:
            from_ref = _upstream_ref_for_edge(m, names, up_edge)
        else:
            from_ref = names.node(up_name).ref if up_name else _ident("(input)")
        body.append(f"    FROM {from_ref}")
    return _Relation(names.node(node.name), header, "\n".join(body))


# --- Lookup (TYPE="Lookup Procedure") ----------------------------------------

# "Lookup policy on multiple match" only picks among several matching rows, so
# it is documented rather than reproduced: a LEFT JOIN returns them all.
_LOOKUP_MULTI_MATCH = {
    "USE ANY VALUE": "an arbitrary matching row (non-deterministic)",
    "USE FIRST VALUE": "the first matching row",
    "USE LAST VALUE": "the last matching row",
    "REPORT ERROR": "PowerCenter fails the session when several rows match",
}


def _lookup_source_ports(node: Node) -> list[Port]:
    """Ports read from the lookup source (``LOOKUP``, ``LOOKUP/OUTPUT``, return)."""
    return [p for p in node.ports if "LOOKUP" in (p.porttype or "").upper()]


def _lookup_output_ports(node: Node) -> list[Port]:
    """Ports that carry a value from the lookup source downstream."""
    return [p for p in _lookup_source_ports(node) if "OUTPUT" in (p.porttype or "").upper()]


def _lookup_pipeline_ports(node: Node) -> list[Port]:
    """Pipeline ports that pass through the lookup (``INPUT/OUTPUT`` / ``OUTPUT``).

    A plain ``INPUT`` port only feeds the lookup condition and is not part of
    the transformation's output, so it is not passed downstream.
    """
    return [
        p for p in node.ports
        if "LOOKUP" not in (p.porttype or "").upper()
        and "OUTPUT" in (p.porttype or "").upper()
    ]


def _single_line_sql(m: Mapping, sql_text: str) -> str:
    """Translate a source-dialect fragment into one line of T-SQL.

    ``translate_sql`` reflows a flattened ``--`` comment onto its own line, and
    a comment cannot be inlined into an ``ON`` clause or a derived table, so
    whole comment lines are dropped (they are comments in the export too).
    """
    translated = translate_sql(sql_text, m.variable_names)
    return " ".join(
        line.strip() for line in translated.splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    )


def _emit_lookup(node: Node, m: Mapping, names: _Names) -> _Relation:
    """Lookup Procedure (the PowerCenter Lookup) -> temp table with a LEFT JOIN.

    The lookup source is the ``Lookup Sql Override`` when it is not empty,
    otherwise the ``Lookup table name``; ``Lookup Source Filter`` narrows
    either one.  ``Lookup condition`` compares lookup ports with pipeline
    ports (``ID_RAPPORTO = ID_RAPPORTO_IN``), so its operands are qualified
    ``lkp.`` (lookup source) and ``src.`` (pipeline row).

    A lookup is passive: a row without a match keeps its pipeline columns and
    gets NULL lookup values, which is a LEFT JOIN.  ``INPUT/OUTPUT`` ports pass
    the pipeline value through under their port name; ``LOOKUP/OUTPUT`` and
    ``LOOKUP/RETURN/OUTPUT`` ports carry the lookup value.

    Two shapes are reported instead of joined: a *dynamic* cache (PowerCenter
    also writes the lookup source) and a stored-procedure source (there is no
    relation to join).  An *unconnected* lookup has no connector feeding it -
    PowerCenter calls it from an expression as ``:LKP.<name>(...)`` - so only
    its source is emitted here; the calls are translated where they appear (see
    ``_rewrite_lookup_calls``).
    """
    in_map = _input_map(m, node)
    upstream = _upstream_refs(m, node, names)
    drive = upstream[0] if upstream else ""

    override = (node.attributes.get("Lookup Sql Override", "") or "").strip()
    table_name = (node.attributes.get("Lookup table name", "") or "").strip()
    source_filter = (node.attributes.get("Lookup Source Filter", "") or "").strip()
    condition = (node.attributes.get("Lookup condition", "") or "").strip()
    policy = (node.attributes.get("Lookup policy on multiple match", "") or "").strip()
    source_type = (node.attributes.get("Source Type", "") or "").strip()

    header = [_banner(node)]
    if override:
        header.append("--   lookup    : sql override"
                      + (f"  (over {table_name})" if table_name else ""))
    else:
        header.append("--   lookup    : "
                      + (_qualified(table_name) if table_name else "(not specified)"))
    if source_filter:
        header.append(f"--   filter    : {source_filter}")
    header.append(f"--   condition : {condition or '(none)'}")
    if policy:
        note = _LOOKUP_MULTI_MATCH.get(policy.upper(), "")
        header.append(f"--   policy    : {policy}" + (f"  ->  {note}" if note else ""))
    header.append("--   (passive lookup: a row without a match keeps its pipeline columns")
    header.append("--   and gets NULL lookup values, which the LEFT JOIN reproduces)")
    if (node.attributes.get("Dynamic Lookup Cache", "") or "").strip().upper() == "YES":
        header.append("--   NOTE: dynamic lookup cache - PowerCenter also inserts/updates the")
        header.append("--   lookup source; the emitted join only reads it")
    if override and has_flattened_comments(override):
        header.append("--   the export had flattened this override onto one line: its '--'")
        header.append("--   comments are back on their own lines (verify their extent)")

    lookup_out = {p.name for p in _lookup_output_ports(node)}
    pipeline_out = {p.name for p in _lookup_pipeline_ports(node)}

    # select list: pipeline passthroughs keep their port name, lookup ports take
    # the value of the aliased lookup source column of the same name
    passthrough_items: list[tuple[str, str]] = []
    for p in node.ports:
        if p.name in pipeline_out:
            col = in_map.get(p.name, p.name)
            passthrough_items.append((f"src.{_ident(col)} AS {_ident(p.name)}", ""))
    lookup_items: list[tuple[str, str]] = [
        (f"lkp.{_ident(p.name)} AS {_ident(p.name)}", "")
        for p in node.ports if p.name in lookup_out
    ]

    joinable = (
        (not source_type or source_type.upper() == "DATABASE")
        and bool(override or table_name)
    )

    if not joinable:
        # A stored-procedure (or otherwise non-relational) lookup source cannot
        # be joined: keep the pipeline columns flowing and leave the lookup
        # values NULL so downstream references still resolve.
        header.append("--   WARNING: lookup source is "
                      + (f"type {source_type!r}" if source_type else "not a database table")
                      + "; the lookup values cannot be resolved and are emitted as NULL")
        null_items = [(f"NULL AS {_ident(p.name)}", f"{p.name} (unresolved)") for p in node.ports
                      if p.name in lookup_out]
        select_items = passthrough_items + null_items
        body = [
            "    SELECT",
            _render_select_list(select_items or [("src.*", "")]),
            f"    FROM {drive} src" if drive else
            "    FROM (SELECT 1 AS __no_upstream) src",
        ]
        return _Relation(names.node(node.name), header, "\n".join(body))

    if not drive:
        # Without a pipeline row there is nothing to look up against: emit the
        # lookup source alone so downstream references stay resolvable.
        header.append("--   NOTE: no connector feeds this lookup (unconnected lookup): PowerCenter")
        header.append("--   calls it from an expression as :LKP.<name>(...); each call is emitted")
        header.append("--   as a scalar subquery, so this temp table is informational")
        body = [
            "    SELECT",
            _render_select_list(lookup_items or [("lkp.*", "")]),
            "    FROM " + (
                f"({_single_line_sql(m, override)}) lkp" if override
                else f"{_qualified(table_name)} lkp"
            ),
        ]
        return _Relation(names.node(node.name), header, "\n".join(body))

    # Lookup condition: lookup ports read lkp., pipeline ports read src.
    subst: dict[str, str] = {}
    unconnected: list[str] = []
    for p in node.ports:
        if "LOOKUP" in (p.porttype or "").upper():
            subst[p.name] = f"lkp.{_ident(p.name)}"
        else:
            col = in_map.get(p.name)
            subst[p.name] = f"src.{_ident(col)}" if col else "NULL"
            if not col:
                unconnected.append(p.name)
    if unconnected:
        header.append("--   NOTE: pipeline port(s) " + ", ".join(unconnected)
                      + " are not connected; the condition sees NULL for them")

    on_parts: list[str] = []
    if condition:
        on_parts.append(_translate(_substitute(condition, subst), m))
    else:
        on_parts.append("1 = 1")
        header.append("--   NOTE: the lookup has no condition: every lookup row matches")
    if source_filter:
        on_parts.append("(" + _single_line_sql(m, source_filter) + ")")

    select_items = passthrough_items + lookup_items
    body = [
        "    SELECT",
        _render_select_list(select_items or [("src.*", "")]),
        f"    FROM {drive} src",
    ]
    if override:
        body.append("    LEFT JOIN (")
        body.extend(_indent_lines(translate_sql(override, m.variable_names).splitlines(), 2))
        body.append("    ) lkp")
    else:
        body.append(f"    LEFT JOIN {_qualified(table_name)} lkp")
    body.append("        ON " + " AND ".join(on_parts))
    return _Relation(names.node(node.name), header, "\n".join(body))


# --- unconnected lookups (``:LKP.<name>(...)`` in an expression) --------------

_LOOKUP_CALL_RE = re.compile(r":LKP\.([A-Za-z_][A-Za-z0-9_]*)\s*\(", re.IGNORECASE)


def _call_arguments(expr: str, open_idx: int) -> tuple[list[str], int] | None:
    """Split the argument list of the call whose ``(`` is at ``open_idx``.

    Returns ``(arguments, index_after_closing_paren)`` or ``None`` when the
    parenthesis is never closed.  Commas inside nested calls and string
    literals do not split arguments.
    """
    args: list[str] = []
    i = open_idx
    depth = 0
    arg_start = open_idx + 1
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch == "'":
            i += 1
            while i < n:
                if expr[i] == "'":
                    if i + 1 < n and expr[i + 1] == "'":
                        i += 2
                        continue
                    break
                i += 1
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                last = expr[arg_start:i].strip()
                if last:
                    args.append(last)
                return args, i + 1
        elif ch == "," and depth == 1:
            args.append(expr[arg_start:i].strip())
            arg_start = i + 1
        i += 1
    return None


def _lookup_return_port(node: Node) -> Port | None:
    """Port an unconnected lookup call returns: the ``RETURN`` port, else the
    first lookup/output port."""
    for p in node.ports:
        if "RETURN" in (p.porttype or "").upper():
            return p
    for p in _lookup_output_ports(node):
        return p
    return None


def _lookup_scalar_subquery(node: Node, m: Mapping, args: list[str]) -> str | None:
    """``:LKP.NAME(a, b)`` -> scalar subquery over the lookup source.

    An unconnected lookup is invoked per row from an expression, so it becomes
    a correlated subquery instead of a join.  The lookup source is wrapped in a
    derived table that renames every referenced column to a generated
    ``__LKPn`` name: an unqualified pipeline reference inside the subquery would
    otherwise bind to the lookup column of the same name and the condition would
    compare that column with itself.
    """
    condition = (node.attributes.get("Lookup condition", "") or "").strip()
    override = (node.attributes.get("Lookup Sql Override", "") or "").strip()
    table_name = (node.attributes.get("Lookup table name", "") or "").strip()
    filter_text = (node.attributes.get("Lookup Source Filter", "") or "").strip()

    returned = _lookup_return_port(node)
    if returned is None or not (override or table_name):
        return None

    input_ports = [
        p for p in node.ports
        if "LOOKUP" not in (p.porttype or "").upper()
        and "INPUT" in (p.porttype or "").upper()
    ]
    used_inputs = [
        p for p in input_ports if re.search(r"\b" + re.escape(p.name) + r"\b", condition)
    ] or input_ports
    if used_inputs and len(used_inputs) != len(args):
        # The call must pass one value per input port used in the condition;
        # anything else cannot be matched to the condition, so leave it as-is.
        return None
    arg_map = {p.name: args[i] for i, p in enumerate(used_inputs)}

    columns: dict[str, str] = {returned.name: "__LKP0"}
    for p in _lookup_source_ports(node):
        if p.name != returned.name and re.search(
            r"\b" + re.escape(p.name) + r"\b", condition
        ):
            columns[p.name] = f"__LKP{len(columns)}"

    prefix = "o." if override else ""
    select_list = ", ".join(
        f"{prefix}{_ident(col)} AS {_ident(alias)}" for col, alias in columns.items()
    )
    source = f"({_single_line_sql(m, override)}) o" if override else _qualified(table_name)
    inner = f"SELECT {select_list} FROM {source}"
    if filter_text:
        inner += f" WHERE {_single_line_sql(m, filter_text)}"

    subst = {name: f"lkp.{_ident(alias)}" for name, alias in columns.items()}
    subst.update(arg_map)
    cond = _substitute(condition, subst)
    return (
        f"(SELECT TOP 1 lkp.{_ident(columns[returned.name])} FROM ({inner}) lkp"
        + (f" WHERE {cond}" if cond else "")
        + ")"
    )


def _rewrite_lookup_calls(expr: str, m: Mapping) -> str:
    """Replace every ``:LKP.<name>(...)`` call with its scalar subquery."""
    out: list[str] = []
    pos = 0
    while True:
        mo = _LOOKUP_CALL_RE.search(expr, pos)
        if mo is None:
            break
        parsed = _call_arguments(expr, mo.end() - 1)
        if parsed is None:
            break
        args, end = parsed
        name = mo.group(1)
        node = m.nodes.get(name)
        if node is None or "LOOKUP" not in node.type.upper():
            node = next(
                (n for n in m.nodes.values()
                 if n.definition.lower() == name.lower() and "LOOKUP" in n.type.upper()),
                None,
            )
        subquery = _lookup_scalar_subquery(node, m, args) if node is not None else None
        if subquery is None:
            out.append(expr[pos:end])            # unknown/unusable lookup: leave it
        else:
            out.append(expr[pos:mo.start()])
            out.append(subquery)
        pos = end
    out.append(expr[pos:])
    return "".join(out)


# --- Update Strategy (statement) ---------------------------------------------

def _target_match_keys(
    target: Node, mapped: list[tuple[str, str]]
) -> tuple[list[str], bool]:
    """Columns identifying a target row: its PRIMARY KEY, or a fallback.

    The export carries ``KEYTYPE`` on every target field, so the physical key
    is known; when the definition has no primary key (or none of its columns is
    mapped) the first mapped column is used, as before.
    """
    mapped_names = {tf for tf, _ in mapped}
    pk = [
        p.name for p in target.ports
        if (p.keytype or "").strip().upper() == "PRIMARY KEY" and p.name in mapped_names
    ]
    if pk:
        return pk, True
    return ([mapped[0][0]] if mapped else ["?"]), False


def _emit_update_strategy(node: Node, m: Mapping, target: Node, names: _Names) -> str:
    """Update Strategy -> INSERT / UPDATE / DELETE / MERGE against its target.

    ``Update Strategy Expression`` is either a literal strategy constant
    (DD_INSERT / DD_UPDATE / DD_DELETE / DD_REJECT) or an expression that
    returns one of them per row (emitted as a MERGE).  The UPDATE / DELETE /
    MERGE match uses the target's ``PRIMARY KEY`` fields (``KEYTYPE`` in the
    export); a target without a primary key falls back to its first mapped
    column.
    """
    strategy = (node.attributes.get("Update Strategy Expression", "") or "").strip()

    src_refs = _upstream_refs(m, node, names)
    src_ref = src_refs[0] if src_refs else "(none)"

    by_field = {e.to_field: e.from_field for e in m.edges if e.to_obj == target.name}
    us_in_map = _input_map(m, node)              # us input port -> source column

    mapped: list[tuple[str, str]] = []
    for p in target.ports:
        if p.name in by_field:
            us_field = by_field[p.name]
            src_col = us_in_map.get(us_field, us_field)
            mapped.append((p.name, src_col))

    keys, from_pk = _target_match_keys(target, mapped)
    src_of = dict(mapped)
    match = " AND ".join(
        f"tgt.{_ident(k)} = src.{_ident(src_of.get(k, k))}" for k in keys
    )

    lines = [_banner(node)]
    lines.append(f"--   strategy  : {strategy}")
    lines.append(f"--   target    : {target.name}")
    lines.append("--   (write is emitted here; the target definition is informational)")
    lines.append(
        "--   (join key = target PRIMARY KEY: " + ", ".join(keys) + ")"
        if from_pk else
        "--   (join key = first mapped column: " + ", ".join(keys)
        + " - the target definition has no mapped PRIMARY KEY)"
    )

    if strategy == "DD_INSERT":
        cols = ", ".join(_ident(tf) for tf, _ in mapped)
        sel = ",\n        ".join(_ident(sc) for _, sc in mapped)
        lines.append(f"INSERT INTO {_ident(target.name)} ({cols})")
        lines.append("SELECT")
        lines.append("        " + sel)
        lines.append(f"FROM {src_ref};")
    elif strategy == "DD_UPDATE":
        sets = [(tf, sc) for tf, sc in mapped if tf not in keys] or mapped
        assignments = ",\n    ".join(
            f"tgt.{_ident(tf)} = src.{_ident(sc)}" for tf, sc in sets
        )
        lines.append(f"UPDATE {_ident(target.name)} tgt")
        lines.append("SET")
        lines.append("    " + assignments)
        lines.append(f"FROM {src_ref} src")
        lines.append(f"WHERE {match};")
    elif strategy == "DD_DELETE":
        lines.append("DELETE tgt")
        lines.append(f"FROM {_ident(target.name)} tgt")
        lines.append(f"INNER JOIN {src_ref} src ON {match};")
    elif strategy == "DD_REJECT":
        lines.append("-- (DD_REJECT: rows are rejected, no write emitted)")
    else:
        sets = ",\n    ".join(f"tgt.{_ident(tf)} = src.{_ident(sc)}" for tf, sc in mapped)
        cols = ", ".join(_ident(tf) for tf, _ in mapped)
        sel = ", ".join(_ident(sc) for _, sc in mapped)
        lines.append("--   (expression-driven strategy -> MERGE)")
        lines.append(f"MERGE INTO {_ident(target.name)} tgt")
        lines.append(f"USING {src_ref} src ON {match}")
        lines.append("WHEN MATCHED THEN UPDATE SET")
        lines.append("    " + sets)
        lines.append(f"WHEN NOT MATCHED THEN INSERT ({cols}) VALUES ({sel});")

    return "\n".join(lines)


def _emit_final_insert(m: Mapping, target: Node, names: _Names) -> str:
    """Target Definition -> the final INSERT ... SELECT statement."""
    # edges feeding the target, ordered by target field order
    by_field = {e.to_field: e.from_field for e in m.edges if e.to_obj == target.name}
    mapped = [(p.name, by_field[p.name]) for p in target.ports if p.name in by_field]
    unmapped = [p.name for p in target.ports if p.name not in by_field]

    lines = [_banner(target)]
    if unmapped:
        lines.append("--   (target columns not mapped by any connector: "
                     + ", ".join(unmapped) + ")")

    insert_cols = ", ".join(_ident(tf) for tf, _ in mapped)
    select_cols = ",\n        ".join(
        (_ident(ff) if ff == tf else f"{_ident(ff)} AS {_ident(tf)}")
        for tf, ff in mapped
    )
    src = _upstream_refs(m, target, names)
    from_ref = src[0] if src else _ident("(none)")

    lines.append(f"INSERT INTO {_ident(target.name)} ({insert_cols})")
    lines.append("SELECT")
    lines.append("        " + select_cols)
    lines.append(f"FROM {from_ref};")
    return "\n".join(lines)


def emit(m: Mapping) -> str:
    names = _Names()
    relations: list[_Relation] = []
    advisories: list[str] = []

    # Build the relation plan in topological (data-flow) order, skipping
    # definitions and the Update Strategy (which is emitted as a statement
    # after the intermediate results).  Building first also registers every
    # temp-table name, so the cleanup block can be emitted before the
    # materialisations while still listing all of them.
    for name in m.order:
        node = m.nodes[name]
        if node.is_source or node.is_target:
            continue
        if node.type == "Source Qualifier":
            relations.append(_emit_sq(node, m, names))
        elif node.type == "Expression":
            relations.append(_emit_expression(node, m, names))
        elif node.type == "Aggregator":
            relations.append(_emit_aggregator(node, m, names))
        elif node.type == "Sorter":
            relations.append(_emit_sorter(node, m, names))
        elif node.type == "Filter":
            relations.append(_emit_filter(node, m, names))
        elif node.type == "Joiner":
            relations.append(_emit_joiner(node, m, names))
        elif node.is_union:
            relations.append(_emit_union(node, m, names))
        elif node.type == "Router":
            relations.extend(_emit_router(node, m, names))
        elif node.type in ("Lookup Procedure", "Lookup"):
            relations.append(_emit_lookup(node, m, names))
        elif node.type == "Update Strategy":
            continue                       # statement, emitted after the temp tables
        else:
            advisories.append(
                _banner(node) + "\n" +
                f"-- {_ident(node.name)}: type '{node.type}' not yet emitted "
                f"(extend emitter for this transformation type)"
            )

    lines: list[str] = []
    lines.append("-- ==========================================================================")
    lines.append(f"-- Mapping  : {m.name}")
    lines.append(f"-- Folder   : {m.folder}")
    lines.append(f"-- Repository: {m.repository}")
    lines.append("-- ==========================================================================")
    lines.append("-- Generated by pc2sql_tmp: one local temporary table (#name) per")
    lines.append("-- PowerCenter object, materialised in data-flow order; all target writes")
    lines.append("-- follow after the intermediate results are available.")
    lines.append("")

    # mapping variables -> DECLARE statements (referenced by the overrides)
    variables_block = _emit_mapping_variables(m)
    if variables_block:
        lines.append(variables_block)
        lines.append("")

    # source / target definition banners first (informational references)
    for src in m.source_nodes:
        lines.append(_emit_source_def(src))
        lines.append("")
    for tgt in m.target_nodes:
        lines.append(_emit_target_def(tgt))
        lines.append("")

    # Drop temp tables left by a previous run in the same session, then create
    # every intermediate result in data-flow order.
    cleanup = _drop_temp_statements(names)
    if cleanup:
        lines.extend(cleanup)
        lines.append("")
    for relation in relations:
        lines.extend(relation.header)
        lines.append(_materialize_relation(relation))
        lines.append("")
    if advisories:
        lines.extend(advisories)
        lines.append("")

    # Final write statements, one per target.  Every statement reads the temp
    # tables above, so multiple targets can share the same pipeline.
    for tgt in m.target_nodes:
        up_names = _upstreams(m, tgt)
        up_node = m.nodes.get(up_names[0]) if len(up_names) == 1 else None
        if up_node is not None and up_node.type == "Update Strategy":
            lines.append(_emit_update_strategy(up_node, m, tgt, names))
        else:
            lines.append(_emit_final_insert(m, tgt, names))
        lines.append("")

    return "\n".join(lines)
