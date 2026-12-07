#!/usr/bin/env bash
# Бэкап состояния: дамп Postgres (модели, ключи, статистика) + .env
# (в нём LITELLM_SALT_KEY, без которого не расшифруются api_key моделей).
#
#   ./scripts/backup.sh            # в ./backups
#   BACKUP_DIR=/mnt/backup ./scripts/backup.sh
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
load_env

require_cmd docker
compose_available || die "не найден docker compose"

backup_dir="${BACKUP_DIR:-$ROOT/backups}"
keep="${BACKUP_KEEP:-10}"
stamp="$(date +%Y%m%d-%H%M%S)"
mkdir -p "$backup_dir"

info "Дамп Postgres → $backup_dir/litellm-db-$stamp.sql.gz"
compose exec -T db pg_dump -U litellm -d litellm --no-owner --clean --if-exists \
  | gzip -9 > "$backup_dir/litellm-db-$stamp.sql.gz"

info "Копия .env → $backup_dir/env-$stamp.bak"
cp "$ENV_FILE" "$backup_dir/env-$stamp.bak"
chmod 600 "$backup_dir/env-$stamp.bak"

# Ротация: оставляем последние $keep дампов и .env
ls -1t "$backup_dir"/litellm-db-*.sql.gz 2>/dev/null | tail -n "+$((keep + 1))" | xargs -r rm -f
ls -1t "$backup_dir"/env-*.bak 2>/dev/null | tail -n "+$((keep + 1))" | xargs -r rm -f

info "Готово. Файлы:"
ls -lh "$backup_dir" | tail -n +2
