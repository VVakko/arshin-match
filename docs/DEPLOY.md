# Развёртывание

Проект разворачивается на **двух машинах**:

| | что | где |
|---|---|---|
| **Машина A — база** | ClickHouse 26.8 в Docker (`docker compose`) | каталог `db/` этого репозитория |
| **Машина B — CLI** | `arshin-match` (Python 3.11+, uv) | корень репозитория |

CLI обращается к базе **только по HTTP 8123**: без SSH, без нативного клиента
9000, без доступа к файловой системе сервера. Весь импорт данных идёт
`INSERT ... FORMAT Parquet`, весь результат — `FORMAT Parquet` в ответе.

## Машина A — сервер ClickHouse

Требования: Docker с `docker compose`, до **60 ГиБ** свободного места под
каталог `db/data` (в пике загрузки и мержей каталог доходит до ~58 ГиБ,
после слияния частей остаётся ~22–30 ГиБ — см. `docs/RUNLOG.md`).

```bash
git clone <адрес репозитория> && cd arshin-match/db
cp .env.example .env            # заполнить CLICKHOUSE_PASSWORD и ARSHIN_PASSWORD
./prepare.sh                    # генерирует config/users.d/arshin.xml из .env
docker compose up -d            # ClickHouse 26.8 на портах 8123 и 9000
```

* `db/.env` — файл сервера: `CLICKHOUSE_PASSWORD` (пользователь `default`,
  администрирование только внутри контейнера через `docker exec`) и
  `ARSHIN_PASSWORD` — тот же пароль, что `ARSHIN_CH_PASSWORD` в `.env` машины B.
* `prepare.sh` подставляет пароль в шаблон `config/users.d/arshin.xml.tpl`
  и пишет `config/users.d/arshin.xml` с правами `644` — сервер в контейнере
  работает под uid 101 и без прав на чтение файла не поднимет порты.
* Конфиги монтируются в контейнер **пофайлово** (не каталогом): entrypoint
  образа сам пишет `users.d/default-user.xml`, каталог целиком только для
  чтения ломает старт.
* Схема (`db/init/01-schema.sql`: база `arshin`, таблицы `poverki`, `grsi`,
  `billing`, `poverki_new`, `grsi_new`, вью `electro` и `last_poverka`)
  применяется автоматически при первой загрузке (`arshin-match load`),
  если таблицы нет.

### Права пользователя БД

Пользователь `arshin` (файл `config/users.d/arshin.xml`, секция `grants`):

```sql
GRANT SELECT, INSERT, CREATE, DROP ON arshin.*
GRANT SELECT ON system.parts
```

Этого ровно хватает контракту CLI ↔ БД:

* `SELECT`/`INSERT` — запросы и загрузка по HTTP;
* `CREATE`/`DROP` в единственной базе `arshin` — авто-применение схемы,
  staging-таблица `poverki_new` и атомарная замена `EXCHANGE TABLES`
  (отдельной привилегии `EXCHANGE` в ClickHouse нет — она следует из
  `SELECT + CREATE + INSERT + DROP` на обеих таблицах);
* `SELECT ON system.parts` — команда `stats` читает размеры партиций;
  `system.parts` не входит в малый набор системных таблиц, открытых всем.

`TRUNCATE` намеренно **не** грантится: незавершённый staging загрузка чистит
`DROP TABLE` + `CREATE TABLE ... AS`. Список сетей (`<networks>`) в шаблоне —
`192.168.0.0/16`, `10.0.0.0/8`, `172.16.0.0/12`; при необходимости
сузьте его до подсети машины B и перегенерируйте файл через `./prepare.sh`.

## Машина B — CLI

Требования: Python 3.11+, [uv](https://docs.astral.sh/uv/), ~30 ГиБ
свободного места (`ARSHIN_DATA_DIR`: слепок ~12 ГиБ + parquet ~16 ГиБ),
доступ к `fgis.gost.ru` из РФ (HTTP-прокси) и к машине A по порту 8123.

```bash
git clone <адрес репозитория> && cd arshin-match
make install                    # uv создаёт .venv по uv.lock (runtime + dev)
source .venv/bin/activate
cp .env.example .env            # заполнить (см. таблицу ниже)
arshin-match doctor             # связь, версия, схема, место на диске
```

Настройка — только переменные окружения (или `.env` в каталоге запуска),
путей и паролей в коде нет:

| переменная | по умолчанию | назначение |
|---|---|---|
| `ARSHIN_CH_URL` | `http://localhost:8123/` | адрес ClickHouse, для двух машин — `http://<машина A>:8123/` |
| `ARSHIN_CH_USER` | `arshin` | пользователь |
| `ARSHIN_CH_PASSWORD` | — | пароль (он же `ARSHIN_PASSWORD` на машине A; только из `.env`) |
| `ARSHIN_DB` | `arshin` | имя базы |
| `ARSHIN_DATA_DIR` | `./data` | каталог для слепков и parquet |
| `ARSHIN_WORKERS` | `min(12, cpu)` | процессов при конвертации |
| `ARSHIN_PROXY` | пусто | `http://host:port` для `fgis.gost.ru` (вне РФ TLS рвётся) |
| `ARSHIN_COOKIE` | пусто | `session-cookie=...`, если exporter его требует |
| `ARSHIN_EXPORTER_URL` | `https://fgis.gost.ru/fundmetrology/exporter/poverki/` | страница выгрузки |
| `ARSHIN_GRSI_URL` | `https://fgis.gost.ru/fundmetrology/api/registry/4/data` | JSON API реестра ГРСИ (команда `grsi`) |
| `ARSHIN_HTTP_TIMEOUT` | `180` | таймаут запросов к БД, сек |

## Первый набор данных

Одной командой — полный цикл `download → to-parquet → load --reset → doctor`:

```bash
arshin-match update             # ~1,5 часа на полном слепке, см. docs/DATA.md
arshin-match stats              # сверка: ~582 млн строк, разрез по годам
```

По этапам (эквивалент `update` вручную):

```bash
arshin-match download           # базовый слепок в ARSHIN_DATA_DIR, сверка md5
arshin-match to-parquet         # zip-слои → партиционированный parquet + manifest.json
arshin-match load --reset       # INSERT ... FORMAT Parquet, затем EXCHANGE TABLES
arshin-match doctor
```

## Ежемесячное обновление

Слепок обновляется полной пересборкой раз в месяц, досливки дельт нет:

```bash
arshin-match update
```

`update` сам определит актуальный слепок по `manifest.json` экспортёра;
если слепок уже скачан, этап `download` деградирует в сверку md5 (~15 с);
если parquet уже соответствует слепку, `to-parquet` пропускает пересборку
(`--force` — принудительная пересборка). Загрузка идёт в `poverki_new` и
подменяет `poverki` атомарным `EXCHANGE TABLES` — база остаётся рабочей
всё время загрузки.

После обновления сверьте объёмы: `arshin-match stats` — число строк
(~582 млн), разрез по годам партиций и размер должны соответствовать
ориентирам из `docs/DATA.md`.

Справочник ГРСИ (колонки «Наименование» и «Производитель» в результате
`match`) обновляется после загрузки слепка отдельной командой:

```bash
arshin-match grsi               # ~15 минут, почти всё время — постраничная выгрузка API
```

## Сопоставление биллинга

```bash
arshin-match match --in billing.xlsx --out result.xlsx
```

В `result.xlsx` появятся листы `Аршин` (все найденные поверки) и `Финал`
(одна строка на строку биллинга); исходный файл не меняется. Правила
сопоставления — `docs/RULES.md`.

## Проверка установки

Единственная проверка проекта — локальный `make check`
(`ruff check`, `ruff format --check`, `pytest -q -m "not internet and not db"`);
CI/CD нет намеренно. Интеграционные тесты помечены маркерами `internet`
(нужны сеть и РФ-прокси) и `db` (нужен запущенный ClickHouse) и запускаются
вручную: `make test-db`, `make test-internet`.
