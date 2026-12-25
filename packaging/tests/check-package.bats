#!/usr/bin/env bats
# check-package.sh --fill-env: the placeholder written into a template's
# empty keys, for the two places that render the compose files from a filled
# template (the package check itself and ci.yml's compose-config job).
# v2.68.0-rc.1 failed on every host because one of them wrote `dummy` into
# the address a port is published on.

setup() {
    ROOT="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
    CHECK="$ROOT/packaging/tests/check-package.sh"
}

@test "only an empty key with no type is filled; every other line is unchanged" {
    cat > "$BATS_TEST_TMPDIR/template" <<'T'
## Section
# A comment.
FREE=
IPV6_TEXT=
#: secret install
PASSWORD=
#: ipv4
ADDRESS=
#: secret url
HOOK=
#: int min=1
COUNT=
#: ipv4
SET=192.0.2.1
T
    run "$CHECK" --fill-env "$BATS_TEST_TMPDIR/template"
    [ "$status" -eq 0 ]
    [ "$output" = "$(sed -E 's/^(FREE|IPV6_TEXT|PASSWORD)=$/&dummy/' "$BATS_TEST_TMPDIR/template")" ]
}

@test "the shipped templates get a password and no listen address" {
    for edition in basic standard pro; do
        "$CHECK" --fill-env "$ROOT/editions/$edition/.env.template" > "$BATS_TEST_TMPDIR/$edition"
    done
    grep -qx 'POSTGRES_PASSWORD=dummy' "$BATS_TEST_TMPDIR/pro"
    grep -qx 'SMOKING_PI_LISTEN_ADDRESS=' "$BATS_TEST_TMPDIR/pro"
    grep -qx 'FLEET_LEAD_LISTEN_ADDRESS=' "$BATS_TEST_TMPDIR/pro"
}

@test "a last line with no newline is still filled" {
    printf 'SET=1\nLAST=' > "$BATS_TEST_TMPDIR/template"
    run "$CHECK" --fill-env "$BATS_TEST_TMPDIR/template"
    [ "$output" = $'SET=1\nLAST=dummy' ]
}

@test "a template that is not there fails with its path" {
    run "$CHECK" --fill-env "$BATS_TEST_TMPDIR/none"
    [ "$status" -eq 2 ]
    [[ "$output" == *"no template at $BATS_TEST_TMPDIR/none"* ]]
}
