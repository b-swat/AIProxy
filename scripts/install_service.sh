#!/usr/bin/env bash
# Ставит стек как systemd-сервис: автозапуск после загрузки, запуск/остановка
# через systemctl, перезапуск контейнеров при старте сервиса.
#
#   ./scripts/install_service.sh              # системный юнит /etc/systemd/system (sudo)
#   ./scripts/install_service.sh --user       # юнит в ~/.config/systemd/user (без sudo)
#   ./scripts/install_service.sh --no-start   # установить и включить, но не запускать
#   ./scripts/install_service.sh --dry-run    # показать юнит и команды, ничего не менять
#   ./scripts/install_service.sh --uninstall  # остановить и удалить юнит (--user для user-режима)
#
# Юнит собирается из deploy/llmproxy.service с подстановкой пользователя, каталога
# проекта и пути к docker, поэтому работает из любого места. Логи:
# systemctl status llmproxy / journalctl -u llmproxy -n 50 (для --user: + --user).
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

SERVICE="llmproxy"
MODE="system"
do_start=1
do_uninstall=0
dry_run=0

usage() {
  sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --user) MODE="user"; shift ;;
    --system) MODE="system"; shift ;;
    --no-start) do_start=0; shift ;;
    --uninstall) do_uninstall=1; shift ;;
    --dry-run) dry_run=1; shift ;;
    --name)
      [ $# -ge 2 ] || die "--name требует значение"
      SERVICE="$2"
      shift 2
      ;;
    --name=*) SERVICE="${1#--name=}"; shift ;;
    -h | --help) usage; exit 0 ;;
    *) die "неизвестный аргумент: $1 (см. --help)" ;;
  esac
done

require_cmd systemctl
require_cmd curl
[ -d /run/systemd/system ] || die "systemd не запущен (контейнер/WSL?) — сервис не создать"

# ---------------------------------------------------------- пользователь и пути
if [ "$MODE" = "user" ]; then
  [ "$(id -u)" -ne 0 ] || die "--user запускается без sudo: от имени нужного пользователя"
  RUN_USER="$(id -un)"
  SYSTEMCTL=(systemctl --user)
  UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  SUDO=()
  LOGS_HINT="journalctl --user -u ${SERVICE}"
else
  RUN_USER="${SUDO_USER:-$(id -un)}"
  SYSTEMCTL=(systemctl)
  UNIT_DIR="/etc/systemd/system"
  if [ "$(id -u)" -eq 0 ]; then
    SUDO=()
  elif command -v sudo >/dev/null 2>&1; then
    SUDO=(sudo)
  else
    die "для системного юнита нужен root или sudo (или используйте --user)"
  fi
  LOGS_HINT="journalctl -u ${SERVICE}"
fi
UNIT_PATH="$UNIT_DIR/${SERVICE}.service"
RUN_GROUP="$(id -gn "$RUN_USER")"
DOCKER_BIN="$(command -v docker || true)"
[ -n "$DOCKER_BIN" ] || die "не найден docker"

info "Режим: $MODE, сервис ${SERVICE}.service, юнит: $UNIT_PATH"
info "Пользователь: ${RUN_USER}:${RUN_GROUP}, каталог: $ROOT, docker: $DOCKER_BIN"

# ---------------------------------------------------------------- сборка юнита
render_unit() {
  local base
  base="$(sed \
    -e "s|^WorkingDirectory=.*|WorkingDirectory=${ROOT}|" \
    -e "s|^Documentation=.*|Documentation=file://${ROOT}/README.md|" \
    -e "s|/usr/bin/docker|${DOCKER_BIN}|g" \
    "$ROOT/deploy/llmproxy.service")"
  if [ "$MODE" = "user" ]; then
    # в user-менеджере нельзя задавать User/Group (иначе 216/GROUP),
    # нет docker.service и multi-user.target
    printf '%s\n' "$base" | sed \
      -e '/^User=/d' \
      -e '/^Group=/d' \
      -e '/^Requires=docker\.service$/d' \
      -e 's|^After=.*|After=network-online.target|' \
      -e 's|^WantedBy=.*|WantedBy=default.target|'
  else
    printf '%s\n' "$base" | sed \
      -e "s|^User=.*|User=${RUN_USER}|" \
      -e "s|^Group=.*|Group=${RUN_GROUP}|"
  fi
}

# --------------------------------------------------------------- проверки стека
compose_available || die "не найден docker compose. Запустите ./scripts/install.sh"
[ -f "$ENV_FILE" ] || die "нет $ENV_FILE — сначала ./scripts/setup.sh"
case " $(id -nG "$RUN_USER") " in
  *" docker "*) ;;
  *) warn "пользователь $RUN_USER не в группе docker — сервис не сможет управлять контейнерами: sudo usermod -aG docker $RUN_USER" ;;
esac

# ------------------------------------------------------------------ dry-run
if [ "$dry_run" -eq 1 ]; then
  priv=""
  if [ "${#SUDO[@]}" -gt 0 ]; then
    priv="${SUDO[*]} "
  fi
  info "dry-run: ничего не меняю"
  echo "--- ${UNIT_PATH} ---"
  render_unit
  echo "--- команды ---"
  if [ "$do_uninstall" -eq 1 ]; then
    printf '%s\n' \
      "${priv}${SYSTEMCTL[*]} disable --now ${SERVICE}" \
      "${priv}rm -f ${UNIT_PATH}" \
      "${priv}${SYSTEMCTL[*]} daemon-reload"
  else
    printf '%s\n' \
      "${priv}install -d -m 755 ${UNIT_DIR}" \
      "${priv}install -m 644 <unit> ${UNIT_PATH}" \
      "${priv}${SYSTEMCTL[*]} daemon-reload" \
      "${priv}${SYSTEMCTL[*]} enable ${SERVICE}" \
      "${priv}${SYSTEMCTL[*]} restart ${SERVICE}"
  fi
  exit 0
fi

# ------------------------------------------------------------------ удаление
if [ "$do_uninstall" -eq 1 ]; then
  info "Останавливаю и удаляю ${SERVICE}.service"
  "${SUDO[@]}" "${SYSTEMCTL[@]}" disable --now "$SERVICE" 2>/dev/null || true
  "${SUDO[@]}" rm -f "$UNIT_PATH"
  "${SUDO[@]}" "${SYSTEMCTL[@]}" daemon-reload
  info "Юнит удалён. Если сервис был запущен, контейнеры остановлены; тома сохранены (поднять: ./scripts/up.sh)"
  exit 0
fi

# ----------------------------------------------------------------- установка
unit_tmp="$(mktemp)"
trap 'rm -f "$unit_tmp"' EXIT
render_unit >"$unit_tmp"

if ! systemctl is-active --quiet docker; then
  info "Docker не запущен — включаю docker.service"
  "${SUDO[@]}" systemctl enable --now docker
fi

info "Устанавливаю юнит"
"${SUDO[@]}" install -d -m 755 "$UNIT_DIR"
"${SUDO[@]}" install -m 644 "$unit_tmp" "$UNIT_PATH"
"${SUDO[@]}" "${SYSTEMCTL[@]}" daemon-reload
"${SUDO[@]}" "${SYSTEMCTL[@]}" enable "$SERVICE"

if [ "$MODE" = "user" ]; then
  linger="$(loginctl show-user "$RUN_USER" -p Linger --value 2>/dev/null || echo unknown)"
  if [ "$linger" != "yes" ]; then
    warn "linger выключен: сервис запустится только после входа $RUN_USER в систему"
    info "автозапуск без входа: sudo loginctl enable-linger $RUN_USER"
  fi
fi

if [ "$do_start" -eq 1 ]; then
  info "Запускаю сервис (ExecStartPre останавливает контейнеры, затем up)"
  "${SUDO[@]}" "${SYSTEMCTL[@]}" restart "$SERVICE"
  if ! wait_for_proxy 240; then
    "${SUDO[@]}" "${SYSTEMCTL[@]}" status "$SERVICE" --no-pager || true
    die "сервис не поднял прокси. Логи: ${LOGS_HINT} -n 50"
  fi
  info "Сервис активен, прокси отвечает"
else
  info "Запуск отложен: ${SYSTEMCTL[*]} start $SERVICE"
fi

if [ "$MODE" = "user" ]; then
  UNINSTALL_ARGS=" --user"
else
  UNINSTALL_ARGS=""
fi
if [ "$SERVICE" != "llmproxy" ]; then
  UNINSTALL_ARGS="${UNINSTALL_ARGS} --name ${SERVICE}"
fi

cat <<EOF

Сервис ${SERVICE}.service установлен и включён в автозапуск.
  Статус:  ${SYSTEMCTL[*]} status ${SERVICE}
  Логи:    ${LOGS_HINT} -n 50 -f
  Стоп:    ${SYSTEMCTL[*]} stop ${SERVICE}
  Удалить: ./scripts/install_service.sh --uninstall${UNINSTALL_ARGS}
EOF
