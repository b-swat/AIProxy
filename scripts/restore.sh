#!/usr/bin/env bash
# Восстанавливает Postgres из дампа, сделанного scripts/backup.sh.
# ВНИМАНИЕ: текущие модели/ключи/статистика будут заменены содержимым дампа.
#
#   ./scripts/restore.sh backups/litellm-db-20260101-120000.sql.gz --yes
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

dump="${1:-}"
[ -n "$dump" ] || die "использование: $0 <dump.sql.gz> --yes"
[ -f "$dump" ] || die "файл не найден: $dump"
[ "${2:-}" = "--yes" ] || die "подтвердите восстановление флагом --yes (данные будут перезаписаны)"

load_env
require_cmd docker
compose_available || die "не найден docker compose"

# .env рядом с дампом (backup.sh кладёт его как env-<stamp>.bak) — нужен,
# чтобы LITELLM_SALT_KEY совпадал с зашифрованными api_key в дампе.
stamp="$(basename "$dump" | sed -n 's/^litellm-db-\(.*\)\.sql\.gz$/\1/p')"
env_bak="$(dirname "$dump")/env-${stamp}.bak"
if [ -f "$env_bak" ]; then
  info "Найден бэкап .env: $env_bak"
  info "Убедитесь, что LITELLM_SALT_KEY в текущем .env совпадает с этим файлом,"
  info "иначе api_key моделей после восстановления не расшифруются."
fi

info "Останавливаю litellm (БД должна быть свободна)"
compose stop litellm

info "Заливаю дамп в Postgres"
gunzip -c "$dump" | compose exec -T db psql -U litellm -d litellm -v ON_ERROR_STOP=1

info "Запускаю litellm"
compose start litellm
wait_for_proxy 240 || die "прокси не поднялся после восстановления, смотрите docker compose logs litellm"

info "Готово. Проверка: ./scripts/models.sh && ./scripts/verify.sh"
