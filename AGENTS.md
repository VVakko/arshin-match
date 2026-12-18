# AGENTS.md — arshin-match

Conventions for agent sessions working on this repository. `SPEC.md` and `TODO.md`
are planning files and are **not committed**, so everything a fresh session needs
must be in this file. If reality and this file diverge, fix this file in the same
change.

## What this is

Pipeline: download the verification snapshot of ФГИС «Аршин» (the Russian federal
metrology registry, `fgis.gost.ru`) → convert it to partitioned parquet → load it
into ClickHouse → the CLI `arshin-match match` joins a billing XLSX export
against the database and returns the ГРСИ registry number and verification data
for every meter serial. The `arshin-match grsi` command maintains the ГРСИ
registry reference (`arshin.grsi`) from the ФГИС registry 4 JSON API.

Full snapshot: ~582 million rows (~21 GiB in ClickHouse). Updates are a full
monthly rebuild, no delta loading.

## Language rule (hard)

* Code, docstrings, comments and this file: **English**.
* `README.md` and `docs/`: **Russian** (the users are Russian utility engineers).
* Keep Russian only where translation is impossible: filter literals
  (`ЭЛЕКТР`, `СЧЁТЧИК`, `ВАТТ-ЧАС`), SQL, sheet names (`Аршин`, `Финал`)
  and column headers.

## Hard rules

* **No CI/CD** — no GitHub Actions, no automated builds or publishing. The only
  gate is `make check` run locally.
* **No new dependencies without explicit discussion.** The stack is fixed:
  Python 3.11+, `requests`, `pyarrow`, `openpyxl`, `python-dotenv`. Do not add
  `clickhouse-connect` — ClickHouse is reached over HTTP 8123 with `requests`.
* **Never change the matching rules below silently.** They are calibrated
  against a reference built from the ФГИС API; any change needs written
  justification and re-measurement against the reference.
* **No paths or passwords in code.** Configuration comes only from environment
  variables / `.env`.
* **Never create, edit or overwrite `.env` files.** They are user-owned and hold
  the user's live edits (passwords, proxy, cookie); an agent rewriting them
  destroys that work. When a configuration variable is added or changed, fix
  only `.env.example` and tell the user which lines to add or adjust in their
  own `.env`. Passing a variable through the command environment
  (`VAR=... pytest …`) is fine; writing the file is not. Verified pitfall:
  `-include .env` in the `Makefile` makes GNU make regenerate `.env` through
  any rule it has, so a `.env: .env.example` auto-copy rule silently `cp`'s
  over the user's file the moment `.env.example` is newer — such a rule is
  forbidden; `make install` seeds `.env` only when it is absent.
* The input XLSX is never modified: results go to a new file, foreign sheets
  and table objects are preserved byte-for-byte.

## Topology and CLI ↔ DB contract

Two independent services:

* **Machine A** — ClickHouse in Docker (`db/`: `compose.yaml`, `config/`,
  `init/`, `prepare.sh`), ports 8123 (HTTP) and 9000 (native, unused by the CLI).
* **Machine B** — the CLI (`src/arshin_match/`), talks to the DB over HTTP only.

The DB user needs `SELECT`/`INSERT` over HTTP plus `CREATE`, `INSERT`, `DROP`
and `EXCHANGE` in the single `arshin` database, plus `SELECT` on
`system.parts` (partition sizes for `stats`; ClickHouse does not open
`system.parts` to ungranted users). No SSH, no filesystem access on the DB
server, no native client — and no user-files mount either: the service
exposes no directory for `file()`/`INTO OUTFILE` (the user lacks the `FILE`
privilege anyway), so all bulk data goes in via `INSERT ... FORMAT Parquet`
and all results come out as `FORMAT Parquet`.

| operation | request |
|---|---|
| connectivity check | `GET /?query=SELECT version()` |
| schema check | `SELECT count() FROM system.tables WHERE database = ? AND name = ?` |
| data load | `POST /?query=INSERT INTO <tbl> FORMAT Parquet`, body = parquet file streamed |
| partitions / size | `system.parts` (`bytes_on_disk` is a `system.parts` column, not a table column) |
| matching | `INSERT ... FORMAT CSV` into a temp table + `SELECT ... FORMAT Parquet` |

## Environment variables (single configuration point)

| variable | default | purpose |
|---|---|---|
| `ARSHIN_CH_URL` | `http://localhost:8123/` | ClickHouse address |
| `ARSHIN_CH_USER` | `arshin` | user |
| `ARSHIN_CH_PASSWORD` | — | password (from `.env` only) |
| `ARSHIN_DB` | `arshin` | database name |
| `ARSHIN_DATA_DIR` | `./data` | directory for snapshots and parquet |
| `ARSHIN_WORKERS` | `min(12, cpu)` | processes for the parquet conversion |
| `ARSHIN_PROXY` | empty | `http://host:port` for `fgis.gost.ru` (TLS is dropped from outside RF) |
| `ARSHIN_COOKIE` | empty | `session-cookie=...`, if the exporter requires it |
| `ARSHIN_EXPORTER_URL` | `https://fgis.gost.ru/fundmetrology/exporter/poverki/` | export page |
| `ARSHIN_GRSI_URL` | `https://fgis.gost.ru/fundmetrology/api/registry/4/data` | ГРСИ registry JSON API (`grsi` command) |
| `ARSHIN_HTTP_TIMEOUT` | `180` | DB request timeout, seconds |

## Data model

### `arshin.poverki` — verification snapshot

| column | type | note |
|---|---|---|
| `vri_id` | `String` | verification record ID in ФГИС |
| `org_title` | `String` | verifier (organization that performed the verification) |
| `mit_number` | `LowCardinality(String)` | ГРСИ registry number |
| `mit_title` | `String` | instrument title |
| `mit_notation` | `String` | type designation |
| `mi_modification` | `String` | modification |
| `mi_number` | `String` | serial number (search key) |
| `verification_date` | `Nullable(Date)` | garbage (`0001-…`, `1899-…`) → `NULL` |
| `valid_date` | `Nullable(Date)` | empty in ~19 % of rows |
| `result_docnum` | `String` | verification document number |
| `applicability` | `UInt8` | application allowed |
| `created` / `modified` | `Nullable(DateTime64(3))` | `modified` often empty |
| `link_id`, `doc_id`, `note` | `String` | service fields |
| `loaded_at` | `DateTime DEFAULT now()` | load timestamp |

```
ENGINE = MergeTree
PARTITION BY toYear(ifNull(verification_date, toDate('1970-01-01')))
ORDER BY (mi_number, mit_number)
SETTINGS index_granularity = 8192
```

Skip indexes: `minmax` on `valid_date`, `set(0)` on `mit_number`.

### Helper tables

* `arshin.grsi (grsi, title, maker, status, sys_status, procedure, pub_date,
  mpi, mpi_years, periodic, party_check, notation, record_id, fs_id,
  alfresco_id, extra Map(String, String))` — `ORDER BY grsi`, ГРСИ registry
  reference (~104k rows, schema version 2) feeding the «Наименование» and
  «Производитель» columns; `extra` keeps every remaining non-empty API
  property keyed by name. Refreshed by `arshin-match grsi` (JSON API →
  parquet → staging `grsi_new` recreated from the schema DDL → `EXCHANGE
  TABLES`, which also migrates a schema change — no `ALTER` in the grant
  contract); an empty table only leaves those columns empty — the `LEFT
  JOIN` never drops result rows.
* `arshin.billing (run_id UInt64, row_no UInt32, serial String, serial_norm String,
  tip String, model String)` — `ORDER BY (run_id, serial_norm)`, the input meter
  list; `run_id` keeps concurrent runs from interfering.
* `arshin.poverki_new` — exact copy of `poverki` for the atomic swap
  (`EXCHANGE TABLES`) during `--reset` loads.
* `arshin.grsi_new` — staging copy of `grsi` for the atomic swap
  (`EXCHANGE TABLES`) during `grsi` loads.
* Views `electro` (the filter below) and `last_poverka` (`argMax` per
  `mi_number, mit_number`).

### Parquet layer

`<ARSHIN_DATA_DIR>/poverki_parquet/verification_year=YYYY/part-<pid>-<idx>.parquet`
plus `verification_year=other` for garbage dates. Columns are **typed**
(dates `date32`, `created`/`modified` `timestamp[ms]`, rest `string`) so the
load is a plain `INSERT ... FORMAT Parquet` with no SQL conversion. Dates
outside the target type range become `NULL` at conversion time. A
`manifest.json` (row count, schema version, snapshot date) lets `load` verify
it inserted exactly what was converted. `to-parquet`/`update` skip a rebuild
when the manifest already matches the snapshot (schema version, file name,
`source_bytes`, and the recorded `source_md5` when present); `--force`
rebuilds regardless.

### Test data

`data/sample.xlsx` — versioned billing sample (real data, no personal data,
committed via a `.gitignore` exception): sheet `Лист1`, 250 rows, columns
`Номер строки, Серийный номер, Тип ПУ, Модель`; 250 unique serials after
normalization, covering new and old type designations (И672 — the `ФАЗ` filter
branch). Invariant for `match`/`selftest`: all 250 serials are expected to hit
a fully loaded `arshin.poverki` (250/250).

## Matching rules (calibrated — change only with justification)

1. **Key = normalized serial number.**
   Python: `re.sub(r"\s+", "", s).upper().lstrip("0") or "0"`.
   ClickHouse: `ltrim(upperUTF8(replaceRegexpAll(mi_number, '\\s+', '')), '0')`.
2. **"This is an electricity meter" filter** — must be applied **inside the
   subquery** on `poverki` (otherwise the join probes all 582M rows instead
   of ~13M):

   ```
   t = upperUTF8(mit_title)
   (ЭЛЕКТР and ЭНЕРГ)
   or (ЭНЕРГ and (СЧЕТЧИК or СЧЁТЧИК or ВАТТ-ЧАС) and not ТЕПЛ)
   or ((СЧЕТЧИК or СЧЁТЧИК) and СТАТИЧ)
   or ((СЧЕТЧИК or СЧЁТЧИК) and ФАЗ)
   ```

   `upperUTF8`, not `upper`: plain `upper` only uppercases ASCII and yields
   3 rows instead of 57M on Cyrillic. `upperUTF8` does **not** fold `Ё` → `Е`,
   so `СЧЁТЧИК` must always be a separate condition.
3. **Join**: `INNER` on the normalized serial against the billing list,
   `LEFT JOIN arshin.grsi` on `mit_number` for the maker column.
4. **Result sort**: `row_no`, then `verification_date DESC`.
5. Reference on the historical 50 000-row billing export: ~60k records,
   ~29.6k billing rows with a hit.

## Model-based GRSI resolution (`resolve`)

`arshin-match resolve` is a separate layer and **does not change the calibrated
`match` rules above**. A GRSI number identifies the instrument type, so rows
without a usable serial hit can be resolved from billing `Тип ПУ` + `Модель`.
The resolver aggregates the electricity subset of `poverki` into
`mit_notation + mi_modification -> mit_number` (with verification/serial
counts) and indexes it together with `arshin.grsi.notation`, including
comma/semicolon-separated designation aliases. Matching runs once per unique
billing type/model pair, not per row.

Evidence order: strict serial+model agreement (`serial_model`, high) → one
GRSI confirmed by other serials of exactly the same raw type/model pair
(`model_serial_consensus`, high) → calibrated serial-prefix/model-majority
evidence (`serial_prefix`, high; `model_serial_majority`, medium) → one best
model candidate with at least five verifications (`model_unique`, medium).
A remaining conflict can be resolved as `serial_numeric_series` (medium): ten
nearest numeric serials must unanimously confirm one historical GRSI and bracket
the target value (interpolation, never extrapolation). Each raw type/model +
candidate pair is accepted separately with >=10 training serials and >=20
leave-one-serial-out predictions at >=99.5% agreement; certificate expiry and
registration recency are not historical evidence. The JSON
`historical_audit.numeric_series` report lists every accepted candidate.
`serial_numeric_alias` applies the same per-candidate validation to full canonical
model aliases (minimum comparison-key length 8, no short-family merging).
Optional `serial_numeric_registry` trains only on exact
`(mit_number, mit_notation, mi_modification)` signatures seen in strict labels;
`--full-series` queries those unique serials, `--series-out` saves them and
`--series-parquet` reuses the answer. Validation removes every spelling of the target normalized serial.
`serial_raw_history` resolves strict serial ambiguity only when one GRSI owns the
raw serial form and at least two verifications independent by date or verifier.
Weak non-strict serial hits are not promoted (a measured hidden-label check
rejected that idea). `registration_date` settles review conflicts from the
optional billing columns «Год выпуска»/«Дата установки» (read by `read_billing`
as `year`/`installed`; placeholders like 1900/0 and pre-1930 dates are ignored):
the ГРСИ number suffix is the type approval year (`pub_date` is the FGIS import
date and cannot serve), so registrations approved after the build year are
impossible for that meter and the decision stands only when exactly one
candidate survives (leave-one-out 87% vs 58% for the conflict leader). When
several registrations were in force at the build year, `verification_window`
decides from a per-ГРСИ first-verification histogram of the snapshot: the type
whose serials entered FGIS in the build year and the next one must hold >=90%
share with >=10 serials of support (leave-one-out 94.7%). The histogram
measures registry enrollment activity, not production (FGIS was populated in
bulk from 2019-2020); picking the newest in-force registration without the
histogram was measured at 49% and is deliberately not done — production under
the old certificate continued. Medium confidence; automatic decisions are
never overridden.
`resolved_pair_majority` covers review rows that have neither a build year nor a
serial hit: the pair's rows already resolved by **independent** evidence
(`serial_model`, `registration_date`, `verification_window`) vote, and one ГРСИ
holding >=98% of >=10 resolved labels is transferred. Consensus, model-majority
and numeric labels never enter the pool — they are derived from the same strict
serials and would double-count them — and a review row cannot vote for itself.
Pairs whose strict serial labels disagree are vetoed: leave-one-out measured
28.6% on that population (the minority of a re-registered model, e.g. Меркурий
230 23345-07 vs 80590-20, is a real correlated cluster, not noise). Thresholds
are the calibrated `model_serial_majority` ones. Medium confidence.
A prefix needs three other serials and >=98% dominance (length 4..10); a
whole-model majority needs ten serials and >=98% dominance. Both leave-one-out
self-check and production use these same thresholds. Sparse unique candidates
(<5 verifications), equal-quality historical registrations, weak prefixes and
unconfirmed serial collisions are filled but marked `проверить` with low
confidence and alternatives (`model_sparse`, `model_ambiguous`,
`serial_model_ambiguous`, `model_serial_conflict`). Calculation rows (`Нет ПУ`,
`Без ПУ`, `Покупка РГ`, `Бесприборное потребление`, `Процент от старшей ТУ`) receive
no GRSI.

Model normalization uses `cmp_key`, folds Latin O/zero and removes generic
modification prefixes. Strict serial labels must preserve differentiating
suffixes: the six-character `model_match` shortcut is deliberately **not**
used (`ЦЭ2727А` != `ЦЭ2727У`). Exact modification > exact designation >
longest model prefix > weak type prefix. Support counts only break ties after
designation quality; they never make a candidate confirmed.

Output adds «ГРСИ» (one row per billing row: number, status, confidence,
method, reason, alternatives; «Решение» and «Уверенность» sit right after
«Номер ГРСИ», then «Обозначение типа ГРСИ» and «Модификация»),
«Кандидаты ГРСИ» (up to five candidates per
unique model, for grouped manual review) and «Сводка ГРСИ» alongside the usual
«Аршин»/«Финал». The JSON/report includes a leave-one-out self-check against
strict serial+model labels; it measures internal consistency and is not an
independent FGIS API accuracy benchmark. See `docs/RESOLVE.md`.
`--matches-parquet` reuses a saved `match` answer without re-uploading billing.

Full 259 757-row calibration/verification run (snapshot 20261201): serial hits
144 593; GRSI filled for 256 898 (98.90%), of which 173 902 (66.95%) are
`авто`, 82 996 are review candidates, 2 668 are non-meters and only 191 have no
candidate. Billing numeric series restored 10 011 historical numbers through 22
used pairs (validation 2 256/2 256). Additional checks restored 5 475: 551 via
14 used alias groups (1 328/1 328), 4 920 via 35 full-snapshot groups
(3 537/3 538; 13 527 439 source serials) and 4 via raw serial + repeated history.
Leave-one-out rates: consensus 99.91%, serial prefix 99.75%, model majority
96.31%, supported unique model 98.59%; numeric methods scored 763/763 (billing),
142/142 (aliases) and 305/306 (full snapshot) in the final evidence chain.
Review-only conflict/ambiguous methods are deliberately much weaker. Exact
counts and limits are in `docs/RESOLVE.md`.

## Result format (XLSX)

* Sheet **`Аршин`** — 19 columns: `№ строки, Номер договора, Код объекта, ID,
  № реестра, Наименование, Обозначение типа, Тип ПУ из Биллинга,
  Модификация ПУ из Биллинга, Модификация, Зав. номер, Дата поверки,
  Действ. до, Пригоден, Поверитель, № документа, Производитель,
  Время сохранения, Поисковый запрос`.
  «Код объекта»/«Тип ПУ»/«Модификация ПУ» are `INDEX/MATCH` formulas into the
  billing sheet; «Пригоден» = `valid_date >= today`; date formats `mm-dd-yy`
  and `m/d/yy h:mm`; control characters `[\x00-\x08\x0b-\x0c\x0e-\x1f]` are
  stripped.
* Sheet **`Финал`** — 14 columns (the 12 result columns plus `Однозначность`
  and `Основание выбора`), one row per billing row: maximum by the tuple
  (a meter beats АИИС/test installations → designation/modification match
  against «Тип ПУ»/«Модель» → valid verification → freshest date → registry
  number and modification for determinism). Model agreement outranks
  validity and date because a non-matching record is a serial-number
  collision with a different device (short serials collide across
  manufacturers in the 582M-row registry), not the billed meter's own
  verification. `model_match` compares through `cmp_key` (punctuation and
  quotes stripped, `Ё`→`Е`, Cyrillic/Latin homoglyphs А В Е К М Н О Р С Т У Х
  folded to Latin), so registry dirt like `"МИРТЕК-32-РУ"` or `CE101` vs
  «СЕ 101» no longer hides a real agreement. `Однозначность` = number of
  distinct registry numbers among the row's candidates (1 = the serial
  identifies one type; > 1 = the join is ambiguous); `Основание выбора`
  states only the model verdict («модель совпала»/«модель не совпала»),
  validity lives in «Пригоден».
  The meter criterion reads `mit_title`
  (the title the filter saw); «Наименование» shows the `grsi` title exactly as
  on «Аршин». Rows without any hit keep the result columns empty with
  «нет совпадений» as the reason, so the sheet has exactly as many rows as
  the billing list.
* Fast sheet writing = direct XML edit inside the xlsx zip (~2 s per 60k rows
  vs ~27 min with `openpyxl`); `openpyxl` stays as the reference implementation
  and for reading.

## Known pitfalls (verified — do not rediscover)

ClickHouse 26.8 / image `clickhouse/clickhouse-server`:

* no `lts`/`stable` tags, versions only (`26.8`, `26.8.54`); `-distroless` is
  unusable — no `/bin/sh`, so healthcheck and client break;
* mount config files **individually**: the entrypoint writes
  `users.d/default-user.xml` itself, mounting the whole directory `:ro` breaks
  startup;
* the user file must be readable by uid 101 inside the container (`644`),
  otherwise `Access to file denied` and the server never opens its ports;
* an unknown setting in a profile kills the server at startup (26.8 has no
  `output_format_datetime_format`);
* `toDate(1970, 1, 1)` is invalid — only `toDate('1970-01-01')`;
* the table function `parquet_scan` does not exist: local files go through
  `file(path, format)` with a path **inside** `user_files_path`;
* `bytes_on_disk` is a column of `system.parts`, not of table data;
* there is no `EXCHANGE` privilege to grant — `EXCHANGE TABLES` (like `RENAME`)
  is permitted by `SELECT + CREATE + INSERT + DROP` on both tables, so
  `GRANT ... EXCHANGE ...` is a syntax error and a bad user config kills startup;
* `TRUNCATE` needs a dedicated `TRUNCATE` privilege that the grant contract above
  deliberately does not include — staging cleanup uses `DROP TABLE` +
  `CREATE TABLE ... AS` (both granted, `AS` clones the full DDL); a `TRUNCATE`
  in the code fails against a contract-conformant user with `Code: 497`;
* inside `users.d/*.xml` `<grants><query>` the grantee is implicit (the user
  being defined) — writing `GRANT ... TO <user>` kills startup with
  `Code 347: You can't specify grantees in query using config file`;
* `CREATE TABLE ... LIKE ...` is a syntax error in 26.8 — clone a table
  structure with `CREATE TABLE [IF NOT EXISTS] <new> AS <existing>`;
* `has(String, substring)` is rejected in 26.8 (first argument must be an
  array/map) — do substring checks as `positionUTF8(haystack, needle) > 0`;
* Cyrillic aliases only inside backticks; the format name is
  `PrettyCompactNoEscapes`;
* `init/*.sql` runs only on an empty `./data` — loading must be able to apply
  the schema itself when the table is missing.

Data and Excel:

* DuckDB does not unescape `\\` in string literals:
  `regexp_replace(x,'\\s+',…)` silently fails to strip whitespace (the old
  reference lost 9 records this way); in ClickHouse `'\\s+'` is correct;
* use `RecordBatch.to_table()` and `table.to_pylist()` — otherwise column
  names end up in the Excel cells instead of values;
* a `*.parquet` glob must not pick up neighbouring `.xlsx` files;
* multiprocessing part names must contain the PID, otherwise parts overwrite
  each other;
* in the snapshot some rows have an empty `mit_number`, some embed the registry
  number in the title (`79430-20/Счетчик …`); spellings like «Электросчетчики…»,
  «счетчик эл.энергии…» exist — a prefix test "starts with Счетчики" loses them;
* `fgis.gost.ru` does not serve TLS from outside Russia — an RF proxy is
  required; download in chunks with retries, the session cookie may expire;
* the exporter WAF throttles request bursts (HTTP 403 `Forbidden` + `Request ID`
  for minutes after repeated hits) — keep the file list to one `manifest.json`
  request and do not re-poll it in a loop;
* a shell-exported `https_proxy`/`http_proxy` silently beats `session.proxies`
  in `requests` (env proxies merge at request level) — when `ARSHIN_PROXY` is
  set, `build_session` also sets `session.trust_env = False` so the explicit
  configuration always wins.

## Verification

* Dev environment: `make install` — uv creates `.venv` from `uv.lock`
  (runtime deps + the dev group: ruff, pytest, pytest-cov). `uv.lock` is
  committed; after changing dependencies run `uv lock` and re-run
  `make install`.
* `make check` = `ruff check . && ruff format --check . && pytest -q -m "not internet and not db"`
  — the only gate, run locally before declaring work done.
* Integration tests carry pytest markers and are excluded from `make check`:
  `internet` (needs network + RF proxy) and `db` (needs a running ClickHouse).
  Run them manually: `make test-db`, `make test-internet`.

## Repository layout

```
db/                    compose.yaml + config/ + init/01-schema.sql + prepare.sh + load.sh
pyproject.toml         package arshin_match, console script, ruff, pytest config
uv.lock                locked dependencies (uv)
src/arshin_match/
  config.py            environment variables, single point
  ch.py                ClickHouse HTTP client (query, insert_parquet, health)
  download.py          exporter page → snapshots (chunks, retries, proxy, md5)
  toparquet.py         nested zip/CSV layers → typed parquet (multiprocessing)
  load.py              parquet → ClickHouse, --reset via EXCHANGE TABLES
  grsi.py              ГРСИ registry JSON API → parquet → load via EXCHANGE TABLES
  match.py             XLSX → temp table → matching query
  resolve.py           serial + model GRSI resolver, confidence levels, self-check
  xlsxwrite.py         generic sheet writer + «Аршин» (XML edit + openpyxl ref)
  final.py             «Финал» sheet: one row per billing row (priority tuple)
  selftest.py          offline end-to-end check: generated 10k-row fixture → load → match
  rules.py             normalization and SQL filter fragments (see Matching rules)
  cli.py               argparse, subcommands, --json
tests/                 fixtures: mini-snapshot.zip, mini-billing.xlsx, expected slices
docs/                  DEPLOY.md, DATA.md, RULES.md — Russian
.env.example  README.md  .gitignore
```
