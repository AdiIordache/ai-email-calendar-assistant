#!/bin/sh
# Creates and migrates Temporal's two databases. Safe to run again: every step is idempotent.
# Adapted from temporalio/samples-server (MIT licence). temporal-sql-tool reads the password from
# SQL_PASSWORD.
set -eu

: "${POSTGRES_SEEDS:?POSTGRES_SEEDS is required}"
: "${POSTGRES_USER:?POSTGRES_USER is required}"
PORT="${DB_PORT:-5432}"

echo "Waiting for PostgreSQL at ${POSTGRES_SEEDS}:${PORT}"
nc -z -w 10 "${POSTGRES_SEEDS}" "${PORT}"

for db in temporal temporal_visibility; do
  case "$db" in
    temporal) schema=temporal ;;
    *) schema=visibility ;;
  esac
  tool="temporal-sql-tool --plugin postgres12 --ep ${POSTGRES_SEEDS} -u ${POSTGRES_USER} -p ${PORT} --db ${db}"
  $tool create
  $tool setup-schema -v 0.0
  $tool update-schema -d "/etc/temporal/schema/postgresql/v12/${schema}/versioned"
done

echo "Temporal schema is ready"
