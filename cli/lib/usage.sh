# shellcheck shell=bash
# smoking-pi usage: --help (the reference) and `smoking-pi` alone (the brief).
# Sourced by cli/smoking-pi, never run on its own.

usage() {
    cat <<'USAGE'
smoking-pi — SmokePing on a Raspberry Pi, with the trimmings

Usage: smoking-pi <command> [args]   (no command: what is installed and running)

  install [--edition basic|standard|pro] [--database influxdb|clickhouse]
          [--profiles mcp,alerts,dns] [--yes]
          [--role all|lead] [--listen tailscale|public|ADDRESS|all]
          [--fleet-init --fleet-url URL [--fleet-name NAME] | --fleet-join
          | --fleet-join-file FILE] [--fleet-node-name NAME] [--fleet-site SITE]
                     First install only: generate secrets, choose the edition,
                     backend and optional profiles, start the stack, print what
                     to open. Interactive unless --yes. Refuses to run over an
                     existing env file (it would rotate the secrets the data
                     volumes already hold); with --role lead, a host that is
                     a dedicated lead already is finished instead. Pro asks
                     whether this Pi is part of a fleet (default: no, which
                     changes nothing); the
                     --fleet-* flags answer it: create one with this Pi as the
                     lead (fleet init), or join one (fleet join; the join
                     string on stdin or in FILE, chmod 600, never an argument).
                     A join or lead that fails leaves a standalone install.
                     --role lead (Pro): a dedicated lead from its first start
                     ('role lead'), so nothing that measures ever runs; then
                     'fleet init' or 'fleet lead join'. --listen (Pro): the one
                     address the published ports are on, before any is
                     published ('fleet lead listen'). On a host with a public
                     address, --role lead needs --listen.
  up | down | restart | status | logs [service]
                     The Compose stack, with the profiles recorded in the env file.
                     'restart' is in place (a changed file needs down + up);
                     on Pro with InfluxDB, a whole-stack restart also checks
                     that Grafana's InfluxDB token still works. Other flags
                     go to docker compose (its own help: docker compose up --help).
  enable | disable [NAME...]
                     The optional services (Pro): mcp, alerts, inference,
                     pathmeter, fleet, fleet-lead, tunnel, dns. No NAME: which are on. Records them in
                     COMPOSE_PROFILES and starts or removes them -- the one
                     way to change that list, so a later 'up' or 'down'
                     keeps what you chose. dns hands over to 'dns enable',
                     and tunnel to 'tunnel enable'.
  role [all | lead [--stop-measuring] | probe [--lead-grafana URL] [--no-store [--without-alerts] | --store] [--wait S]]
                     What this installation is for (Pro, docs/fleet.md, "A
                     dedicated lead", "A light probe"). No argument: the role now. all (the
                     default): it measures, stores and shows. lead: a
                     dedicated lead -- it stores a fleet's data, leads the
                     fleet and shows the Fleet views in Grafana (which opens
                     on Fleet – Nodes), and measures nothing: no SmokePing,
                     web admin, config API, PostgreSQL, traffic meter, MCP,
                     alerts, inference, path meter or fleet agent here. It
                     turns fleet-lead on and sets FLEET_LEAD_MODE=dedicated.
                     A host that has measured is refused unless
                     --stop-measuring says so; the DNS observer must be
                     turned off first ('dns disable'). Nothing is deleted:
                     'role all' measures again over the data it kept.
                     probe: a light probe -- an enrolled probe of a fleet
                     that measures, stores and sends, and runs no Grafana,
                     MCP server or inference (it turns mcp and inference
                     off); its dashboards are the lead's Fleet views, and its
                     alerts link there once --lead-grafana (or 'links
                     --lead-grafana') says where the lead's Grafana is.
                     Refused unless the agent is enrolled and its data plane
                     sends, on InfluxDB, on a host that leads no fleet, and
                     while OpenClaw's agent push uses this host's MCP server.
                     'role all' brings Grafana back over its kept volume.
                     probe --no-store: a light probe that keeps no database
                     ("A probe with no store"): no InfluxDB or alerter; its
                     measurements go through a spool to its lead. Refused on a lead, on ClickHouse, and
                     unless the probe is enrolled and sends. Measuring
                     pauses until what this host measured is on the lead
                     (at most --wait seconds, 600 by default; otherwise
                     nothing changes). InfluxDB's volume is kept.
                     Refused while this host alerts and its lead does not
                     say it alerts for its probes: --without-alerts goes
                     anyway, knowing nothing will alert for it. The pause
                     is marked in the data as an upgrade's window is.
                     probe --store (or 'role all') goes back: the spool
                     reaches the lead first, then InfluxDB runs again,
                     and the alerts no store turned off come back on.
  fleet status [--json]
                     This installation's place in a Fleet (Pro, docs/fleet.md):
                     its node id (the first run creates it and writes it to
                     the env file, so backup and restore carry it), node and site
                     names, role (node, lead, both or none), the lead URLs,
                     whether the fleet agent is enrolled, and once it is: the
                     lead in use, the last heartbeat, the certificate's end,
                     and a revoked, stopped or expired state; what leaves the
                     node (the store, the replication queue, the history
                     seed); on a lead, what it serves.
  fleet join [--yes] Join a fleet (Pro, docs/fleet.md): paste the join string
                     that 'fleet token' printed on the lead, or pipe it in --
                     never as an argument (it holds a token). Checks the lead's
                     root against it, makes this node's key here, enrolls,
                     records FLEET_LEAD_URLS and turns the fleet agent on. On
                     a terminal it first asks this node's name and site if
                     unset, and shows what joining shares with the lead for
                     you to agree to; --yes skips both.
  fleet join --self  On the fleet's active lead (lead mode node): its own
                     agent joins the fleet it leads, with a join string made
                     here and never shown. While it leads, its data stays its
                     own bucket; if the lead role moves, its measurements
                     follow it like any probe's. 'fleet init' and 'fleet lead
                     promote' run it; run it by hand on a lead set up before.
  fleet leave [--force] [--wait SECONDS]
                     Leave the fleet: wait (up to --wait, default 900 s) for
                     what is queued for the fleet store to be sent, tell the
                     lead, remove the replication, the key and certificate,
                     turn the agent off. --force: no wait, and leave even
                     when no lead answers. The measurements and their history
                     stay.
  fleet init [--url URL [--url URL...]] [--name NAME] [--yes]
                     Make this host a fleet's lead (Pro): create the fleet,
                     its CA (a root and this lead's intermediate) and node
                     registry, and turn the fleet-lead service on. URL: where
                     nodes reach this lead (https, port FLEET_LEAD_PORT). On a
                     terminal it asks what is missing (the URL, this node's
                     name and site); --yes asks nothing.
  fleet token [--name NAME] [--site SITE] [--ttl 15m]
                     On the lead: print a join string for one node, once
                     (single use; --ttl up to 24h). --name/--site: file the
                     node under these names whatever it calls itself.
  fleet nodes [--json]
                     On the lead: the nodes (this lead too, when it measures),
                     their state, when each was last heard from, version,
                     where their data is (bucket, replicating or not) and
                     certificate expiry. --json adds the last replication and
                     history-seed state each node reported.
  fleet label NODE [--name NAME] [--site SITE] [--reset]
                     On the lead: the name and site shown for a node, which
                     win over what the node calls itself; --reset gives them
                     back to the node.
  fleet revoke NODE  On the lead: cut a node off (its id, 8+ characters of it,
                     or its name). Its writes are refused at once and its next
                     heartbeat is told to stop; its data stays. Only a new
                     join string brings it back.
  fleet delete-data NODE [--yes]
                     On the lead: delete everything a revoked or departed
                     node sent (its bucket). Asks for the node's name first.
  fleet dead-letters [--json] [--requeue --all | --requeue --hour HOUR...]
                     On a probe: the lines its lead refused as content, held
                     apart in its spool (never deleted, never sent again by
                     themselves), by hour, with why and since when.
                     --requeue puts them back in the sending order; a line
                     refused again is held apart again, its refusals counted.
  fleet ca status | offline-root FILE | restore-root FILE|-
                     On the lead: the fleet CA; move the root key to FILE (0600)
                     and off the lead once the copy is checked, or put it back
                     (- reads it on stdin).
  fleet ca export-root | fleet ca remove-root FILE|-
                     To a password manager, in two steps: export-root writes
                     the key to a pipe (refused on the lead's own terminal)
                     and keeps it on the lead; remove-root takes the stored
                     copy back on stdin and
                     deletes the lead's key only if it is exactly that key.
  fleet lead token [--name NAME] [--ttl MINUTES]
                     On the active lead: a lead join string for a host that
                     becomes a standby lead (single use, an hour by default).
  fleet lead install USER@HOST --listen tailscale|public|ADDRESS|all
          --init | --join [--url URL] [--name NAME] [--version V]
          [--data-device DEVICE] [--plan]
                     On your own machine, without sudo: make another Linux host
                     a dedicated lead over SSH. Checks the host, installs this
                     release there with its ports where --listen says from the
                     first start, creates a fleet (--init; --name is the
                     fleet's) or joins yours as a standby lead (--join; --name
                     is the lead's, the one 'fleet lead approve' takes; the
                     lead join string pasted when asked, or piped in), then
                     looks at which ports answer from here, at the --url
                     addresses too. --data-device keeps the lead's data on a
                     disk of its own, formatted only when it is blank: with it,
                     a new server is the same lead. --plan only checks. Again
                     after a cut, it goes on. SSH as you have it set up (agent,
                     ~/.ssh/config); never a password. docs/install-lead-over-ssh.md
  fleet lead join --url URL [--url URL] [--name NAME] [--wait SECONDS]
                     On that host: paste the lead join string; it waits until
                     the request is approved on the active lead. Before or
                     after 'role lead'. --name is what 'fleet lead approve'
                     takes. Again on a standby, it checks the string is for
                     the same fleet and finishes what is missing. Again while
                     an earlier one waits there, it waits with that one.
  fleet lead approve NAME [--root-key FILE] [--yes]
  fleet lead approve NAME --root-key - --confirm LEAD_ID:KEY_SHA256
                     On the active lead: sign the waiting standby's certificate
                     with the root key (FILE when it is offline: read, used,
                     never written to the lead; - reads it on stdin, with no
                     prompt: --confirm says what you compared, as the command
                     without the key shows it).
  fleet lead remove NAME [--yes]
                     On the active lead: take a standby out of the fleet.
  fleet lead list [--json]
                     On any lead: the fleet's leads, requests waiting, and how
                     many probes hold the current lead list.
  fleet lead leave [--yes]
                     On a standby: turn its lead service off and delete its
                     lead state; its measurements and agent are untouched.
  fleet lead standby NAME [--yes]
                     On the active lead: make a retired lead a standby again.
  fleet lead name [LEAD] NEW_NAME
                     On the active lead: give a lead a name, or another one
                     (this lead without LEAD; LEAD is a name, a lead id or its
                     first 8 characters). The lead's Fleet service restarts.
                     A name that starts with "-" goes after --.
  fleet lead addresses [LEAD] URL[,URL...] [--yes]
                     On the active lead: replace a lead's addresses (this
                     lead without LEAD), checked as 'fleet lead join --url'
                     checks them; probes and standbys take the new lead list
                     by themselves. No root key. Asks first when an address
                     is dropped (probes and standbys that are off keep only
                     what they held). A LEAD that starts with "-" goes
                     after --. The lead's Fleet service restarts.
  fleet lead promote [--yes] [--accept-risk]
                     On a standby (or a retired lead moving back): take the
                     fleet's lead role; the active lead retires, keeping its
                     data and keys. Safe to run again if it stops half-way.
                     Names first the probes with no store: what they sent
                     before the move is on the old lead until 'copy-history'
                     brings it, and going ahead needs --accept-risk as well
                     (or typing it).
  fleet lead promote --old-lead-gone [--fleet-name NAME] [--accept-risk]
                     The active lead is gone for good: take the role from this
                     standby's last copy (or a retired lead's own records).
                     Refused while the old lead answers; says what is lost;
                     deletes nothing. --yes does not apply: type the fleet's
                     name (--fleet-name NAME in scripts); records over an hour
                     old, or an address where something other than the lead
                     answers or nothing can be told, also need --accept-risk
                     (or typing it).
  fleet lead copy-history [--from LEAD] [--status]
                     On a standby (before the move) or on the lead that took
                     the role (after it): copy here the history another lead
                     holds of the fleet, one hour at a time, each hour
                     read back here. Stop it and run it again at any time: it
                     goes on from there. The other lead has to let this
                     one read first; until then this prints the command to
                     run on it. Deletes nothing on either. Once this Pi
                     leads, it also copies what its own InfluxDB lacks of its
                     own measurements, such as the weeks it kept no store.
                     The last line is 'Done:', 'Done, except what this
                     bucket's retention refuses:', 'Done for now:' (this Pi
                     does not lead yet), or 'NOT DONE:' with an error and,
                     above it, the command to run for each lead that led and
                     is not finished. A run that cannot start says why
                     instead (docs/fleet.md, "Bringing the history over").
                     --status: hours done, pending, failed and gone.
  fleet lead catch-up [--yes]
                     Probes hold a newer lead list than this lead's (a lead
                     restored from an older backup), or another lead's at its
                     epoch: publish one above it (asks first; the lead's Fleet
                     service restarts). Never while another lead still serves.
  fleet lead share-history [--with LEAD_ID:KEY_SHA256 | --stop] [--yes]
                     On a lead that leads or led: let one other lead read the
                     history this one holds of every probe, for 7 days, while
                     it copies it. 'fleet lead copy-history' on that lead
                     prints the command with its id and its key; compare them
                     before you type its name here. Alone: who may read, and
                     until when. --stop: nobody. The lead's Fleet service
                     restarts.
  fleet lead credential [--rotate]
                     On a lead: give its service its own InfluxDB credential
                     (buckets and bucket write tokens, nothing else) instead
                     of the operator token, or check the one it has; --rotate
                     replaces its InfluxDB user: the old one is deleted with
                     every token it held and any login made with it (probes
                     get new tokens at their next heartbeat).
                     enable fleet-lead and upgrade do this.
  fleet lead listen [tailscale | public | ADDRESS | all] [--force] [--no-apply]
                     Pro: the one address every published port (Grafana,
                     InfluxDB, the web admin, the fleet lead) listens on --
                     tailscale: this host's tailnet address (a lead outside
                     your home; docs/fleet.md); public: the fleet lead's port
                     on this host's public address and every other one on
                     its loopback; ADDRESS: an IPv4 address this
                     host holds; all: every address, the default. Alone, says
                     what they listen on and whether that is public. Refuses
                     an address none of the lead URLs leads to ('fleet lead
                     addresses' first; --force: a port forward does).
                     Recreates what publishes ports (--no-apply: written
                     only, for a host not started yet); at boot, 'up' waits
                     for the address (SMOKING_PI_LISTEN_WAIT, 300 s).
  fleet lead dismiss-differences [LEAD] [--yes]
                     On the active lead: drop what a lead that stepped down to
                     it had and it lacks ('fleet status', DIFFERS), once
                     compared. Nothing of it was or is applied; no measurement
                     is touched. Asks first.
  fleet doc-images [--keep | --down] [--out DIR] [--chromium PATH]
                     For maintainers, from a repository clone only: retake the
                     Fleet docs' four dashboard images (docs/img/fleet-*.png)
                     from a week of invented data, on a throwaway InfluxDB and
                     Grafana (compose project fleet-doc-images, loopback ports
                     18086 and 13000) that is removed afterwards; never touches
                     the installed stack. Needs Docker, Chromium (--chromium or
                     CHROMIUM) and ImageMagick. --keep leaves it up to look at
                     (http://127.0.0.1:13000); --down removes a kept one; --out
                     writes the PNGs into another existing directory. No sudo
                     needed, only access to Docker (under sudo the PNGs are
                     still the invoking user's).
  cloud plan NAME [--type TYPE] [--location LOCATION] [--volume-gb N]
          [--listen tailscale|public] [--ssh-from ADDRESS...] [--ssh-key FILE.pub]
          [--version V] [--init | --join] [--url URL...] [--name NAME]
          [--replace] [--get-tofu]
                     On your own machine, without sudo: what 'cloud apply' would
                     create or change, and what the lead costs. Reads the prices
                     and the stock from Hetzner now, and runs OpenTofu's plan.
                     Changes nothing. The project's API token comes from
                     HCLOUD_TOKEN, or is asked for unseen; a read-only one is
                     enough here. By default a cx23 in nbg1 with a 10 GB
                     volume, SSH open to this machine's public address only,
                     and nothing else (--listen public opens the lead's port
                     8443 too). With --listen tailscale, the default, the server
                     gets Tailscale and joins your tailnet. Of a lead that
                     exists, what each option would change. --get-tofu: when
                     this machine has no OpenTofu 1.12 or later, download one
                     for this command, its SHA-256 checked.
                     docs/lead-on-hetzner.md
  cloud apply NAME [the options of 'cloud plan'] [--server-gone] [--confirm NAME]
                     A dedicated lead on a new server at Hetzner, or the changes
                     to one that exists: the plan, the lead's name typed as the
                     answer to its cost (--confirm NAME from a script; --yes
                     answers nothing here), the server, Tailscale on it,
                     then 'fleet lead install'. The auth key for your tailnet
                     (one use, with a tag) comes from TS_AUTHKEY, or is asked for
                     unseen; a new server on the same volume needs none.
                     --init creates a fleet, --join makes it a standby lead;
                     --url and --name are 'fleet lead install's. What was
                     chosen is remembered: the same command, or only
                     'cloud apply NAME', goes on after a cut and creates nothing
                     twice. --replace: a new server on the same volume. Before
                     a server goes or stops, its lead is stopped and its volume
                     unmounted over SSH; --server-gone goes on when it does not
                     answer. Exits 3 when the lead runs and its public address
                     does not answer from here, and 4 when the server is not in
                     your tailnet yet (it says what is left).
  cloud destroy NAME [--with-data] [--server-gone] [--confirm NAME] [--get-tofu]
                     Deletes the server, its firewall and its SSH key. Keeps the
                     volume and, with --listen public, the IPv4, says what they
                     cost, and 'cloud apply NAME' brings the lead back on them.
                     --with-data deletes those too, for good. Asks for the
                     lead's name.
  cloud status [NAME] [--get-tofu]
                     What a lead on Hetzner has now and what it costs, its
                     firewall, the ports that answer from here, and whether it
                     is as the modules ask for. Finds a lead by its labels too,
                     when this machine lost its state. Exits 1 when something
                     differs. No NAME: the leads this machine has a state of
                     and, with HCLOUD_TOKEN set, those of its project.
  cloud access plan HOSTNAME [--team TEAM] [--email ADDRESS...]
          [--account-id ID] [--zone-id ID] [--lead USER@HOST] [--get-tofu]
                     On your own machine, without sudo: what 'cloud access apply'
                     would create or change at Cloudflare. Changes nothing. The
                     API token comes from CLOUDFLARE_API_TOKEN, or is asked for
                     unseen. docs/cloudflare-tunnel-setup.md
  cloud access apply HOSTNAME [the options of 'cloud access plan']
          [--confirm HOSTNAME]
                     Grafana at HOSTNAME, behind Cloudflare Access: the login and
                     who may pass it, then the tunnel, then the DNS record. Each
                     --email is one person, and together they are the whole list.
                     What was chosen is remembered: the first run needs --team,
                     --email, --account-id and --zone-id, and a later one only
                     what changes. Asks for the name (--confirm HOSTNAME from a
                     script). Then it prints the two commands that the lead
                     needs, 'tunnel enable' and 'tunnel sso'. With --lead it runs
                     them there over SSH, and the lead gets the tunnel's token on
                     standard input. Exits 4 when the lead did not see TEAM's
                     login at the name, and says what it saw.
  cloud access destroy HOSTNAME [--confirm HOSTNAME] [--get-tofu]
                     Deletes the DNS record, the tunnel and the login, in that
                     order. First, on the lead: 'tunnel disable'.
  tunnel [status | start [--yes] | stop]
                     Cloudflare quick tunnels: public trycloudflare.com URLs
                     for the web pages, no account needed. Anyone with a URL
                     reaches that page and its login, and the URLs change on
                     every start. For assistants use 'connect --tailscale'.
  tunnel enable [HOSTNAME --team TEAM] | disable
                     Grafana at a name of yours, behind Cloudflare Access (Pro,
                     docs/cloudflare-tunnel-setup.md): starts a connector that
                     opens no port. Asks for the tunnel's token (hidden, or on
                     stdin), never as an argument. Starts only when HOSTNAME
                     already asks for the login of TEAM.cloudflareaccess.com,
                     and stops again if it does not once Grafana is behind it.
                     HOSTNAME, TEAM and the token are remembered. If the
                     connector does not connect, the one that ran before runs
                     again with its settings. Interrupted, it leaves the
                     tunnel off. On another machine, with this one's disk or
                     card, the next 'up' turns the tunnel off.
  tunnel sso [TAG | off]
                     One login instead of two: Grafana signs in, as a Viewer,
                     whoever the Access application with this audience tag let
                     through. Any other token gets Grafana's own login. Only
                     while the tunnel is on. 'off' brings back Grafana's own
                     login for everybody. Alone: how it is now. Exits 3 when
                     Grafana does not run or is not as the settings say, 5
                     when it did not take the change (a new tag is not kept).
  tunnel check [HOSTNAME --team TEAM]
        [--ip ADDRESS [--listen tailscale|public] [--lead-port PORT]]
                     The name as a stranger sees it: three requests without
                     cookies, and each has to get Access's login. An answer
                     without one stops this host's connector, whatever name
                     it was enabled for: one tunnel can serve many. Runs on
                     any computer. --ip: also the ports of that public
                     address, from outside its network: 3000 and 8086 closed,
                     and the fleet lead's as --listen says. --lead-port: that
                     port, when it is not 8443 (on a lead, its own is known).
                     Exits 1 when the name answers without a login, 3 when a
                     port or Grafana's sign-in is not as it should be, 4 when
                     an answer is not the login and does not say whether
                     Grafana is open ('enable' too, and 5 when the connector
                     does not connect).
  upgrade [--skip-doctor]
                     After a new package or checkout: pull the release's images
                     (or rebuild, from a clone), recreate what changed, refresh
                     a stale OpenClaw skill, run the doctor.
                     Read docs/upgrades.md first for a PostgreSQL or
                     InfluxDB major; 'backup' before one.
  backup [DIR] [--online]
                     pg_dumpall, then every volume the stack mounts as a
                     tarball with the stack stopped (--online: keep it running;
                     the tarballs may be inconsistent), plus the env file and
                     config directory. Default DIR: ./smoking-pi-backup-<timestamp>.
  restore DIR [--force] [--no-start] [--yes]
                     Put back the env file and config (--force: overwrite ones
                     that exist); then, after you type the project name, stop
                     the stack, replace each volume's contents from DIR's
                     tarballs and start it (--no-start: leave it stopped to
                     inspect first). The tunnel to Grafana comes back off:
                     'tunnel enable' checks its name first.
  purge [--config] [--yes]
                     Stop the stack and delete its Docker volumes -- a year of
                     measurements -- after you type the project name.
                     --config also deletes the env file, config and output
                     directories (what 'install' needs gone to start over).
  passwords [--show-secrets [--force]]
                     Show URLs, usernames and health checks. Secret VALUES
                     are hidden unless --show-secrets; that refuses a pipe
                     or a file unless --force, so they stay out of logs.
  url [--wait SECONDS]
                     The address to open in a browser -- over SSH, the one your
                     computer reaches -- the username, and whether it answers
                     (--wait: keep trying that long first). Exits 1 if not.
  config list [SECTION] | describe KEY | get KEY [--show-secrets]
         | set KEY [VALUE] [--no-apply] | unset KEY
                     Settings in the env file, by name: only keys the edition's
                     .env.template declares. 'list' groups them by section (a
                     word narrows it: 'config list alerts'); 'describe' says
                     what one does, its type and default, and what reads it.
                     'set' refuses a value of the wrong type (a number, true or
                     false, one of a list, HH:MM, a time zone, a URL) before
                     anything reads it. 'set' recreates just the services
                     whose compose entry reads the key (--no-apply: only write).
                     A secret (flagged in the template) is never taken
                     from the command line: it is asked for, or read from stdin.
                     Credentials install generated are refused: the data
                     volumes hold them.
  links [--lan auto|mdns|ADDRESS] [--tunnel https://HOST] [--off]
        [--lead-grafana URL|off]
                     Where the links in alerts and assistant answers point
                     (Pro). No option: show it. --lan auto: this machine's
                     address on the local network. --lan mdns: the .local
                     name the mdns service holds. --tunnel: the address that
                     works from anywhere (a Cloudflare tunnel), scheme included.
                     --lead-grafana: on a light probe ('role probe'), the
                     lead's Grafana (http://LEAD:3000): its Grafana links go
                     to this node's Fleet views there; without it, none.
  alerts [--telegram [--to CHAT_ID] | --openclaw [--to RECIPIENT] | --webhook
         | --off] [--test] [--yes] [--weekly DAY HH:MM | --no-weekly]
         [--digest-tz ZONE] [--quiet HH:MM-HH:MM|off]
  alerts --deadman [off]
  alerts status
                     Where alerts go (Pro): set NOTIFY_MODE and its keys, turn
                     on the alerts profile, recreate the alerter and print its
                     own delivery preflight. --telegram: a bot of your own,
                     no OpenClaw; asks for its token (hidden, or on stdin)
                     and finds the chat id from a message you send the bot.
                     --test (or answering yes) sends one labeled test
                     message: the only proof one arrives.
                     --weekly: a summary of the week before on DAY (mon..sun)
                     at HH:MM, sent only when the week had something worth
                     telling; alone or with the rest. --digest-tz: the zone
                     of every message, its schedule and quiet hours (else TZ).
                     --quiet: nothing sounds between the two times (that
                     zone); what is still going on is alerted after, what
                     is over is one silent message. status: what is set.
                     --deadman: check in with an outside service
                     (healthchecks.io) that says when this host goes
                     silent; asks for its ping URL (hidden, or on stdin).
  alerts history [--days N] [--kind KIND] [--json]
                     Every notification the alerter decided in the last N
                     days (default 7, at most 30): time in DIGEST_TZ's
                     zone, kind, outcome (sent, handed, queued, held,
                     failed, skipped-duplicate) and
                     its first line. KIND: alert, recovery, monitor,
                     pattern, watchdog, outbox_summary, quiet_bundle,
                     weekly, report.
  connect --tailscale [--off] [--yes]
                     Publish the MCP server for remote assistants through
                     Tailscale Funnel (Pro): installs Tailscale if asked, signs
                     in (printing the link), keeps Tailscale off this Pi's DNS,
                     turns Funnel on, sets MCP_PUBLIC_URL to the real ts.net
                     name and checks it from outside. --off undoes it.
  connect [NAME [--as KIND] [--check] | --list]
                     Connect an assistant (Pro). With no NAME: what is
                     connected and the URL to give one. 'connect openclaw':
                     an OpenClaw gateway on this machine (as 'openclaw'
                     below). Any other NAME: a remote assistant that can add
                     a remote MCP server; prints the URL, a one-time pairing
                     code, and the steps for that assistant (claude,
                     claude-code, chatgpt, cursor, grok, or a name that
                     starts with one, like claude-work; --as KIND for any
                     other name; --list shows them). It gets read-only
                     tools. Needs MCP_PUBLIC_URL and a tunnel: without one,
                     it offers 'connect --tailscale' (docs/remote-connector.md).
                     --check: whether NAME has called a tool since it signed
                     in, the only proof it uses your measurements.
  disconnect NAME    Sign a remote assistant out; the others keep working.
  openclaw [--check] [--push agent|message]
                     Connect this stack to an OpenClaw gateway on this machine:
                     the MCP token, the mcp profile, registration and the skill.
                     --check asks the agent a question and reads the MCP
                     server's log, which is the only thing that proves the
                     agent is using your history instead of its own shell,
                     and says which way alerts go.
                     --push agent: the agent writes each alert in your chat,
                     so you can reply to it (sets up its hooks); --push
                     message: the alerter's fixed text, relayed.
                     It also sets up the heartbeat and the weekly (below);
                     --check reports them.
                     Pro only; OpenClaw elsewhere: docs/remote-openclaw.md.
  openclaw automations [--interval 1h|3h|6h] [--disable] [--disable-builtin-heartbeat]
                     Two OpenClaw automations posting to OPENCLAW_TO: the
                     heartbeat (get_updates_since; at most one message a day,
                     never at night) and, with --push agent and the weekly on,
                     the weekly (get_weekly_summary; only a week with news).
                     A look that finds nothing costs no model turn.
                     --interval: how often the heartbeat looks (default 1h).
                     --disable removes both; --disable-builtin-heartbeat turns
                     off OpenClaw's own heartbeat, a model turn every 30-60
                     min that never looks at this Pi.
  budget [--json]
                     What the configured measurements cost (Standard, Pro):
                     samples per hour and approximate MB per day per probe,
                     most expensive first, against MEASUREMENT_BUDGET_MB_PER_DAY
                     and MEASUREMENT_BUDGET_SAMPLES_PER_HOUR. Accounting only:
                     nothing is throttled. See docs/measurement-budget.md.
  traffic [--json]
                     What the Pi sent and received (Pro): today, yesterday,
                     this week, this month, last month and the last 30 days,
                     on the uplink interface and to the Internet only, with
                     how much of each period was measured and this month's
                     traffic by service. See docs/measurement-budget.md.
  taxonomy [list [--json] | unknown [--json] | set TARGET SERVICE CAT[,CAT...] [--note TEXT] | reset TARGET]
                     What kind of service each target is (Standard, Pro):
                     a service name and categories (video, gaming,
                     ai_assistant, dns...) from the project's vocabulary,
                     beside the technical category. 'list' shows every
                     target's label and the rule behind it; 'unknown' the
                     active targets no rule labels yet. 'set' overrides one
                     target's label, 'reset' goes back to the default
                     (both need database mode; a note that starts with '-'
                     is --note=TEXT). docs/taxonomy.md.
  dns [status [--json] | test [--via ROUTER] [--json] | adopt [--dry-run] [--force] | config-restore [N] [--yes] | enable [--yes] | disable [--yes]]
                     The DNS observer (Pro): AdGuard Home on port 53, for the
                     router to forward the house's DNS to. 'enable' turns on
                     the dns profile, starts it and says what to set on the
                     router; 'status' says whether it is receiving queries and,
                     if not, why (router reverted, never configured, down).
                     'test' checks the whole path in seconds, right after
                     changing the router: the Pi answers on the LAN, resolves
                     upstream, and the router forwards unique test names here.
                     'adopt' measures what the DNS wizard selected (the
                     services behind 80% of the house's activity, plus one
                     per network and CDN): ICMP, TCP 443, HTTP/1.1, /2, /3,
                     in the dns_wizard category. Adds services; tries each
                     new layer first and skips one the host does not
                     answer, and deactivates layers silent for a day.
                     --dry-run lists, and says whether it fits the
                     measurement budget; over it, adopting is refused unless
                     --force. --retire-only only deactivates.
                     'disable' asks you to point the router back first.
                     'config-restore' lists the copies of AdGuard Home's
                     config kept before a schema migration; with N, stops the
                     observer, keeps the live file under its own schema and
                     puts AdGuardHome.yaml.schema-N back, for going back to an
                     older release. DNS stays down until that release starts
                     it (docs/upgrades.md).
                     docs/dns-observer.md.
  watchdog [status | enable [--no-reboot] | disable | check [--no-reboot] [--dry-run]]
                     Recover by itself from what used to need a power cycle:
                     a hung Wi-Fi radio (nothing, router or Internet, answers
                     through Wi-Fi for 10 min: reload the driver; 5 min later
                     still nothing: reboot, at most once every 6 h;
                     --no-reboot: never) and
                     a SmokePing whose service did not start with its
                     container (restart it, at most 3 times in 6 h).
                     'enable' installs a systemd timer that runs 'check'
                     every minute; 'status' shows what it did. Needs sudo.
                     docs/watchdog.md.
  discover           Every Smoking Pi on this network and where to open it, from
                     their DNS-SD announcements (needs avahi-browse). install,
                     up and upgrade announce this one when Avahi runs here;
                     down withdraws it.
  doctor [--live]    Instrumentation doctor (needs the doctor package).
  link               From a clone: make 'smoking-pi' a command in every directory
                     (a link in /usr/local/bin, else ~/.local/bin). setup.sh and
                     'upgrade' do it already; the package and Homebrew install
                     their own.
  paths              Where things are (home, edition, env file, config, output, images, data).
  version            Installed version.

Environment: SMOKING_PI_HOME (default: this checkout or /opt/smoking-pi),
             SMOKING_PI_EDITION (default: pro),
             SMOKING_PI_PACKAGED=1 adds docker-compose.packaged.yml (no source
             bind-mounts; the package sets it),
             SMOKING_PI_ENV_FILE, SMOKING_PI_CONFIG_DIR, SMOKING_PI_OUTPUT_DIR
             (default: beside the edition's compose file; the package sets
             /etc/smoking-pi/env, /etc/smoking-pi/config, /var/lib/smoking-pi/output).
             SMOKING_PI_VERSION pulls the published images of that release
             instead of building (packaged: the installed version unless
             set; a clone: the release tag its checkout is on, else `dev`,
             never published, so it builds; `dev` forces a build),
             SMOKING_PI_REGISTRY to pull a fork's images,
             SMOKING_PI_LISTEN_WAIT: how long `up` off a terminal (the unit at
             boot) waits for SMOKING_PI_LISTEN_ADDRESS to appear (default 300 s).
USAGE
}

command_help() {
    # `smoking-pi COMMAND --help`: COMMAND's entries in the reference above,
    # and nothing else. An entry starts at a line indented two spaces whose
    # leading words name the command ("  up | down | restart ...",
    # "  connect --tailscale ..."); it runs until the next one. Returns 1
    # when the reference has no entry for it.
    [ -n "${1:-}" ] || return 1
    usage | awk -v cmd="$1" '
        /^Environment:/ { on = 0 }
        /^  [^ ]/ {
            head = $0; sub(/^  /, "", head); sub(/   .*/, "", head)
            # The names: the first word, and the other alternatives when the
            # first is a bare word ("up | down | restart ..."). "config list
            # [SECTION] | describe KEY" names config only.
            n = split(head, w, / \| /)
            split(w[1], f, " "); on = (f[1] == cmd)
            if (w[1] !~ / /) for (i = 2; i <= n; i++) { split(w[i], f, " "); if (f[1] == cmd) on = 1 }
            if (on) found = 1
        }
        on { print }
        END { exit !found }'
}

brief() {
    # `smoking-pi` alone: what is here and the handful of commands a person
    # actually needs, not the full reference (that is --help).
    local v running total=0
    v="$(installed_version)"
    echo "smoking-pi ${v:-unknown} -- SmokePing network monitoring"
    echo
    if [ ! -d "$EDITION_DIR" ]; then
        echo "No $SMOKING_PI_EDITION edition at $EDITION_DIR."
    elif env_locked; then
        # Packaged: /etc/smoking-pi is root's, secrets included, and the
        # edition file with it, so the edition is not named here.
        # Nor can this user tell a set-up install from a package that was
        # never set up: the edition file is in there too. Name both.
        echo "The package is installed. Its settings are in $(dirname "$ENV_FILE"), which only root can read."
        echo "Run it with sudo to see its state: sudo smoking-pi"
        echo "Not set up yet? sudo smoking-pi install"
    elif [ ! -f "$ENV_FILE" ]; then
        echo "Not installed on this machine yet. Start with:"
        echo "  smoking-pi install        choose the edition, then start it"
    else
        # `config` needs no daemon, `ps` does: only a ps that answered counts.
        if running="$(compose ps --status running --services 2>/dev/null)"; then
            running="$(printf '%s' "$running" | grep -c . || true)"
            total="$(compose config --services 2>/dev/null | grep -c . || true)"
            echo "Edition:  $SMOKING_PI_EDITION, $running of $total services running"
        else
            echo "Edition:  $SMOKING_PI_EDITION (Docker did not answer: is it running, and may you use it?)"
        fi
        case "$SMOKING_PI_EDITION" in
            basic) echo "Open:     http://$(host_address):$(env_value SMOKEPING_PORT | grep . || echo 8080)/" ;;
            standard) echo "Open:     http://$(host_address):$(env_value WEB_ADMIN_PORT | grep . || echo 8080)/" ;;
            *) if [ "$(host_role)" = lead ]; then
                   echo "Role:     lead -- a dedicated lead: stores, leads and shows a fleet, measures nothing"
                   echo "Open:     $(grafana_at)   (Grafana, on Fleet – Nodes)"
               elif [ "$(host_role)" = probe ]; then
                   echo "Role:     probe -- a light probe: measures and sends to its lead, no Grafana here"
                   echo "Open:     http://$(host_address):8080/   (dashboards $(role_probe_dashboards_line))"
               else
                   echo "Open:     http://$(host_address):8080/   (Grafana on :3000)"
                   case "$(listen_address)" in 127.*) echo "          on this host only; from another computer: $(cli_name) url" ;; esac
               fi ;;
        esac
    fi
    cat <<'COMMON'

Common commands:
  smoking-pi status                   the containers and their state
  smoking-pi url                      what to open in a browser, and whether it answers
  smoking-pi passwords                usernames and health checks (--show-secrets: the values)
  smoking-pi doctor --live            is it measuring?
  smoking-pi logs [service]           follow the logs
  smoking-pi upgrade                  after a new release
  smoking-pi backup                   everything, to a directory

Every command and option: smoking-pi --help
COMMON
    # Run by its path from a clone that is not on the PATH yet.
    if [ -e "$SMOKING_PI_HOME/.git" ] && [ "${SMOKING_PI_PACKAGED:-0}" != 1 ] \
        && [ "$(readlink -f "$(command -v smoking-pi 2>/dev/null || echo /nonexistent)")" != "$(readlink -f "$SMOKING_PI_HOME/cli/smoking-pi")" ]; then
        echo
        echo "Tip: 'smoking-pi' is not a command in every directory yet: $SMOKING_PI_HOME/cli/smoking-pi link"
    fi
}
