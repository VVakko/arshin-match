# arshin-match

Сопоставление приборов учёта из биллинговой выгрузки (XLSX) с базой поверок
ФГИС «Аршин» (ГРСИ). Пайплайн: скачивание слепка поверок с `fgis.gost.ru` →
конвертация в parquet → загрузка в ClickHouse → CLI-команда `arshin-match match`,
которая по заводским номерам ПУ находит № ГРСИ и данные последней поверки.

Полный слепок — ~582 млн строк (~21 ГиБ в ClickHouse), обновление — полная
пересборка раз в месяц. Точечный выбор по заводскому номеру — единицы миллисекунд.

> **Проект не аффилирован с Росаккредитацией.** Все данные принадлежат ФГИС
> «Аршин» (ФБУ «Российский институт метрологии» / `fgis.gost.ru`); проект
> использует только открытые выгрузки.

## Требования

* **Машина A (база данных):** Docker с `docker compose`, до 60 ГиБ свободного
  места на диске: в пике загрузки и мержей каталог данных доходит до ~60 ГиБ,
  после слияния частей остаётся ~23–30 ГиБ.
* **Машина B (CLI):** Python 3.11+, [uv](https://docs.astral.sh/uv/) (для
  `make install`), ~30 ГиБ свободного места (слепок ~12 ГиБ + parquet ~16 ГиБ).
* **Доступ к `fgis.gost.ru` из РФ** — сайт не отдаёт TLS из-за рубежа, нужен
  российский HTTP-прокси (`ARSHIN_PROXY`).
* Сетевая связность B → A по порту 8123 (HTTP ClickHouse).

## Быстрый старт (две машины)

### Машина A — база ClickHouse

```bash
git clone <адрес репозитория> && cd arshin-match/db
cp .env.example .env            # заполнить CLICKHOUSE_PASSWORD и ARSHIN_PASSWORD
./prepare.sh                    # генерирует файл пользователя из db/.env (chmod 644)
docker compose up -d            # ClickHouse 26.8 на портах 8123 и 9000
```

`db/.env` — отдельный файл от `.env` машины B: `ARSHIN_PASSWORD` здесь должно
совпадать с `ARSHIN_CH_PASSWORD` в конфигурации CLI.

### Машина B — CLI

```bash
git clone <адрес репозитория> && cd arshin-match
make install                    # .venv через uv (зависит от uv.lock)
source .venv/bin/activate
cp .env.example .env            # ARSHIN_CH_URL=http://<машина A>:8123/ и пароль
arshin-match doctor             # связь, версия, схема, место на диске
arshin-match update             # download → to-parquet → load --reset → doctor
arshin-match grsi               # справочник ГРСИ (колонки «Наименование», «Производитель»)
arshin-match match --in billing.xlsx --out result.xlsx
```

В результате `match` в `result.xlsx` появятся листы `Аршин` (все найденные
поверки) и `Финал` (одна строка на строку биллинга); исходный файл не меняется.
Команда `resolve` дополнительно восстанавливает ГРСИ по типу и модели для строк
без серийного совпадения, а неоднозначные исторические регистрации выдаёт с
альтернативами и статусом «проверить» (подробности — `docs/RESOLVE.md`).

## Команды

| команда | что делает |
|---|---|
| `arshin-match doctor` | проверка связи с БД, версии, наличия схемы, места на диске; код 0/1 |
| `arshin-match download [--date YYYYMMDD] [--keep-parts] [--with-deltas]` | скачать базовый слепок (при `--with-deltas` — и месячные дельты) в `ARSHIN_DATA_DIR`, проверить размер и md5 |
| `arshin-match to-parquet [--snapshot FILE] [--out DIR] [--workers N] [--force]` | конвертировать zip-слепок (вложенные zip/CSV читаются потоково) в партиционированный parquet + `manifest.json`; при готовом датасете пересборка пропускается, `--force` — пересобрать |
| `arshin-match load [--dataset DIR] [--reset] [--table NAME]` | загрузить parquet в БД (`INSERT ... FORMAT Parquet` с ретраями); при `--reset` — в `poverki_new` и `EXCHANGE TABLES` |
| `arshin-match grsi [--out DIR] [--skip-download] [--no-load]` | выгрузить реестр ГРСИ из JSON API (208 страниц по 500 записей) → parquet + `manifest.json` → загрузка в `arshin.grsi` (staging + `EXCHANGE`); питает колонки «Наименование» и «Производитель» |
| `arshin-match update [--date YYYYMMDD] [--force]` | полный цикл `download → to-parquet → load --reset → doctor` с отчётом |
| `arshin-match match --in BILLING.xlsx [--sheet Биллинг] [--out RESULT.xlsx] [--columns-map MAP.json]` | сопоставить ПУ из биллинговой выгрузки с базой поверок; в файл `--out` пишет листы `Аршин` и `Финал`, исходный файл не меняется |
| `arshin-match resolve --in BILLING.xlsx [--out RESULT.xlsx] [--matches-parquet FILE]` | дополнительно восстановить ГРСИ по типу/модели; добавляет листы `ГРСИ`, `Кандидаты ГРСИ` и `Сводка ГРСИ`, спорные дубли помечает «проверить» |
| `arshin-match stats [--top N]` | строк, партиции, годы, размер, топ ГРСИ (`--top` — сколько № ГРСИ в топе, по умолчанию 10) |
| `arshin-match selftest [--fixture DIR]` | end-to-end без сети: фикстура 10 000 строк → загрузка → матч 100 ПУ → сверка с ожидаемым; плюс инвариант `data/sample.xlsx` — 250 из 250 попаданий (пропускается при пустой `poverki`) |

Общие флаги: `--json` (машинночитаемый отчёт) и `--verbose` у всех команд,
`--dry-run` — у `download`, `to-parquet`, `grsi`, `update`, `match` и `resolve`
(напечатать план или сводку по файлу, ничего не выполняя).

Примеры:

```bash
arshin-match download --date 20261201 --keep-parts
arshin-match to-parquet --snapshot data/poverki.snapshot.20261201.csv.zip --workers 8
arshin-match load --dataset data/poverki_parquet --reset
arshin-match grsi --dry-run                     # план выгрузки реестра без сети
arshin-match grsi --skip-download               # загрузка уже скачанного parquet в БД
arshin-match match --in billing.xlsx --sheet Биллинг --out result.xlsx --json
arshin-match resolve --in billing.xlsx --out result.grsi.xlsx --json
arshin-match stats --json
arshin-match selftest --json                      # end-to-end проверка на фикстурах
```

## Настройка

Только переменные окружения (или `.env` в каталоге запуска). Путей и паролей
в коде нет.

| переменная | по умолчанию | назначение |
|---|---|---|
| `ARSHIN_CH_URL` | `http://localhost:8123/` | адрес ClickHouse |
| `ARSHIN_CH_USER` | `arshin` | пользователь |
| `ARSHIN_CH_PASSWORD` | — | пароль (только из `.env`) |
| `ARSHIN_DB` | `arshin` | имя базы |
| `ARSHIN_DATA_DIR` | `./data` | каталог для слепков и parquet |
| `ARSHIN_WORKERS` | `min(12, cpu)` | процессов при конвертации |
| `ARSHIN_PROXY` | пусто | `http://host:port` для `fgis.gost.ru` |
| `ARSHIN_COOKIE` | пусто | `session-cookie=...`, если exporter его требует |
| `ARSHIN_EXPORTER_URL` | `https://fgis.gost.ru/fundmetrology/exporter/poverki/` | страница выгрузки |
| `ARSHIN_GRSI_URL` | `https://fgis.gost.ru/fundmetrology/api/registry/4/data` | JSON API реестра ГРСИ (команда `grsi`) |
| `ARSHIN_HTTP_TIMEOUT` | `180` | таймаут запросов к БД, сек |

## Документация

* `docs/DEPLOY.md` — развёртывание на двух машинах, `.env`, права пользователя БД,
  ежемесячное обновление;
* `docs/DATA.md` — что за слепок: страница exporter, размер, md5, прокси, кука;
  реестр ГРСИ (команда `grsi`);
* `docs/RULES.md` — правила сопоставления и чем они откалиброваны;
* `docs/RESOLVE.md` — восстановление ГРСИ по модели, уровни уверенности и самопроверка;
* `docs/RUNLOG.md` — журнал замеров полного прогона `update`.

## Разработка

Окружение ставится одной командой `make install` (uv создаёт `.venv` по
`uv.lock`, включая dev-инструменты). Единственная проверка — локальный
`make check` (`ruff check`, `ruff format --check`,
`pytest -q -m "not internet and not db"`). Интеграционные тесты помечены
маркерами `internet` (нужны сеть и RF-прокси) и `db` (нужен запущенный
ClickHouse) и запускаются вручную: `make test-db`, `make test-internet`.
CI/CD в проекте нет намеренно.

## Лицензия

MIT — см. файл `LICENSE`. Код — MIT; данные ФГИС «Аршин» принадлежат их
правообладателю и в репозиторий не включаются.
