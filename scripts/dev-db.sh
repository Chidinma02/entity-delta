#!/usr/bin/env bash
# Local PostgreSQL 15 on port 5434 without Docker (used by `nix develop`).
# Credentials match the default DATABASE_URL, so tests and the CLI work unchanged.
#
#   ./scripts/dev-db.sh start | stop | status
set -euo pipefail

cd "$(dirname "$0")/.."
PGDATA="${PGDATA:-$PWD/.pgdata}"
PGPORT="${PGPORT:-5434}"
LOG="$PGDATA/postgres.log"
export PGDATA PGPORT

init() {
  [ -f "$PGDATA/PG_VERSION" ] && return
  echo "Initialising $PGDATA"
  pwfile="$(mktemp)"
  echo entity > "$pwfile"
  initdb --username=entity --pwfile="$pwfile" --auth=scram-sha-256 --encoding=UTF8 >/dev/null
  rm -f "$pwfile"
}

case "${1:-start}" in
  start)
    init
    if pg_ctl status >/dev/null 2>&1; then
      echo "Postgres already running on port $PGPORT"
    else
      pg_ctl -l "$LOG" -o "-p $PGPORT -c listen_addresses=localhost -c unix_socket_directories=''" -w start
    fi
    PGPASSWORD=entity psql -h localhost -p "$PGPORT" -U entity -d postgres -tAc \
      "SELECT 1 FROM pg_database WHERE datname = 'entitydelta'" | grep -q 1 \
      || PGPASSWORD=entity createdb -h localhost -p "$PGPORT" -U entity entitydelta
    echo "Ready: postgresql://entity:entity@localhost:$PGPORT/entitydelta"
    ;;
  stop)   pg_ctl -m fast stop ;;
  status) pg_ctl status ;;
  *)      echo "usage: $0 start|stop|status" >&2; exit 1 ;;
esac
