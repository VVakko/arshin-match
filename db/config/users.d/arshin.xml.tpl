<?xml version="1.0"?>
<!--
  Template for the arshin user. ./prepare.sh replaces the password placeholder
  (the double-underscore token in the <password> element) with the value from
  .env and writes arshin.xml next to this file. The generated arshin.xml must
  stay world-readable (644): the server runs as uid 101 inside the container
  and refuses to open its ports otherwise.

  Grants follow the CLI<->DB contract (AGENTS.md): SELECT/INSERT over HTTP
  plus CREATE/DROP in the single arshin database. EXCHANGE TABLES has no
  dedicated privilege in ClickHouse — like RENAME, it is permitted by
  SELECT + CREATE + INSERT + DROP on both tables. Access to system.* is
  always allowed, so has_table()/system.parts checks need no extra grants.
-->
<clickhouse>
    <users>
        <arshin>
            <password>__ARSHIN_PASSWORD__</password>
            <!-- Adjust to the networks the CLI machine lives in. -->
            <networks>
                <ip>192.168.0.0/16</ip>
                <ip>10.0.0.0/8</ip>
                <ip>172.16.0.0/12</ip>
            </networks>
            <profile>default</profile>
            <quota>default</quota>
            <grants>
                <query>GRANT SELECT, INSERT, CREATE, DROP ON arshin.* TO arshin</query>
            </grants>
        </arshin>
    </users>
</clickhouse>
