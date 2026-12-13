-- Schema for the ФГИС «Аршин» verification snapshot database.
-- Runs automatically on the FIRST container start (empty ./data); the loader
-- must also be able to apply this file itself when arshin.poverki is missing.
-- Every statement is idempotent (IF NOT EXISTS).

CREATE DATABASE IF NOT EXISTS arshin;

-- Main table: 582M+ rows. The key is the serial number — the primary scenario
-- is "find every verification of a given meter".
CREATE TABLE IF NOT EXISTS arshin.poverki
(
    vri_id            String                           COMMENT 'verification record ID in FGIS Arshin',
    org_title         String                           COMMENT 'verification organization (verifier)',
    mit_number        LowCardinality(String)           COMMENT 'state registry (GSI) number',
    mit_title         String                           COMMENT 'instrument title',
    mit_notation      String                           COMMENT 'type designation',
    mi_modification   String                           COMMENT 'modification',
    mi_number         String                           COMMENT 'serial number (search key)',
    verification_date Nullable(Date)                   COMMENT 'verification date; garbage dates (0001-, 1899-) are NULL',
    valid_date        Nullable(Date)                   COMMENT 'valid until; empty in ~19% of rows',
    result_docnum     String                           COMMENT 'verification document number',
    applicability     UInt8                            COMMENT 'application allowed (1/0)',
    created           Nullable(DateTime64(3))          COMMENT 'record created',
    modified          Nullable(DateTime64(3))          COMMENT 'record modified (often empty)',
    link_id           String,
    doc_id            String,
    note              String,
    loaded_at         DateTime DEFAULT now()           COMMENT 'load timestamp',

    INDEX idx_valid_date valid_date TYPE minmax GRANULARITY 1,
    INDEX idx_grsi       mit_number TYPE set(0)   GRANULARITY 1
)
ENGINE = MergeTree
-- Garbage dates become NULL and land in partition 1970.
-- toDate takes a single string argument: toDate('1970-01-01'), not toDate(1970, 1, 1).
PARTITION BY toYear(ifNull(verification_date, toDate('1970-01-01')))
ORDER BY (mi_number, mit_number)
SETTINGS index_granularity = 8192;

-- GSI registry reference (~104k rows): the «Наименование»/«Производитель»
-- columns plus every useful scalar property of the registry API; `extra`
-- keeps the remaining properties keyed by their API name (foei:*).
CREATE TABLE IF NOT EXISTS arshin.grsi
(
    grsi        String              COMMENT 'state registry (GSI) number',
    title       String              COMMENT 'instrument title',
    maker       String              COMMENT 'manufacturer',
    status      String              COMMENT 'registry status (Действует / Не действует / Приостановлен)',
    sys_status  String              COMMENT 'system status (Опубликована ...)',
    procedure   String              COMMENT 'approval procedure',
    pub_date    Nullable(Date)      COMMENT 'publication date',
    mpi         String              COMMENT 'verification interval as text (МПИ)',
    mpi_years   Nullable(UInt16)    COMMENT 'verification interval in years (Лет)',
    periodic    String              COMMENT 'periodic verification exists (Да/Нет)',
    party_check String              COMMENT 'batch verification allowed (Да/Нет)',
    notation    String              COMMENT 'type designation (Обозначение типа СИ)',
    record_id   UInt64              COMMENT 'registry record number (Номер записи)',
    fs_id       String              COMMENT 'record id in FGIS Arshin',
    alfresco_id String              COMMENT 'alfresco node id',
    extra       Map(String, String) COMMENT 'remaining API properties keyed by name'
)
ENGINE = MergeTree
ORDER BY grsi;

-- Staging copy of grsi for the atomic swap (EXCHANGE TABLES) during `grsi`
-- loads; the same pattern as poverki_new.  The `grsi` command recreates the
-- staging from the DDL above (not `AS grsi`), so a schema change migrates
-- through the EXCHANGE without ALTER (no ALTER in the grant contract);
-- EXCHANGE itself does not require identical structures (verified on 26.8).
CREATE TABLE IF NOT EXISTS arshin.grsi_new AS arshin.grsi;

-- Input meter list of a match run; run_id keeps concurrent runs apart.
CREATE TABLE IF NOT EXISTS arshin.billing
(
    run_id      UInt64 COMMENT 'match run id',
    row_no      UInt32 COMMENT 'billing sheet row number',
    serial      String COMMENT 'serial number as written in the billing sheet',
    serial_norm String COMMENT 'normalized serial number (match key)',
    tip         String COMMENT 'meter type from the billing sheet',
    model       String COMMENT 'meter model from the billing sheet'
)
ENGINE = MergeTree
ORDER BY (run_id, serial_norm);

-- Exact copy of poverki for the atomic swap (EXCHANGE TABLES) during --reset
-- loads; AS guarantees identical structure, which EXCHANGE requires.
-- (ClickHouse 26.8 does not accept CREATE TABLE ... LIKE ...; use AS <table>.)
CREATE TABLE IF NOT EXISTS arshin.poverki_new AS arshin.poverki;

-- Electricity-meter subset — the calibrated filter (see AGENTS.md "Matching
-- rules"). upperUTF8, not upper: plain upper only folds ASCII. upperUTF8 does
-- not fold Ё to Е, so the СЧЁТЧИК spellings must stay separate conditions.
-- positionUTF8(...) > 0 for substring checks: 26.8 rejects has(String, String).
CREATE VIEW IF NOT EXISTS arshin.electro AS
WITH upperUTF8(mit_title) AS t
SELECT *
FROM arshin.poverki
WHERE (positionUTF8(t, 'ЭЛЕКТР') > 0 AND positionUTF8(t, 'ЭНЕРГ') > 0)
   OR (positionUTF8(t, 'ЭНЕРГ') > 0
       AND (positionUTF8(t, 'СЧЕТЧИК') > 0 OR positionUTF8(t, 'СЧЁТЧИК') > 0 OR positionUTF8(t, 'ВАТТ-ЧАС') > 0)
       AND positionUTF8(t, 'ТЕПЛ') = 0)
   OR ((positionUTF8(t, 'СЧЕТЧИК') > 0 OR positionUTF8(t, 'СЧЁТЧИК') > 0) AND positionUTF8(t, 'СТАТИЧ') > 0)
   OR ((positionUTF8(t, 'СЧЕТЧИК') > 0 OR positionUTF8(t, 'СЧЁТЧИК') > 0) AND positionUTF8(t, 'ФАЗ') > 0);

-- Last verification per (serial number, GSI number) pair — convenience view.
CREATE VIEW IF NOT EXISTS arshin.last_poverka AS
SELECT
    mi_number,
    mit_number,
    max(verification_date)                        AS last_date,
    argMax(valid_date, verification_date)         AS valid_until,
    argMax(org_title, verification_date)          AS last_verifier,
    argMax(result_docnum, verification_date)      AS last_doc,
    count()                                       AS records
FROM arshin.poverki
GROUP BY mi_number, mit_number;
