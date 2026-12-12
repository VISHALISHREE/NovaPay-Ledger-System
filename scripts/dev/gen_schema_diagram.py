#!/usr/bin/env python
"""Generate docs/schema/schema.mmd (Mermaid erDiagram) from a migrated database; nothing is hand-drawn.

    DATABASE_URL=postgresql+psycopg://...@host:port/novapay_test python scripts/dev/gen_schema_diagram.py docs/schema/schema.mmd

Partitions (ledger_entries months, archive months) are omitted: they share their parent's columns. Run against a disposable database.
"""
import os
import re
import sys

import psycopg

url = re.sub(r"^postgresql\+psycopg", "postgresql", os.environ["DATABASE_URL"])
if url.rstrip("/").rsplit("/", 1)[-1] == "novapay":
    sys.exit("REFUSED: run against a disposable database, not the live one")
out = ["erDiagram"]
with psycopg.connect(url) as c:
    tables = [r[0] for r in c.execute("""
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT c.relispartition ORDER BY 1""")]
    for t in tables:
        out.append(f"    {t} {{")
        for name, typ, nullable, ml in c.execute("""
            SELECT column_name, data_type, is_nullable, character_maximum_length FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position""", (t,)):
            ty = {"character varying": "varchar", "character": "char", "timestamp with time zone": "timestamptz",
                  "timestamp without time zone": "timestamp"}.get(typ, typ).replace(" ", "_")
            if ml:
                ty += f"_{ml}_"
            out.append(f'        {ty} {name}' + (' "NOT NULL"' if nullable == "NO" else ""))
        out.append("    }")
    seen = set()
    for parent, child, cols in c.execute("""
        SELECT confrelid::regclass::text, conrelid::regclass::text,
               (SELECT string_agg(a.attname, ', ' ORDER BY k.ord) FROM unnest(conkey) WITH ORDINALITY k(attnum, ord)
                  JOIN pg_attribute a ON a.attrelid = conrelid AND a.attnum = k.attnum)
        FROM pg_constraint WHERE contype = 'f' ORDER BY 1, 2, 3"""):
        if parent in tables and child in tables and (parent, child, cols) not in seen:
            seen.add((parent, child, cols))
            out.append(f'    {parent} ||--o{{ {child} : "{cols}"')
open(sys.argv[1], "w", encoding="utf8", newline="\n").write("\n".join(out) + "\n")
print(f"{len(tables)} tables, {len(seen)} relationships")
