#!/usr/bin/env bats
# `smoking-pi cloud access` with the real OpenTofu and Cloudflare provider,
# against the fake of Cloudflare's API in shared/cloud/cloudflare/tests and a
# simulated ssh (fake_ssh.sh): no network, no account and no token. As in
# cloud.bats, the provider comes from TF_PLUGIN_CACHE_DIR (CONTRIBUTING.md,
# "Development workflow"). Without it, or without tofu, the tests that need them
# are skipped, and fail in CI.
# Run from the repo: bats cli/tests/access.bats

setup() {
    REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
    CLI="$REPO/cli/smoking-pi"
    TOKEN="NotARealToken$(printf 'x%.0s' {1..27})"
    ACCOUNT=0123456789abcdef0123456789abcdef ZONE=fedcba9876543210fedcba9876543210
    NAME=grafana.example.com
    CHOSEN=(--team example --email you@example.com --account-id "$ACCOUNT" --zone-id "$ZONE")
    REAL_TOFU="$(command -v tofu || true)"
    REAL_PYTHON="$(command -v python3)"
    # What Cloudflare was asked, every program with its arguments, and whether a
    # connector runs the tunnel.
    LOG="$BATS_TEST_TMPDIR/requests"
    export HOME="$BATS_TEST_TMPDIR/me" CALLS="$BATS_TEST_TMPDIR/calls" CONNECTOR="$BATS_TEST_TMPDIR/connector"
    export SSH_LOG="$BATS_TEST_TMPDIR/ssh" SIM="$BATS_TEST_TMPDIR/lead" SIM_ADDR=192.0.2.7
    unset XDG_STATE_HOME XDG_CACHE_HOME SUDO_USER CLOUDFLARE_API_TOKEN CLOUDFLARE_API_KEY CLOUDFLARE_EMAIL \
        CLOUDFLARE_BASE_URL SIM_ENABLE SMOKING_PI_ENV_FILE SMOKING_PI_PACKAGED SMOKING_PI_VERSION SMOKING_PI_EDITION
    STATES="$HOME/.local/state/smoking-pi/cloud-access"
    : > "$LOG"; : > "$CALLS"

    # The tree as the package installs it: this user cannot write to it.
    export SMOKING_PI_HOME="$BATS_TEST_TMPDIR/opt"
    mkdir -p "$SMOKING_PI_HOME/shared/cloud/hetzner/keep" "$SMOKING_PI_HOME/shared/cloud/cloudflare" "$HOME" "$SIM" bin
    cp "$REPO/shared/cloud/hetzner/keep/versions.tf" "$SMOKING_PI_HOME/shared/cloud/hetzner/keep/"
    cp "$REPO"/shared/cloud/cloudflare/{*.tf,.terraform.lock.hcl} "$SMOKING_PI_HOME/shared/cloud/cloudflare/"
    chmod -R a-w "$SMOKING_PI_HOME"
    ssh-keygen -q -t ed25519 -N '' -f "$SIM/hostkey"
    printf '%s\n' "system debian:13" "sudo yes" > "$SIM/base"
    echo lead > "$SIM/role"

    mkdir -p "$BATS_TEST_TMPDIR/bin"
    cd "$BATS_TEST_TMPDIR/bin"
    # Each plan that is applied is kept. TOFU_INT: Ctrl-C, once Cloudflare was
    # asked for this.
    cat > tofu <<STUB
#!/bin/sh
echo "tofu \$*" >> "$CALLS"
case "\$*" in *" apply -json "*)
    for plan; do :; done; cp "\$plan" "$BATS_TEST_TMPDIR/plan.\$\$"
    if [ -n "\$TOFU_INT" ]; then
        trap : INT
        "$REAL_TOFU" "\$@" &
        until grep -q "\$TOFU_INT" "$LOG"; do sleep 0.05; done
        kill -INT \$PPID
        wait; wait; exit
    fi ;;
esac
exec "${REAL_TOFU:-false}" "\$@"
STUB
    printf '#!/bin/sh\necho "python3 $*" >> "%s"\nexec "%s" "$@"\n' "$CALLS" "$REAL_PYTHON" > python3
    printf '#!/bin/sh\necho "ssh $*" >> "%s"\nexec "%s" "$@"\n' "$CALLS" "$REPO/cli/tests/fake_ssh.sh" > ssh
    chmod +x tofu python3 ssh
    PATH="$BATS_TEST_TMPDIR/bin:$PATH"
    cd "$BATS_TEST_TMPDIR"
}

teardown() {
    [ -z "${FAKE_PID:-}" ] || kill "$FAKE_PID" 2>/dev/null || true
    chmod -R u+rwX "$BATS_TEST_TMPDIR" 2>/dev/null || true
}

# cloudflare [OPTIONS]: a new account with one domain (fake_cloudflare.py).
cloudflare() {
    local missing=""
    [ -n "$REAL_TOFU" ] || missing="OpenTofu is not installed"
    [ -d "${TF_PLUGIN_CACHE_DIR:-/nonexistent}/registry.opentofu.org/cloudflare/cloudflare" ] || missing="${missing:-TF_PLUGIN_CACHE_DIR does not hold the provider}"
    if [ -n "$missing" ]; then
        [ -z "${CI:-}" ] || { echo "$missing"; return 1; }
        skip "$missing"
    fi
    PYTHONDONTWRITEBYTECODE=1 "$REAL_PYTHON" "$REPO/shared/cloud/cloudflare/tests/fake_cloudflare.py" \
        --token "$TOKEN" --log "$LOG" --connector "$CONNECTOR" --failing "$BATS_TEST_TMPDIR/failing" "$@" > "$BATS_TEST_TMPDIR/endpoint" 3>&- &
    FAKE_PID=$!
    for _ in $(seq 100); do [ ! -s "$BATS_TEST_TMPDIR/endpoint" ] || break; sleep 0.1; done
    CLOUDFLARE_BASE_URL="$(cat "$BATS_TEST_TMPDIR/endpoint")"
    export CLOUDFLARE_BASE_URL
}

access() { CLOUDFLARE_API_TOKEN="$TOKEN" run "$CLI" cloud access "$@" < /dev/null; }

# created [ARGS]: the name, as the first `apply` makes it.
created() {
    access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME" "$@"
    exits 0
}

exits() { [ "$status" -eq "$1" ] || { echo "exit $status, output: $output"; false; }; }

says() { [[ "$output" == *"$1"* ]] || { printf 'not said: %s\n--- output:\n%s\n' "$1" "$output"; false; }; }

says_not() { [[ "$output" != *"$1"* ]] || { printf 'said: %s\n--- output:\n%s\n' "$1" "$output"; false; }; }

# changed LINE...: what Cloudflare was asked to change, and no more, in order.
changed() {
    local got want
    want="$(printf '%s\n' "$@")"
    got="$(sed -E '/^GET /d; s#/client/v4/(accounts|zones)/[0-9a-f]+/##; s#\?.*##; s#[0-9a-f-]{36}#ID#' "$LOG")"
    [ "$got" = "$want" ] || { printf 'wanted:\n%s\n--- got:\n%s\n' "$want" "$got"; false; }
}

not_asked() { [ ! -s "$LOG" ] || { cat "$LOG"; false; }; }

aud() { "$REAL_PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1]))["outputs"]["aud"]["value"])' "$STATES/$NAME/cloudflare/terraform.tfstate"; }

@test "cloud access plan: what it would create, for whom, and nothing is created" {
    cloudflare
    access plan "$NAME" "${CHOSEN[@]}" --email Second@Example.com
    exits 0
    [ "$output" = "https://grafana.example.com, behind Cloudflare Access
  login       example.cloudflareaccess.com
  let in      second@example.com, you@example.com, and nobody else
  behind it   http://grafana:3000 on the lead, through a tunnel
OpenTofu would, at Cloudflare:
  create      Access policy, Access application, tunnel, the tunnel's route, DNS record
Nothing was created or changed. To do it: smoking-pi cloud access apply grafana.example.com --team example --email you@example.com --account-id $ACCOUNT --zone-id $ZONE --email Second@Example.com" ] || { echo "$output"; false; }
    grep -q '^GET ' "$LOG"
    changed ""
    [ ! -e "$STATES/$NAME/cloudflare/terraform.tfstate" ]
}

@test "cloud access apply: the login first, the DNS record last, and then what to type on the lead" {
    cloudflare
    created
    changed "POST access/policies" "POST access/apps" "POST cfd_tunnel" "PUT cfd_tunnel/ID/configurations" "POST dns_records"
    says "sudo smoking-pi tunnel enable grafana.example.com --team example"
    says "sudo smoking-pi tunnel sso $(aud)"
    [ ! -e "$SSH_LOG" ]
}

@test "cloud access apply: the same command again changes nothing and asks nothing" {
    cloudflare
    created
    : > "$LOG"
    access apply "$NAME"
    exits 0
    says "OpenTofu would change nothing"
    says "sudo smoking-pi tunnel enable grafana.example.com --team example"
    grep -q '^GET ' "$LOG"
    changed ""
}

@test "cloud access apply --email: the list given is the whole list, and only the policy changes" {
    cloudflare
    created
    : > "$LOG"
    access apply "$NAME" --email another@example.com --confirm "$NAME"
    exits 0
    says "let in      another@example.com, and nobody else"
    says "update      Access policy"
    changed "PUT access/policies/ID"
}

@test "cloud access apply: nothing without the name as the answer" {
    cloudflare
    access apply "$NAME" "${CHOSEN[@]}"
    exits 1
    says "add --confirm $NAME"
    access apply "$NAME" "${CHOSEN[@]}" --confirm other.example.com
    exits 1
    access apply "$NAME" "${CHOSEN[@]}" --yes
    exits 2
    changed ""
    command -v script >/dev/null || skip "no script(1) for a terminal"
    CLOUDFLARE_API_TOKEN="$TOKEN" run script -qec "'$CLI' cloud access apply $NAME ${CHOSEN[*]}" /dev/null <<< "yes"
    says "That is not $NAME. Nothing was changed."
    changed ""
    [ ! -e "$STATES/$NAME/draft" ]
    CLOUDFLARE_API_TOKEN="$TOKEN" run script -qec "'$CLI' cloud access apply $NAME ${CHOSEN[*]}" /dev/null <<< "$NAME"
    exits 0
    grep -q '^POST .*/dns_records' "$LOG"
}

@test "cloud access apply --lead: the lead gets the tunnel's token on standard input, and then the tag" {
    cloudflare
    created --lead operator@192.0.2.7
    says "On operator@192.0.2.7: smoking-pi tunnel enable grafana.example.com --team example"
    grep -c "smoking-pi tunnel" "$CALLS" | grep -qx 2
    grep "smoking-pi tunnel" "$CALLS" | tail -n 1 | grep -q "sudo -n smoking-pi tunnel sso $(aud)$"
    # The token of this tunnel, as `tunnel enable` takes one, and nothing else.
    local given; given="$(grep -l '^eyJ' "$SSH_LOG".stdin.*)"
    [ "$(wc -l < "$given")" = 1 ]
    tr -d '\n' < "$given" | bash -c '. "$1"; tunnel_token_valid' _ "$REPO/cli/lib/tunnel.sh"
    base64 -d "$given" | grep -q "\"a\": \"$ACCOUNT\", \"t\": \"$(sed -n 's/.*"tunnel_id": "\([^"]*\)".*/\1/p' "$STATES/$NAME/cloudflare/terraform.tfstate" | head -n 1)\""
    says "smoking-pi tunnel check $NAME --team example"
}

@test "cloud access apply --lead: a lead that does not let us in is said before Cloudflare is asked to change" {
    cloudflare
    touch "$SIM/down"
    access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME" --lead operator@192.0.2.7
    exits 1
    says "Nothing was changed"
    rm "$SIM/down"
    sed -i 's/sudo yes/sudo no/' "$SIM/base"
    access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME" --lead operator@192.0.2.7
    exits 1
    says "sudo without a password"
    changed ""
}

@test "cloud access apply --lead: a name that does not ask for the login yet exits 4, and the tag is not set" {
    cloudflare
    SIM_ENABLE=4 access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME" --lead operator@192.0.2.7
    exits 4
    says "the login of another team"
    says "the same command goes on from here"
    if grep -q "tunnel sso" "$CALLS"; then false; fi
    access apply "$NAME" --lead operator@192.0.2.7
    exits 0
    grep -q "tunnel sso" "$CALLS"
}

@test "cloud access apply --lead: a host that cannot run 'tunnel enable' is said before Cloudflare is asked to change" {
    cloudflare
    refused() {
        access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME" --lead operator@192.0.2.7
        exits 1
        says "$1"
        says "Nothing was changed at Cloudflare"
        changed ""
    }
    rm "$SIM/role"; refused "no Smoking Pi"
    echo probe > "$SIM/role"; refused "the role probe"
    echo all > "$SIM/role"; echo standard > "$SIM/edition"; refused "the standard edition"
    rm "$SIM/edition"; touch "$SIM/no_tunnel_sso"; refused "upgrade it first"
    # Pair: a lead that also measures has the role all.
    rm "$SIM/no_tunnel_sso"
    created --lead operator@192.0.2.7
}

@test "cloud access: no secret in a state, a plan, a file, an argument or the output" {
    cloudflare
    created --lead operator@192.0.2.7
    local all="$output" given secret found
    access plan "$NAME"; all+="$output"
    given="$(grep -h '^eyJ' "$SSH_LOG".stdin.*)"
    secret="$(base64 -d <<< "$given" | sed 's/.*"s": "\([^"]*\)".*/\1/')"
    [ "${#secret}" -gt 20 ]
    # A plan is a zip archive.
    for found in plan.*; do "$REAL_PYTHON" -m zipfile -e "$found" "unzipped/$found"; done
    for found in "$TOKEN" "$given" "$secret"; do
        if grep -rF -- "$found" "$HOME" unzipped "$CALLS" "$SSH_LOG" "$SSH_LOG.env" <(echo "$all"); then false; fi
    done
    # Pair: they are where they have to be.
    grep -rqF -- "$given" "$SSH_LOG".stdin.*
    grep -rqF you@example.com "$HOME"
    grep -rqF "$ACCOUNT" unzipped
}

@test "cloud access apply: what the token may not do stops it with the login in place, and the next run goes on" {
    cloudflare --denied dns_records
    access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME"
    exits 1
    says "three permissions"
    changed ""
    kill "$FAKE_PID"
    cloudflare --denied tunnels
    access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME"
    exits 1
    says "Access application created"
    says "The same command again goes on from there"
    changed "POST access/policies" "POST access/apps" "POST cfd_tunnel"
}

@test "cloud access apply: Ctrl-C keeps what was made, and the same command finishes" {
    cloudflare
    TOFU_INT='^POST .*/access/apps' access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME"
    exits 1
    says "Stopped."
    if grep -q '^POST .*/dns_records' "$LOG"; then false; fi
    access apply "$NAME" --confirm "$NAME"
    exits 0
    [ "$(grep -c '^POST .*/access/apps' "$LOG")" = 1 ]
    [ "$(grep -c '^POST .*/dns_records' "$LOG")" = 1 ]
}

@test "cloud access apply: a name with a DNS record of somebody else is refused before anything is made" {
    cloudflare
    "$REAL_PYTHON" - "$TOKEN" "$ZONE" "$NAME" <<'PY'
import json, os, sys, urllib.request
token, zone, name = sys.argv[1:]
urllib.request.urlopen(urllib.request.Request(
    f"{os.environ['CLOUDFLARE_BASE_URL']}/zones/{zone}/dns_records",
    json.dumps({"name": name, "type": "A", "content": "192.0.2.1"}).encode(),
    {"Authorization": f"Bearer {token}"}))
PY
    : > "$LOG"
    access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME"
    exits 1
    says "already has a DNS record"
    changed ""
    grep -q "dns_records?name.exact=$NAME$" "$LOG"
    # Pair: a record with another name is no reason, also when the filter is ignored.
    access apply other.example.com "${CHOSEN[@]}" --confirm other.example.com
    exits 0
}

@test "cloud access destroy: the DNS record goes first and the login after the tunnel" {
    cloudflare
    created
    : > "$LOG"
    access destroy "$NAME" --confirm "$NAME"
    exits 0
    changed "DELETE dns_records/ID" "DELETE cfd_tunnel/ID/configurations" "DELETE cfd_tunnel/ID" "DELETE access/apps/ID" "DELETE access/policies/ID"
    [ ! -e "$STATES/$NAME" ]
    access destroy "$NAME" --confirm "$NAME"
    exits 1
    says "no state of $NAME"
}

@test "cloud access destroy: with the connector on, the name goes and the login stays until it is off" {
    cloudflare
    created --lead operator@192.0.2.7
    : > "$LOG"
    access destroy "$NAME" --confirm "$NAME"
    exits 1
    says "sudo smoking-pi tunnel disable"
    says "DNS record deleted"
    if grep -q '^DELETE .*/access/' "$LOG"; then false; fi
    rm "$CONNECTOR"
    access destroy "$NAME" --confirm "$NAME"
    exits 0
    grep -q '^DELETE .*/access/apps/' "$LOG"
}

# deleted_by_hand KIND: somebody deletes it at Cloudflare, with a token of theirs.
deleted_by_hand() {
    local id; id="$("$REAL_PYTHON" -c 'import json, sys
print(*(r["instances"][0]["attributes"]["id"] for r in json.load(open(sys.argv[1]))["resources"] if r["type"] == sys.argv[2]))' "$STATES/$NAME/cloudflare/terraform.tfstate" "$1")"
    curl -fsS -X DELETE -H "Authorization: Bearer $TOKEN" "$CLOUDFLARE_BASE_URL/$2/$id" >/dev/null
}

@test "cloud access: after somebody deleted the tunnel, destroy finishes and apply makes another" {
    local gone
    for gone in deleted_at 404; do
        cloudflare --gone "$gone"
        created
        deleted_by_hand cloudflare_zero_trust_tunnel_cloudflared "accounts/$ACCOUNT/cfd_tunnel"
        : > "$LOG"
        # Before a person confirms, they are told, and the state stays as it was.
        cp "$STATES/$NAME/cloudflare/terraform.tfstate" before
        access plan "$NAME"
        exits 0
        says "create      tunnel, the tunnel's route"
        access destroy "$NAME"
        exits 1
        says "This deletes, in this order: DNS record, Access application, Access policy."
        access apply "$NAME"
        exits 1
        cmp before "$STATES/$NAME/cloudflare/terraform.tfstate"
        changed ""
        access apply "$NAME" --confirm "$NAME"
        exits 0
        changed "POST cfd_tunnel" "PUT cfd_tunnel/ID/configurations" "PUT dns_records/ID"
        deleted_by_hand cloudflare_zero_trust_tunnel_cloudflared "accounts/$ACCOUNT/cfd_tunnel"
        : > "$LOG"
        access destroy "$NAME" --confirm "$NAME"
        exits 0
        changed "DELETE dns_records/ID" "DELETE access/apps/ID" "DELETE access/policies/ID"
        [ ! -e "$STATES/$NAME" ]
        kill "$FAKE_PID"
        : > "$LOG"
    done
}

# As a run that was killed while Cloudflare created it.
without_dns_record() {
    "$REAL_PYTHON" - "$STATES/$NAME/cloudflare/terraform.tfstate" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
state["resources"] = [r for r in state["resources"] if r["type"] != "cloudflare_dns_record"]
json.dump(state, open(sys.argv[1], "w"))
PY
}

@test "cloud access destroy: a DNS record that is not in the state is said" {
    cloudflare
    created
    without_dns_record
    access destroy "$NAME" --confirm "$NAME"
    exits 1
    says "Cloudflare still has a DNS record with that name"
    says_not "Cloudflare has no DNS record"
}

@test "cloud access: a tunnel lookup that fails changes no state" {
    cloudflare
    created
    cp "$STATES/$NAME/cloudflare/terraform.tfstate" before
    : > "$LOG"
    local code command
    for code in 500 403; do
        echo "$code /cfd_tunnel/" > failing
        for command in plan "apply --confirm $NAME" "destroy --confirm $NAME"; do
            # shellcheck disable=SC2086
            access ${command%% *} "$NAME" $([ "$command" = plan ] || echo "${command#* }")
            exits 1
            says "$code"
            cmp before "$STATES/$NAME/cloudflare/terraform.tfstate"
        done
    done
    changed ""
}

@test "cloud access destroy: when only the last look at Cloudflare fails, the same command finishes" {
    cloudflare
    created
    echo "500 name.exact" > failing
    access destroy "$NAME" --confirm "$NAME"
    exits 1
    says "DNS record deleted"
    rm failing
    access destroy "$NAME" --confirm "$NAME"
    exits 0
    says "Cloudflare has no DNS record with that name"
    [ ! -e "$STATES/$NAME" ]
}

@test "cloud access apply: after a run that was killed before the DNS record was in the state, it says the way out" {
    cloudflare
    created
    cp "$STATES/$NAME/cloudflare/terraform.tfstate" whole
    without_dns_record
    access apply "$NAME" --confirm "$NAME"
    exits 1
    says "If a run of this command was cut here, delete the record in Cloudflare's dashboard, and run it again."
    # What it says to do.
    cp "$STATES/$NAME/cloudflare/terraform.tfstate" cut
    cp whole "$STATES/$NAME/cloudflare/terraform.tfstate"
    deleted_by_hand cloudflare_dns_record "zones/$ZONE/dns_records"
    cp cut "$STATES/$NAME/cloudflare/terraform.tfstate"
    access apply "$NAME" --confirm "$NAME"
    exits 0
    access plan "$NAME"
    says "OpenTofu would change nothing"
}

@test "cloud access destroy: the state is not forgotten without the name, even when Cloudflare has nothing" {
    cloudflare
    created
    kill "$FAKE_PID"
    cloudflare
    access destroy "$NAME"
    exits 1
    says "Cloudflare has nothing of what this machine created"
    says "add --confirm $NAME"
    grep -q cloudflare_dns_record "$STATES/$NAME/cloudflare/terraform.tfstate"
    access destroy "$NAME" --confirm "$NAME"
    exits 0
    [ ! -e "$STATES/$NAME" ]
}

@test "cloud access apply: a name outside the domain of --zone-id stops before the lead" {
    cloudflare
    access apply grafana.example.net "${CHOSEN[@]}" --confirm grafana.example.net --lead operator@192.0.2.7
    exits 1
    says "has none named grafana.example.net"
    if grep "tunnel enable" "$SSH_LOG"; then false; fi
    # Nothing to change now, and still not right.
    access apply grafana.example.net
    exits 1
    says "has none named grafana.example.net"
    access plan grafana.example.net
    exits 1
    says "has none named grafana.example.net"
    : > "$LOG"
    access destroy grafana.example.net --confirm grafana.example.net
    exits 0
    grep -q '^DELETE .*/dns_records/' "$LOG"
}

@test "cloud access: another account or domain is refused while the name is in the first one" {
    cloudflare
    created
    : > "$LOG"
    access apply "$NAME" --zone-id 00000000000000000000000000000000 --confirm "$NAME"
    exits 1
    says "cloud access destroy $NAME"
    not_asked
}

@test "cloud access: what is wrong is said before the token, and Cloudflare is not asked" {
    cloudflare
    local case
    run "$CLI" cloud access < /dev/null
    exits 2
    for case in "apply" "apply not_a_name" "apply $NAME --team example" "apply $NAME --bypass" "destroy $NAME" "plan $NAME --confirm $NAME"; do
        # shellcheck disable=SC2086
        run "$CLI" cloud access $case < /dev/null
        [ "$status" -ne 0 ] || { echo "$case"; false; }
        says_not "API token"
    done
    run "$CLI" cloud access apply "$NAME" "${CHOSEN[@]}" "eyJhIjoiMDEyMyJ9" < /dev/null
    exits 2
    says "Not as an argument"
    run "$CLI" cloud access apply "$NAME" "${CHOSEN[@]}" < /dev/null
    exits 2
    says "No Cloudflare API token"
    CLOUDFLARE_API_TOKEN=0123456789abcdef0123456789abcdef01234 run "$CLI" cloud access apply "$NAME" "${CHOSEN[@]}" < /dev/null
    exits 2
    says "That is not a Cloudflare API token"
    not_asked
}

@test "cloud access: a policy for a domain or for nobody is refused, with nothing created" {
    cloudflare
    local email
    for email in @example.com "*@example.com" everyone; do
        access apply "$NAME" --team example --email "$email" --account-id "$ACCOUNT" --zone-id "$ZONE" --confirm "$NAME"
        exits 1
        says "whole email address of a person"
    done
    access apply "$NAME" --team example --account-id "$ACCOUNT" --zone-id "$ZONE" --confirm "$NAME"
    exits 1
    says "--email ADDRESS"
    changed ""
}

@test "cloud access: an address is what was typed, and OpenTofu evaluates nothing in it" {
    cloudflare
    local email
    for email in 'a%{if(true)}b@example.com%{endif}' 'a${1+1}@example.com' 'a$${b}@example.com'; do
        access apply "$NAME" --team example --email "$email" --account-id "$ACCOUNT" --zone-id "$ZONE" --confirm "$NAME"
        # Refused, or let in exactly as shown.
        [ "$status" = 1 ] || grep -qF "\"$email\"" "$STATES/$NAME/cloudflare/terraform.tfstate"
    done
    if grep -E '"(ab|a2)@example.com"' "$STATES/$NAME/cloudflare/terraform.tfstate"; then false; fi
    grep -qF 'a$${b}@example.com' "$STATES/$NAME/cloudflare/terraform.tfstate"
}

@test "cloud access: a global API key in the environment does not take the token's place" {
    cloudflare
    CLOUDFLARE_API_KEY="$(printf 'f%.0s' {1..37})" CLOUDFLARE_EMAIL=you@example.com CLOUDFLARE_API_TOKEN="$TOKEN" \
        run "$CLI" cloud access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME" < /dev/null
    exits 0
    grep -q '^POST ' "$LOG"
    if grep X-Auth- "$LOG"; then false; fi
}

@test "cloud access: two runs for one name do not overlap" {
    cloudflare
    mkdir -p "$STATES"
    exec 8>> "$STATES/$NAME.lock"
    flock -n 8
    access apply "$NAME" "${CHOSEN[@]}" --confirm "$NAME" 8>&-
    exits 1
    says 'Another "smoking-pi cloud access" is at work'
}
