#!/usr/bin/env bash
# Интерактивный мастер настройки: порт, кэш, ключи и пароли.
# Пишет значения в .env (chmod 600), поднимает стек и прогоняет смоук-тесты.
# Можно запускать повторно — текущие значения предлагаются как значения
# по умолчанию. Шлюзы (upstream) спрашиваются отдельно и по умолчанию
# пропускаются: Enter — настроить позже в /ui или повторным запуском.
#
#   ./scripts/setup.sh          # интерактивно (Enter на шлюзах — пропустить)
#   ./scripts/setup.sh --yes    # без вопросов: текущие/сгенерированные секреты,
#                               # шлюзы не трогать
#
# Только для локального/доверенного терминала: ввод ключей не эхоится,
# но .env после записи содержит их в открытом виде.
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

usage() {
  sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

AUTO=0
while [ $# -gt 0 ]; do
  case "$1" in
    --yes | -y) AUTO=1; shift ;;
    -h | --help) usage; exit 0 ;;
    *) die "неизвестный аргумент: $1 (см. --help)" ;;
  esac
done

# ------------------------------------------------------------------ helpers
section() { printf '\n== %s ==\n' "$*"; }

mask() {
  local v="${1-}"
  if [ ${#v} -le 8 ]; then printf '****'; else printf '%s…' "${v:0:6}"; fi
}

# ask "вопрос" "default" → значение (пустой ввод = default)
ask() {
  local label="$1" default="${2-}" reply=""
  if [ "$AUTO" -eq 1 ]; then
    printf '%s' "$default"
    return 0
  fi
  if [ -n "$default" ]; then printf '%s [%s]: ' "$label" "$default" >&2
  else printf '%s: ' "$label" >&2; fi
  IFS= read -r reply || reply=""
  printf '%s' "${reply:-$default}"
}

# ask_yn "вопрос" y|n → 0, если ответ «да»
ask_yn() {
  local label="$1" default="${2:-n}" reply
  reply="$(ask "$label (y/n)" "$default")"
  case ",${reply,,}," in
    ,y,|,yes,|,д,|,да,) return 0 ;;
    *) return 1 ;;
  esac
}

# ask_secret "label" "текущее" → пустой ввод оставляет текущее значение
ask_secret() {
  local label="$1" current="${2-}" reply=""
  if [ "$AUTO" -eq 1 ]; then
    printf '%s' "$current"
    return 0
  fi
  if [ -n "$current" ]; then
    printf '%s [Enter — оставить %s]: ' "$label" "$(mask "$current")" >&2
  else
    printf '%s: ' "$label" >&2
  fi
  IFS= read -rs reply || reply=""
  printf '\n' >&2
  printf '%s' "${reply:-$current}"
}

gen_key() { printf 'sk-%s' "$(openssl rand -hex 32)"; }
gen_pass() { openssl rand -hex 12; }

is_placeholder() {
  case "${1-}" in '' | *CHANGE-ME*) return 0 ;; *) return 1 ;; esac
}

cur() { env_value "$1" 2>/dev/null || true; }

# set_env_var KEY VALUE — заменяет строку в .env, сохраняя комментарии
set_env_var() {
  KEY="$1" VALUE="$2" ENVFILE="$ENV_FILE" python3 - <<'PY'
import os, re
path, key, value = os.environ["ENVFILE"], os.environ["KEY"], os.environ["VALUE"]
lines = open(path, encoding="utf-8").read().splitlines()
pat = re.compile(rf"^{re.escape(key)}=")
out, done = [], False
for line in lines:
    if pat.match(line):
        if not done:
            out.append(f"{key}={value}")
            done = True
    else:
        out.append(line)
if not done:
    out.append(f"{key}={value}")
open(path, "w", encoding="utf-8").write("\n".join(out) + "\n")
PY
}

model_count() {
  # </dev/null обязателен: иначе docker exec съедает stdin мастера
  compose exec -T db psql -U litellm -d litellm -tAc \
    'select count(*) from "LiteLLM_ProxyModelTable"' </dev/null 2>/dev/null | tr -d '[:space:]' || echo 0
}

# ------------------------------------------------------------------ checks
require_cmd docker
require_cmd curl
require_cmd openssl
require_cmd python3
compose_available || die "не найден docker compose. Запустите ./scripts/install.sh"
cd "$ROOT"

if [ ! -f "$ENV_FILE" ]; then
  [ -f "$ROOT/.env.example" ] || die "нет ни $ENV_FILE, ни .env.example"
  cp "$ROOT/.env.example" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  info "Создан $ENV_FILE из .env.example"
fi

cat <<'EOF'

LLMProxy — мастер настройки
===========================
Enter — принять значение по умолчанию. Секреты вводятся без отображения.

EOF

# --------------------------------------------------------------- 1. прокси
section "Шаг 1/4. Прокси и кэш"
port="$(ask "Порт шлюза на localhost" "$(cur LLMPROXY_PORT)")"
port="${port:-4000}"
[[ "$port" =~ ^[0-9]+$ ]] || die "порт должен быть числом: $port"

ttl="$(ask "TTL кэша ответов, секунды" "$(cur CACHE_TTL)")"
ttl="${ttl:-3600}"
[[ "$ttl" =~ ^[0-9]+$ ]] || die "TTL должен быть числом секунд: $ttl"

tag="$(ask "Тег образа LiteLLM (обновление: ./scripts/update.sh)" "$(cur LITELLM_IMAGE_TAG)")"
tag="${tag:-main-stable}"

# ------------------------------------------------------- 2. ключи и пароли
section "Шаг 2/4. Ключи и пароли"

master="$(cur LITELLM_MASTER_KEY)"
if is_placeholder "$master"; then
  master="$(gen_key)"
  info "Мастер-ключ сгенерирован: $(mask "$master")"
elif ask_yn "Сгенерировать новый мастер-ключ? Старый перестанет работать" n; then
  master="$(gen_key)"
  info "Мастер-ключ сгенерирован: $(mask "$master")"
else
  master="$(ask_secret "Мастер-ключ (sk-...)" "$master")"
fi
[[ "$master" == sk-* ]] || die "мастер-ключ должен начинаться с 'sk-'"

ui_user="$(ask "Логин в /ui" "$(cur UI_USERNAME)")"
ui_user="${ui_user:-admin}"

ui_pass="$(cur UI_PASSWORD)"
if is_placeholder "$ui_pass"; then
  ui_pass="$(gen_pass)"
  info "Пароль /ui сгенерирован: $ui_pass"
elif ask_yn "Сгенерировать новый пароль /ui? Старый перестанет работать" n; then
  ui_pass="$(gen_pass)"
  info "Пароль /ui сгенерирован: $ui_pass"
else
  ui_pass="$(ask_secret "Пароль /ui" "$ui_pass")"
fi
[ ${#ui_pass} -ge 8 ] || die "пароль /ui должен быть не короче 8 символов (Enter — оставить текущий, 'y' — сгенерировать)"
info "Логин/пароль админки: ${ui_user} / ${ui_pass}  (сохранены в $ENV_FILE: UI_USERNAME, UI_PASSWORD)"

db_models="$(model_count)"
db_models="${db_models:-0}"

salt="$(cur LITELLM_SALT_KEY)"
if is_placeholder "$salt"; then
  salt="$(gen_key)"
  info "LITELLM_SALT_KEY сгенерирован"
elif [ "$db_models" -gt 0 ]; then
  warn "в БД уже $db_models модел(ей): смена LITELLM_SALT_KEY сделает их api_key нечитаемыми"
  if ask_yn "Всё равно сменить SALT_KEY? (потребуется заново ввести ключи шлюзов)" n; then
    salt="$(gen_key)"
  fi
else
  if ask_yn "Сменить LITELLM_SALT_KEY? (в БД нет моделей, это безопасно)" n; then
    salt="$(gen_key)"
  fi
fi

db_pass="$(cur POSTGRES_PASSWORD)"
redis_pass="$(cur REDIS_PASSWORD)"
rotate_db=0
if is_placeholder "$db_pass" || is_placeholder "$redis_pass"; then
  db_pass="$(gen_pass)"
  redis_pass="$(gen_pass)"
  info "Пароли Postgres и Redis сгенерированы"
elif ask_yn "Сменить пароли Postgres и Redis?" n; then
  rotate_db=1
  db_pass="$(gen_pass)"
  redis_pass="$(gen_pass)"
fi

# ------------------------------------------------------------ 3. шлюзы
section "Шаг 3/4. Шлюзы (upstream)"

configure_gateways=0
if [ "$AUTO" -eq 1 ]; then
  echo "Режим --yes: шлюзы в .env не меняются (настроить: ./scripts/setup.sh или /ui)." >&2
elif ask_yn "Настроить шлюзы (upstream) сейчас? (Enter — пропустить, настрою позже в /ui)" n; then
  configure_gateways=1
fi

declare -A GW
gw_total=0
if [ "$configure_gateways" -eq 1 ]; then
  echo "Пустой BASE_URL или API_KEY — шлюз пропускается seed_models.sh." >&2

  n=1
  while [ "$n" -le 9 ]; do
    name_cur="$(cur "GW${n}_NAME")"
    url_cur="$(cur "GW${n}_BASE_URL")"
    key_cur="$(cur "GW${n}_API_KEY")"
    model_cur="$(cur "GW${n}_MODEL")"
    proto_cur="$(cur "GW${n}_PROTOCOL")"
    order_cur="$(cur "GW${n}_ORDER")"
    in_cur="$(cur "GW${n}_INPUT_COST_PER_1M")"
    out_cur="$(cur "GW${n}_OUTPUT_COST_PER_1M")"

    # второй и далее шлюзы настраиваются только по желанию
    if [ "$n" -gt 1 ]; then
      if [ -z "$url_cur$key_cur$name_cur" ] || [ -z "$key_cur" ]; then
        if ! ask_yn "Настроить шлюз №$n (резерв/дополнительный)?" n; then break; fi
      fi
    fi

    echo >&2
    printf -- '-- шлюз №%s --\n' "$n" >&2
    default_name="claude-main"
    [ "$n" -gt 1 ] && default_name="claude-backup$([ "$n" -gt 2 ] && printf -- '-%s' "$n")"

    GW["${n}_NAME"]="$(ask "  GW${n}_NAME — имя модели для клиентов" "${name_cur:-$default_name}")"
    GW["${n}_PROTOCOL"]="$(ask "  GW${n}_PROTOCOL (anthropic|openai)" "${proto_cur:-anthropic}")"
    GW["${n}_BASE_URL"]="$(ask "  GW${n}_BASE_URL — адрес шлюза" "$url_cur")"
    GW["${n}_API_KEY"]="$(ask_secret "  GW${n}_API_KEY" "$key_cur")"
    GW["${n}_MODEL"]="$(ask "  GW${n}_MODEL — имя модели у провайдера" "${model_cur:-claude-sonnet-4-5}")"
    GW["${n}_ORDER"]="$(ask "  GW${n}_ORDER — приоритет (1=основной, 2=резерв)" "${order_cur:-$n}")"
    GW["${n}_INPUT_COST_PER_1M"]="$(ask "  GW${n}_INPUT_COST_PER_1M (USD, для статистики)" "${in_cur:-3}")"
    GW["${n}_OUTPUT_COST_PER_1M"]="$(ask "  GW${n}_OUTPUT_COST_PER_1M (USD)" "${out_cur:-15}")"

    case "${GW[${n}_PROTOCOL],,}" in
      anthropic | openai) ;;
      *) warn "неизвестный протокол '${GW[${n}_PROTOCOL]}', ожидается anthropic или openai" ;;
    esac
    if [ -n "${GW[${n}_BASE_URL]}" ] && [[ "${GW[${n}_BASE_URL]}" != http*://* ]]; then
      warn "BASE_URL не похож на URL: ${GW[${n}_BASE_URL]}"
    fi
    gw_total=$((gw_total + 1))
    n=$((n + 1))
  done
fi

# ------------------------------------------------------------ 4. применить
section "Шаг 4/4. Применение"

db_running=0
if docker ps --format '{{.Names}}' 2>/dev/null | grep -qx llmproxy-db; then
  db_running=1
fi

if [ "$rotate_db" -eq 1 ] && [ "$db_running" -eq 1 ]; then
  info "Меняю пароль Postgres в работающем кластере (данные сохраняются)"
  if ! compose exec -T db psql -U litellm -d litellm -v ON_ERROR_STOP=1 \
    -c "ALTER USER litellm WITH PASSWORD '${db_pass}';" >/dev/null; then
    die "не удалось сменить пароль Postgres — .env не изменён"
  fi
fi

info "Записываю настройки в $ENV_FILE"
set_env_var LLMPROXY_PORT "$port"
set_env_var CACHE_TTL "$ttl"
set_env_var LITELLM_IMAGE_TAG "$tag"
set_env_var LITELLM_MASTER_KEY "$master"
set_env_var LITELLM_SALT_KEY "$salt"
set_env_var UI_USERNAME "$ui_user"
set_env_var UI_PASSWORD "$ui_pass"
set_env_var POSTGRES_PASSWORD "$db_pass"
set_env_var REDIS_PASSWORD "$redis_pass"
for i in $(seq 1 "$gw_total"); do
  for field in NAME PROTOCOL BASE_URL API_KEY MODEL ORDER INPUT_COST_PER_1M OUTPUT_COST_PER_1M; do
    set_env_var "GW${i}_${field}" "${GW[${i}_${field}]}"
  done
done
chmod 600 "$ENV_FILE"

has_gateway=0
for i in $(seq 1 "$gw_total"); do
  if [ -n "${GW[${i}_BASE_URL]}" ] && [ -n "${GW[${i}_API_KEY]}" ] &&
    [ -n "${GW[${i}_NAME]}" ] && [ -n "${GW[${i}_MODEL]}" ]; then
    has_gateway=1
  fi
done

info "Запуск стека"
ENV_FILE="$ENV_FILE" "$ROOT/scripts/up.sh"

run_verify=0
if [ "$has_gateway" -eq 1 ]; then
  info "Заливаю шлюзы в Postgres"
  ENV_FILE="$ENV_FILE" "$ROOT/scripts/seed_models.sh"
  # router читает order/failover при старте, поэтому перезапускаем после seed
  info "Перезапуск litellm, чтобы роутер подхватил order"
  compose restart litellm
  if ! wait_for_proxy 240; then
    warn "litellm не ответил после перезапуска, смотрите: docker compose logs -f litellm"
  fi
  run_verify=1
elif [ "$gw_total" -gt 0 ]; then
  warn "шлюзы без BASE_URL/API_KEY пропущены: заполните их и запустите ./scripts/seed_models.sh"
else
  models_now="$(model_count)"
  models_now="${models_now:-0}"
  if [ "$models_now" -gt 0 ]; then
    info "Шлюзы не настраивались; в БД уже $models_now модел(ей) — оставляю как есть"
    run_verify=1
  else
    warn "шлюзы не настроены: заполните GW1_* в .env и запустите ./scripts/seed_models.sh либо добавьте модель в /ui"
  fi
fi

verify_ok=0
if [ "$run_verify" -eq 1 ]; then
  echo
  info "Смоук-тесты"
  if ENV_FILE="$ENV_FILE" "$ROOT/scripts/verify.sh"; then
    verify_ok=1
  else
    warn "смоук-тесты не прошли — смотрите вывод выше"
  fi
fi

load_env
api="$(api_url)"
cat <<EOF

=====================================================================
Готово. Настройки записаны в $ENV_FILE (chmod 600)

  Шлюз (API):      ${api}
  Anthropic-вход:  ${api}/v1/messages
  OpenAI-вход:     ${api}/v1/chat/completions
  Админка:         ${api}/ui
  Логин админки:   ${ui_user}
  Пароль админки:  ${ui_pass}
  Мастер-ключ:     ${master}
EOF
if [ -n "$(env_value LITELLM_SALT_KEY)" ]; then
  cat <<EOF
  SALT-ключ:       ${salt}
EOF
fi
if [ "$run_verify" -eq 0 ]; then
  cat <<EOF
  Модели:          не настроены (шлюзы пропущены) — см. пункт 0 ниже
EOF
fi
cat <<EOF

Дальше:
  1) Зайдите в админку и создайте virtual key с нужными моделями и бюджетом
     (Keys → Create Key). Клиентам выдавайте только такие ключи.
  2) Если сервер удалённый — прокинуть порт на свой компьютер:
       ssh -L 4000:127.0.0.1:4000 <user>@<server>
     и открыть http://127.0.0.1:4000/ui
  3) Бэкап (БД + .env): ./scripts/backup.sh
  4) Обновление одной командой: ./scripts/update.sh
EOF
if [ "$run_verify" -eq 0 ]; then
  cat <<EOF
  0) Шлюзы (upstream) не настроены — можно в любой момент:
       ./scripts/setup.sh     # ответ 'y' на вопрос «Настроить шлюзы?»
       или /ui → Models → Add Model
     после этого: ./scripts/seed_models.sh && docker compose restart litellm
EOF
fi

if [ "$verify_ok" -eq 1 ]; then
  info "Смоук-тесты пройдены"
fi
