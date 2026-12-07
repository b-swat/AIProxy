#!/usr/bin/env bash
# Поднимает стек: при отсутствии .env генерирует его со случайными
# секретами, запускает контейнеры и ждёт готовности прокси.
#
#   ./scripts/up.sh
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

cd "$ROOT"

require_cmd curl
require_cmd openssl
compose_available || die "не найден docker compose. Сначала ./scripts/install.sh"

generated=0
if [ ! -f "$ENV_FILE" ]; then
  info "Файл .env не найден — создаю из .env.example со случайными секретами"
  master_key="sk-$(openssl rand -hex 32)"
  salt_key="sk-$(openssl rand -hex 32)"
  ui_password="$(openssl rand -hex 12)"
  pg_password="$(openssl rand -hex 24)"
  redis_password="$(openssl rand -hex 24)"

  cp "$ROOT/.env.example" "$ENV_FILE"
  sed -i \
    -e "s|^LITELLM_MASTER_KEY=.*|LITELLM_MASTER_KEY=${master_key}|" \
    -e "s|^LITELLM_SALT_KEY=.*|LITELLM_SALT_KEY=${salt_key}|" \
    -e "s|^UI_PASSWORD=.*|UI_PASSWORD=${ui_password}|" \
    -e "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=${pg_password}|" \
    -e "s|^REDIS_PASSWORD=.*|REDIS_PASSWORD=${redis_password}|" \
    "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  generated=1
else
  info "Использую существующий $ENV_FILE"
  chmod 600 "$ENV_FILE" || warn "не удалось выставить права 600 на $ENV_FILE"
  if grep -q 'CHANGE-ME' "$ENV_FILE"; then
    warn "в .env остались значения CHANGE-ME — замените их на реальные секреты"
  fi
fi

info "Запуск контейнеров"
compose up -d --remove-orphans

info "Ожидание готовности прокси (до 240 с; первый старт делает миграции БД)"
if ! wait_for_proxy 240; then
  warn "прокси не ответил вовремя, показываю логи:"
  compose logs --tail 60 litellm || true
  die "стек не поднялся. Диагностика: docker compose ps; docker compose logs litellm"
fi

load_env
api="$(api_url)"
ui_pass="$(env_value UI_PASSWORD)"
ui_user="$(env_value UI_USERNAME)"

cat <<EOF

Стек запущен.

  Шлюз (API):      ${api}
  Anthropic-вход:  ${api}/v1/messages
  OpenAI-вход:     ${api}/v1/chat/completions
  Админка:         ${api}/ui
  Логин админки:   ${ui_user} / ${ui_pass}
  Мастер-ключ:     ${LITELLM_MASTER_KEY}

Дальше:
  1) ./scripts/seed_models.sh   — залить шлюзы из .env в БД (или добавьте модели в UI)
  2) ./scripts/verify.sh        — смоук-тесты
EOF

if [ "$generated" -eq 1 ]; then
  cat <<'EOF'

Секреты записаны в .env (chmod 600). Сохраните LITELLM_SALT_KEY в надёжном
месте: без него api_key моделей в базе не расшифруются. Бэкап: ./scripts/backup.sh
EOF
fi

compose ps
