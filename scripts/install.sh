#!/usr/bin/env bash
# Установка зависимостей на Ubuntu 24.04: Docker Engine + compose v2.
# Идемпотентен: повторный запуск ничего не ломает.
#
#   ./scripts/install.sh            # обычный запуск
#   SKIP_SUDO=1 ./scripts/install.sh  # только user-space установка compose
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

info "Проверка Docker"
CUR_USER="$(id -un)"
if ! command -v docker >/dev/null 2>&1; then
  cat >&2 <<EOF
Docker не установлен. Выполните от пользователя с sudo:

  sudo apt-get update
  sudo apt-get install -y docker.io docker-buildx
  sudo systemctl enable --now docker
  sudo usermod -aG docker "${CUR_USER}"   # затем перелогиниться

После этого запустите ./scripts/install.sh снова.
EOF
  exit 1
fi
docker --version

if ! docker info >/dev/null 2>&1; then
  if id -nG "$CUR_USER" | tr ' ' '\n' | grep -qx docker; then
    die "Docker daemon недоступен. Проверьте: sudo systemctl start docker"
  fi
  die "нет доступа к Docker daemon. Выполните: sudo usermod -aG docker ${CUR_USER} и перелогиньтесь"
fi
info "Docker daemon доступен"

info "Проверка docker compose"
if docker compose version >/dev/null 2>&1; then
  docker compose version
  info "Готово: docker compose уже установлен"
  exit 0
fi

if [ "${SKIP_SUDO:-0}" != "1" ] && sudo -n true 2>/dev/null; then
  info "Устанавливаю docker-compose-v2 через apt (sudo без пароля доступен)"
  sudo apt-get update -qq
  sudo apt-get install -y docker-compose-v2
  docker compose version
  info "Готово: docker compose установлен через apt"
  exit 0
fi

# Пользовательская установка плагина: ~/.docker/cli-plugins/docker-compose
info "apt/sudo недоступны — ставлю compose v2 как пользовательский плагин"
require_cmd curl

case "$(uname -m)" in
  x86_64 | amd64) arch="x86_64" ;;
  aarch64 | arm64) arch="aarch64" ;;
  *) die "неподдерживаемая архитектура: $(uname -m)" ;;
esac

compose_version="${COMPOSE_VERSION:-}"
if [ -z "$compose_version" ]; then
  compose_version="$(curl -fsSL https://api.github.com/repos/docker/compose/releases/latest \
    | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -n 1)"
fi
[ -n "$compose_version" ] || die "не удалось определить версию docker compose"

plugin_dir="$HOME/.docker/cli-plugins"
mkdir -p "$plugin_dir"
url="https://github.com/docker/compose/releases/download/${compose_version}/docker-compose-linux-${arch}"

info "Скачиваю $url"
curl -fsSL --retry 3 -o "$plugin_dir/docker-compose" "$url"
chmod +x "$plugin_dir/docker-compose"

if ! docker compose version >/dev/null 2>&1; then
  die "плагин установлен в $plugin_dir, но docker его не видит. Проверьте, что $plugin_dir есть в PATH docker-плагинов"
fi
docker compose version
info "Готово: docker compose установлен как пользовательский плагин"
