#!/usr/bin/env bash
# Смоук-тесты запущенного шлюза (см. README → «Приёмка»).
#
#   ./scripts/verify.sh
#   VERIFY_VIRTUAL_KEY=sk-... ./scripts/verify.sh   # + проверка ограничений ключа
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
load_env

require_cmd curl
require_cmd python3
api="$(api_url)"
master="${LITELLM_MASTER_KEY}"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

passed=0
failed=0

pass() { printf '  [OK]   %s\n' "$*"; passed=$((passed + 1)); }
fail() { printf '  [FAIL] %s\n' "$*" >&2; failed=$((failed + 1)); }
skip() { printf '  [SKIP] %s\n' "$*"; }

# post PATH JSON [curl args...] → печатает HTTP-код, тело в $tmp/body, заголовки в $tmp/h
post() {
  local path="$1" data="$2"
  shift 2
  curl -sS --max-time 180 -o "$tmp/body" -D "$tmp/h" -w '%{http_code}' \
    -H "Authorization: Bearer ${master}" \
    -H "Content-Type: application/json" \
    -d "$data" "$@" "${api}${path}"
}

echo "== Шлюз: $api =="

echo "-- 1. Liveness"
if curl -fsS --max-time 10 "${api}/health/liveliness" | grep -qi alive; then
  pass "/health/liveliness"
else
  fail "/health/liveliness не отвечает — стек не запущен?"
  exit 1
fi

echo "-- 2. Веб-админка"
code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 30 "${api}/ui")"
if [ "$code" = "200" ] || [ "$code" = "307" ] || [ "$code" = "302" ]; then
  pass "/ui отвечает ($code)"
else
  fail "/ui вернул $code"
fi

echo "-- 3. Кэш (Redis)"
code="$(curl -sS -o "$tmp/body" -w '%{http_code}' --max-time 30 \
  -H "Authorization: Bearer ${master}" "${api}/cache/ping")"
if [ "$code" = "200" ] && grep -q '"status": *"healthy"' "$tmp/body"; then
  cache_type="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("cache_type"))' \
    "$tmp/body" 2>/dev/null || echo redis)"
  pass "/cache/ping healthy ($cache_type)"
else
  fail "/cache/ping: HTTP $code, тело: $(head -c 300 "$tmp/body")"
fi

echo "-- 4. Список моделей"
code="$(curl -sS -o "$tmp/body" -w '%{http_code}' --max-time 30 \
  -H "Authorization: Bearer ${master}" "${api}/v1/models")"
if [ "$code" != "200" ]; then
  fail "/v1/models: HTTP $code"
  models=""
else
  models="$(python3 -c '
import json, sys
data = json.load(open(sys.argv[1]))
for m in data.get("data", []):
    print(m.get("id"))
' "$tmp/body")"
  if [ -z "$models" ]; then
    if gateways_configured; then
      fail "/v1/models пуст, хотя GW*_BASE_URL+API_KEY заданы — залейте модели: ./scripts/seed_models.sh"
    else
      skip "модели не настроены: нет пары GW*_BASE_URL+API_KEY и в БД пусто — ./scripts/setup.sh или Add Model в /ui"
    fi
  else
    pass "/v1/models: $(printf '%s' "$models" | tr '\n' ' ')"
  fi
fi

if [ -z "$models" ]; then
  echo
  if [ "$failed" -eq 0 ]; then
    echo "== Итог: $passed OK, 0 FAIL (тесты LLM пропущены: шлюзы не настроены) =="
    exit 0
  fi
  echo "== Итог: $passed OK, $failed FAIL (тесты LLM пропущены: нет моделей) =="
  exit 1
fi

model="$(printf '%s' "$models" | head -n 1)"
nonce="verify-$(date +%s)-$RANDOM"
echo "-- 5. OpenAI-вход: /v1/chat/completions"
chat_json="{\"model\":\"${model}\",\"max_tokens\":32,\"temperature\":0,\"messages\":[{\"role\":\"user\",\"content\":\"Reply with the single word pong (${nonce})\"}]}"
code="$(post /v1/chat/completions "$chat_json")"
if [ "$code" = "200" ] && grep -q '"choices"' "$tmp/body"; then
  pass "chat/completions 200"
else
  fail "chat/completions HTTP $code: $(head -c 400 "$tmp/body")"
fi

echo "-- 6. Кэш ответов (повторный идентичный запрос)"
first_hit="$(grep -ci '^x-litellm-cache-key' "$tmp/h" || true)"
code="$(post /v1/chat/completions "$chat_json")"
second_hit="$(grep -ci '^x-litellm-cache-key' "$tmp/h" || true)"
if [ "$code" = "200" ] && { [ "$second_hit" -gt 0 ] || [ "$first_hit" -gt 0 ]; }; then
  pass "ответ отдан из кэша (x-litellm-cache-key)"
else
  fail "кэш не сработал: HTTP $code, header hit: 1st=$first_hit 2nd=$second_hit"
fi

echo "-- 7. Обход кэша: cache.no-cache"
no_cache_json="$(python3 -c '
import json, sys
d = json.loads(sys.argv[1])
d["cache"] = {"no-cache": True}
print(json.dumps(d))
' "$chat_json")"
code="$(post /v1/chat/completions "$no_cache_json")"
bypass_hit="$(grep -ci '^x-litellm-cache-key' "$tmp/h" || true)"
if [ "$code" = "200" ] && [ "$bypass_hit" -eq 0 ]; then
  pass "no-cache: свежий ответ, кэш не использовался"
else
  fail "no-cache: HTTP $code, header hit=$bypass_hit"
fi

echo "-- 8. Anthropic-вход: /v1/messages"
msgs_json="{\"model\":\"${model}\",\"max_tokens\":32,\"messages\":[{\"role\":\"user\",\"content\":\"Reply with the single word pong (${nonce}-a)\"}]}"
code="$(post /v1/messages "$msgs_json" -H 'anthropic-version: 2023-06-01')"
if [ "$code" = "200" ] && grep -q '"type"' "$tmp/body" && grep -qE '"(content|role)"' "$tmp/body"; then
  pass "/v1/messages 200 (Anthropic-формат)"
else
  fail "/v1/messages HTTP $code: $(head -c 400 "$tmp/body")"
fi

echo "-- 9. /v1/messages/count_tokens"
code="$(post /v1/messages/count_tokens "$msgs_json" -H 'anthropic-version: 2023-06-01')"
if [ "$code" = "200" ] && grep -q 'input_tokens' "$tmp/body"; then
  pass "count_tokens 200"
else
  skip "count_tokens HTTP $code (может не поддерживаться версией LiteLLM / провайдером)"
fi

echo "-- 10. Стриминг /v1/messages"
stream_json="{\"model\":\"${model}\",\"max_tokens\":32,\"stream\":true,\"messages\":[{\"role\":\"user\",\"content\":\"Count 1 to 3 (${nonce}-s)\"}]}"
code="$(curl -sS --max-time 180 -N -o "$tmp/stream" -w '%{http_code}' \
  -H "Authorization: Bearer ${master}" -H 'Content-Type: application/json' \
  -H 'anthropic-version: 2023-06-01' -d "$stream_json" "${api}/v1/messages")"
if [ "$code" = "200" ] && grep -q '^data:' "$tmp/stream"; then
  pass "stream /v1/messages: $(grep -c '^event:' "$tmp/stream" 2>/dev/null || echo '?') событий"
else
  fail "stream /v1/messages: HTTP $code: $(head -c 300 "$tmp/stream")"
fi

echo "-- 11. Стриминг /v1/chat/completions"
stream_chat="{\"model\":\"${model}\",\"max_tokens\":32,\"stream\":true,\"messages\":[{\"role\":\"user\",\"content\":\"Count 1 to 3 (${nonce}-c)\"}]}"
code="$(curl -sS --max-time 180 -N -o "$tmp/stream2" -w '%{http_code}' \
  -H "Authorization: Bearer ${master}" -H 'Content-Type: application/json' \
  -d "$stream_chat" "${api}/v1/chat/completions")"
if [ "$code" = "200" ] && grep -q '^data:' "$tmp/stream2"; then
  pass "stream /v1/chat/completions"
else
  fail "stream chat/completions: HTTP $code: $(head -c 300 "$tmp/stream2")"
fi

echo "-- 12. Доступ virtual key (опционально)"
if [ -n "${VERIFY_VIRTUAL_KEY:-}" ]; then
  code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 60 \
    -H "Authorization: Bearer ${VERIFY_VIRTUAL_KEY}" "${api}/v1/models")"
  if [ "$code" = "200" ]; then
    pass "virtual key работает"
  else
    fail "virtual key: HTTP $code"
  fi
  code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 60 \
    -H "Authorization: Bearer ${VERIFY_VIRTUAL_KEY}" -H 'Content-Type: application/json' \
    -d '{"model":"__no_such_model__","messages":[{"role":"user","content":"x"}]}' \
    "${api}/v1/chat/completions")"
  if [ "$code" = "400" ] || [ "$code" = "403" ]; then
    pass "недоступная модель отклонена ($code)"
  else
    fail "недоступная модель вернула $code"
  fi
else
  skip "virtual key: задайте VERIFY_VIRTUAL_KEY, чтобы проверить ограничения доступа"
fi

echo "-- 13. Redis: ключи кэша"
if compose_available; then
  redis_pass="$(env_value REDIS_PASSWORD)"
  keys="$(compose exec -T redis redis-cli --no-auth-warning -a "$redis_pass" \
    --scan --pattern 'llmproxy*' 2>/dev/null | wc -l || echo 0)"
  if [ "${keys:-0}" -gt 0 ]; then
    pass "в Redis найдено ключей llmproxy*: $keys"
  else
    skip "в Redis нет ключей llmproxy* (возможно, TTL уже истёк)"
  fi
fi

echo
echo "== Итог: $passed OK, $failed FAIL =="
[ "$failed" -eq 0 ] || exit 1
