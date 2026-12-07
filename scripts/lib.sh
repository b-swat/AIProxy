#!/usr/bin/env bash
# Общие функции для всех скриптов LLMProxy.
# Использование: source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT/.env}"

die() {
  printf 'ОШИБКА: %s\n' "$*" >&2
  exit 1
}

info() {
  printf '==> %s\n' "$*"
}

warn() {
  printf 'ПРЕДУПРЕЖДЕНИЕ: %s\n' "$*" >&2
}

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || die "не найдена команда '$1'"
}

# docker compose (v2, плагин) или docker-compose (v1, standalone)
compose() {
  if docker compose version >/dev/null 2>&1; then
    docker compose "$@"
  elif command -v docker-compose >/dev/null 2>&1; then
    docker-compose "$@"
  else
    die "не найден docker compose. Запустите ./scripts/install.sh"
  fi
}

compose_available() {
  docker compose version >/dev/null 2>&1 || command -v docker-compose >/dev/null 2>&1
}

# Загружает .env в окружение процесса (значения без кавычек с пробелами
# в .env не поддерживаются by design).
# Переменные, уже заданные в окружении, имеют приоритет над .env — так можно
# разово переопределить настройки: GW1_BASE_URL=http://... ./scripts/seed_models.sh
load_env() {
  [ -f "$ENV_FILE" ] || die "нет файла $ENV_FILE. Скопируйте .env.example в .env или запустите ./scripts/up.sh"
  local line var
  local -A preset=()
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    var="${line%%=*}"
    var="${var#export }"
    var="${var//[[:space:]]/}"
    [[ "$var" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    [ -n "${!var+x}" ] && preset["$var"]="${!var}"
  done < "$ENV_FILE"
  # shellcheck disable=SC1090
  set -a
  . "$ENV_FILE"
  set +a
  for var in "${!preset[@]}"; do
    printf -v "$var" '%s' "${preset[$var]}"
    export "$var"
  done
}

api_url() {
  printf 'http://127.0.0.1:%s' "${LLMPROXY_PORT:-4000}"
}

# curl с мастер-ключом: api_curl /health/liveliness
api_curl() {
  curl -sS --max-time "${API_TIMEOUT:-120}" \
    -H "Authorization: Bearer ${LITELLM_MASTER_KEY:?LITELLM_MASTER_KEY не задан}" \
    "$@" "$(api_url)$API_PATH"
}

# Ждёт, пока прокси начнёт отвечать на /health/liveliness.
wait_for_proxy() {
  local timeout="${1:-240}" start now
  start="$(date +%s)"
  while :; do
    if curl -fsS --max-time 5 "$(api_url)/health/liveliness" >/dev/null 2>&1; then
      return 0
    fi
    now="$(date +%s)"
    if (( now - start > timeout )); then
      return 1
    fi
    sleep 3
  done
}

# Ключ из .env (без загрузки всего окружения)
env_value() {
  local key="$1"
  sed -n "s/^${key}=//p" "$ENV_FILE" | tail -n 1
}
