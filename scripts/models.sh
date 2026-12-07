#!/usr/bin/env bash
# Показывает модели, которые сейчас отдаёт шлюз (из Postgres).
# Удобно для проверки после seed/правок в UI.
#
#   ./scripts/models.sh
set -euo pipefail

source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
load_env

require_cmd curl
require_cmd python3

curl -fsS --max-time 30 -H "Authorization: Bearer ${LITELLM_MASTER_KEY}" \
  "$(api_url)/model/info" | python3 -c '
import json, sys

data = json.load(sys.stdin).get("data", [])
if not data:
    print("Моделей нет. Добавьте их в /ui или запустите ./scripts/seed_models.sh")
    raise SystemExit(0)

rows = []
for item in data:
    params = item.get("litellm_params") or {}
    info = item.get("model_info") or {}
    rows.append((
        str(item.get("model_name") or ""),
        str(params.get("model") or ""),
        str(params.get("api_base") or ""),
        str(params.get("order") if params.get("order") is not None else ""),
        str(info.get("id") or "")[:8],
    ))

headers = ("MODEL_NAME", "LITELLM_MODEL", "API_BASE", "ORDER", "ID")
widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(5)]

def line(values):
    return "  ".join(v.ljust(widths[i]) for i, v in enumerate(values))

print(line(headers))
print(line(["-" * w for w in widths]))
for r in rows:
    print(line(r))
print(f"\nВсего моделей: {len(rows)}")
'
