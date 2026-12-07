#!/usr/bin/env bash
# Идемпотентно создаёт/обновляет модели (шлюзы) в Postgres по переменным
# GW1_…GW9_ из .env. Модели с тем же GW<N>_NAME обновляются на месте,
# поэтому скрипт можно запускать повторно после смены api_base/api_key.
#
#   ./scripts/seed_models.sh            # из .env
#   ENV_FILE=/path/to/.env ./scripts/seed_models.sh
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

require_cmd curl
require_cmd python3
load_env

api="$(api_url)"
auth="Authorization: Bearer ${LITELLM_MASTER_KEY}"

info "Читаю текущий список моделей: $api/model/info"
current="$(curl -fsS --max-time 30 -H "$auth" "$api/model/info")" \
  || die "прокси недоступен по $api. Запустите ./scripts/up.sh"

seeded=0
updated=0
for i in 1 2 3 4 5 6 7 8 9; do
  name_var="GW${i}_NAME"
  model_var="GW${i}_MODEL"
  base_var="GW${i}_BASE_URL"
  key_var="GW${i}_API_KEY"
  protocol_var="GW${i}_PROTOCOL"
  order_var="GW${i}_ORDER"
  in_var="GW${i}_INPUT_COST_PER_1M"
  out_var="GW${i}_OUTPUT_COST_PER_1M"

  name="${!name_var:-}"
  model="${!model_var:-}"
  base="${!base_var:-}"
  key="${!key_var:-}"
  protocol="${!protocol_var:-anthropic}"
  order="${!order_var:-}"
  in_cost="${!in_var:-}"
  out_cost="${!out_var:-}"

  if [ -z "$base" ] || [ -z "$key" ]; then
    [ -n "$base" ] && warn "GW${i}: задан BASE_URL, но нет API_KEY — пропускаю"
    continue
  fi
  [ -n "$name" ] || die "GW${i}_NAME не задан (нужно имя модели, которое видят клиенты)"
  [ -n "$model" ] || die "GW${i}_MODEL не задан"

  payload="$(NAME="$name" MODEL="$model" BASE="$base" KEY="$key" \
             PROTOCOL="$protocol" ORDER="$order" \
             IN_COST="$in_cost" OUT_COST="$out_cost" python3 - <<'PY'
import json, os

env = os.environ
litellm_params = {
    "model": f"{env['PROTOCOL']}/{env['MODEL']}",
    "api_base": env["BASE"],
    "api_key": env["KEY"],
}
if env.get("ORDER"):
    litellm_params["order"] = int(env["ORDER"])

model_info = {}
if env.get("IN_COST"):
    model_info["input_cost_per_token"] = float(env["IN_COST"]) / 1_000_000
if env.get("OUT_COST"):
    model_info["output_cost_per_token"] = float(env["OUT_COST"]) / 1_000_000

print(json.dumps({
    "model_name": env["NAME"],
    "litellm_params": litellm_params,
    "model_info": model_info,
}, ensure_ascii=False))
PY
)"

  model_id="$(printf '%s' "$current" | NAME="$name" python3 -c '
import json, os, sys
name = os.environ["NAME"]
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
for item in data.get("data", []):
    if item.get("model_name") == name:
        print((item.get("model_info") or {}).get("id") or "")
        break
')"

  if [ -n "$model_id" ]; then
    body="$(printf '%s' "$payload" | ID="$model_id" python3 -c '
import json, os, sys
data = json.load(sys.stdin)
# /model/update ищет запись по model_info.id (поля id в корне схема не имеет)
data.setdefault("model_info", {})["id"] = os.environ["ID"]
print(json.dumps(data, ensure_ascii=False))
')"
    info "Обновляю модель '$name' (id=$model_id): $protocol/$model @ $base"
    result="$(curl -fsS --max-time 60 -X POST -H "$auth" -H 'Content-Type: application/json' \
      -d "$body" "$api/model/update")" || die "не удалось обновить модель '$name'"
    updated=$((updated + 1))
  else
    info "Создаю модель '$name': $protocol/$model @ $base"
    result="$(curl -fsS --max-time 60 -X POST -H "$auth" -H 'Content-Type: application/json' \
      -d "$payload" "$api/model/new")" || die "не удалось создать модель '$name'"
  fi

  printf '    %s\n' "$(printf '%s' "$result" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin), ensure_ascii=False))' 2>/dev/null || printf '%s' "$result")"
  seeded=$((seeded + 1))
done

if [ "$seeded" -eq 0 ]; then
  warn "ни одной модели не залито: заполните GW1_BASE_URL и GW1_API_KEY в $ENV_FILE"
  exit 0
fi

info "Готово: обработано моделей — $seeded"
info "Проверьте список: ./scripts/models.sh"

if [ "$updated" -gt 0 ]; then
  cat <<'EOF'

Обновлённые модели: api_base/api_key применяются сразу, а `order` (приоритет
основной/резерв) роутер подхватывает только после перезапуска:

  docker compose restart litellm
EOF
fi

# Предупреждение про failover: если моделей 2+, напомнить про router_settings.fallbacks
if [ "$seeded" -gt 1 ]; then
  cat <<'EOF'

Подсказка: чтобы при сбое основного шлюза трафик автоматически уходил
на резервный, добавьте в litellm/config.yaml:

  router_settings:
    fallbacks: [{"claude-main": ["claude-backup"]}]

(имена — ваши GW<N>_NAME), затем: docker compose restart litellm
EOF
fi
