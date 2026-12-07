# LLMProxy — Claude Gateway на LiteLLM

Личный шлюз для Claude-клиентов (Claude Code, Anthropic SDK, любой OpenAI-совместимый
клиент): один вход, несколько upstream-шлюзов, кэш ответов с TTL, веб-админка,
статистика расходов. Всё на LiteLLM Proxy + Postgres + Redis в Docker.

```
клиенты ──► http://127.0.0.1:4000 ──► LiteLLM ──► шлюз 1 (Anthropic/OpenAI-совместимый)
                 /v1/messages            │  └──► шлюз 2 (резерв / fallback)
                 /v1/chat/completions    ├──► Postgres: модели, ключи, статистика
                 /ui  (админка)          └──► Redis: кэш ответов
```

## Возможности

| Что | Как |
|---|---|
| Anthropic-вход `POST /v1/messages` (+ `count_tokens`, стриминг) | из коробки LiteLLM |
| OpenAI-вход `POST /v1/chat/completions` (+ стриминг) | из коробки LiteLLM |
| Список моделей `GET /v1/models` — только разрешённые ключу | virtual keys |
| Несколько upstream-шлюзов на одно имя модели | модели в Postgres + `router_settings.fallbacks` |
| Кэш ответов в Redis с настраиваемым TTL, обход кэша на запрос | `litellm/config.yaml` + параметр `cache` в теле |
| Веб-админка `/ui`: модели, ключи, пользователи, статистика, чат | LiteLLM Admin UI |
| Учёт расходов и бюджеты на ключ/команду | spend logs в Postgres |
| Docker Compose + скрипты для Ubuntu 24.04 | этот репозиторий |

## Требования

- Ubuntu 24.04 (или другой Linux с Docker), ~1 GB RAM и 3 GB диска на стек
- Docker Engine 24+; `docker compose` v2 — если нет, `scripts/install.sh` поставит
  (через apt или пользовательским плагином в `~/.docker/cli-plugins`, sudo не обязателен)
- `curl`, `openssl`, `python3`, `gzip` — есть в базовой системе

## Быстрый старт

```bash
cd /home/user/Desktop/Src/LLMProxy

./scripts/install.sh        # проверка/установка docker compose
./scripts/setup.sh          # мастер: порт, секреты → стек + тесты
```

`setup.sh` по шагам спрашивает порт, TTL кэша, тег образа, мастер-ключ, пароль `/ui`
и пароли Postgres/Redis, пишет всё в `.env`. Шлюзы (upstream) спрашиваются отдельным
вопросом и по умолчанию **пропускаются** — Enter, а настроить можно позже в
`/ui` → Models → Add Model или повторным запуском мастера. Если ответить `y` на
вопрос о шлюзах, мастер после записи `.env` сам зальёт модели, перезапустит роутер
(для `order`) и прогонит `verify.sh`. В конце печатается сводка с URL, логином и
**паролем админки открытым текстом** — сохраните его. Повторный запуск безопасен:
текущие значения предлагаются по умолчанию, секреты вводятся без эха. `--yes` —
без вопросов, шлюзы не меняются (для автоматизации).

По шагам вручную (то же самое, но без мастера):

```bash
./scripts/up.sh             # создаст .env со случайными секретами и поднимет стек

# заполните свои шлюзы в .env (GW1_BASE_URL, GW1_API_KEY, GW1_MODEL, ...), затем:
./scripts/seed_models.sh    # залить/обновить модели в Postgres
./scripts/verify.sh         # смоук-тесты всех входов, кэша и стриминга
```

`up.sh` печатает URL админки, логин/пароль и мастер-ключ. Админка: <http://127.0.0.1:4000/ui>
(как открыть её с другого компьютера — раздел «Веб-админка (дашборд)»).

Минимальный `.env` для одного шлюза:

```dotenv
LITELLM_MASTER_KEY=sk-...          # echo "sk-$(openssl rand -hex 32)"
LITELLM_SALT_KEY=sk-...            # генерируется один раз, потом НЕ меняется
POSTGRES_PASSWORD=...
REDIS_PASSWORD=...
CACHE_TTL=3600

GW1_NAME=claude-main               # имя модели, которое видят клиенты
GW1_MODEL=claude-sonnet-4-5        # имя модели у провайдера
GW1_PROTOCOL=anthropic             # anthropic | openai
GW1_BASE_URL=https://api.anthropic.com
GW1_API_KEY=sk-ant-...
```

> `GW<N>_PROTOCOL` — это протокол **апстрима**, а не клиента. Если ваш «Claude Gateway»
> говорит на Anthropic API — `anthropic`; если на OpenAI API — `openai`.
> Клиенты при этом могут пользоваться обоими входами прокси независимо от протокола апстрима.

## Первое развертывание на сервере

Полный путь от чистого Ubuntu 24.04 до работающего шлюза с автозапуском.
Если запускаете локально на своей машине — это шаги 3–6, путь можно оставить
текущий (`/home/user/Desktop/Src/LLMProxy`).

### 1. Подготовка сервера

```bash
ssh <user>@<server>
sudo apt-get update
sudo apt-get install -y docker.io docker-buildx rsync

sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"     # затем перелогиниться: newgrp docker или новый ssh
```

`docker compose` v2 отдельно ставить не нужно: `scripts/install.sh` поставит его
через apt или пользовательским плагином в `~/.docker/cli-plugins`.

### 2. Скопировать проект

С машины, где лежит репозиторий. `.env` и `backups/` не переносим — на сервере
должны быть свои секреты и своя история бэкапов:

```bash
rsync -av --exclude '.env' --exclude 'backups' --exclude 'legacy' \
  /home/user/Desktop/Src/LLMProxy/ <user>@<server>:/opt/llmproxy/
```

Без `rsync` на сервере: `tar -czf - --exclude=.env --exclude=backups . | ssh <user>@<server> 'mkdir -p /opt/llmproxy && tar -xzf - -C /opt/llmproxy'`.

### 3. Проверить Docker и поставить compose

```bash
cd /opt/llmproxy
./scripts/install.sh
docker info >/dev/null && echo 'docker ok'
```

### 4. Мастер настройки

```bash
./scripts/setup.sh
```

Что спросит (Enter — значение по умолчанию, секреты вводятся без эха):

- порт `4000` (наружу не публикуется, см. шаг 7);
- TTL кэша `3600` секунд;
- тег образа: `main-stable` (плавающий) или закреплённая версия;
- сгенерировать мастер-ключ, пароль `/ui`, пароли Postgres/Redis — ответ `y`/Enter;
- шлюзы (необязательно, ответ `y` на «Настроить шлюзы сейчас?»; Enter — пропустить
  и настроить позже в `/ui`): `GW1_NAME` (имя модели для клиентов), протокол
  (`anthropic`/`openai`), `GW1_BASE_URL` вашего Claude Gateway, `GW1_API_KEY`,
  имя модели у провайдера, приоритет `1`.

Мастер запишет `.env` (chmod 600), поднимет стек; если шлюзы настроены — зальёт
модели, перезапустит роутер (чтобы подхватился `order`) и прогонит смоук-тесты.
Ожидаемый финал — блок «Готово» с URL, логином и **паролем админки** и мастер-ключом,
все проверки OK (virtual key — `SKIP`, если не задан `VERIFY_VIRTUAL_KEY`). Первый
старт занимает 1–3 минуты: LiteLLM выполняет миграции БД.

Если реального шлюза под рукой нет — оставьте `BASE_URL`/`API_KEY` пустыми:
модели зальются позже повторным `./scripts/setup.sh` или `./scripts/seed_models.sh`.

### 5. Проверить, что поднялось

```bash
docker compose ps                # litellm/db/redis — все healthy
./scripts/models.sh              # модели из БД
./scripts/verify.sh              # входы, кэш, стриминг — 0 FAIL
curl -s http://127.0.0.1:4000/health/liveliness
```

Пока шлюзы не настроены, шаг 4 печатает `[SKIP]` (а не `[FAIL]`) и итог
`3 OK, 0 FAIL`: проверки LLM просто нечего запускать. `[FAIL]` появляется только
если в `.env` заполнена пара `GW<N>_BASE_URL` + `GW<N>_API_KEY`, а модели не залиты
(дефолтный `GW1_BASE_URL=https://api.anthropic.com` с пустым ключом настройкой не считается).

### 6. Открыть админку и выдать ключ

На своём компьютере: `ssh -L 4000:127.0.0.1:4000 <user>@<server>`, затем
<http://127.0.0.1:4000/ui> (логин/пароль печатает мастер; посмотреть снова —
`grep -E '^UI_' /opt/llmproxy/.env`).

Дальше `/ui` → **Virtual Keys → Create Key**: выберите разрешённые модели, задайте
бюджет и лимиты. Клиент использует выданный `sk-...`, а не мастер-ключ.

### 7. Доступ снаружи (по желанию)

По умолчанию порт слушает только `127.0.0.1`, для работы через SSH-туннель больше
ничего не нужно. Прямой доступ публикуйте **только через TLS**: мастер-ключ,
пароль `/ui` и ключи моделей идут в заголовках и теле запросов — по HTTP их видно
любому, кто стоит на пути.

Адрес публикации порта задаётся в `.env` (`LLMPROXY_BIND`), после правки —
`./scripts/up.sh`:

| `LLMPROXY_BIND` | Что получается |
| --- | --- |
| `127.0.0.1` (по умолчанию) | доступ только с самого сервера и через SSH-туннель |
| `0.0.0.0` | доступ из LAN и через проброс порта; `127.0.0.1` тоже работает, скрипты не ломаются |
| `200.0.0.100` | только конкретный интерфейс; `verify.sh`/`up.sh` перестанут видеть прокси на `127.0.0.1` |

```bash
grep -q '^LLMPROXY_BIND=' .env || echo 'LLMPROXY_BIND=0.0.0.0' >> .env
./scripts/up.sh                 # печатает «Доступ по сети: http://<LAN-IP>:4000»
```

Дальше — два варианта: (A) TLS-прокси на сервере, на роутере пробрасывается только
443 (рекомендуется), (B) проброс 4000 напрямую в доверенной сети.

### Подпуть за Apache: https://example.ru/llm/

Если порт 4000 проксируется Apache в подпуть `/llm`, в `.env` задайте
`SERVER_ROOT_PATH=/llm` и перезапустите (`./scripts/up.sh`): иначе `/ui` отдаёт
страницы со ссылками от корня и не открывается. Префикс прокси **не отрезает**
(иначе `/llm/ui` даст 404). В `<VirtualHost *:443>` с готовым сертификатом:

```apache
RedirectMatch ^/llm$ /llm/
ProxyPreserveHost On
ProxyTimeout 600
ProxyPass        /llm/ http://127.0.0.1:4000/llm/ retry=0 flushpackets=on
ProxyPassReverse /llm/ http://127.0.0.1:4000/llm/
RequestHeader set X-Forwarded-Proto "https"
```

Затем `sudo apache2ctl configtest && sudo systemctl reload apache2`; при этом
`LLMPROXY_BIND=127.0.0.1`. Клиентам: base URL `https://example.ru/llm`, админка —
`https://example.ru/llm/ui`. Модули `proxy`, `proxy_http`, `headers`, `ssl` включены
командой `a2enmod`.

Файрвол на самом сервере (Ubuntu):

```bash
sudo ufw default deny incoming
sudo ufw allow OpenSSH
sudo ufw allow 443/tcp          # для варианта B — 4000/tcp
sudo ufw enable
```

#### Вариант A (рекомендуется): Caddy на сервере, на роутере — 443

`LLMPROXY_BIND` остаётся `127.0.0.1`, наружу смотрит только Caddy:

```bash
sudo apt-get install -y caddy
```

`/etc/caddy/Caddyfile` (домен должен указывать на внешний IP роутера; без домена —
`tls internal` и доверие внутреннему CA на клиентах):

```
llm.example.com {
    reverse_proxy 127.0.0.1:4000
}
```

```bash
sudo systemctl reload caddy
sudo ufw allow 443/tcp
```

#### Вариант B: проброс 4000 напрямую

В `.env`: `LLMPROXY_BIND=0.0.0.0`, затем `./scripts/up.sh` и `sudo ufw allow 4000/tcp`.
Порт открыт в интернет без шифрования — только для доверенной сети или на время отладки.

#### MikroTik (RouterOS) — собственно проброс на 200.0.0.100

Перед изменениями включите Safe Mode (`Ctrl+X` в терминале WinBox) — если сессия
оборвётся, RouterOS откатит правки. `ether1` ниже — ваш WAN-интерфейс, `200.0.0.0/24` —
LAN-подсеть роутера, `dhcp1` — имя DHCP-сервера: сверьтесь с
`/interface list member print`, `/ip address print`, `/ip dhcp-server print`.

```rsc
# 1) адрес сервера не должен меняться после перезагрузки
/ip dhcp-server lease add address=200.0.0.100 mac-address=AA:BB:CC:DD:EE:FF server=dhcp1 comment="llmproxy"

# 2) проброс: WAN tcp/443 -> 200.0.0.100:443   (для варианта B: 443 -> 4000)
/ip firewall nat add chain=dstnat action=dst-nat protocol=tcp dst-port=443 in-interface=ether1 to-addresses=200.0.0.100 to-ports=443 comment="LLMProxy TLS"

# 3) hairpin NAT: чтобы из LAN внешний адрес тоже открывался
/ip firewall nat add chain=srcnat action=masquerade protocol=tcp src-address=200.0.0.0/24 dst-address=200.0.0.100 dst-port=443 comment="LLMProxy hairpin"

# 4) разрешить forward к сервису (правило ставим до финального drop)
/ip firewall filter add chain=forward action=accept protocol=tcp dst-address=200.0.0.100 dst-port=443 connection-nat-state=dstnat in-interface=ether1 comment="LLMProxy allow" place-before=[find where chain=forward action=drop]
```

Ограничить источники (рекомендуется — прокси не должен быть открыт «всему интернету»):

```rsc
/ip firewall address-list add list=llmproxy-allow address=203.0.113.10 comment="офис"
/ip firewall address-list add list=llmproxy-allow address=198.51.100.0/24 comment="партнёры"
/ip firewall nat set [find comment="LLMProxy TLS"] src-address-list=llmproxy-allow
```

Проверка:

```rsc
/ip firewall nat print stats          # у правил должны расти счётчики пакетов
/tool torch interface=ether1 port=443 # видно, доходят ли пакеты до роутера
```

Снаружи: `curl -sS https://llm.example.com/health/liveliness` (вариант A) или
`curl -sS http://<внешний-IP>:4000/health/liveliness` (вариант B). Если пакеты до
роутера не доходят, а `/ip address print` показывает WAN-адрес из `100.64.0.0/10`
или приватный — провайдер держит вас за CGNAT, входящий проброс невозможен: нужен
публичный IP или VPN.

#### Альтернатива: WireGuard вместо проброса

Ничего не публикуем наружу, кроме одного UDP-порта; админка и API доступны только
из туннеля (`200.0.0.100` — как обычно, только с VPN-клиентов):

```rsc
/interface wireguard add name=wg-llm listen-port=51820 private-key="<private-key>"
/ip address add address=10.10.10.1/24 interface=wg-llm
/interface wireguard peers add interface=wg-llm public-key="<public-key-клиента>" allowed-address=10.10.10.2/32
/ip firewall filter add chain=input action=accept protocol=udp dst-port=51820 comment="WireGuard" place-before=[find where chain=input action=drop]
```

Для клиента: `AllowedIPs = 10.10.10.0/24, 200.0.0.0/24`, `Endpoint = <внешний-IP>:51820`.

### 8. Автозапуск после перезагрузки

```bash
./scripts/install_service.sh                 # спросит sudo-пароль
systemctl status llmproxy.service --no-pager
```

Скрипт сам подставляет в `deploy/llmproxy.service` текущего пользователя, каталог
проекта и путь к `docker`, кладёт юнит в `/etc/systemd/system`, включает автозапуск,
запускает сервис и ждёт готовности прокси. Без прав root: `--user` (юнит в
`~/.config/systemd/user`, автозапуск — только после входа, см. подсказку про
`loginctl enable-linger`). Юнит выполняет `docker compose up -d` без `-v`, поэтому
данные в томах переживают перезапуск.

Удалить сервис (контейнеры остановятся, тома сохранятся):
`./scripts/install_service.sh --uninstall`.

### 9. Бэкапы и сохранность секретов

```bash
./scripts/backup.sh          # дамп Postgres + .env → ./backups
```

Cron на сервере (`crontab -e`):

```cron
15 3 * * * cd /opt/llmproxy && ./scripts/backup.sh >> backups/backup.log 2>&1
```

Скопируйте `.env` в менеджер секретов: без `LITELLM_SALT_KEY` из него `api_key`
моделей из дампа не расшифруются. `.env` и `backups/` в git не попадают.

### 10. Что дальше

- обновление: `./scripts/update.sh` (бэкап → pull → автооткат при сбое);
- автозапуск после перезагрузки: `./scripts/install_service.sh` (шаг 8);
- резервный шлюз: `./scripts/setup.sh` → шлюз №2 с `order=2`;
- после создания своего admin-пользователя отключите bootstrap-логин
  (`disable_env_credential_login`) — раздел «Virtual keys и безопасность».

Перенос уже работающего инстанса: скопируйте `.env` **и** дамп, выполните
`./scripts/restore.sh backups/litellm-db-...sql.gz --yes`, затем `./scripts/up.sh`.
`LITELLM_SALT_KEY` должен совпадать с исходным, иначе ключи моделей не расшифруются.

## Веб-админка (дашборд)

```bash
./scripts/setup.sh      # или ./scripts/up.sh — в конце печатает логин/пароль и URL
grep -E '^UI_' .env     # если забыли: UI_USERNAME / UI_PASSWORD
```

Адрес: <http://127.0.0.1:4000/ui> (порт — `LLMPROXY_PORT`). Прокси слушает только
`127.0.0.1`, поэтому на сервере без графики доступ такой:

```bash
# на своём компьютере: туннель до сервера, оставить окно открытым
ssh -L 4000:127.0.0.1:4000 <user>@<server>

# затем в браузере на своём компьютере:
# http://127.0.0.1:4000/ui
```

Что внутри:

| Раздел | Для чего |
|---|---|
| Models | добавить/включить/выключить шлюз, поменять `api_base`/`api_key`, цены, кнопка Test Connection |
| Virtual Keys | создать ключ клиенту: разрешённые модели, бюджет, лимиты, TTL |
| Usage / Logs | расходы по ключам и моделям, последние запросы и ошибки |
| Test Key / Chat | быстрый чат через выбранную модель без клиента |

Пароль и ключи можно пересоздать мастером (`./scripts/setup.sh`: «Сгенерировать новый
мастер-ключ?» / «Сгенерировать новый пароль /ui?»). Мастер-ключ и пароль админки
хранятся в `.env` в открытом виде — файл `chmod 600`, в git не попадает.

## Подключение клиентов

Все клиенты используют **virtual key** (создаётся в `/ui` → Virtual Keys), а не мастер-ключ.
Мастер-ключ нужен только для админки и management API.

### Claude Code

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:4000
export ANTHROPIC_AUTH_TOKEN=sk-virtual-key        # Claude Code шлёт его как x-api-key
export ANTHROPIC_MODEL=claude-main                # имя модели из /v1/models
# при желании: export ANTHROPIC_SMALL_FAST_MODEL=claude-main
claude
```

### Anthropic Python SDK

```python
from anthropic import Anthropic

client = Anthropic(base_url="http://127.0.0.1:4000", api_key="sk-virtual-key")
msg = client.messages.create(
    model="claude-main", max_tokens=256,
    messages=[{"role": "user", "content": "Привет"}],
)
print(msg.content[0].text)
```

### OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:4000/v1", api_key="sk-virtual-key")
print(client.chat.completions.create(
    model="claude-main",
    messages=[{"role": "user", "content": "Привет"}],
).choices[0].message.content)
```

### curl

```bash
# Anthropic-вход
curl -sS http://127.0.0.1:4000/v1/messages \
  -H "x-api-key: $VIRTUAL_KEY" -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-main","max_tokens":64,"messages":[{"role":"user","content":"ping"}]}'

# OpenAI-вход
curl -sS http://127.0.0.1:4000/v1/chat/completions \
  -H "Authorization: Bearer $VIRTUAL_KEY" -H "Content-Type: application/json" \
  -d '{"model":"claude-main","messages":[{"role":"user","content":"ping"}]}'
```

## Модели и переключение между шлюзами

**Источник истины — Postgres.** Модели добавляются/редактируются в `/ui` → *Models + Endpoints*
или скриптом `scripts/seed_models.sh`; `model_list` в `config.yaml` намеренно пуст.
Посмотреть текущее состояние из терминала: `./scripts/models.sh`.

Что где:

| Задача | Где | Вступает в силу |
|---|---|---|
| Добавить шлюз | UI → Models + Endpoints → Add Model (или `GW<N>_*` + `seed_models.sh`) | сразу |
| Сменить `api_base`/`api_key` (переключить шлюз) | UI → модель → Edit Settings | сразу, для новых запросов |
| Проверить шлюз | UI → модель → Test Connection | — |
| Удалить шлюз | UI → модель → Delete Model | сразу |
| Цена модели для статистики | UI → Edit Settings → input/output cost per 1M tokens, либо `GW<N>_*_COST_PER_1M` | сразу |
| Приоритет «основной/резерв» | `GW<N>_ORDER` (1 — основной, 2 — резерв) | после `docker compose restart litellm` |
| Автоматический failover на другое имя модели | `litellm/config.yaml` → `router_settings.fallbacks` | после `docker compose restart litellm` |
| Какие модели видит клиент | UI → Virtual Keys → models | сразу |
| Модель недоступна клиентам, но нужна админу | оставить модель в БД, не выдавать её в ключе | — |

### Failover на одном имени модели (`order`)

Чтобы клиенты не меняли имя модели при переключении, заведите оба шлюза под одним
`model_name` (например `claude-main`) — в UI *Add Model* с тем же именем, либо
`GW1_*`/`GW2_*` с одинаковым `GW<N>_NAME` и разными `GW<N>_ORDER`.

Поведение проверено на живом стеке (мёртвый апстрим + рабочая заглушка):

| Ситуация | Что происходит |
|---|---|
| Оба деплоймента живы | трафик идёт только в группу с **меньшим** `order`; внутри группы — случайно (`simple-shuffle`) |
| Деплоймент основного `order` упал | запрос ретраится (`num_retries: 2`) и уходит в следующий `order` — клиент получает 200, если резерв жив |
| Основной падает повторно | после `allowed_fails: 3` деплоймент уходит в кулдаун на `cooldown_time: 30` с (ключ `deployment:<id>:cooldown` в Redis) — на это время трафик идёт сразу в резерв, без задержки на неудачную попытку |
| Резерв тоже недоступен | клиент получает 500 с текстом ошибки апстрима |
| Оба деплоймента с **одинаковым** `order` | это не приоритет, а балансировка: запросы делятся случайно, и ретрай может снова попасть в упавший деплоймент → часть запросов вернёт 500 |

Изменение `order` у уже существующей модели (`seed_models.sh`/UI) применяется только
после `docker compose restart litellm`; `api_base`/`api_key` начинают использоваться сразу.

### Failover на другое имя модели (`fallbacks`)

Если резерв заведён отдельным именем (`claude-backup`), опишите связь явно:

```yaml
router_settings:
  num_retries: 2
  allowed_fails: 3
  cooldown_time: 30
  fallbacks: [{"claude-main": ["claude-backup"]}]
```

и перезапустите прокси. При недоступности `claude-main` LiteLLM выполнит запрос к
`claude-backup` (клиент продолжает слать `model: claude-main`).

## Кэш ответов и TTL

Включён в `litellm/config.yaml` (`litellm_settings.cache`) поверх Redis. Работает для
`/v1/messages`, `/v1/chat/completions`, `/v1/completions`, `/v1/responses`, `/embeddings`.

| Что | Как |
|---|---|
| TTL по умолчанию | `CACHE_TTL` в `.env` (секунды) → нужен `docker compose restart litellm` |
| Пространство ключей | `namespace: llmproxy` (префикс ключей в Redis) |
| Обход кэша на один запрос | в теле: `"cache": {"no-cache": true}` |
| Не отдавать из кэша, но кэшировать | `"cache": {"no-store": true}` |
| Свой TTL на запрос | `"cache": {"ttl": 60}` |
| Отдельный namespace на запрос | `"cache": {"namespace": "team-a"}` |
| Проверить, что кэш жив | `POST /cache/ping` с мастер-ключом |
| Удалить запись | `POST /cache/delete` с `{"keys": ["<x-litellm-cache-key>"]}` |
| Понять, что ответ из кэша | заголовок `x-litellm-cache-key`, `cache_hit` в Usage-логах |

Очистить весь кэш: `docker compose exec redis redis-cli -a "$REDIS_PASSWORD" --scan --pattern 'llmproxy*' | xargs -r docker compose exec -T redis redis-cli -a "$REDIS_PASSWORD" del`
(или просто `docker compose restart redis` для непостоянного сброса).

Важные ограничения кэша:

- **Точное совпадение**: ключ — хэш всего тела запроса. Любое изменение диалога = промах,
  поэтому на агентном трафике (Claude Code) попаданий почти не будет. Реальная польза —
  повторяющиеся одинаковые запросы, тесты, ретраи.
- **TTL только глобальный** (в `.env`) или на конкретный запрос. Настроек «свой TTL для
  модели» в LiteLLM нет.
- **Клиенты Claude Code и Anthropic SDK не умеют** передавать объект `cache` — для них
  всегда действует `CACHE_TTL`.
- Кэш хранит ответ целиком; на стриминговых запросах LiteLLM отдаёт сохранённый ответ
  из кэша (смоук-тест `verify.sh` это проверяет).

## Статистика, расходы и бюджеты

- UI → *Usage* / *Spend Logs*: запросы по моделям и ключам, токены, стоимость, `cache_hit`.
- API: `GET /spend/logs`, `GET /global/spend/report`, `GET /key/info` (с мастер-ключом).
- Стоимость считается по прайсу LiteLLM. Если модель/шлюз там неизвестен или у вас
  особые цены — задайте `input_cost_per_token` / `output_cost_per_token` в модели
  (UI → Edit Settings → cost per 1M tokens, или `GW<N>_INPUT_COST_PER_1M`/`GW<N>_OUTPUT_COST_PER_1M`).
  Без цен статистика покажет токены и запросы, но нулевую стоимость.

Бюджеты (уже реализованы в LiteLLM, включаются по желанию):

```bash
# лимит $5 на ключ с автопродлением раз в сутки
curl -sS http://127.0.0.1:4000/key/generate \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H 'Content-Type: application/json' \
  -d '{"models":["claude-main"],"max_budget":5,"budget_duration":"1d"}'
```

В UI то же самое: *Virtual Keys → Create Key → Max Budget / Budget Duration / RPM / TPM*.
Глобальный лимит прокси — `litellm_settings.max_budget` в `config.yaml` (опционально).

## Virtual keys и безопасность

1. Первый вход в `/ui`: логин `UI_USERNAME` / пароль `UI_PASSWORD` из `.env`.
2. Создайте **своего** пользователя с ролью admin (*Internal Users → Invite User*) и
   сгенерируйте для него ключ — дальше входите под ним.
3. После этого отключите bootstrap-логин из окружения: добавьте в `litellm/config.yaml`

   ```yaml
   general_settings:
     disable_env_credential_login: true
   ```

   и выполните `docker compose restart litellm`.
4. Клиентам выдавайте только **virtual keys** с ограниченным списком `models`.
   Мастер-ключ не покидает админку/скрипты.
5. Прокси слушает `127.0.0.1` (`LLMPROXY_BIND`, порт `LLMPROXY_PORT`). Для внешнего
   доступа — reverse proxy с TLS (Caddy/nginx) и проброс на роутере только 443;
   не публикуйте 4000 в интернет (см. шаг 7 «Доступ снаружи»).
6. `.env` — `chmod 600`, не в git. `LITELLM_SALT_KEY` — часть бэкапа: без него
   `api_key` моделей в Postgres не расшифруются.
7. Ключи провайдеров можно хранить не в `.env`, а вводить в UI — они шифруются
   `LITELLM_SALT_KEY` и лежат в БД.
8. `POST /model/info` доступен с любым валидным ключом: он возвращает только модели,
   разрешённые этому ключу. `api_key` в ответе зашифрован, но `api_base` и остальные
   параметры видны — не храните в URL секретов и не публикуйте прокси в интернет без TLS.
9. `GET /v1/models` отдаёт клиенту только разрешённые ему модели, а запрос к чужой
   модели возвращает 403 `key_model_access_denied` (проверяется `verify.sh`).

## Бэкап, восстановление, обновление

```bash
./scripts/backup.sh                                  # дамп Postgres + .env → ./backups
./scripts/restore.sh backups/litellm-db-...sql.gz --yes
```

Ежедневный бэкап по cron:

```cron
15 3 * * * cd /home/user/Desktop/Src/LLMProxy && ./scripts/backup.sh >> backups/backup.log 2>&1
```

Обновление LiteLLM одной командой:

```bash
./scripts/update.sh                        # бэкап → pull текущего тега → up → verify
./scripts/update.sh --tag v1.80.0-stable   # перейти на конкретную версию
./scripts/update.sh --skip-verify          # без смоук-тестов
./scripts/update.sh --no-backup            # без бэкапа (не рекомендуется)
```

Что делает `update.sh`: дамп Postgres + `.env` (`backup.sh`), скачивание образа,
запись нового `LITELLM_IMAGE_TAG` в `.env`, пересоздание контейнеров, ожидание
`/health/liveliness` до 300 с, затем `verify.sh`. Если после смены тега прокси не
поднялся — скрипт сам возвращает прежний тег и перезапускает стек; `.env` при
неудачном скачивании образа не меняется. Провал `verify.sh` версию не откатывает
(обновление уже применено) — печатается готовая команда возврата.

Версия закрепляется в `.env` (`LITELLM_IMAGE_TAG`). `main-stable` — плавающий тег:
обновление по нему = «последний стабильный билд». Для воспроизводимых установок
укажите конкретный тег, например `v1.80.0-stable`.

Миграции БД LiteLLM выполняет сам при старте контейнера. Откат: `./scripts/update.sh
--tag <старый тег>`; если БД несовместима со старой версией — `./scripts/restore.sh
backups/litellm-db-...sql.gz --yes`.

## Автозапуск (systemd)

```bash
./scripts/install_service.sh              # системный юнит + запуск (нужен sudo)
./scripts/install_service.sh --user       # юнит в ~/.config/systemd/user, без sudo
./scripts/install_service.sh --no-start   # установить и включить, но не запускать
./scripts/install_service.sh --dry-run    # показать юнит и команды, ничего не менять
./scripts/install_service.sh --uninstall  # остановить и удалить юнит (--user для user-режима)
```

Скрипт собирает юнит из `deploy/llmproxy.service`, подставляя текущего пользователя
(под `sudo` — пользователя, который вызвал sudo), каталог проекта и реальный путь к
`docker`. Поэтому сервис работает и из `/opt/llmproxy`, и из домашнего каталога — без
ручной правки `User`/`WorkingDirectory`. После установки: `daemon-reload`, `enable`,
`restart` и ожидание `/health/liveliness` (обычно 10–20 с, потому что `ExecStartPre`
сначала останавливает старые контейнеры).

В user-режиме юнит отличается: нет `User=`/`Group=` (user-менеджер их не принимает —
ошибка `216/GROUP`), `WantedBy=default.target`, без `Requires=docker.service`.
Автозапуск без входа пользователя требует linger:

```bash
sudo loginctl enable-linger "$(id -un)"
```

Диагностика и управление:

```bash
systemctl status llmproxy                 # для --user: systemctl --user status llmproxy
journalctl -u llmproxy -n 50 -f           # для --user: journalctl --user -u llmproxy -n 50 -f
sudo systemctl stop llmproxy              # останавливает контейнеры (ExecStop = compose down)
sudo systemctl start llmproxy             # снова поднимает стек
```

Пользователь, от имени которого работает сервис, должен быть в группе `docker`
(`sudo usermod -aG docker <user>`) — скрипт предупреждает, если группы нет.
`docker compose down -v` юнит не выполняет, поэтому данные в томах переживают
перезапуски и переустановку сервиса.

## Проверка без реальных трат (заглушка апстрима)

```bash
python3 tests/mock_upstream.py --port 8099          # Anthropic + OpenAI, со стримингом

GW1_NAME=claude-main GW1_MODEL=claude-sonnet-4-5 GW1_PROTOCOL=anthropic \
  GW1_BASE_URL=http://host.docker.internal:8099 GW1_API_KEY=mock-key \
  GW1_INPUT_COST_PER_1M=3 GW1_OUTPUT_COST_PER_1M=15 ./scripts/seed_models.sh

./scripts/verify.sh
```

Переменные, заданные в командной строке, имеют приоритет над `.env` — поэтому заглушку
можно подключить разово, не трогая реальные `GW1_*`. Чтобы вернуться на реальный шлюз,
запустите `./scripts/seed_models.sh` без переопределений.

Контейнер видит хост как `host.docker.internal` (проброшено в compose через
`extra_hosts`). Так можно прогнать весь смоук-тест: оба входа, кэш, стриминг, статистику —
не тратя денег, и только потом переключить `GW1_BASE_URL` на реальный шлюз.

## Ограничения (осознанные)

| Ограничение | Причина / обход |
|---|---|
| Кэш exact-match, на агентном трафике почти не срабатывает | так работает LiteLLM; для агентов кэш бесполезен по определению |
| Нет per-model TTL | только глобальный `CACHE_TTL` и per-request `cache.ttl` |
| TTL меняется не из UI | правка `.env`/`config.yaml` + `docker compose restart litellm` (несколько секунд) |
| Админка на английском | стандартный LiteLLM UI |
| «Кнопки Active gateway» нет | переключение = Edit Settings модели (api_base/api_key) или приоритеты/fallback |
| Модели только в БД | после `docker compose down -v` нужен `seed_models.sh`/восстановление дампа |
| Изменение `order` требует рестарта | роутер читает приоритеты деплойментов при старте: `docker compose restart litellm` |
| Нет реального биллинга/платежей | в LiteLLM есть только учёт расходов и бюджеты |

## Диагностика

| Симптом | Что делать |
|---|---|
| `up.sh`: «стек не поднялся» | `docker compose ps`, `docker compose logs --tail 100 litellm` |
| `install_service.sh --user`: `permission denied ... /var/run/docker.sock`, хотя `docker compose` из shell работает | менеджер `systemd --user` держит группы, которые были при его старте (до `usermod -aG docker`). Перезапустите менеджер: `sudo systemctl restart user@$(id -u).service` (сессия оборвётся, контейнеры не затрагиваются), войдите заново и повторите установку. Альтернативы: `sudo loginctl terminate-user $USER` + вход или reboot. Скрипт проверяет это сам и не ставит заведомо нерабочий юнит |
| `curl localhost:4000` отвечает, `curl <LAN-IP>:4000` — нет | контейнер опубликован только на loopback: в `.env` `LLMPROXY_BIND=127.0.0.1` (дефолт). Поставьте `LLMPROXY_BIND=0.0.0.0` и выполните `./scripts/up.sh`; проверка — `ss -ltn \| grep 4000` должен показать `0.0.0.0:4000`, а `docker compose ps` — `0.0.0.0:4000->4000/tcp`. Это же нужно для проброса порта на роутере |
| `/v1/models` пуст | если в `verify.sh` это `[FAIL]` — пара `GW<N>_BASE_URL`+`GW<N>_API_KEY` заполнена, а модели не залиты: `./scripts/seed_models.sh` или UI → Add Model. Если `[SKIP]` — шлюзы ещё не настраивались, это не ошибка |
| 401 на запросы | используете мастер-ключ вместо virtual key или наоборот; для `/v1/messages` ключ передаётся как `x-api-key` или `Authorization: Bearer` |
| 400 «model not found» | имя модели в запросе не совпадает с `/v1/models`; ключ не имеет доступа к модели |
| Кэш не срабатывает | проверьте `POST /cache/ping`; убедитесь, что тела запросов идентичны; `cache: {"no-cache": true}` отключает кэш |
| Failover не срабатывает | у деплойментов одинаковый `order` (это балансировка, а не резерв) или `order` меняли без `docker compose restart litellm`; посмотрите ключи `deployment:*` в Redis (`docker compose exec redis redis-cli -a "$REDIS_PASSWORD" --scan --pattern 'deployment:*'`) |
| Модели «пропали» после перезапуска | потерян том `pgdata` (например `docker compose down -v`) — восстановите из `./scripts/backup.sh` |
| Ошибка расшифровки api_key в UI/логах | изменился `LITELLM_SALT_KEY` — верните прежнее значение из бэкапа `.env` |
| Порт занят | поменяйте `LLMPROXY_PORT` в `.env` и `./scripts/up.sh` |
| Проброс с роутера не работает | контейнер слушает только loopback: поставьте `LLMPROXY_BIND=0.0.0.0` в `.env` и `./scripts/up.sh`; проверьте `ss -ltnp \| grep 4000` на сервере, `sudo ufw status`, что WAN-адрес роутера публичный (не CGNAT) и что фильтр forward пропускает порт |
| Скрипт/мастер «не видит» значения из `.env` | переменные (`GW1_*`, `LITELLM_*`, `UI_*`) уже экспортированы в текущей сессии и важнее файла: `env \| grep GW1_`, затем `unset` их или откройте новый терминал |
| `update.sh`: «не удалось скачать образ» | тег указан неверно или нет сети; `.env` не меняется, стек остаётся на прежней версии |

## Структура репозитория

```
docker-compose.yml        стек: litellm + postgres + redis
litellm/config.yaml       кэш, роутер/fallback, general_settings
.env.example              шаблон окружения (копируется в .env)
scripts/install.sh        docker compose: apt или пользовательский плагин
scripts/setup.sh          интерактивный мастер: .env, секреты, шлюзы, запуск, тесты
scripts/up.sh             генерация .env + запуск + ожидание готовности
scripts/update.sh         обновление одной командой: бэкап, тег, автооткат, verify
scripts/install_service.sh установка/удаление systemd-юнита (system или --user)
scripts/seed_models.sh    идемпотентная заливка GW1..GW9 в Postgres
scripts/models.sh         список моделей из БД в терминале
scripts/verify.sh         13 смоук-проверок (входы, кэш, стриминг, Redis); без моделей — SKIP
scripts/backup.sh         дамп Postgres + .env, ротация
scripts/restore.sh        восстановление из дампа
scripts/lib.sh            общие функции скриптов
deploy/llmproxy.service   systemd-юнит (автозапуск)
tests/mock_upstream.py    локальная заглушка LLM для тестов
legacy/                   прежняя кастомная реализация (не используется)
```

`legacy/` — ранняя версия прокси на FastAPI (собственный роутинг, SQLite-реестр провайдеров,
свой кэш). Оставлена только для истории: работающий шлюз — это LiteLLM из
`docker-compose.yml`. Код из `legacy/` не подключается и не поддерживается.
