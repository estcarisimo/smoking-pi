#!/usr/bin/env bats
# generate-passwords.sh, which every edition's setup.sh (and so every
# `smoking-pi install`) runs first: it writes the secrets and must never
# print one. Until 2.15.8 it printed every password and token of the new
# install to the terminal, a few lines above install's own "not printed".
#   bats packaging/tests/generate-passwords.bats

setup() {
    REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
    SCRIPT="$REPO/shared/scripts/generate-passwords.sh"
    # No timedatectl here: the timezone falls back to UTC, not the host's.
    mkdir -p "$BATS_TEST_TMPDIR/bin"
    printf '#!/bin/sh\nexit 1\n' > "$BATS_TEST_TMPDIR/bin/timedatectl"
    chmod +x "$BATS_TEST_TMPDIR/bin/timedatectl"
    export PATH="$BATS_TEST_TMPDIR/bin:$PATH"
    # Nor the machine's /etc: an empty one, unless a test fills it.
    export SMOKING_PI_HOST_ETC="$BATS_TEST_TMPDIR/etc"
    mkdir -p "$SMOKING_PI_HOST_ETC"
}

# Every non-empty value the script put where its edition's template had an
# empty one or a default: the generated secrets, whatever their names.
generated_values() {
    local template="$1" env="$2" key value
    while IFS='=' read -r key value; do
        case "$key" in ""|\#*) continue ;; esac
        [ -n "$value" ] || continue
        grep -qxF "$key=$value" "$template" || printf '%s\n' "$value"
    done < "$env"
}

check_edition() {
    local edition="$1" env="$BATS_TEST_TMPDIR/$1.env"
    run bash "$SCRIPT" --edition "$edition" --target-dir "$REPO/editions/$edition" --env-file "$env"
    [ "$status" -eq 0 ]
    [ -f "$env" ]
    # 0600 from the start is not observable here; 0600 at the end is.
    [ "$(stat -c %a "$env" 2>/dev/null || stat -f %Lp "$env")" = 600 ]
    local value found=0
    while IFS= read -r value; do
        # Short values (UTC, a port) are not secrets and could match text.
        [ "${#value}" -ge 16 ] || continue
        found=$((found + 1))
        if [[ "$output" == *"$value"* ]]; then
            echo "a generated value is in the output: ${value:0:4}..." >&2
            return 1
        fi
    done < <(generated_values "$REPO/editions/$edition/.env.template" "$env")
    echo "$found"
}

@test "pro: no generated secret is printed" {
    run check_edition pro
    [ "$status" -eq 0 ]
    # Nine secrets on InfluxDB: a count of zero would mean the check
    # compared nothing, and passed for that reason.
    [ "$output" -ge 9 ]
}

@test "pro: the output names the command that shows the secrets" {
    run bash "$SCRIPT" --edition pro --target-dir "$REPO/editions/pro" --env-file "$BATS_TEST_TMPDIR/e"
    [ "$status" -eq 0 ]
    [[ "$output" == *"smoking-pi passwords --show-secrets"* ]]
    # The old ending told a package install to run `docker compose up -d`.
    [[ "$output" != *"docker compose up"* ]]
}

@test "standard: no generated secret is printed" {
    run check_edition standard
    [ "$status" -eq 0 ]
    [ "$output" -ge 4 ]
}

@test "basic: runs and prints no secret (it generates none)" {
    run check_edition basic
    [ "$status" -eq 0 ]
}

@test "pro and standard: no generated secret starts with a dash (influx setup reads one as an option)" {
    # The random bytes whose base64 is all '+', so every '-' there can be.
    cat > "$BATS_TEST_TMPDIR/bin/openssl" <<'SH'
#!/bin/sh
[ "$2" = -base64 ] || { printf '%064d\n' 0; exit 0; }
for _ in $(seq "$3"); do printf '\373\357\276'; done | head -c "$3" | base64
SH
    chmod +x "$BATS_TEST_TMPDIR/bin/openssl"
    local edition
    for edition in pro standard; do
        run bash "$SCRIPT" --edition "$edition" --target-dir "$REPO/editions/$edition" --env-file "$BATS_TEST_TMPDIR/e"
        [ "$status" -eq 0 ]
        run grep -cE '^[A-Z_]+=-' "$BATS_TEST_TMPDIR/e"
        [ "$output" = 0 ]
        grep -qxE 'POSTGRES_PASSWORD=_-{31}' "$BATS_TEST_TMPDIR/e"
    done
}

@test "the zone comes from /etc/localtime on a host without /etc/timezone or timedatectl (Ubuntu 26.04)" {
    ln -s ../usr/share/zoneinfo/America/Chicago "$SMOKING_PI_HOST_ETC/localtime"
    run bash "$SCRIPT" --edition pro --target-dir "$REPO/editions/pro" --env-file "$BATS_TEST_TMPDIR/e"
    [ "$status" -eq 0 ]
    grep -qx 'TZ=America/Chicago' "$BATS_TEST_TMPDIR/e"
}

@test "an empty /etc/timezone directory (an older Docker mount's) is not read as a zone" {
    mkdir "$SMOKING_PI_HOST_ETC/timezone"
    ln -s /usr/share/zoneinfo/Europe/Madrid "$SMOKING_PI_HOST_ETC/localtime"
    run bash "$SCRIPT" --edition pro --target-dir "$REPO/editions/pro" --env-file "$BATS_TEST_TMPDIR/e"
    [ "$status" -eq 0 ]
    grep -qx 'TZ=Europe/Madrid' "$BATS_TEST_TMPDIR/e"
}

@test "with nothing to read, the zone is UTC" {
    run bash "$SCRIPT" --edition pro --target-dir "$REPO/editions/pro" --env-file "$BATS_TEST_TMPDIR/e"
    [ "$status" -eq 0 ]
    grep -qx 'TZ=UTC' "$BATS_TEST_TMPDIR/e"
}
