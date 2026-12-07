#!/usr/bin/env bash
# Обновление стека одной командой: бэкап → смена тега → pull → перезапуск →
# ожидание готовности → смоук-тесты. При неудачном старте автоматически
# возвращает прежний тег.
#
#   ./scripts/update.sh                       # обновить образ текущего тега
#   ./scripts/update.sh --tag v1.80.0-stable  # сменить тег и обновиться
#   ./scripts/update.sh --no-backup           # без бэкапа (не рекомендуется)
#   ./scripts/update.sh --skip-verify         # без смоук-тестов
#   ./scripts/update.sh --no-rollback         # без автоотката при сбое
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

usage() {
  sed -n '2,10p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

new_tag=""
do_backup=1
do_verify=1
auto_rollback=1

while [ $# -gt 0 ]; do
  case "$1" in
    --tag)
      [ $# -ge 2 ] || die "--tag требует значение"
      new_tag="$2"
      shift 2
      ;;
    --tag=*)
      new_tag="${1#--tag=}"
      shift
      ;;
    --no-backup) do_backup=0; shift ;;
    --skip-verify) do_verify=0; shift ;;
    --no-rollback) auto_rollback=0; shift ;;
    -h | --help) usage; exit 0 ;;
    *) die "неизвестный аргумент: $1 (см. --help)" ;;
  esac
done

[ -f "$ENV_FILE" ] || die "нет файла $ENV_FILE — сначала ./scripts/up.sh"
require_cmd docker
require_cmd curl
require_cmd gzip
compose_available || die "не найден docker compose. Запустите ./scripts/install.sh"

load_env
cd "$ROOT"

image_repo="ghcr.io/berriai/litellm"
old_tag="$(env_value LITELLM_IMAGE_TAG)"
old_tag="${old_tag:-main-stable}"
[ -n "$new_tag" ] || new_tag="$old_tag"

if [ "$do_backup" -eq 1 ]; then
  info "Бэкап перед обновлением"
  ENV_FILE="$ENV_FILE" "$ROOT/scripts/backup.sh"
fi

container_before="$(docker inspect -f '{{.Image}}' llmproxy-litellm 2>/dev/null || true)"

info "Скачиваю образ ${image_repo}:${new_tag}"
if ! docker pull "${image_repo}:${new_tag}"; then
  die "не удалось скачать ${image_repo}:${new_tag} — .env не изменён, стек работает как раньше"
fi

if [ "$new_tag" != "$old_tag" ]; then
  info "Меняю LITELLM_IMAGE_TAG в $ENV_FILE: $old_tag → $new_tag"
  if grep -q '^LITELLM_IMAGE_TAG=' "$ENV_FILE"; then
    sed -i "s|^LITELLM_IMAGE_TAG=.*|LITELLM_IMAGE_TAG=${new_tag}|" "$ENV_FILE"
  else
    printf 'LITELLM_IMAGE_TAG=%s\n' "$new_tag" >>"$ENV_FILE"
  fi
fi

info "Перезапускаю контейнеры (изменённые образы пересоздаются)"
compose up -d --remove-orphans

info "Ожидание готовности прокси (до 300 с)"
if ! wait_for_proxy 300; then
  warn "прокси не ответил после обновления, последние логи:"
  compose logs --tail 60 litellm || true
  if [ "$auto_rollback" -eq 1 ] && [ "$new_tag" != "$old_tag" ]; then
    warn "откатываюсь на прежний тег $old_tag"
    sed -i "s|^LITELLM_IMAGE_TAG=.*|LITELLM_IMAGE_TAG=${old_tag}|" "$ENV_FILE"
    compose up -d --remove-orphans
    if wait_for_proxy 300; then
      die "обновление отменено: стек работает на прежней версии ${old_tag}"
    else
      die "откат не удался. Восстановление из бэкапа: ./scripts/restore.sh <дамп> --yes"
    fi
  fi
  die "обновление не удалось: прокси не отвечает (тег в .env: $(env_value LITELLM_IMAGE_TAG))"
fi

container_after="$(docker inspect -f '{{.Image}}' llmproxy-litellm 2>/dev/null || true)"
echo
if [ "$container_before" = "$container_after" ] && [ "$new_tag" = "$old_tag" ]; then
  info "Образ не изменился: ${image_repo}:${new_tag} уже актуален"
else
  info "Обновлено: $( [ "$new_tag" = "$old_tag" ] && echo "${image_repo}:${new_tag} (новый digest)" || echo "${image_repo}:${old_tag} → ${image_repo}:${new_tag}" )"
fi

if [ "$do_verify" -eq 1 ]; then
  echo
  info "Смоук-тесты"
  if ! ENV_FILE="$ENV_FILE" "$ROOT/scripts/verify.sh"; then
    warn "смоук-тесты не прошли (обновление уже применено)"
    [ "$new_tag" = "$old_tag" ] \
      || warn "вернуться на прежнюю версию: ./scripts/update.sh --tag $old_tag --no-backup"
    exit 1
  fi
fi

echo
info "Готово. Версия: ${container_after:0:19}, тег в .env: $(env_value LITELLM_IMAGE_TAG)"
