#!/usr/bin/env bats
# `smoking-pi cloud` with the real OpenTofu and Hetzner provider, against the
# fake of Hetzner's API in shared/cloud/hetzner/tests: no network, no account
# and no token. As in that directory's pytest suite, the provider comes from
# TF_PLUGIN_CACHE_DIR (CONTRIBUTING.md, "Development workflow"). Without it, or
# without tofu, the tests that need them are skipped, and fail in CI.
# Run from the repo: bats cli/tests/cloud.bats

setup() {
    REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
    CLI="$REPO/cli/smoking-pi"
    TOKEN="NotARealToken$(printf 'x%.0s' {1..51})"
    REAL_TOFU="$(command -v tofu || true)"
    REAL_PYTHON="$(command -v python3)"
    LOG="$BATS_TEST_TMPDIR/requests"
    export HOME="$BATS_TEST_TMPDIR/me" CALLS="$BATS_TEST_TMPDIR/calls"
    # What the stubs answer: this machine's address, and the open ports.
    export OWN_V4=203.0.113.9 OPEN_PORTS=22
    unset XDG_STATE_HOME XDG_CACHE_HOME SUDO_USER HCLOUD_TOKEN SMOKING_PI_APT_URL \
        SMOKING_PI_ENV_FILE SMOKING_PI_PACKAGED SMOKING_PI_VERSION SMOKING_PI_EDITION
    STATES="$HOME/.local/state/smoking-pi/cloud"
    : > "$LOG"; : > "$CALLS"

    # The tree as the package installs it: this user cannot write to it.
    export SMOKING_PI_HOME="$BATS_TEST_TMPDIR/opt"
    mkdir -p "$SMOKING_PI_HOME/shared/cloud/hetzner" "$HOME/.ssh" "$BATS_TEST_TMPDIR/bin"
    tar -C "$REPO/shared/cloud/hetzner" --exclude=.terraform -cf - keep host \
        | tar -C "$SMOKING_PI_HOME/shared/cloud/hetzner" -xf -
    echo "version: 9.9.9" > "$SMOKING_PI_HOME/CITATION.cff"
    chmod -R a-w "$SMOKING_PI_HOME"
    ssh-keygen -q -t ed25519 -N '' -C operator@laptop -f "$HOME/.ssh/id_ed25519"

    cd "$BATS_TEST_TMPDIR/bin"
    cat > tofu <<STUB
#!/bin/sh
echo "tofu \$*" >> "$CALLS"
[ -z "\$OLD_TOFU" ] || { echo "{\"terraform_version\": \"\$OLD_TOFU\"}"; exit; }
exec "${REAL_TOFU:-false}" "\$@"
STUB
    cat > python3 <<STUB
#!/bin/sh
echo "python3 \$*" >> "$CALLS"
exec "$REAL_PYTHON" "\$@"
STUB
    cat > curl <<'STUB'
#!/bin/sh
echo "curl $*" >> "$CALLS"
case "$*" in
    *cdn-cgi/trace*) printf 'fl=1\nip=%s\n' "$OWN_V4" ;;
    */Packages) printf 'Package: smoking-pi\nVersion: 9.9.%s\n\n' 8 9 ;;
    *"-o "*github.com/opentofu/*) while [ "$1" != -o ]; do shift; done; cp "$ARCHIVE" "$2" ;;
    *) exit 97 ;;
esac
STUB
    # tcp_open's: the last two arguments are the address and the port.
    cat > timeout <<'STUB'
#!/bin/sh
while [ $# -gt 2 ]; do shift; done
case " $OPEN_PORTS " in *" $2 "*) exit 0 ;; esac
exit 1
STUB
    cat > id <<'STUB'
#!/bin/sh
[ "$1" = -u ] && [ -n "$SIM_UID" ] && { echo "$SIM_UID"; exit; }
PATH="${PATH#*:}" exec id "$@"
STUB
    chmod +x tofu python3 curl timeout id
    PATH="$BATS_TEST_TMPDIR/bin:$PATH"
    cd "$BATS_TEST_TMPDIR"
}

teardown() {
    [ -z "${FAKE_PID:-}" ] || kill "$FAKE_PID" 2>/dev/null || true
    chmod -R u+rwX "$BATS_TEST_TMPDIR" 2>/dev/null || true
}

# hetzner [OPTIONS]: a new and empty project (fake_hetzner.py has the options).
hetzner() {
    local missing=""
    [ -n "$REAL_TOFU" ] || missing="OpenTofu is not installed"
    [ -d "${TF_PLUGIN_CACHE_DIR:-/nonexistent}/registry.opentofu.org/hetznercloud/hcloud" ] || missing="${missing:-TF_PLUGIN_CACHE_DIR does not hold the provider}"
    if [ -n "$missing" ]; then
        [ -z "${CI:-}" ] || { echo "$missing"; return 1; }
        skip "$missing"
    fi
    [ -z "${FAKE_PID:-}" ] || kill "$FAKE_PID"
    PYTHONDONTWRITEBYTECODE=1 "$REAL_PYTHON" "$REPO/shared/cloud/hetzner/tests/fake_hetzner.py" \
        --token "$TOKEN" --log "$LOG" "$@" > "$BATS_TEST_TMPDIR/endpoint" 3>&- &
    FAKE_PID=$!
    for _ in $(seq 100); do [ ! -s "$BATS_TEST_TMPDIR/endpoint" ] || break; sleep 0.1; done
    HCLOUD_ENDPOINT="$(cat "$BATS_TEST_TMPDIR/endpoint")"
    export HCLOUD_ENDPOINT
}

# console METHOD KIND [ACTION [JSON]]: what a person does in Hetzner's console
# to the only resource of a kind.
console() {
    TOKEN="$TOKEN" "$REAL_PYTHON" - "$@" <<'PY'
import json, os, sys, urllib.request

def call(method, path, body=b"{}"):
    request = urllib.request.Request(
        f"{os.environ['HCLOUD_ENDPOINT']}/{path}", body, method=method,
        headers={"Authorization": f"Bearer {os.environ['TOKEN']}"})
    return json.loads(urllib.request.urlopen(request).read() or b"{}")

method, kind, action, body = (*sys.argv[1:], "", "{}")[:4]
(only,) = call("GET", kind)[kind]
call(method, f"{kind}/{only['id']}{action}", body.encode())
PY
    : > "$LOG"
}

# module keep|host NAME VAR=VALUE...: OpenTofu applies a module of lead NAME,
# with its state where the command looks for it.
module() {
    local module="$1" state="$STATES/$2/$1/terraform.tfstate" vars=() var
    for var in "name=$2" location=nbg1 "${@:3}"; do vars+=(-var "$var"); done
    export HCLOUD_TOKEN="$TOKEN" TF_DATA_DIR="$BATS_TEST_TMPDIR/data-$2-$1"
    "$REAL_TOFU" "-chdir=$SMOKING_PI_HOME/shared/cloud/hetzner/$module" init -input=false -lockfile=readonly "-backend-config=path=$state" >/dev/null
    "$REAL_TOFU" "-chdir=$SMOKING_PI_HOME/shared/cloud/hetzner/$module" apply -input=false -auto-approve "${vars[@]}" >/dev/null
    unset HCLOUD_TOKEN TF_DATA_DIR
}

# create_lead NAME [public]: a lead with the defaults, as `cloud apply` will
# make one.
create_lead() {
    local public=false vars=()
    [ $# -eq 1 ] || public=true
    [ -r "$HOME/.ssh/$1.pub" ] || ssh-keygen -q -t ed25519 -N '' -f "$HOME/.ssh/$1"
    module keep "$1" "public=$public"
    [ $# -eq 1 ] || vars+=("ipv4_id=$(output_of "$1" ipv4_id)")
    module host "$1" "public=$public" server_type=cx23 "volume_id=$(output_of "$1" volume_id)" "${vars[@]}" \
        "ssh_public_key=$(cat "$HOME/.ssh/$1.pub")" 'ssh_from=["203.0.113.9/32"]'
    # The log shows a change when there is one, so its absence means something.
    grep -q '^POST /v1/servers$' "$LOG"
    : > "$LOG"
}

# output_of NAME OUTPUT: what lead NAME's keep module gives to host.
output_of() {
    "$REAL_PYTHON" -c 'import json, sys; print(json.load(open(sys.argv[1]))["outputs"][sys.argv[2]]["value"])' \
        "$STATES/$1/keep/terraform.tfstate" "$2"
}

cloud() { HCLOUD_TOKEN="$TOKEN" run "$CLI" cloud "$@" < /dev/null; }

# exits STATUS: with the output, when it is another one.
exits() { [ "$status" -eq "$1" ] || { echo "exit $status, output: $output"; false; }; }

says() { [[ "$output" == *"$1"* ]] || { printf 'not said: %s\n--- output:\n%s\n' "$1" "$output"; false; }; }

says_not() { [[ "$output" != *"$1"* ]] || { printf 'said: %s\n--- output:\n%s\n' "$1" "$output"; false; }; }

# Hetzner was asked, and nothing but GET.
only_read() {
    grep -q '^GET ' "$LOG"
    if grep -v '^GET ' "$LOG"; then false; fi
}

not_asked() { [ ! -s "$LOG" ] || { cat "$LOG"; false; }; }

@test "cloud plan: a new lead's server, prices, ports and version, and nothing is created" {
    hetzner
    cloud plan office
    exits 0
    [ "$output" = "Lead \"office\" on Hetzner, nbg1 (prices read now from Hetzner, without VAT)
  server   cx23, 2 vCPU, 4 GB, amd64  available            EUR 5.49/month
  IPv4                                released by destroy  EUR 0.50/month
  volume   10 GB                      kept by destroy      EUR 0.57/month
  total                                                    EUR 6.56/month
  open     22 from 203.0.113.9/32 only (listen: tailscale)
  SSH key  ssh-ed25519 ...$(cut -d' ' -f2 "$HOME/.ssh/id_ed25519.pub" | tail -c 13) operator@laptop
  version  smoking-pi 9.9.9, the same as this command
OpenTofu would, in the lead's two states:
  keep     create   volume
  host     create   SSH key, firewall, server, volume attachment
Nothing was created or changed. To do it: smoking-pi cloud apply office
This release does not have that command yet." ] || { echo "$output"; false; }
    only_read
    [ ! -e "$STATES/office/keep/terraform.tfstate" ]
    [ ! -e "$STATES/office/host/terraform.tfstate" ]
}

@test "cloud plan: every option changes the plan, and the apply it names repeats them" {
    hetzner
    ssh-keygen -q -t ed25519 -N '' -C second@laptop -f "$HOME/second"
    cloud plan office --type cax11 --volume-gb 50 --listen public \
        --ssh-from 198.51.100.7 --ssh-from 192.0.2.0/24 --ssh-key "$HOME/second.pub" --version 9.9.9
    exits 0
    says "cax11, 2 vCPU, 4 GB, arm64"
    [[ "$output" =~ "volume   50 GB"\ +"kept by destroy  EUR 2.86/month" ]]
    [[ "$output" =~ "IPv4"\ +"kept by destroy  EUR 0.50/month" ]]
    says "open     22 from 198.51.100.7/32, 192.0.2.0/24 only (listen: public)"
    says "open     8443 from everywhere, for the probes (listen: public)"
    says "second@laptop"
    says "keep     create   volume, IPv4"
    says "smoking-pi cloud apply office --type cax11 --volume-gb 50 --listen public --ssh-from 198.51.100.7 --ssh-from 192.0.2.0/24 --ssh-key $HOME/second.pub --version 9.9.9"
    only_read
}

@test "cloud plan: no stock, or no such type there, is refused with what there is" {
    hetzner --sold-out cx23
    cloud plan office
    exits 1
    [ "$output" = "Hetzner has no server cx23 to give in nbg1 now. With that memory or more it has:
  --type cax11 --location nbg1   cax11, 2 vCPU, 4 GB, arm64, EUR 5.99/month
  --type cx33 --location nbg1   cx33, 4 vCPU, 8 GB, amd64, EUR 8.49/month" ] || { echo "$output"; false; }
    cloud plan office --type cx33 --location hel1
    exits 1
    says "Hetzner has no server cx33 to give in hel1 now."
    says "--type cx33 --location nbg1"
    only_read
}

@test "cloud plan: SSH open to the world is refused before Hetzner is asked, and so is not knowing from where" {
    HCLOUD_ENDPOINT=http://127.0.0.1:9; export HCLOUD_ENDPOINT
    local wide
    for wide in 0.0.0.0/0 ::/0; do
        cloud plan office --ssh-from "$wide"
        exits 2
        [ "$output" = "--ssh-from $wide opens SSH to the whole Internet, and this command never does. Give your own address, or a network of /16 or smaller." ] || { echo "$output"; false; }
    done
    # The whole Internet in two halves.
    cloud plan office --ssh-from 0.0.0.0/1 --ssh-from 128.0.0.0/1
    exits 2
    says "--ssh-from 0.0.0.0/1 is too wide: /16 or smaller."
    cloud plan office --ssh-from 2001:db8::1
    exits 2
    says "the server has no IPv6 address"
    cloud plan office --ssh-from here
    exits 2
    says "an IPv4 address or network, such as 203.0.113.9"
}

@test "cloud plan: with no public address to see, it asks for --ssh-from" {
    hetzner
    local address
    for address in "" 192.168.1.10; do
        OWN_V4="$address" cloud plan office
        exits 1
        says "SSH is never open to the whole Internet. Say where you connect from: --ssh-from ADDRESS"
    done
    not_asked
}

@test "cloud: without a token nothing is asked of Hetzner" {
    hetzner
    local sub
    for sub in plan status; do
        run "$CLI" cloud "$sub" office < /dev/null
        exits 2
        says "No Hetzner Cloud API token: set HCLOUD_TOKEN"
        HCLOUD_TOKEN="short" run "$CLI" cloud "$sub" office < /dev/null
        exits 2
        says "That is not a Hetzner Cloud API token"
        says_not short
    done
    HCLOUD_TOKEN=$'two\nlines' run "$CLI" cloud status < /dev/null
    exits 2
    says_not lines
    not_asked
}

@test "cloud: the token is typed unseen, and is in no file, argument or output" {
    command -v script >/dev/null || skip "no script(1) for a pty"
    hetzner
    # A person types when asked. (Before that, the terminal itself echoes.)
    {
        for _ in $(seq 100); do ! grep -qs 'API token' screen || break; sleep 0.1; done
        printf '%s\n' "$TOKEN"
    } | SHELL=/bin/bash script -qefc "'$CLI' cloud plan office" /dev/null > screen
    output="$(cat screen)"
    says "Hetzner Cloud API token (a read-only one is enough; it is not shown or kept):"
    says "EUR 6.56/month"
    says_not "$TOKEN"
    create_lead office
    cloud status office
    exits 0
    says_not "$TOKEN"
    if grep -rF "$TOKEN" "$HOME" "$CALLS" "$SMOKING_PI_HOME"; then false; fi
    # The calls that the last line looked in are there.
    grep -q '^python3 .*cloud_hetzner.py plan' "$CALLS"
    grep -q '^tofu .* plan ' "$CALLS"
}

@test "cloud: a token that Hetzner refuses is said, and not repeated" {
    hetzner
    TOKEN="${TOKEN//x/y}" cloud plan office
    exits 1
    says "Hetzner refused the token."
    says_not NotARealToken
}

@test "cloud plan: of a lead that exists, what each option would change" {
    hetzner
    create_lead office
    local before; before="$(cat "$STATES"/office/*/terraform.tfstate | cksum)"
    # The address it was made with stays, whatever this machine's is now.
    OWN_V4=198.51.100.7 cloud plan office
    exits 0
    says "22 from 203.0.113.9/32 only"
    says "OpenTofu would change nothing. What exists at Hetzner is as asked for."
    says_not "cloud apply"
    # The release that the lead runs is not at Hetzner.
    cloud plan office --version 9.9.8
    exits 0
    says "version  not read or changed here. On the server: sudo smoking-pi upgrade"
    says_not 9.9.8
    cloud plan office --type cx33
    exits 0
    says "host     update   server"
    cloud plan office --listen public
    exits 0
    says "keep     create   IPv4"
    says "host     replace  server"
    says "A replaced server is a new machine. The volume stays."
    says "version  smoking-pi 9.9.9, the same as this command"
    # Hetzner's documentation refuses these three (docs/plan-lead-on-hetzner.md).
    cloud plan office --type cax11
    exits 1
    [ "$output" = "Hetzner does not change this server to cax11: cx23 is amd64, and cax11 is arm64." ] || { echo "$output"; false; }
    cloud plan office --type cx13
    exits 1
    [ "$output" = "Hetzner does not change this server to cx13: its disk has 40 GB, and cx13 has 20 GB." ] || { echo "$output"; false; }
    cloud plan office --type cx13-net
    exits 1
    [ "$output" = "Hetzner does not change this server to cx13-net: cx23 has local storage, and cx13-net has network storage." ] || { echo "$output"; false; }
    # A new server can be of any type.
    cloud plan office --type cax11 --listen public
    exits 0
    says "host     replace  server"
    cloud plan office --location hel1
    exits 1
    says "The lead's volume is in nbg1, and Hetzner does not move a volume to another location."
    only_read
    [ "$(cat "$STATES"/office/*/terraform.tfstate | cksum)" = "$before" ]
}

@test "cloud plan: a key that the project has already is refused, since Hetzner takes it once" {
    hetzner
    create_lead office
    cloud plan second --ssh-key "$HOME/.ssh/office.pub"
    exits 1
    says 'The project already has this SSH key, as "office-operator"'
    cloud plan second
    exits 0
    only_read
}

@test "cloud status: what a lead has, costs and opens, and that it is as asked for" {
    hetzner --max-per-page 1
    create_lead office
    cloud status office
    exits 0
    [ "$output" = "Lead \"office\" on Hetzner (prices read now from Hetzner, without VAT)
  server   cx23, 2 vCPU, 4 GB, amd64  running, nbg1        EUR 5.49/month
  IPv4     203.0.113.104              released by destroy  EUR 0.50/month
  volume   10 GB                      kept by destroy      EUR 0.57/month
  total                                                    EUR 6.56/month
  open     22 from 203.0.113.9/32
  answers  22 (tried from this machine: 22, 3000, 8086, 8443)
It is as the modules of this release ask for." ] || { echo "$output"; false; }
    only_read
}

@test "cloud status: a public lead's kept address is billed once, and only its port may answer" {
    hetzner
    create_lead office public
    OPEN_PORTS="22 8443" cloud status office
    exits 0
    [[ "$output" =~ IPv4\ +203\.0\.113\.[0-9]+\ +"kept by destroy" ]]
    says "EUR 6.56/month"
    says_not "released by destroy"
    says "open     8443 from everywhere"
    says "It is as the modules of this release ask for."
    OPEN_PORTS="22 8086 8443" cloud status office
    exits 1
    says "These ports answer and should not: 8086."
    # Back to the tailnet: the kept address goes, and the plan says so.
    cloud plan office --listen tailscale
    exits 0
    says "keep     delete   IPv4"
    says "Probes that reach the lead at its kept IPv4 will lose it."
    only_read
}

@test "cloud status: what someone changed at Hetzner, and a port that should not answer" {
    hetzner
    create_lead office
    console POST firewalls /actions/set_rules '{"rules": [{"direction": "in", "protocol": "tcp", "port": "22",
        "source_ips": ["0.0.0.0/0"], "destination_ips": [], "description": null}]}'
    OPEN_PORTS="22 3000" cloud status office
    exits 1
    says "open     22 from everywhere"
    says "The firewall is not as asked for."
    says "These ports answer and should not: 3000."
    says_not "It is as the modules"

    console DELETE servers
    cloud status office
    exits 1
    says "There is no server now. Hetzner bills what is listed all the same."
    says "The server is missing."
    says "total"
    only_read
}

@test "cloud status: a lead whose state is lost is found by its labels, and plan does not create a second one" {
    hetzner
    create_lead office
    rm -rf "$STATES"
    cloud status office
    exits 1
    says "EUR 6.56/month"
    # (OpenTofu creates the key and the firewall at once, so either id is 102.)
    [[ "$output" =~ "This machine has no state for: volume office-data (id 101), SSH key office-operator (id "10[23]"), firewall office-lead (id "10[23]"), server office (id 105)." ]]
    cloud status
    exits 0
    [ "$output" = "  office           no state on this machine, EUR 6.56/month" ] || { echo "$output"; false; }
    cloud plan office
    exits 1
    says 'This project already has a lead "office", and this machine has no state for: volume office-data (id 101)'
    says "See it with: smoking-pi cloud status office"
    only_read
}

@test "cloud status: with only the volume's state lost, nothing else is said to differ" {
    local mode
    for mode in "" public; do
        hetzner
        rm -rf "$STATES"
        create_lead office $mode
        rm -rf "$STATES/office/keep"
        OPEN_PORTS=22 cloud status office
        exits 1
        says "This machine has no state for: volume office-data"
        says_not "as asked for"
        only_read
    done
}

@test "cloud status: no such lead, or the token of another project" {
    hetzner
    cloud status office
    exits 1
    says 'This Hetzner project has no lead "office", and this machine has no state of one.'
    create_lead office
    hetzner
    local sub
    for sub in status plan; do
        cloud "$sub" office
        exits 1
        says "The token may be another project's."
    done
}

@test "cloud status without a name: the leads of this machine, and with a token those of its project" {
    run "$CLI" cloud status < /dev/null
    exits 0
    [ "$output" = "No leads in this machine's states.
Set HCLOUD_TOKEN to look for leads in its Hetzner project too." ] || { echo "$output"; false; }
    hetzner --max-per-page 1
    create_lead office
    create_lead second
    rm -rf "$STATES/second"
    run "$CLI" cloud status < /dev/null
    exits 0
    [ "$output" = "  office           cx23 in nbg1, 203.0.113.104
Set HCLOUD_TOKEN to look for leads in its Hetzner project too." ] || { echo "$output"; false; }
    not_asked
    cloud status
    exits 0
    [ "$output" = "  office           cx23 in nbg1, 203.0.113.104, EUR 6.56/month
  second           no state on this machine, EUR 6.56/month" ] || { echo "$output"; false; }
    only_read
}

@test "cloud: what it keeps is for this user only, and the installed modules stay as they are" {
    hetzner
    chmod -R u+w "$SMOKING_PI_HOME"
    local before; before="$(cd "$SMOKING_PI_HOME" && find . -type f -exec cksum {} + | sort)"
    export XDG_STATE_HOME="$BATS_TEST_TMPDIR/state" XDG_CACHE_HOME="$BATS_TEST_TMPDIR/cache"
    ( umask 022; HCLOUD_TOKEN="$TOKEN" "$CLI" cloud plan office < /dev/null )
    [ -d "$XDG_STATE_HOME/smoking-pi/cloud/office/keep" ]
    [ ! -e "$HOME/.local" ]
    [ -z "$(find "$XDG_STATE_HOME/smoking-pi/cloud" -not -type l -perm /077)" ]
    [ "$(cd "$SMOKING_PI_HOME" && find . -type f -exec cksum {} + | sort)" = "$before" ]
}

@test "cloud: an OpenTofu that is too old is refused, with how to get one" {
    OLD_TOFU=1.11.5 cloud plan office
    exits 1
    says "This command needs OpenTofu 1.12 or later, and this machine has 1.11.5."
    says "https://opentofu.org/docs/intro/install/"
    says "--get-tofu"
    if grep -q github.com "$CALLS"; then false; fi
}

@test "cloud: without an OpenTofu that runs, it says how to get one, and nothing else" {
    local needs="This command needs OpenTofu 1.12 or later, and this machine has none that runs."
    # As a version manager's, with no version chosen.
    printf '#!/bin/sh\necho "no version is set" >&2\nexit 126\n' > bin/tofu
    cloud plan office
    exits 1
    [ "${lines[0]}" = "no version is set" ]
    [ "${lines[1]}" = "$needs" ] || { echo "$output"; false; }
    says_not Traceback
    # And with none at all, unless this machine's is where its other tools are.
    rm bin/tofu
    PATH="$BATS_TEST_TMPDIR/bin:/usr/bin:/bin"
    if ! command -v tofu; then
        cloud plan office
        exits 1
        [ "${lines[0]}" = "$needs" ] || { echo "$output"; false; }
    fi
}

@test "cloud plan --get-tofu: a download that does not match its checksum is deleted, and never run" {
    export ARCHIVE="$BATS_TEST_TMPDIR/bad.tar.gz" OLD_TOFU=1.11.5
    printf '#!/bin/sh\ntouch "%s/ran"\n' "$BATS_TEST_TMPDIR" > tofu; chmod +x tofu; tar -czf "$ARCHIVE" tofu
    cloud plan office --get-tofu
    exits 1
    says "The download does not have the SHA-256 this release expects."
    [ ! -e "$BATS_TEST_TMPDIR/ran" ]
    [ -z "$(ls -A "$HOME/.cache/smoking-pi/tofu")" ]
    # As root it does not even download.
    : > "$CALLS"
    SIM_UID=0 cloud plan office --get-tofu
    exits 1
    says "--get-tofu does not run as root."
    if grep -q github.com "$CALLS"; then false; fi
}

@test "cloud plan --get-tofu: a download that matches is used, and kept for the next time" {
    hetzner
    export ARCHIVE="$BATS_TEST_TMPDIR/good.tar.gz" OLD_TOFU=1.11.5
    printf '#!/bin/sh\necho "downloaded $*" >> "%s"\nexec "%s" "$@"\n' "$CALLS" "$REAL_TOFU" > tofu
    chmod +x tofu; tar -czf "$ARCHIVE" tofu
    # This command, with the checksum of that archive for every platform.
    cp -r "$REPO/cli" "$BATS_TEST_TMPDIR/cli"
    sed -i -E "s/^((linux|darwin)_[a-z0-9]+) [0-9a-f]{64}/\1 $(sha256sum "$ARCHIVE" | cut -d' ' -f1)/" "$BATS_TEST_TMPDIR/cli/lib/cloud.sh"
    CLI="$BATS_TEST_TMPDIR/cli/smoking-pi"
    cloud plan office --get-tofu
    exits 0
    says "EUR 6.56/month"
    grep -q '^downloaded .* plan ' "$CALLS"
    : > "$CALLS"
    cloud plan office
    exits 0
    grep -q '^downloaded .* plan ' "$CALLS"
    if grep -q github.com "$CALLS"; then false; fi
}

@test "cloud: the OpenTofu it downloads is the one CI runs the modules with" {
    local workflow="$REPO/.github/workflows/cloud-modules.yml"
    [ "$(sed -n 's/^CLOUD_TOFU_VERSION=//p' "$REPO/cli/lib/cloud.sh")" = "$(sed -n 's/^ *TOFU_VERSION: //p' "$workflow")" ]
    grep -q "^linux_amd64 $(sed -n 's/^ *TOFU_SHA256: //p' "$workflow")$" "$REPO/cli/lib/cloud.sh"
}

@test "cloud: no sudo, and no env file read" {
    SIM_UID=0 SUDO_USER=operator cloud plan office
    exits 2
    says "Run it without sudo"
    mkdir "$BATS_TEST_TMPDIR/etc"; : > "$BATS_TEST_TMPDIR/etc/.env"; chmod 000 "$BATS_TEST_TMPDIR/etc"
    SMOKING_PI_ENV_FILE="$BATS_TEST_TMPDIR/etc/.env" run "$CLI" cloud status < /dev/null
    exits 0
}

@test "cloud: apply and destroy say that they are not there, and what is wrong is said before the token" {
    local sub
    for sub in apply destroy; do
        cloud "$sub" office
        exits 2
        says "'smoking-pi cloud $sub' is not in this release."
    done
    run "$CLI" cloud < /dev/null
    exits 2
    says "cloud plan NAME"
    run "$CLI" cloud plan < /dev/null
    exits 2
    says "Usage: smoking-pi cloud plan NAME"
    run "$CLI" cloud plan ../office < /dev/null
    exits 2
    says "is not a lead's name"
    run "$CLI" cloud plan office --volume-gb 5 < /dev/null
    exits 2
    says "a whole number from 10 to 10240"
    run "$CLI" cloud plan office --listen everywhere < /dev/null
    exits 2
    # The private key, by mistake; and a file with no key, which is not the
    # same as no option.
    : > empty.pub; printf '\n%s\n' "$(cat "$HOME/.ssh/id_ed25519.pub")" > second-line.pub
    local file
    for file in "$HOME/.ssh/id_ed25519" empty.pub second-line.pub; do
        run "$CLI" cloud plan office --ssh-key "$file" < /dev/null
        exits 2
        [ "$output" = "The first line of $file is not an SSH public key. Give the .pub file, never the private key." ] || { echo "$output"; false; }
    done
}

@test "cloud plan: a release that the server could not install is refused" {
    hetzner
    cloud plan office --version 8.0.0
    exits 1
    says "smoking-pi 8.0.0 is not in the apt repository"
    not_asked
}
