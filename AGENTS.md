# AGENTS.md — правила работы над LLMProxy

## Что это за проект

Личный LLM-шлюз («Claude Gateway») для Claude/OpenAI-совместимых клиентов.
Движок — **LiteLLM Proxy** (готовый образ), хранилище — **Postgres**, кэш — **Redis**,
оркестрация — **Docker Compose**. Всё разворачивается скриптами на Ubuntu 24.04.

## Жёсткие ограничения

1. **Не писать собственный прокси/шлюз.** Никакого FastAPI «своего LiteLLM».
   Вся логика маршрутизации, кэша, ключей, статистики — средствами LiteLLM.
   Каталог `legacy/` — архив прежней кастомной реализации; его нельзя подключать,
   импортировать, дорабатывать или «оживлять».
2. **Модели и шлюзы живут в Postgres** (`STORE_MODEL_IN_DB=True`) и управляются из `/ui`.
   `model_list` в `litellm/config.yaml` остаётся пустым. Не переносить модели в YAML.
3. **Секреты только в `.env`** (git-ignored, `chmod 600`) или в UI. Никогда не хардкодить
   ключи в `config.yaml`, скриптах, README, тестах, коммитах.
4. `LITELLM_SALT_KEY` неизменен после первого запуска — иначе `api_key` в БД не
   расшифруются. Не «перегенерировать» его в скриптах.
5. Прокси публикуется только на `127.0.0.1`. Не менять на `0.0.0.0` без TLS-прокси.

## Структура

```
docker-compose.yml      стек (litellm/db/redis), healthchecks, тома
litellm/config.yaml     cache, router_settings, general_settings
.env.example            шаблон окружения (GW1_..GW9_ — описаны там же)
scripts/lib.sh          общие функции (load_env, compose, wait_for_proxy)
scripts/install.sh      установка docker compose (apt или user-plugin)
scripts/setup.sh        интерактивный мастер: секреты, запуск, verify (шлюзы — по желанию)
scripts/up.sh           генерация .env + запуск + ожидание готовности
scripts/update.sh       обновление одной командой (бэкап, тег, автооткат)
scripts/install_service.sh systemd-юнит: установка/удаление, system или --user
scripts/seed_models.sh  upsert моделей из GW<N>_* через /model/new|/model/update
scripts/models.sh       печать моделей из /model/info
scripts/verify.sh       смоук-тесты (13 проверок)
scripts/backup.sh       pg_dump + .env, ротация
scripts/restore.sh      восстановление дампа (требует --yes)
deploy/llmproxy.service systemd unit
tests/mock_upstream.py  заглушка апстрима (Anthropic + OpenAI, стриминг)
legacy/                 архив, не трогать
```

## Конвенции

- Bash: `#!/usr/bin/env bash`, `set -euo pipefail`, общие функции — в `scripts/lib.sh`,
  запуск из любой директории (`ROOT` вычисляется от `BASH_SOURCE`).
- Сообщения для пользователя — на русском, комментарии в коде — на русском.
- Внешние зависимости — только то, что есть в Ubuntu по умолчанию: `curl`, `openssl`,
  `python3` (stdlib), `jq`, `gzip`, `docker`. Никаких `pip install` в скриптах.
- Python-код (`tests/mock_upstream.py`) — только стандартная библиотека.
- JSON собирать/разбирать через `python3` (stdlib), не через хрупкий `sed`.
- Все скрипты идемпотентны: повторный запуск не должен ломать состояние.
- `load_env` не перетирает переменные, уже заданные в окружении — на этом построены
  разовые переопределения (`GW1_BASE_URL=http://... ./scripts/seed_models.sh`).
  Обратная сторона: переменные `GW<N>_*`, `LITELLM_*`, `UI_*`, экспортированные в текущей
  сессии, важнее `.env`. Если поведение «не как в .env» — проверьте `env | grep GW1_`.
- В интерактивных скриптах дочерние процессы не должны читать stdin:
  `docker compose exec` вызывать с `</dev/null`, иначе он съедает ответы пользователя
  (проверено на `setup.sh` → `model_count`).
- Скрипты, меняющие `.env`, пишут значение только после успешной проверки: `update.sh`
  сначала качает образ, и потом меняет `LITELLM_IMAGE_TAG` — неудачный pull не оставляет
  битый тег.
- `setup.sh` не должен заставлять настраивать шлюзы: шаг 3 — один вопрос `y/N`, по
  умолчанию пропуск (значения `GW*` в `.env` остаются как есть), `--yes` шлюзы не
  трогает вообще. Если шлюзы пропущены, но модели уже есть в БД — мастер только
  прогоняет `verify.sh`.
- Пароль `/ui` в `setup.sh` печатается открытым текстом (сводка и строка «Пароль /ui
  сгенерирован: …») — это требование владельца: мастер запускается на доверенном
  терминале, иначе пароль приходится искать в `.env`. Мастер-ключ в сводке тоже
  открыт, при генерации — маскируется.
- `config.yaml` — минимальный; новые настройки добавлять с комментарием, зачем нужны.
- Кэш: `ttl` берётся из `os.environ/CACHE_TTL`; namespace `llmproxy`.
- `install_service.sh` не хранит собственных копий юнита: единственный источник —
  `deploy/llmproxy.service`, скрипт подставляет `User`/`Group`/`WorkingDirectory`/путь
  к `docker` через `sed`. Логин брать через `id -un` и `SUDO_USER` (переменная `$USER`
  в окружении бывает «протухшей»), иначе в юнит попадёт чужое имя.
- В user-режиме (`--user`) из юнита обязательно убирать `User=`/`Group=` (иначе
  `status=216/GROUP`), `Requires=docker.service` и `WantedBy=multi-user.target` —
  менять на `WantedBy=default.target`; автозапуск без входа требует `enable-linger`.
- Адрес публикации порта — `LLMPROXY_BIND` (по умолчанию `127.0.0.1`). `lib.sh`
  проверяет прокси на `127.0.0.1`, поэтому для LAN/проброса использовать `0.0.0.0`,
  а не конкретный LAN-IP (иначе `verify.sh` и `wait_for_proxy` не видят стек).
- `install_service.sh --user` проверяет группы **менеджера** `systemd --user`
  (`/proc/<pid>/status` → `Groups`), а не только shell: после `usermod -aG docker`
  менеджер держит старый набор групп, и юнит падает с `permission denied ...
  /var/run/docker.sock`. Лечение — `sudo systemctl restart user@$(id -u).service`
  (сессия оборвётся) или reboot; скрипт в этом случае отказывается ставить юнит.
  Для тестов проверки доступен `SYSTEMD_USER_PID=<pid>`.

  (`lib.sh`): шлюз считается настроенным только при заполненной паре
  `GW<N>_BASE_URL` + `GW<N>_API_KEY` (дефолтный BASE_URL в `.env.example` с пустым
  ключом — не настройка). Пустой `/v1/models` без такой пары — `[SKIP]` и код 0,
  с парой — `[FAIL]` и код 1. Поэтому `update.sh` на чистой установке не печатает
  ложное «смоук-тесты не прошли».

## Роутинг и failover (проверено на живом стеке)

- `order` — приоритет, а не балансировка: трафик идёт в группу с меньшим `order`,
  внутри группы выбор случайный (`simple-shuffle`).
- Ошибка в группе → ретрай (`num_retries`) уходит в следующий `order`; после
  `allowed_fails` деплоймент висит в кулдауне `cooldown_time` (ключ
  `deployment:<id>:cooldown` в Redis), и трафик идёт в резерв без лишней попытки.
- Деплойменты с **одинаковым** `order` — именно балансировка: при падении одного
  часть запросов вернёт 500, потому что ретрай может попасть в тот же деплоймент.
  Для схемы «основной/резерв» всегда задавайте разные `order` либо `fallbacks`.
- Изменение `order` у существующей модели подхватывается только после
  `docker compose restart litellm` (api_base/api_key применяются сразу).
- `/model/update` ищет запись по `model_info.id`; поля `id` в корне схемы нет — учтено
  в `seed_models.sh`. Новый API: `PATCH /model/{model_id}/update`.
- `/model/info` доступен любому валидному ключу, но возвращает только разрешённые ему
  модели (`api_key` зашифрован, `api_base` виден).

## Как проверять изменения

```bash
docker compose config -q          # валидация compose
python3 -c "import yaml;yaml.safe_load(open('litellm/config.yaml'))"
bash -n scripts/*.sh              # синтаксис
shellcheck scripts/*.sh           # если установлен

./scripts/up.sh
./scripts/seed_models.sh
./scripts/verify.sh               # должен быть 0 FAIL
```

Мастер настройки без TTY (подставить ответы через пайп; пустая строка = значение
по умолчанию, `n` — отказ от генерации, `y` — настроить шлюз/резерв). Порядок
вопросов: порт, TTL, тег, «новый мастер-ключ?», мастер-ключ, логин `/ui`, «новый
пароль?», пароль, «сменить SALT?», «сменить пароли БД?», «настроить шлюзы?», далее
поля шлюза (NAME, PROTOCOL, BASE_URL, API_KEY, MODEL, ORDER, цены), «шлюз №2?»:

```bash
# шлюзы пропущены (Enter на вопросе о шлюзах) — быстрая проверка шагов 1–2
printf '%s\n' '' '' '' n '' '' n '' n n '' | ./scripts/setup.sh

# шлюз №1 через заглушку апстрима (перед этим: tests/mock_upstream.py --port 8099)
printf '%s\n' '' '' '' n '' '' n '' n n y '' '' http://host.docker.internal:8099 \
  mock-key '' '' '' '' n | ./scripts/setup.sh
```

Скрипт обновления проверяется без реальной смены версии: `./scripts/update.sh
--skip-verify` (образ уже локально) и заведомо битым тегом
`./scripts/update.sh --tag v0.0.0-nonexistent --no-backup` — `.env` должен остаться
неизменным.

Установка сервиса проверяется без root: `--dry-run` печатает юнит и команды,
`--user` ставит живой юнит в `~/.config/systemd/user`, после чего
`systemctl --user is-active llmproxy` = `active`, `verify.sh` зелёный, а
`--uninstall --user` останавливает контейнеры (вернуть стек — `./scripts/up.sh`).
Системный режим проверяется тем же `--dry-run` (команды должны содержать `sudo`
только при не-root).

Без реальных ключей проверять через `tests/mock_upstream.py` +
`GW1_BASE_URL=http://host.docker.internal:8099` (см. README → «Проверка без реальных трат»).

## Definition of done для задач

1. `./scripts/verify.sh` — 0 FAIL (или явно объяснено, какие проверки SKIP и почему).
2. `docker compose config -q` без ошибок, `bash -n` по всем скриптам без ошибок.
3. В README обновлены затронутые разделы (входы, кэш, переключение шлюзов, диагностика).
4. Секретов в репозитории нет (`git grep -nE 'sk-[a-zA-Z0-9]{16,}'` — только плейсхолдеры).
5. Данные переживают `docker compose restart`; бэкап/восстановление проверены при изменениях схемы.
