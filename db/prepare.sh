#!/usr/bin/env bash
# Generate config/users.d/arshin.xml from config/users.d/arshin.xml.tpl + .env.
#
#   cp .env.example .env    # fill in ARSHIN_PASSWORD (and CLICKHOUSE_PASSWORD)
#   ./prepare.sh
#
# The generated file is chmod 644 on purpose: the server inside the container
# runs as uid 101 and fails to start when it cannot read the user config.
set -euo pipefail
cd "$(dirname "$0")"

ENV_FILE="${1:-${ENV_FILE:-.env}}"
TPL="config/users.d/arshin.xml.tpl"
OUT="config/users.d/arshin.xml"

die() {
    echo "ERROR: $*" >&2
    exit 1
}

# Read a variable from the env file: last assignment wins, surrounding
# whitespace and quotes are stripped.
env_get() {
    local line value
    line=$(grep -E "^[[:space:]]*${1}[[:space:]]*=" "$ENV_FILE" | tail -n 1 || true)
    value=${line#*=}
    value=${value#"${value%%[![:space:]]*}"}
    value=${value%"${value##*[![:space:]]}"}
    value=${value#\"}
    value=${value%\"}
    value=${value#\'}
    value=${value%\'}
    printf '%s' "$value"
}

[[ -f "$ENV_FILE" ]] || die "$ENV_FILE not found (copy .env.example to .env and fill it in)"
[[ -f "$TPL" ]] || die "$TPL not found"

ARSHIN_PASSWORD=$(env_get ARSHIN_PASSWORD)
[[ -n "$ARSHIN_PASSWORD" ]] || die "ARSHIN_PASSWORD must be set in $ENV_FILE"

# XML-escape the password (inside the single-quoted sed scripts \& is a
# literal '&', so bash/sed replacement quirks cannot corrupt the value).
xml_esc=$(printf '%s' "$ARSHIN_PASSWORD" |
    sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g')

# Insert the password by splitting the template on the placeholder instead of
# pattern substitution: bash 5.2+ treats '&' in a replacement as the matched
# text, which would corrupt passwords containing & < >.
tpl=$(<"$TPL")
[[ "$tpl" == *'__ARSHIN_PASSWORD__'* ]] || die "placeholder __ARSHIN_PASSWORD__ missing in $TPL"
printf '%s%s%s\n' \
    "${tpl%__ARSHIN_PASSWORD__*}" "$xml_esc" "${tpl##*__ARSHIN_PASSWORD__}" >"$OUT"
chmod 644 "$OUT"
echo "wrote $OUT from $TPL (password taken from $ENV_FILE)"
