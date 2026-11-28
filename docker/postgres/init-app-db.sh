#!/usr/bin/env bash
set -Eeuo pipefail

if [[ ! "${APP_DB_USER:-}" =~ ^[a-z_][a-z0-9_]{0,62}$ ]] ||
   [[ "$APP_DB_USER" == "$POSTGRES_USER" || "$APP_DB_USER" == pg_* ]]; then
  printf '%s\n' 'Invalid APP_DB_USER' >&2
  exit 1
fi
for pla_password_name in APP_DB_PASSWORD POSTGRES_PASSWORD; do
  pla_password="${!pla_password_name:-}"
  if [[ -z "$pla_password" || "$pla_password" == change-me-* ||
        "$pla_password" == *$'\n'* || "$pla_password" == *$'\r'* ]]; then
    printf 'Invalid %s\n' "$pla_password_name" >&2
    exit 1
  fi
done
unset pla_password pla_password_name

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --no-psqlrc --set ON_ERROR_STOP=1 <<'SQL'
\getenv app_user APP_DB_USER
\getenv app_database POSTGRES_DB
SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE', :'app_user') \gexec
ALTER DATABASE :"app_database" OWNER TO :"app_user";
ALTER SCHEMA public OWNER TO :"app_user";
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SQL

# \password는 서버에 평문 PASSWORD SQL을 보내지 않도록 클라이언트에서 해시합니다.
printf '%s\n%s\n' "$APP_DB_PASSWORD" "$APP_DB_PASSWORD" |
  psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --no-psqlrc \
    --set ON_ERROR_STOP=1 --command "\\password $APP_DB_USER"
