#!/usr/bin/env bash
# Phase 0 of Doppelgänger: move Vitals from its own Railway Postgres into the shared
# pgvector Postgres, under the `vitals` schema. Read-only on the old database.
#
#   OLD_DATABASE_URL=<Vitals' current Postgres> \
#   DATABASE_URL=<the shared pgvector Postgres> \
#   backend/scripts/move_to_shared_db.sh
#
# Run from backend/ with `uv sync` done. Pause the Garmin sync cron first, so nothing
# writes to the old database while it is copied. Needs pg_dump/pg_restore at least as
# new as the old server.
#
#   1. Backs up the old database (custom format) to $BACKUP_DIR.
#   2. Restores its `public` tables into the shared database's `public` schema.
#      Refuses if any Vitals table is already in the shared database's public or
#      vitals schema, so it can never overwrite.
#   3. `vitals db adopt-schema` moves them into `vitals` (indexes, constraints and
#      sequences go with them), alembic_version included.
#   4. `alembic upgrade head`, then compares row counts table by table.
set -euo pipefail

: "${OLD_DATABASE_URL:?Set OLD_DATABASE_URL to the current Vitals Postgres}"
: "${DATABASE_URL:?Set DATABASE_URL to the shared Postgres}"
SCHEMA="${VITALS_DB_SCHEMA:-vitals}"
BACKUP_DIR="${BACKUP_DIR:-./db-backups}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# libpq tools want postgres://, SQLAlchemy URLs may carry +asyncpg.
libpq() { sed -E 's#^postgresql\+asyncpg://#postgresql://#' <<<"$1"; }
OLD="$(libpq "$OLD_DATABASE_URL")"
NEW="$(libpq "$DATABASE_URL")"
q() { psql "$1" -X -At -v ON_ERROR_STOP=1 -c "$2"; }

TABLES="$(uv run python -c 'from vitals.db.maintenance import _owned_tables; print("\n".join(_owned_tables()))')"
IN_LIST="$(sed "s/.*/'&'/" <<<"$TABLES" | paste -sd, -)"

CLASH="$(q "$NEW" "select schemaname || '.' || tablename from pg_tables
  where schemaname in ('public', '$SCHEMA') and tablename in ($IN_LIST)")"
if [ -n "$CLASH" ]; then
  echo "The shared database already has Vitals tables; stopping:" >&2
  echo "$CLASH" >&2
  exit 1
fi

counts() { # $1 = url, $2 = schema
  local sql=""
  while read -r t; do
    sql+="select '$t', count(*) from \"$2\".\"$t\" where to_regclass('\"$2\".\"$t\"') is not null union all "
  done < <(q "$1" "select tablename from pg_tables where schemaname = '$2' and tablename in ($IN_LIST) order by 1")
  [ -n "$sql" ] && psql "$1" -X -At -F' ' -c "${sql% union all } order by 1"
}

mkdir -p "$BACKUP_DIR"
echo "Backing up the old database to $BACKUP_DIR/vitals-$STAMP.dump …"
pg_dump "$OLD" -Fc --no-owner --no-acl --schema=public -f "$BACKUP_DIR/vitals-$STAMP.dump"
counts "$OLD" public > "$WORK/old_counts"

echo "Restoring into the shared database …"
# Extensions are created by the migrations (in public) — skip the dump's own copies,
# and the public schema entry, which already exists.
pg_restore -l "$BACKUP_DIR/vitals-$STAMP.dump" | grep -vE ' (EXTENSION|SCHEMA) ' > "$WORK/toc"
q "$NEW" "create extension if not exists pgcrypto with schema public"
pg_restore -d "$NEW" --no-owner --no-acl --exit-on-error --single-transaction \
  -L "$WORK/toc" "$BACKUP_DIR/vitals-$STAMP.dump"

echo "Moving the tables into $SCHEMA …"
DATABASE_URL="$DATABASE_URL" uv run vitals db adopt-schema
DATABASE_URL="$DATABASE_URL" uv run alembic upgrade head

echo "Comparing row counts …"
counts "$NEW" "$SCHEMA" > "$WORK/new_counts"
join "$WORK/old_counts" "$WORK/new_counts" | awk '
  { ok = ($2 == $3); bad += !ok; printf "  %s %-22s %10s %10s\n", (ok ? "✓" : "✗"), $1, $2, $3 }
  END { exit bad > 0 }' || { echo "Row counts differ." >&2; exit 1; }
LEFT="$(q "$NEW" "select tablename from pg_tables where schemaname = 'public' and tablename in ($IN_LIST)")"
[ -z "$LEFT" ] || { echo "Still in public: $LEFT" >&2; exit 1; }

echo "Done. The old database is untouched; its backup is $BACKUP_DIR/vitals-$STAMP.dump"
