#!/usr/bin/env bats
# `smoking-pi cloud` with the real OpenTofu and Hetzner provider, against the
# fake of Hetzner's API in shared/cloud/hetzner/tests and a simulated ssh
# (fake_ssh.sh): no network, no account and no token. As in that directory's
# pytest suite, the provider comes from TF_PLUGIN_CACHE_DIR (CONTRIBUTING.md,
# "Development workflow"). Without it, or without tofu, the tests that need them
# are skipped, and fail in CI.
# Run from the repo: bats cli/tests/cloud.bats

setup() {
    REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
    CLI="$REPO/cli/smoking-pi"
    TOKEN="NotARealToken$(printf 'x%.0s' {1..51})"
    REAL_TOFU="$(command -v tofu || true)"
    REAL_PYTHON="$(command -v python3)"
    # What Hetzner was asked and what ran on the server, in order.
    LOG="$BATS_TEST_TMPDIR/requests"
    export HOME="$BATS_TEST_TMPDIR/me" CALLS="$BATS_TEST_TMPDIR/calls"
    # What the stubs answer: this machine's address, and the open ports.
    export OWN_V4=203.0.113.9 OPEN_PORTS=22
    # The tailnet that a server signs in to (fake_tailscale.sh).
    export FAKE_TAILSCALE="$BATS_TEST_DIRNAME/fake_tailscale.sh" TAILNET="$BATS_TEST_TMPDIR/tailnet"
    mkdir "$TAILNET"; : > "$TAILNET/keys"; : > "$TAILNET/log"
    export SIMS="$BATS_TEST_TMPDIR/hosts" SSH_LOG="$BATS_TEST_TMPDIR/ssh" SMOKING_PI_CLOUD_WAIT=0
    unset XDG_STATE_HOME XDG_CACHE_HOME SUDO_USER HCLOUD_TOKEN TS_AUTHKEY SMOKING_PI_APT_URL SSH_AUTH_SOCK SIM_CUT TOFU_CUT \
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
    # TOFU_CUT: the module whose apply is the last thing that the command does
    # before something kills it; or the signal that it gets in the middle of
    # one, once Hetzner was asked for the volume; or `detach`, Ctrl-C while
    # Hetzner detaches it: the answer waits until OpenTofu knows that it has to
    # stop. `protect` and `lock` are what somebody does to the server in the
    # console once the lead is stopped. Each plan that is applied is kept.
    cat > tofu <<STUB
#!/bin/sh
echo "tofu \$*" >> "$CALLS"
[ -z "\$OLD_TOFU" ] || { echo "{\"terraform_version\": \"\$OLD_TOFU\"}"; exit; }
case "\$*" in *" apply -json "*) for plan; do :; done; cp "\$plan" "$BATS_TEST_TMPDIR/plan.\$\$" ;; esac
case "\$TOFU_CUT:\$*" in
    protect:*/host\ apply*) "$BATS_TEST_TMPDIR/bin/console" POST servers /actions/change_protection '{"delete": true}' ;;
    lock:*/host\ apply*) "$BATS_TEST_TMPDIR/bin/console" PUT servers "" '{"locked": true}' ;;
    detach:*/host\ apply*)
        trap : INT
        touch "$BATS_TEST_TMPDIR/hold"
        "$REAL_TOFU" "\$@" > "$BATS_TEST_TMPDIR/cut" &
        until grep -q '/actions/detach\$' "$LOG"; do sleep 0.05; done
        kill -INT \$PPID
        until grep -q "Stopping operation" "$BATS_TEST_TMPDIR/cut"; do sleep 0.05; done
        sleep 1; rm "$BATS_TEST_TMPDIR/hold"
        wait; cat "$BATS_TEST_TMPDIR/cut"; exit ;;
    # A second Ctrl-C, while the first one is cleaned up after.
    INT:*\ untaint*) kill -INT \$PPID; sleep 0.5 ;;
    keep:*/keep\ apply*|host:*/host\ apply*) "$REAL_TOFU" "\$@"; kill -KILL \$PPID; exit ;;
    INT:*/keep\ apply*|KILL:*/keep\ apply*)
        trap : INT
        "$REAL_TOFU" "\$@" &
        until grep -q '^POST /v1/volumes\$' "$LOG"; do sleep 0.05; done
        kill "-\$TOFU_CUT" \$PPID
        wait; wait; exit ;;
esac
exec "${REAL_TOFU:-false}" "\$@"
STUB
    # The simulated host is the server that Hetzner has at that address. A new
    # one has nothing of the one before but what is on the volume.
    cat > ssh <<STUB
#!/bin/sh
export SIM SIM_ADDR SIM_HOSTKEY
if [ "\$1" = -G ]; then
    for SIM_ADDR; do :; done; SIM_ADDR="\${SIM_ADDR#*@}"
    for key in "\$HOME"/.ssh/*.pub; do echo "identityfile \${key%.pub}"; done
    exec "$REPO/cli/tests/fake_ssh.sh" "\$@"
fi
for last; do SIM_ADDR="\$cmd"; cmd="\$last"; done; SIM_ADDR="\${SIM_ADDR#*@}"
echo "ssh \$cmd" >> "$LOG"
# SIM_DRIFT: what somebody does in the console between the plan and the answer.
[ "\$cmd" != "sudo -n true" ] || [ -z "\$SIM_DRIFT" ] || eval "$BATS_TEST_TMPDIR/bin/console \$SIM_DRIFT"
world="\$(TOKEN="$TOKEN" "$REAL_PYTHON" "$BATS_TEST_TMPDIR/world.py" "\$SIM_ADDR")"
read -r server volume <<WORLD
\$world
WORLD
[ -n "\$server" ] && [ -z "\$SIM_DOWN" ] || { echo "ssh: connect to host \$SIM_ADDR port 22: Connection timed out" >&2; exit 255; }
SIM="\$SIMS/\$volume" SIM_HOSTKEY="../hostkey-\$server"
mkdir -p "\$SIM"
[ -f "\$SIM/disk" ] || echo blank > "\$SIM/disk"
[ "\$(cat "\$SIM/server" 2>/dev/null)" = "\$server" ] || rm -rf "\${SIM:?}/package" "\${SIM:?}/mounted" "\${SIM:?}/up" "\${SIM:?}/bin"
echo "\$server" > "\$SIM/server"
[ -f "\$SIM/\$SIM_HOSTKEY" ] || ssh-keygen -q -t ed25519 -N '' -f "\$SIM/\$SIM_HOSTKEY"
printf '%s\n' "system ubuntu:24.04" "system_name Ubuntu 24.04" "arch amd64" "sudo yes" "ram_mb 3800" "disk_mb 35000" "uplink \$SIM_ADDR" \
    "addresses 127.0.0.1 \$SIM_ADDR" > "\$SIM/base"
exec "$REPO/cli/tests/fake_ssh.sh" "\$@"
STUB
    # The running server at an address, when the firewall lets this machine
    # reach port 22, and the volume that is attached to it.
    cat > ../world.py <<'PY'
import ipaddress, json, os, sys, urllib.request

def get(path):
    request = urllib.request.Request(
        f"{os.environ['HCLOUD_ENDPOINT']}/{path}",
        headers={"Authorization": f"Bearer {os.environ['TOKEN']}"})
    return json.load(urllib.request.urlopen(request))

def every(kind, page=1):
    while page:
        answer = get(f"{kind}?page={page}")
        yield from answer[kind]
        page = answer["meta"]["pagination"]["next_page"]

me = ipaddress.ip_address(os.environ["OWN_V4"])
for server in every("servers"):
    net = server["public_net"]
    if net["ipv4"]["ip"] == sys.argv[1] and server["status"] == "running":
        rules = get(f"firewalls/{net['firewalls'][0]['id']}")["firewall"]["rules"]
        if any(me in ipaddress.ip_network(source) for rule in rules
               if rule["port"] == "22" for source in rule["source_ips"]):
            volumes = [v["id"] for v in every("volumes") if v["server"] == server["id"]]
            print(server["id"], *(volumes or ["none"]))
PY
    # console METHOD KIND [ACTION [JSON]]: what a person does in Hetzner's
    # console to the only resource of a kind.
    cat > console <<STUB
#!$REAL_PYTHON
import json, os, sys, urllib.request

def call(method, path, body=b"{}"):
    request = urllib.request.Request(
        f"{os.environ['HCLOUD_ENDPOINT']}/{path}", body, method=method,
        headers={"Authorization": "Bearer $TOKEN"})
    return json.loads(urllib.request.urlopen(request).read() or b"{}")

method, kind, action, body = (*sys.argv[1:], "", "{}")[:4]
(only,) = call("GET", kind)[kind]
call(method, f"{kind}/{only['id']}{action}", body.encode())
STUB
    # PY_FAILS: the last arguments of a run that is killed. GARBLED: what comes
    # in place of a proposal.
    cat > python3 <<STUB
#!/bin/sh
echo "python3 \$*" >> "$CALLS"
[ -z "\$PY_FAILS" ] || case "\$* " in *" \$PY_FAILS ") exit 137 ;; esac
[ -z "\$GARBLED" ] || case "\$*" in *" plan-destroy "*|*" --propose "*)
    "$REAL_PYTHON" "\$@" 3>/dev/null; echo "\$GARBLED" >&3; exit ;; esac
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
    # tcp_open's: the last two arguments are the address and the port. In the
    # tailnet no firewall is in between.
    cat > timeout <<'STUB'
#!/bin/sh
while [ $# -gt 2 ]; do shift; done
case "$1" in 100.64.*) exit 0 ;; esac
case " $OPEN_PORTS " in *" $2 "*) exit 0 ;; esac
exit 1
STUB
    cat > id <<'STUB'
#!/bin/sh
[ "$1" = -u ] && [ -n "$SIM_UID" ] && { echo "$SIM_UID"; exit; }
PATH="${PATH#*:}" exec id "$@"
STUB
    chmod +x tofu python3 curl timeout id ssh console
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
        --token "$TOKEN" --log "$LOG" --hold-detach "$BATS_TEST_TMPDIR/hold" "$@" > "$BATS_TEST_TMPDIR/endpoint" 3>&- &
    FAKE_PID=$!
    for _ in $(seq 100); do [ ! -s "$BATS_TEST_TMPDIR/endpoint" ] || break; sleep 0.1; done
    HCLOUD_ENDPOINT="$(cat "$BATS_TEST_TMPDIR/endpoint")"
    export HCLOUD_ENDPOINT
}

# console METHOD KIND [ACTION [JSON]]: bin/console, before the part of a test
# that looks at the log.
console() { "$BATS_TEST_TMPDIR/bin/console" "$@"; : > "$LOG"; }

# create_lead NAME [public]: a lead with the defaults, as `cloud apply` makes
# one, with a key of its own.
create_lead() {
    local listen=tailscale open=22
    [ $# -eq 1 ] || { listen=public; open="22 8443"; }
    [ -r "$HOME/.ssh/$1.pub" ] || ssh-keygen -q -t ed25519 -N '' -f "$HOME/.ssh/$1"
    TS_AUTHKEY="$(auth_key)" OPEN_PORTS="$open" cloud apply "$1" --init --listen "$listen" --ssh-key "$HOME/.ssh/$1.pub" --confirm "$1"
    [[ "$output" == *"smoking-pi fleet token --name NAME"* ]] || { echo "$output"; false; }
    # The log shows a change when there is one, so its absence means something.
    grep -q '^POST /v1/servers$' "$LOG"
    : > "$LOG"
}

# auth_key: a new one of the tailnet, for one use.
auth_key() {
    local key; key="tskey-auth-kNotReal$(wc -l < "$TAILNET/keys")CNTRL-NotARealSecret$RANDOM"
    echo "$key" | tee -a "$TAILNET/keys"
}

# How many machines the tailnet has.
machines() { cat "$TAILNET/machines" 2>/dev/null | wc -l; }

# happened: what Hetzner was asked to change and what ran on the server, in
# order, without what only looks.
happened() {
    sed -E '/^GET /d; /^ssh (true|sudo -n (true|cat .*)|sh -s.*|timeout 600 cloud-init.*)$/d; s#/v1/##; s#/[0-9]+(/|$)#/N\1#' "$LOG"
}

# happened_in_order LINE...: each of them did, once, and in this order.
happened_in_order() {
    local line got want
    want="$(printf '%s\n' "$@")"
    got="$(happened | grep -xF -- "$want")" || true
    [ "$got" = "$want" ] || { printf 'wanted:\n%s\n--- happened:\n%s\n' "$want" "$(happened)"; false; }
}

# own_release VERSION: this machine has another release of smoking-pi.
own_release() {
    chmod u+w "$SMOKING_PI_HOME" "$SMOKING_PI_HOME/CITATION.cff"
    echo "version: $1" > "$SMOKING_PI_HOME/CITATION.cff"
}

# What the simulated servers of the only lead have in a file ($SIM, cli.bats).
host_file() { cat "$SIMS"/*/"$1"; }

# The next SIM_CUT cuts again.
cut_again() { rm -f "${SIMS:?}"/*/was_cut; }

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

# Only looked at, at Hetzner and on the server.
only_looked() { if happened | grep .; then false; fi; }

# internals COMMAND [ARGS]: cloud_hetzner.py, as cloud.sh runs it.
internals() {
    HCLOUD_TOKEN="$TOKEN" "$REAL_PYTHON" "$REPO/cli/lib/cloud_hetzner.py" "$1" --dir "$STATES" --name office \
        --modules "$SMOKING_PI_HOME/shared/cloud/hetzner" --tofu "$BATS_TEST_TMPDIR/bin/tofu" "${@:2}"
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
  tailnet  Tailscale on the server, installed and signed in with your key if it is not
  SSH key  ssh-ed25519 ...$(cut -d' ' -f2 "$HOME/.ssh/id_ed25519.pub" | tail -c 13) operator@laptop
  version  smoking-pi 9.9.9, the same as this command
OpenTofu would, in the lead's two states:
  keep     create   volume
  host     create   SSH key, firewall, server, volume attachment
Nothing was created or changed. To do it: smoking-pi cloud apply office --init
(--init creates a fleet. With --join in its place, the lead joins the one you have, as a standby.)" ] || { echo "$output"; false; }
    only_read
    [ ! -e "$STATES/office/keep/terraform.tfstate" ]
    [ ! -e "$STATES/office/host/terraform.tfstate" ]
}

@test "cloud plan: every option changes the plan, and the apply it names repeats them" {
    hetzner
    ssh-keygen -q -t ed25519 -N '' -C second@laptop -f "$HOME/second"
    cloud plan office --type cax11 --volume-gb 50 --listen public \
        --ssh-from 198.51.100.7 --ssh-from 192.0.2.0/24 --ssh-key "$HOME/second.pub" --version 9.9.9 \
        --join --url https://lead.example:8443 --name "Server (2)"
    exits 0
    says "cax11, 2 vCPU, 4 GB, arm64"
    [[ "$output" =~ "volume   50 GB"\ +"kept by destroy  EUR 2.86/month" ]]
    [[ "$output" =~ "IPv4"\ +"kept by destroy  EUR 0.50/month" ]]
    says "open     22 from 198.51.100.7/32, 192.0.2.0/24 only (listen: public)"
    says "open     8443 from everywhere, for the probes (listen: public)"
    says_not "Tailscale"
    says "second@laptop"
    says "keep     create   volume, IPv4"
    says "smoking-pi cloud apply office --type cax11 --volume-gb 50 --listen public --ssh-from 198.51.100.7 --ssh-from 192.0.2.0/24 --ssh-key $HOME/second.pub --version 9.9.9 --join --url https://lead.example:8443 --name Server\\ \\(2\\)"
    says_not "--init"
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
    for sub in plan status destroy "apply --init"; do
        # shellcheck disable=SC2086
        run "$CLI" cloud $sub office < /dev/null
        exits 2
        says "No Hetzner Cloud API token: set HCLOUD_TOKEN"
        # shellcheck disable=SC2086
        HCLOUD_TOKEN="short" run "$CLI" cloud $sub office < /dev/null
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
    says "The lead is stopped and its volume unmounted first, over SSH."
    says "To do it: smoking-pi cloud apply office --type cx33"
    # What Hetzner's documentation refuses (docs/lead-on-hetzner.md) takes a
    # new server.
    cloud plan office --type cax11
    exits 0
    says "host     replace  server, volume attachment"
    says "The new server is a new machine (cx23 is amd64, and cax11 is arm64). The volume stays, and with it the lead."
    says "version  smoking-pi 9.9.9, the same as this command"
    cloud plan office --type cx13
    exits 0
    says "(its disk has 40 GB, and cx13 has 20 GB)"
    cloud plan office --type cx13-net
    exits 0
    says "(cx23 has local storage, and cx13-net has network storage)"
    cloud plan office --replace
    exits 0
    says "(--replace asks for it)"
    says "Its sign-in to your tailnet is on the volume too, and with it its address there."
    # Its probes know it by its address.
    cloud plan office --listen public
    exits 1
    says "The lead was created with --listen tailscale, and its probes look for it at that address."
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
  IPv4     203.0.113.102              released by destroy  EUR 0.50/month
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
    says "This machine has no state for: volume office-data (id 101), SSH key office-operator (id 301), firewall office-lead (id 401), server office (id 501)."
    cloud status
    exits 0
    [ "$output" = "  office           no state on this machine, EUR 6.56/month" ] || { echo "$output"; false; }
    cloud plan office
    exits 1
    says 'This project has a lead "office", and this machine has no state for: volume office-data (id 101)'
    says "smoking-pi cloud status office"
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
    [ "$output" = "  office           cx23 in nbg1, 203.0.113.102
Set HCLOUD_TOKEN to look for leads in its Hetzner project too." ] || { echo "$output"; false; }
    not_asked
    cloud status
    exits 0
    [ "$output" = "  office           cx23 in nbg1, 203.0.113.102, EUR 6.56/month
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

@test "cloud: what is wrong is said before the token" {
    run "$CLI" cloud < /dev/null
    exits 2
    says "cloud plan NAME"
    run "$CLI" cloud plan < /dev/null
    exits 2
    says "Usage: smoking-pi cloud plan NAME"
    run "$CLI" cloud plan ../office < /dev/null
    exits 2
    says "is not a lead's name"
    # What may be a secret is not shown again.
    local arg
    for arg in "$TOKEN" "--token=$TOKEN"; do
        run "$CLI" cloud plan "$arg" < /dev/null
        exits 2
        says_not "$TOKEN"
    done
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

# --- cloud apply ----------------------------------------------------------------

@test "cloud apply: from nothing to a public lead that serves, and once more changes nothing" {
    hetzner
    OPEN_PORTS="22 8443" cloud apply office --init --listen public --name Home --confirm office
    exits 0
    says "Hetzner bills EUR 6.56/month for it, without VAT, until it is deleted, whether the lead is used or not."
    says "$(ssh-keygen -l -f "$SIMS"/hostkey-*.pub | cut -d' ' -f2)"
    says "the lead answers at https://203.0.113.102:8443"
    says "This lead sends no alerts: a dedicated lead runs no alerter."
    says "It is as the modules of this release ask for."
    says "Grafana: ssh -L 3000:localhost:3000 smokingpi@203.0.113.102, then http://localhost:3000/"
    happened_in_order "POST primary_ips" "POST servers"
    happened_in_order "POST volumes" "POST servers" "POST volumes/N/actions/attach" \
        "ssh sudo -n bash -s -- '/dev/disk/by-id/scsi-0HC_Volume_101'" \
        "ssh sudo -n smoking-pi install --role lead --listen public --yes" \
        "ssh sudo -n smoking-pi fleet init --yes --url 'https://203.0.113.102:8443' --name 'Home'"
    # This command logs in as the user that the module creates.
    grep -A1 '"ssh_user": {' "$STATES/office/host/terraform.tfstate" | grep -q '"value": "smokingpi"'
    # The token is in no file: not in a state, in lead.json or in a saved plan,
    # which is a compressed archive.
    grep -q office-data "$STATES/office/keep/terraform.tfstate"
    if grep -rF "$TOKEN" "$HOME" "$CALLS" "$SIMS" "$SSH_LOG"; then false; fi
    "$REAL_PYTHON" - "$TOKEN" "$BATS_TEST_TMPDIR"/plan.* <<'PY'
import sys, zipfile

token, *plans = sys.argv[1:]
assert len(plans) == 2, plans
for plan in plans:
    with zipfile.ZipFile(plan) as parts:
        text = b"".join(parts.read(part) for part in parts.namelist())
    assert b"office" in text and token.encode() not in text, plan
PY
    # What was chosen is remembered, and nobody is asked about nothing.
    : > "$LOG"
    OPEN_PORTS="22 8443" cloud apply office
    exits 0
    says "OpenTofu would change nothing."
    [ "$(host_file created | wc -l)" -eq 1 ]
    if grep -v '^GET \|^ssh ' "$LOG"; then false; fi
}

@test "cloud apply cut after every step: the same command goes on, and creates nothing twice" {
    hetzner
    export OPEN_PORTS="22 8443"
    local again=(apply office --init --listen public --confirm office) step
    # Killed in the middle of the first request: OpenTofu goes on alone, and
    # what it creates is in the state.
    TOFU_CUT=KILL cloud "${again[@]}"
    exits 137
    for _ in $(seq 100); do ! grep -qs '"hcloud_primary_ip"' "$STATES/office/keep/terraform.tfstate" || break; sleep 0.1; done
    TOFU_CUT=keep cloud "${again[@]}"
    exits 137
    TOFU_CUT=host cloud "${again[@]}"
    exits 137
    # The server is there and does not answer yet.
    SIM_DOWN=1 cloud "${again[@]}"
    exits 1
    says "Connection timed out"
    says "The server is there, and Hetzner bills it, but this machine cannot log in to it."
    for step in format mount package install start fleet; do
        SIM_CUT="$step" cloud "${again[@]}"
        exits 1
        says "failed or dropped"
        cut_again
    done
    cloud "${again[@]}"
    exits 0
    says "It is as the modules of this release ask for."
    [ "$(happened | grep '^POST' | sort)" = "POST firewalls
POST primary_ips
POST primary_ips/N/actions/change_protection
POST servers
POST ssh_keys
POST volumes
POST volumes/N/actions/attach
POST volumes/N/actions/change_protection" ] || { happened; false; }
    if grep '^\(DELETE\|PUT\) ' "$LOG"; then false; fi
    [ "$(host_file formatted | wc -l)" -eq 1 ]
    [ "$(host_file created | wc -l)" -eq 1 ]
}

@test "cloud apply stopped with Ctrl-C: OpenTofu ends its request and writes its state, and nothing else begins" {
    hetzner
    TOFU_CUT=INT cloud apply office --init --confirm office
    exits 1
    says "Stopped. What was made is in this machine's state"
    grep -q '"name": "office-data"' "$STATES/office/keep/terraform.tfstate"
    if happened | grep -x 'POST servers'; then false; fi
    # The volume that it was creating is not one to create again.
    grep -q '^tofu .* untaint hcloud_volume' "$CALLS"
    if grep tainted "$STATES/office/keep/terraform.tfstate"; then false; fi
    cloud apply office --confirm office
    exits 4
    [ "$(happened | grep -cx 'POST volumes')" -eq 1 ]
}

@test "cloud apply --listen tailscale: from nothing to a lead in the tailnet, and the key is nowhere else" {
    hetzner
    local key; key="$(auth_key)"
    TS_AUTHKEY="$key" cloud apply office --init --confirm office
    exits 0
    says "tailnet  Tailscale on the server, installed and signed in with your key if it is not"
    says "The server is in your tailnet, at 100.64.0.7."
    says "Grafana: http://100.64.0.7:3000/"
    # In the tailnet, with its sign-in on the volume, before anything listens.
    happened_in_order "POST servers" "ssh sudo -n bash -s -- '/dev/disk/by-id/scsi-0HC_Volume_101'" \
        "ssh sudo -n bash -s -- tailscale" "ssh sudo -n bash -s -- tailnet" \
        "ssh sudo -n smoking-pi install --role lead --listen tailscale --yes" \
        "ssh sudo -n smoking-pi fleet init --yes --url 'https://100.64.0.7:8443'"
    # Tailscale reads it from a file of root's, which is gone.
    [ "$(cat "$TAILNET/log")" = "up --accept-dns=false --timeout=60s --auth-key=file:$SIMS/101/run-smoking-pi-tailscale-key
-rw-------" ] || { cat "$TAILNET/log"; false; }
    [ ! -e "$SIMS/101/run-smoking-pi-tailscale-key" ]
    # It crossed once, on standard input, and is nowhere else: no argument, no
    # environment of another program, no file here, no state, no output.
    [ "$(grep -lF -- "$key" "$SSH_LOG".stdin.* | wc -l)" -eq 1 ]
    if grep -rF -- "$key" "$HOME" "$SIMS" "$CALLS" "$LOG" "$SSH_LOG" "$SSH_LOG.env" "$TAILNET" "$BATS_TEST_TMPDIR"/plan.*; then false; fi
    says_not NotARealSecret
    # Port 8443 stays closed to everyone at Hetzner.
    [ "$(internals chosen --keys settings public)" = False ]
    cloud status office
    says "open     22 from 203.0.113.9/32"
    says_not 8443/
    # Once more needs no key, and does not touch Tailscale.
    : > "$LOG"
    TS_AUTHKEY="$(auth_key)" cloud apply office
    exits 0
    says "The Tailscale auth key was not used."
    if happened | grep -v '^ssh'; then false; fi
    if happened | grep 'tailscale$\|tailnet$'; then false; fi
    [ "$(machines)" -eq 1 ]
}

@test "cloud apply in a tailnet, cut after every step: the same command goes on, and one key is enough" {
    hetzner
    local again=(apply office --init --confirm office) step
    export TS_AUTHKEY; TS_AUTHKEY="$(auth_key)"
    for step in format mount tailscale tailnet signed package install start fleet; do
        SIM_CUT="$step" cloud "${again[@]}"
        exits 1
        says "failed or dropped"
        cut_again
        # A key is for one use. After it, the sign-in is on the volume.
        [ "$step" != signed ] || unset TS_AUTHKEY
    done
    cloud "${again[@]}"
    exits 0
    [ "$(machines)" -eq 1 ]
    [ "$(host_file formatted | wc -l)" -eq 1 ]
    [ "$(host_file created | wc -l)" -eq 1 ]
    [ "$(happened | grep -cx 'POST servers')" -eq 1 ]
}

@test "cloud apply in a tailnet: a new server on the same volume has the same address, and needs no key" {
    hetzner
    create_lead office
    cloud apply office --replace --confirm office
    exits 0
    says "Its sign-in to your tailnet is on the volume too"
    says "The server is in your tailnet, at 100.64.0.7."
    says "is back, with its data."
    cloud destroy office --confirm office
    exits 0
    cloud apply office --confirm office
    exits 0
    says "Grafana: http://100.64.0.7:3000/"
    [ "$(machines)" -eq 1 ]
    # Signed out since, or removed from the tailnet: the address is another
    # one, and no probe looks for the lead there.
    rm "$SIMS/101/tailnet"
    cloud apply office
    exits 4
    says "The volume holds a lead whose probes look for it at https://100.64.0.7:8443."
}

@test "cloud apply in a tailnet whose sign-in ended: the address alone is not the tailnet, and a good key renews it" {
    hetzner
    create_lead office
    not_in_the_tailnet() {
        exits 4
        says "it is not in your tailnet"
        says "Create an auth key"
        says_not "The server is in your tailnet"
        if happened | grep 'smoking-pi \(install\|fleet\)'; then false; fi
    }
    : > "$LOG"; : > "$TAILNET/log"
    # Tailscale keeps the address of a sign-in that ended.
    : > "$SIMS/101/expired"
    cloud apply office
    not_in_the_tailnet
    TS_AUTHKEY=tskey-auth-kOld-Used cloud apply office
    says "invalid key"
    not_in_the_tailnet
    TS_AUTHKEY="$(auth_key)" cloud apply office
    exits 0
    says "The server is in your tailnet, at 100.64.0.7."
    # Once more, and Tailscale started since: it has no address then.
    echo restarted > "$SIMS/101/expired"
    : > "$LOG"
    TS_AUTHKEY=tskey-auth-kOld-Used cloud apply office
    says "invalid key"
    not_in_the_tailnet
    # The refused key left Tailscale in no state at all, and a good one is taken.
    TS_AUTHKEY="$(auth_key)" cloud apply office
    exits 0
    says "The server is in your tailnet, at 100.64.0.7."
    # The same machine throughout. An ended sign-in needs no --force-reauth.
    [ "$(wc -l < "$TAILNET/machines")" -eq 1 ]
    if grep -e --force-reauth "$TAILNET/log"; then false; fi
}

@test "cloud apply in a tailnet without a key: the server stays, it says what is left, and then the lead comes" {
    hetzner
    cloud apply office --init --confirm office
    exits 4
    says "The server runs, and it is not a lead yet: it is not in your tailnet."
    says "Create an auth key"
    says_not "not a Tailscale auth key"
    says "ssh -t smokingpi@203.0.113.102 sudo tailscale up --accept-dns=false"
    says "smoking-pi cloud apply office"
    if happened | grep 'smoking-pi install'; then false; fi
    # One that was used, or never was: Tailscale's own words, and the same end.
    TS_AUTHKEY=tskey-auth-kOld-Used cloud apply office
    exits 4
    says "invalid key"
    says "Create an auth key"
    says_not kOld
    # A tailnet where an administrator approves each machine. The key is used up.
    touch "$TAILNET/approval"
    TS_AUTHKEY="$(auth_key)" cloud apply office
    exits 4
    says "Approve it in Tailscale's admin console."
    cloud apply office
    exits 4
    says "Approve it"
    says_not "Create an auth key"
    rm "$SIMS/101/approve"
    # That sign-in ends some day.
    echo 2027-06-23T10:11:12Z > "$SIMS/101/expires"
    : > "$LOG"
    cloud apply office
    exits 0
    says "The server's sign-in to Tailscale ends on 2027-06-23, and then no probe reaches the lead."
    if happened | grep -v '^ssh'; then false; fi
    happened_in_order "ssh sudo -n smoking-pi install --role lead --listen tailscale --yes" \
        "ssh sudo -n smoking-pi fleet init --yes --url 'https://100.64.0.7:8443'"
    # Out of the tailnet's admin console, and not out of this command.
    cloud destroy office --with-data --confirm office
    exits 0
    says "Remove it in Tailscale's admin console."
}

@test "cloud apply: a Tailscale key is typed unseen, and what is not an auth key costs nothing" {
    hetzner
    local wrong key
    for wrong in tskey-api-kX-hunter2 tskey-client-kX-hunter2 hunter2 "tskey-auth-kX-hunter2'; id"; do
        TS_AUTHKEY="$wrong" cloud apply office --init --confirm office
        exits 2
        says "That is not a Tailscale auth key: one starts with tskey-auth-."
        says_not hunter2
    done
    for wrong in "office --init tskey-auth-kX-hunter2" "office --init --ts-key=tskey-auth-kX-hunter2" "office --init --confirm tskey-auth-kX-hunter2"; do
        # shellcheck disable=SC2086
        cloud apply $wrong
        exits 2
        says "Not as an argument: a Tailscale key shows in 'ps'"
        says_not hunter2
    done
    not_asked
    command -v script >/dev/null || skip "no script(1) for a pty"
    key="$(auth_key)"
    {
        for _ in $(seq 300); do ! grep -qs "A Tailscale auth key" screen || break; sleep 0.1; done
        printf '%s\n' "$key"
        # (Until the command ends: a terminal that closes ends it.)
        for _ in $(seq 300); do ! grep -qs "^Grafana: " screen || break; sleep 0.1; done
    } | HCLOUD_TOKEN="$TOKEN" SHELL=/bin/bash script -qefc "'$CLI' cloud apply office --init --confirm office" /dev/null > screen
    output="$(cat screen)"
    says "The server is in your tailnet, at 100.64.0.7."
    says_not NotARealSecret
    # A public lead has no use for one, whatever it is.
    ssh-keygen -q -t ed25519 -N '' -f "$HOME/.ssh/second"
    TS_AUTHKEY=other OPEN_PORTS="22 8443" cloud apply second --init --listen public --ssh-key "$HOME/.ssh/second.pub" --confirm second
    exits 0
    if happened | grep -c 'tailnet$' | grep -vx 1; then false; fi
}

@test "cloud apply --version: kept until the lead is installed, and the plan says what will be" {
    hetzner
    cloud apply office --init --version 9.9.8 --confirm office
    exits 4
    TS_AUTHKEY="$(auth_key)" SIM_CUT=package cloud apply office
    exits 1
    says "version  smoking-pi 9.9.8"
    cloud plan office
    says "version  smoking-pi 9.9.8"
    cut_again
    cloud apply office
    exits 0
    [ "$(host_file package)" = 9.9.8 ]
    # That lead is there. The next server gets the release of this command.
    cloud plan office
    says "version  not read or changed here."
    cloud apply office --replace --confirm office
    exits 0
    [ "$(host_file package)" = 9.9.9 ]
}

@test "cloud apply: nothing is created without the lead's name, and --yes is no answer" {
    hetzner
    cloud apply office --init
    exits 2
    says "Nobody is here to confirm that. Run it on a terminal, or add --confirm office. Nothing was changed."
    only_read
    : > "$LOG"
    cloud apply office --init --confirm second
    exits 2
    says "--confirm second is not the name of this lead, office."
    cloud apply office --init --yes
    exits 2
    says "--yes answers nothing here"
    cloud apply office
    exits 2
    says "Say which lead this is: --init creates a fleet, --join"
    cloud apply office --init --join
    exits 2
    cloud apply office --init --name "it's"
    exits 2
    cloud apply office --init --url http://lead.example
    exits 2
    not_asked
    command -v script >/dev/null || skip "no script(1) for a pty"
    {
        for _ in $(seq 300); do ! grep -qs "Type the lead's name" screen || break; sleep 0.1; done
        echo offcie
    } | HCLOUD_TOKEN="$TOKEN" SHELL=/bin/bash script -qefc "'$CLI' cloud apply office --init" /dev/null > screen || status=$?
    exits 2
    output="$(cat screen)"
    says "EUR 6.56/month"
    says "Type the lead's name (office) to go on: "
    says "That is not office. Nothing was changed."
    only_read
}

@test "cloud apply: a key that ssh cannot use by itself is refused before anything costs money" {
    hetzner
    ssh-keygen -q -t ed25519 -N 'a passphrase' -C locked@laptop -f "$HOME/.ssh/locked"
    cloud apply office --init --ssh-key "$HOME/.ssh/locked.pub" --confirm office
    exits 1
    says "cannot use the key"
    says "locked@laptop"
    says "ssh-add FILE"
    not_asked
    # An agent that has it.
    printf '#!/bin/sh\n[ "$1" = -L ] && cat "$HOME/.ssh/locked.pub"\n' > bin/ssh-add; chmod +x bin/ssh-add
    cloud apply office --init --ssh-key "$HOME/.ssh/locked.pub"
    exits 2
    says "Nobody is here to confirm that."
}

@test "cloud apply --join: a wrong string stops it before Hetzner, and a right one reaches the server on standard input only" {
    hetzner
    export OPEN_PORTS="22 8443" HCLOUD_TOKEN="$TOKEN"
    local string id=0b1e2f3a-0000-4000-8000-000000000001
    run "$CLI" cloud apply office --join --listen public --confirm office <<< spfleet1_notalead
    exits 2
    says "That is not a lead join string"
    # --join takes no value.
    local wrong
    for wrong in "--join spfleetlead1_secret office" "office --join=spfleetlead1_secret" "office --join --confirm spfleetlead1_secret"; do
        # shellcheck disable=SC2086
        cloud apply $wrong
        exits 2
        says "Not as an argument: the lead join string holds a token"
        says_not secret
    done
    not_asked
    string="spfleetlead1_$(printf '{"fleet_id": "%s"}' "$id" | base64 -w0 | tr '+/' '-_' | tr -d =)"
    run "$CLI" cloud apply office --join --listen public --confirm office <<< "$string"
    exits 0
    says "is a standby lead"
    [ "$(host_file fleet)" = standby ]
    [ "$(grep -lxF -- "$string" "$SSH_LOG".stdin.* | wc -l)" -eq 1 ]
    if grep -rF -- "$string" "$HOME" "$SIMS" "$CALLS" "$LOG" "$SSH_LOG" "$SSH_LOG.env"; then false; fi
    says_not "$string"
    # A standby already, or one that comes back on its volume, needs none.
    cloud apply office
    exits 0
    says "standby lead of fleet $id already"
    cloud destroy office --confirm office
    exits 0
    cloud apply office --confirm office
    exits 0
    says "The standby lead of fleet $id is back, with its data."
}

@test "cloud apply: what cannot change on a lead that exists is refused, and what can is changed" {
    hetzner
    create_lead office
    cloud apply office --listen public --confirm office
    exits 1
    says "This command does not move a lead to another one."
    cloud apply office --location hel1 --confirm office
    exits 1
    not_asked
    cloud apply office --volume-gb 20 --confirm office
    exits 0
    happened_in_order "POST volumes/N/actions/resize" "ssh sudo -n resize2fs '/dev/disk/by-id/scsi-0HC_Volume_101'"
    if grep poweroff "$LOG"; then false; fi
    cloud apply office --volume-gb 10 --confirm office
    exits 1
    says "The lead's volume has 20 GB, and Hetzner does not shrink one."
}

@test "cloud apply: a firewall rule alone needs no name, but somebody who sees it" {
    hetzner
    command -v script >/dev/null || skip "no script(1) for a pty"
    create_lead office
    # This machine's address changed.
    export OWN_V4=198.51.100.7
    cloud apply office
    exits 1
    says "The firewall lets SSH in only from 203.0.113.9/32"
    cloud apply office --ssh-from 198.51.100.7
    exits 2
    says "host     update   firewall"
    says "Nobody is here to confirm that."
    if happened | grep .; then false; fi
    HCLOUD_TOKEN="$TOKEN" SHELL=/bin/bash run script -qefc "'$CLI' cloud apply office --ssh-from 198.51.100.7" /dev/null < /dev/null
    exits 0
    says "host     update   firewall"
    says_not "Type the lead's name"
    says "22 from 198.51.100.7/32"
    cloud apply office --ssh-from 198.51.100.8 --confirm office
    says "host     update   firewall"
    happened | grep -qx 'POST firewalls/N/actions/set_rules'
    # Anything else does need it, whether it costs money or not.
    console POST volumes /actions/detach
    OWN_V4=198.51.100.8 cloud apply office
    exits 2
    says "host     create   volume attachment"
    if happened | grep .; then false; fi
}

@test "cloud apply: the name confirms what this run showed, whatever another run proposed since" {
    hetzner
    command -v script >/dev/null || skip "no script(1) for a pty"
    create_lead office
    cloud destroy office --confirm office
    exits 0
    # One terminal waits for the name, to bring the lead back on its volume.
    mkfifo typed
    HCLOUD_TOKEN="$TOKEN" SHELL=/bin/bash script -qefc "'$CLI' cloud apply office" /dev/null < typed > screen 3>&- &
    local first=$! second said
    exec 8> typed
    for _ in $(seq 300); do ! grep -qs "Type the lead's name" screen || break; sleep 0.1; done
    # In another one, somebody starts to delete the data, and does not go on.
    cloud destroy office --with-data 8>&-
    second="$status" said="$output"
    echo office >&8
    wait "$first" || true
    exec 8>&-
    if grep 'DELETE /v1/volumes\|change_protection' "$LOG"; then cat screen; false; fi
    output="$(cat screen)"
    says "is back, with its data."
    status="$second" output="$said"
    exits 1
    says 'Another "smoking-pi cloud" is at work on the lead "office" on this machine'
}

@test "cloud apply cannot delete the data, whatever proposal it is given" {
    hetzner
    create_lead office public
    local files
    files="$(ls -A "$STATES/office")"
    cloud destroy office --with-data
    exits 2
    [ "$(ls -A "$STATES/office")" = "$files" ]
    internals plan-destroy --with-data 3> deletes >/dev/null
    grep -q '"volume": "delete"' deletes
    if grep -F "$TOKEN" deletes; then false; fi
    : > "$LOG"; : > "$CALLS"
    run internals apply < deletes
    exits 1
    says "Nothing was changed."
    run internals destroy < deletes
    exits 1
    says "Nothing was changed."
    not_asked
    # One that says that it is this command's, and asks for more than it can do.
    "$REAL_PYTHON" - > forged <<PY
import json

header, forged = open("deletes").read().split("\\n")
forged = json.loads(forged)
forged |= json.load(open("$STATES/office/lead.json")) | {"command": "apply", "replace": False, "options": ["-destroy"]}
forged["settings"] |= {"delete_data": True, "protect": False, "protect_volume": False}
print(header, json.dumps(forged), sep="\\n")
PY
    run internals apply < forged
    exits 0
    sed -i 's/"command": "apply"/"command": "destroy"/' forged
    run internals destroy < forged
    exits 0
    says "volume   10 GB"
    if happened | grep 'DELETE \(volumes\|primary_ips\)\|change_protection'; then false; fi
    if grep 'protect_\(volume\|ipv4\)=false\|keep .*-destroy' "$CALLS"; then false; fi
}

# --- cloud apply: another type, another server -----------------------------------

@test "cloud apply --type: a larger one in place, with the lead stopped first" {
    hetzner
    create_lead office
    cloud apply office --type cx33 --confirm office
    exits 0
    says "The lead is stopped and its volume unmounted first, over SSH."
    happened_in_order "ssh sudo -n bash -s" "POST servers/N/actions/poweroff" "POST servers/N/actions/change_type" \
        "ssh sudo -n smoking-pi install --role lead --listen tailscale --yes"
    if grep '^DELETE' "$LOG"; then false; fi
    # Its disk did not grow, so the smaller one is there again.
    cloud plan office --type cx23
    exits 0
    says "host     update   server"
}

@test "cloud apply --type of another processor: a new server, with the same address, volume and lead" {
    hetzner
    create_lead office public
    export OPEN_PORTS="22 8443"
    cloud apply office --type cax11 --confirm office
    exits 0
    happened_in_order "ssh sudo -n bash -s" "POST volumes/N/actions/detach" "DELETE servers/N" "POST servers" \
        "POST volumes/N/actions/attach" "ssh sudo -n smoking-pi install --role lead --listen public --yes"
    says "The active lead of fleet 0b1e2f3a-0000-4000-8000-000000000001 is back, with its data."
    [ "$(host_file created | wc -l)" -eq 1 ]
    [ "$(host_file formatted | wc -l)" -eq 1 ]
    if grep 'DELETE /v1/\(volumes\|primary_ips\)' "$LOG"; then false; fi
}

@test "cloud apply --replace: cut after the new server, the same command does not replace it again" {
    hetzner
    create_lead office
    # Stopped, and cut there: nothing at Hetzner changed.
    SIM_CUT=release cloud apply office --replace --confirm office
    exits 1
    says "That failed, so nothing was changed at Hetzner."
    if happened | grep -v '^ssh'; then false; fi
    TOFU_CUT=host cloud apply office --replace --confirm office
    exits 137
    cloud apply office --replace --confirm office
    exits 0
    says "This one goes on with the new server, and does not replace it again."
    [ "$(happened | grep -cx 'POST servers')" -eq 1 ]
    [ "$(host_file created | wc -l)" -eq 1 ]
    # That one ended, so another --replace is another replacement.
    cloud apply office --replace --confirm office
    exits 0
    [ "$(happened | grep -cx 'POST servers')" -eq 2 ]
}

@test "cloud apply --replace: when the new server is broken too, there is a way to replace it" {
    hetzner
    create_lead office
    TOFU_CUT=host cloud apply office --replace --confirm office
    exits 137
    SIM_DOWN=1 cloud apply office --replace --confirm office
    exits 1
    says "does not replace it again. If that one is broken, delete it (smoking-pi cloud destroy office) and create another (smoking-pi cloud apply office). The volume stays."
    : > "$LOG"
    SIM_DOWN=1 cloud destroy office --server-gone --confirm office
    exits 0
    cloud apply office --confirm office
    exits 0
    says "is back, with its data."
    happened_in_order "DELETE servers/N" "POST servers"
    # What Hetzner refuses to change takes a new server, in this state too.
    TOFU_CUT=host cloud apply office --replace --confirm office
    exits 137
    : > "$LOG"
    cloud apply office --replace --type cax11 --confirm office
    exits 0
    says "The new server is a new machine (cx23 is amd64, and cax11 is arm64)."
    says_not "does not replace it again"
    happened_in_order "ssh sudo -n bash -s" "DELETE servers/N" "POST servers"
    if grep 'change_type\|DELETE /v1/volumes' "$LOG"; then false; fi
}

@test "cloud apply: a release that is older than the lead's data is refused while the old server is there" {
    hetzner
    own_release 9.9.8
    create_lead office
    # The lead was upgraded on its server since.
    echo 9.9.9 | tee "$SIMS/101/release" > "$SIMS/101/package"
    SIM_DOWN=1 cloud apply office --replace --server-gone
    exits 2
    says "Which release wrote the data on the volume could not be checked."
    cloud apply office --replace --version 9.9.8 --confirm office
    exits 1
    says "smoking-pi 9.9.9 wrote the data on the volume, and 9.9.8 is older"
    says "smoking-pi cloud apply office --replace --version 9.9.9"
    says "Nothing was changed."
    # From now on this machine knows it, too.
    cloud plan office --type cax11
    exits 1
    says "smoking-pi cloud apply office --type cax11 --version 9.9.9"
    only_looked
    # The same server keeps the release that it has.
    cloud apply office --type cx33 --confirm office
    exits 0
    cloud apply office --replace --version 9.9.9 --confirm office
    exits 0
    says "is back, with its data."
    [ "$(host_file package)" = 9.9.9 ]
}

@test "cloud destroy: remembers the release of the lead's data, and apply does not create a server with an older one" {
    hetzner
    own_release 9.9.8
    create_lead office
    echo 9.9.9 | tee "$SIMS/101/release" > "$SIMS/101/package"
    cp "$STATES/office/lead.json" before.json
    cloud destroy office --confirm office
    exits 0
    : > "$LOG"
    cloud apply office --confirm office
    exits 1
    says "smoking-pi cloud apply office --version 9.9.9"
    only_read
    # When nothing here knows it, the volume says it before the install.
    cp before.json "$STATES/office/lead.json"
    cloud apply office --confirm office
    exits 1
    says "smoking-pi 9.9.9 wrote the data on the volume, and 9.9.8 is older"
    says "smoking-pi cloud apply office --version 9.9.9"
    if happened | grep '^ssh'; then false; fi
    cloud apply office --version 9.9.9
    exits 0
    says "is back, with its data."
}

@test "cloud: a volume that was made larger in the console stays so, and can be deleted" {
    hetzner
    create_lead office
    console POST volumes /actions/resize '{"size": 50}'
    cloud status office
    exits 1
    says "The volume has 50 GB, and 10 GB was asked for."
    cloud apply office --volume-gb 20 --confirm office
    exits 1
    says "The lead's volume has 50 GB, and Hetzner does not shrink one."
    cloud apply office
    exits 0
    says "volume   50 GB"
    says "It is as the modules of this release ask for."
    happened_in_order "ssh sudo -n resize2fs '/dev/disk/by-id/scsi-0HC_Volume_101'"
    console POST volumes /actions/resize '{"size": 60}'
    cloud destroy office --with-data --confirm office
    exits 0
    says "bills nothing"
    if grep resize "$LOG"; then false; fi
}

@test "cloud apply: only another type changes a server in a way that powers it off" {
    hetzner
    create_lead office
    # A server's attributes that the modules set and somebody can change in the
    # console. OpenTofu does not read its addresses back.
    console PUT servers "" '{"labels": {}, "public_net": {"firewalls": [], "floating_ips": [],
        "ipv4": {"id": 102, "ip": "203.0.113.102", "blocked": false, "dns_ptr": ""},
        "ipv6": {"id": 103, "ip": "2001:db8::/64", "blocked": false, "dns_ptr": []}}}'
    cloud plan office
    exits 0
    says "host     update   server"
    says_not "The lead is stopped"
    cloud apply office --confirm office
    exits 0
    [ "$(happened | grep -v '^ssh')" = "PUT servers/N
POST firewalls/N/actions/apply_to_resources" ] || { happened; false; }
}

@test "cloud apply --replace: a server that does not answer, or does not let go of the volume, stays" {
    hetzner
    create_lead office
    SIM_DOWN=1 cloud apply office --replace --confirm office
    exits 1
    says "does not answer over SSH (above), so its lead cannot be stopped and its volume unmounted first. Nothing was changed."
    says "The firewall lets SSH in only from 203.0.113.9/32."
    says "add --server-gone"
    if happened | grep -v '^ssh'; then false; fi
    # --server-gone is for one that does not answer. This one does.
    touch "$SIMS/101/busy"
    cloud apply office --replace --server-gone --confirm office
    exits 1
    says "/var/lib/docker/volumes is in use there, and could not be unmounted."
    if happened | grep -v '^ssh'; then false; fi
    # A server that was powered off in Hetzner's console, and never comes back.
    console POST servers /actions/poweroff
    cloud apply office --replace --server-gone --confirm office
    exits 0
    says "this goes on without stopping its lead or unmounting the volume."
    says "is back, with its data."
    happened_in_order "POST volumes/N/actions/detach" "DELETE servers/N" "POST servers"
}

# --- cloud destroy ----------------------------------------------------------------

@test "cloud destroy: the volume stays, and apply brings the same lead back on it" {
    hetzner
    export OPEN_PORTS="22 8443"
    create_lead office public
    cloud destroy office
    exits 2
    says "Nobody is here to confirm that."
    only_looked
    : > "$LOG"
    cloud destroy office --confirm office
    exits 0
    says "This deletes: SSH key, firewall, server, volume attachment."
    says "It keeps the volume and the IPv4, and the lead comes back on it with: smoking-pi cloud apply office"
    [[ "$output" =~ "What is left, and Hetzner bills until it is deleted too:"$'\n'"  IPv4"\ +"203.0.113.102"\ +"kept by destroy  EUR 0.50/month"$'\n'"  volume"\ +"10 GB"\ +"kept by destroy  EUR 0.57/month"$'\n'"  total"\ +"EUR 1.07/month" ]] || { echo "$output"; false; }
    happened_in_order "ssh sudo -n bash -s" "POST volumes/N/actions/detach" "DELETE servers/N"
    if grep 'DELETE /v1/\(volumes\|primary_ips\)\|change_protection' "$LOG"; then false; fi
    # There is nothing left to destroy, so nobody is asked.
    cloud destroy office
    exits 0
    says "There is no server to delete."

    : > "$LOG"
    cloud apply office --confirm office
    exits 0
    says "The active lead of fleet 0b1e2f3a-0000-4000-8000-000000000001 is back, with its data."
    says "the lead answers at https://203.0.113.102:8443"
    if happened | grep -x 'POST \(volumes\|primary_ips\)'; then false; fi
    [ "$(host_file created | wc -l)" -eq 1 ]
    [ "$(host_file formatted | wc -l)" -eq 1 ]
}

@test "cloud destroy: a server that does not answer stays, unless the person says that it is gone" {
    hetzner
    create_lead office
    SIM_DOWN=1 cloud destroy office --confirm office
    exits 1
    says "Nothing was changed."
    if happened | grep -v '^ssh'; then false; fi
    SIM_DOWN=1 cloud destroy office --server-gone --confirm office
    exits 0
    says "server's IPv4"
    [[ "$output" =~ "  total"\ +"EUR 0.57/month" ]]
    if grep 'DELETE /v1/volumes' "$LOG"; then false; fi
}

@test "cloud destroy --with-data: a server that does not answer, or does not let go of the volume, stays too" {
    hetzner
    create_lead office
    # This machine has another address now, and the firewall drops its SSH.
    OWN_V4=198.51.100.7 cloud destroy office --with-data --confirm office
    exits 1
    says "does not answer over SSH (above), so its lead cannot be stopped and its volume unmounted first. Nothing was changed."
    says "add --server-gone"
    touch "$SIMS/101/busy"
    local gone
    for gone in "" --server-gone; do
        # shellcheck disable=SC2086
        cloud destroy office --with-data $gone --confirm office
        exits 1
        says "/var/lib/docker/volumes is in use there, and could not be unmounted."
        says "To start the lead again: ssh smokingpi@203.0.113.102 sudo systemctl start docker smoking-pi"
    done
    if happened | grep -v '^ssh'; then false; fi
    SIM_DOWN=1 cloud destroy office --with-data --server-gone --confirm office
    exits 0
    says "bills nothing"
}

@test "cloud: when this machine cannot read what it would do, or what was chosen, it changes nothing" {
    hetzner
    create_lead office public
    export OPEN_PORTS="22 8443"
    PY_FAILS=stops SIM_DOWN=1 cloud destroy office --confirm office
    exits 1
    PY_FAILS=confirm cloud destroy office
    exits 2
    local line
    for line in " " "{" stops stays "stops no" "goes shown" "maybe name" "stays perhaps"; do
        GARBLED="$line" cloud destroy office --confirm office
        exits 1
        says "What this would do could not be read. Nothing was changed."
    done
    PY_FAILS="settings ssh_from" OWN_V4=198.51.100.7 cloud apply office --confirm office
    exits 137
    PY_FAILS="settings ssh_public_key" cloud apply office --confirm office
    exits 137
    if happened | grep .; then false; fi
    # A public lead stays one.
    PY_FAILS="settings public" cloud apply office
    exits 137
    if happened | grep 'listen tailscale'; then false; fi
}

@test "cloud: what Hetzner would refuse is said before the lead is stopped" {
    hetzner
    create_lead office
    local command
    console POST servers /actions/change_protection '{"delete": true}'
    for command in destroy "destroy --with-data" "apply --replace"; do
        # shellcheck disable=SC2086
        cloud $command office --confirm office
        exits 1
        says "The server is protected in Hetzner's console, and Hetzner would refuse to delete it."
    done
    console PUT servers "" '{"protection": {"delete": false}, "locked": true}'
    for command in destroy "apply --type cx33"; do
        # shellcheck disable=SC2086
        cloud $command office --confirm office
        exits 1
        says "Hetzner has the server locked"
    done
    console PUT servers "" '{"locked": false}'
    # What changed while the question waited.
    for command in "apply --type cx33" "apply --replace"; do
        console PUT firewalls "" '{"labels": {"managed-by": "smoking-pi", "lead": "office"}}'
        # shellcheck disable=SC2086
        SIM_DRIFT="PUT firewalls '' '{\"labels\": {}}'" cloud $command office --confirm office
        exits 1
        says "this would now update firewall, and nobody confirmed that."
    done
    if happened | grep -v '^PUT firewalls/N$'; then false; fi
}

@test "cloud: a change that fails once the lead is stopped says how to start it again" {
    hetzner
    create_lead office
    TOFU_CUT=lock cloud apply office --type cx33 --confirm office
    exits 1
    says "locked"
    says "The lead is stopped, and its volume is unmounted. To start it again: ssh smokingpi@203.0.113.102 sudo systemctl start docker smoking-pi"
    # OpenTofu powers it off to change its type, and leaves it so when that fails.
    says "If the server is off, turn it on in Hetzner's console: the lead starts with it."
    console PUT servers "" '{"locked": false}'
    TOFU_CUT=protect cloud destroy office --confirm office
    exits 1
    says "protected"
    says "The lead is stopped, and its volume is on no server. The data stays on it. To bring the lead back: smoking-pi cloud apply office"
    console POST servers /actions/change_protection '{"delete": false}'
    cloud apply office --type cx23 --confirm office
    exits 0
    says "is back, with its data."
}

@test "cloud destroy that stopped half-way: the next run stops the lead again before its server goes" {
    hetzner
    create_lead office
    # Ctrl-C, and then a server that somebody protected in the meantime.
    TOFU_CUT=detach cloud destroy office --confirm office
    exits 1
    says "Stopped."
    if grep '^DELETE /v1/servers' "$LOG"; then false; fi
    : > "$LOG"
    TOFU_CUT=protect cloud destroy office --confirm office
    exits 1
    says "protected"
    happened_in_order "ssh sudo -n bash -s" "DELETE servers/N"
    # The lead may be running again by now. Without an answer nothing goes, for
    # either command.
    console POST servers /actions/change_protection '{"delete": false}'
    local command
    for command in destroy "apply --replace"; do
        # shellcheck disable=SC2086
        SIM_DOWN=1 cloud $command office --confirm office
        exits 1
        says "does not answer over SSH (above), so its lead cannot be stopped"
    done
    if happened | grep -v '^ssh'; then false; fi
    cloud apply office --replace --confirm office
    exits 0
    happened_in_order "ssh sudo -n bash -s" "DELETE servers/N" "POST servers"
    # A state that does not say where the server is.
    sed -i 's/"ipv4_address": "[^"]*"/"ipv4_address": ""/' "$STATES/office/host/terraform.tfstate"
    : > "$LOG"
    cloud destroy office --confirm office
    exits 1
    says "The address of the server is not in this machine's state."
    says "add --server-gone"
    if happened | grep .; then false; fi
    cloud destroy office --server-gone --confirm office
    exits 0
}

@test "cloud destroy: a volume that lost its labels in the console is still the lead's" {
    hetzner
    create_lead office
    console PUT volumes "" '{"labels": {}}'
    cloud destroy office --confirm office
    exits 0
    says_not "bills nothing"
    [[ "$output" =~ "What is left, and Hetzner bills until it is deleted too:"$'\n'"  volume"\ +"10 GB" ]] || { echo "$output"; false; }
    cloud status office
    says "volume   10 GB"
    says "The volume is not as asked for."
    HCLOUD_TOKEN="$TOKEN" run "$CLI" cloud status
    says "no server, only what a destroy keeps, EUR 0.57/month"
    cloud apply office --confirm office
    exits 0
    says "is back, with its data."
    # Without them it is deleted when that is what was asked for, and only then.
    console PUT volumes "" '{"labels": {}}'
    cloud destroy office --with-data --confirm office
    exits 0
    says "bills nothing"
    happened_in_order "DELETE servers/N" "DELETE volumes/N"
}

@test "cloud destroy --with-data: says what is lost, needs the name, and only then lifts the protection" {
    hetzner
    create_lead office public
    cloud destroy office --with-data
    exits 2
    says "With the volume this is lost, and Hetzner has no copy: the lead's keys"
    says "The IPv4 address is lost too"
    says "Nobody is here to confirm that."
    cloud destroy office --with-data --yes
    exits 2
    cloud destroy office --with-data --confirm offcie
    exits 2
    only_looked
    : > "$LOG"
    # Cut once the server is gone: the volume is there, and still protected.
    TOFU_CUT=host cloud destroy office --with-data --confirm office
    exits 137
    if grep 'DELETE /v1/volumes\|change_protection' "$LOG"; then false; fi
    cloud destroy office --with-data --confirm office
    exits 0
    says 'Hetzner has nothing of the lead "office" now, and bills nothing.'
    happened_in_order "ssh sudo -n bash -s" "DELETE servers/N" "DELETE volumes/N"
    [ "$(happened | grep -cx 'POST volumes/N/actions/change_protection')" -eq 1 ]
    [ ! -e "$STATES/office" ]
    cloud destroy office --confirm office
    exits 1
    says 'This Hetzner project has no lead "office"'
}

@test "cloud destroy --with-data cut before the volume went: it is unprotected, status says so, and apply protects it again" {
    hetzner
    create_lead office
    TOFU_CUT=keep cloud destroy office --with-data --confirm office
    exits 137
    [ "$(happened | tail -n 1)" = "POST volumes/N/actions/change_protection" ]
    cloud destroy office
    exits 0
    cloud status office
    exits 1
    says "The volume is not as asked for."
    : > "$LOG"
    cloud apply office --confirm office
    exits 0
    says "It is as the modules of this release ask for."
    happened_in_order "POST volumes/N/actions/change_protection" "POST servers"
}

@test "the volume is deleted by one command only: no other asks OpenTofu for less than its protection" {
    hetzner
    create_lead office
    cloud apply office --replace --confirm office
    exits 0
    cloud destroy office --confirm office
    exits 0
    # What OpenTofu was told, by every command so far.
    grep -q 'protect_volume=true' "$CALLS"
    if grep 'protect_\(volume\|ipv4\)=false' "$CALLS"; then false; fi
    if grep 'keep .*-destroy' "$CALLS"; then false; fi
}

@test "cloud apply and destroy: a lead that this machine has no state for is refused, with what to do" {
    hetzner
    create_lead office
    mv "$STATES/office" "$BATS_TEST_TMPDIR/lost"
    local sub
    for sub in "apply --init" destroy "destroy --with-data"; do
        # shellcheck disable=SC2086
        cloud $sub office --confirm office
        exits 1
        says 'This project has a lead "office", and this machine has no state for: volume office-data (id 101)'
        says "copy its $STATES/office here"
    done
    only_read
    # With the directory of the machine that created it, it goes on.
    mv "$BATS_TEST_TMPDIR/lost" "$STATES/office"
    cloud destroy office --confirm office
    exits 0
}

@test "what stops the lead and unmounts its volume does it in order, and says when it could not" {
    local at="$BATS_TEST_TMPDIR/host"
    mkdir "$at"
    # Three mounts, each a file that umount removes, and Docker's two units.
    printf '#!/bin/sh\necho "systemctl $*" >> "%s/log"\n[ "$1 $2" != "stop docker.socket" ] || rm -f "%s/docker"\n[ "$1" != is-active ] || [ -e "%s/docker" ]\n' "$at" "$at" "$at" > bin/systemctl
    printf '#!/bin/sh\n[ -e "%s/$(echo "$2" | tr / _)" ]\n' "$at" > bin/mountpoint
    printf '#!/bin/sh\necho "umount $1" >> "%s/log"\n[ ! -e "%s/busy" ] || exit 32\nrm "%s/$(echo "$1" | tr / _)"\n' "$at" "$at" "$at" > bin/umount
    chmod +x bin/*
    released() {
        run bash -c '. "$1"; lead_host_release_script | sed "s#/run/#$2/#" | bash' _ "$REPO/cli/lib/leadhost.sh" "$at"
    }
    touch "$at/docker" "$at/_etc_smoking-pi" "$at/_var_lib_docker_volumes" "$at/_var_lib_smoking-pi-data"
    released
    exits 0
    [ "$(cat "$at/log")" = "systemctl stop smoking-pi.service
systemctl stop docker.socket docker.service
systemctl is-active -q docker.service
umount /etc/smoking-pi
umount /var/lib/docker/volumes
umount /var/lib/smoking-pi-data" ] || { cat "$at/log"; false; }
    # With Tailscale's state on the volume, it stops too, after the lead.
    : > "$at/log"
    touch "$at/_var_lib_tailscale" "$at/_var_lib_smoking-pi-data"
    released
    exits 0
    [ "$(tail -n 3 "$at/log")" = "systemctl stop tailscaled.service
umount /var/lib/tailscale
umount /var/lib/smoking-pi-data" ] || { cat "$at/log"; false; }
    # Again, with nothing left to do.
    released
    exits 0
    says "The lead is stopped, and the volume is unmounted."
    touch "$at/_var_lib_docker_volumes" "$at/busy"
    released
    exits 1
    says "/var/lib/docker/volumes is in use there, and could not be unmounted."
}

@test "Tailscale's state goes to the volume before Tailscale is there, and a sign-in by hand goes with it" {
    local at="$BATS_TEST_TMPDIR/host" run
    mkdir -p "$at/var/lib/smoking-pi-data" "$at/etc/systemd/system" "$at/run" "$at/bin"
    printf 'UUID=1 /var/lib/smoking-pi-data ext4 defaults,nofail 0 2' > "$at/etc/fstab"
    # A host in a directory: a bind mount is a link, and apt-get "installs".
    printf '#!/bin/sh\n[ -L "$2" ] || [ "$2" = "%s/var/lib/smoking-pi-data" ]\n' "$at" > bin/mountpoint
    printf '#!/bin/sh\necho "mount" >> "%s/log"\nrm -r "$1"; ln -s "%s/var/lib/smoking-pi-data/tailscale" "$1"\n' "$at" "$at" > bin/mount
    printf '#!/bin/sh\necho "systemctl $*" >> "%s/log"\n[ "$1" != is-active ]\n' "$at" > bin/systemctl
    printf '#!/bin/sh\necho installed > "%s/package"\necho "apt-get" >> "%s/log"\n' "$at" "$at" > bin/apt-get
    printf '#!/bin/sh\ncat "%s/package" 2>/dev/null\n' "$at" > bin/dpkg-query
    printf '#!/bin/sh\n' > bin/dpkg
    printf '#!/bin/sh\nwhile [ "$1" != -o ]; do [ "$1" = -fsSL ] || echo "$1" >> "%s/urls"; shift; done; : > "$2"\n' "$at" > bin/curl
    printf '#!/bin/sh\nprintf "{\\n  \\"BackendState\\": \\"NeedsLogin\\",\\n"\n' > bin/tailscale
    chmod +x bin/*
    mkdir -p "$at/usr/share/keyrings" "$at/etc/apt/sources.list.d"
    printf 'ID=ubuntu\nVERSION_CODENAME=noble\n' > "$at/etc/os-release"
    moved() {
        run bash -c '. "$1"; lead_host_tailscale_script | sed -E "s#(^|[ =\">])(/run/|/etc/|/var/|/usr/)#\1$2\2#g" | bash' _ "$REPO/cli/lib/leadhost.sh" "$at"
    }
    moved
    exits 0
    # Mounted before the package comes, which starts Tailscale by itself.
    [ "$(grep -v 'is-active\|^systemctl stop' "$at/log" | uniq)" = "systemctl daemon-reload
mount
apt-get
systemctl enable -q --now tailscaled.service" ] || { cat "$at/log"; false; }
    [ "$(cat "$at/urls")" = "https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg
https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list" ]
    [ -e "$at/var/lib/tailscale/.smoking-pi-data" ]
    [ "$(wc -l < "$at/etc/fstab")" -eq 2 ]
    grep -q "^AssertPathExists=" "$at/etc/systemd/system/tailscaled.service.d/smoking-pi-data.conf"
    # Again changes nothing.
    : > "$at/log"
    moved
    exits 0
    if grep 'mount\|apt-get\|stop' "$at/log"; then false; fi
    # A new server, where Tailscale already ran: what the volume has stays.
    echo ours > "$at/var/lib/smoking-pi-data/tailscale/tailscaled.state"
    rm "$at/var/lib/tailscale"; mkdir "$at/var/lib/tailscale"; echo another > "$at/var/lib/tailscale/tailscaled.state"
    moved
    exits 0
    [ "$(cat "$at/var/lib/tailscale/tailscaled.state")" = ours ]
    [ "$(wc -l < "$at/etc/fstab")" -eq 2 ]
    # A volume that has none takes the one that a person made by hand.
    rm -r "$at/var/lib/tailscale" "$at/var/lib/smoking-pi-data/tailscale"
    mkdir "$at/var/lib/tailscale"; echo by-hand > "$at/var/lib/tailscale/tailscaled.state"
    moved
    exits 0
    [ "$(cat "$at/var/lib/smoking-pi-data/tailscale/tailscaled.state")" = by-hand ]
}
