#!/bin/sh
# Runs once, when the PostgreSQL data volume is first created: gives the application its own
# role and database next to Temporal's.
set -eu

: "${APP_DB_PASSWORD:?APP_DB_PASSWORD is required}"

psql -v ON_ERROR_STOP=1 -v pw="$APP_DB_PASSWORD" --username "$POSTGRES_USER" --dbname postgres <<'SQL'
CREATE ROLE assistant LOGIN PASSWORD :'pw';
CREATE DATABASE assistant OWNER assistant;
SQL
