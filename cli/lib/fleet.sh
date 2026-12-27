# shellcheck shell=bash
# smoking-pi fleet: this installation's place in a Fleet (docs/fleet.md).
# Sourced by cli/smoking-pi, never run on its own.
#
# Subcommands: `status`; on a node `join` and `leave` (fleet_join,
# fleet_leave); on the lead `init`, `token`, `nodes`, `label`, `revoke`,
# `delete-data` and `ca` (below, "The lead").

# A version 4 UUID, lowercase. /proc has one on Linux; elsewhere (macOS)
# 16 random bytes with the version and variant bits set.
fleet_new_uuid() {
    if [ -r /proc/sys/kernel/random/uuid ]; then
        tr 'A-F' 'a-f' < /proc/sys/kernel/random/uuid
        return
    fi
    local h
    h="$(od -An -tx1 -N16 /dev/urandom | tr -d ' \n')"
    printf '%s-%s-4%s-%x%s-%s\n' "${h:0:8}" "${h:8:4}" "${h:13:3}" \
        "$(( (0x${h:16:1} & 3) | 8 ))" "${h:17:3}" "${h:20:12}"
}

fleet_valid_id() {
    # Whole string (bash's `$` is end of string, not before a newline), and
    # the C locale so the ranges mean ASCII.
    local LC_ALL=C
    [[ "$1" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$ ]]
}

# This installation's node id: created the first time Fleet is touched
# (`fleet status`, `enable fleet`, `enable fleet-lead`) and kept in the env
# file from then on, so upgrades keep it and `backup`/`restore` carry it.
# Never regenerated: an id that is there but malformed was edited by hand,
# and replacing it would silently make this a different node.
fleet_ensure_node_id() {
    local id
    id="$(env_get FLEET_NODE_ID)"
    if [ -n "$id" ]; then
        fleet_valid_id "$id" && return 0
        echo "FLEET_NODE_ID in $ENV_FILE is not a node id (a lowercase version 4 UUID)." >&2
        echo "It is created once and never edited; see docs/fleet.md, \"Two installations, one node id\"." >&2
        return 1
    fi
    id="$(fleet_new_uuid)"
    fleet_valid_id "$id" || { echo "could not create a node id" >&2; return 1; }
    env_set FLEET_NODE_ID "$id"
    echo "Created this installation's Fleet node id: $id (kept in the env file; 'smoking-pi backup' carries it)."
}

# node, lead, node+lead or none, from the profiles that are on.
fleet_role() {
    local agent=0 lead=0
    profile_on fleet && agent=1
    profile_on fleet-lead && lead=1
    case "$agent$lead" in
        10) echo node ;;
        01) echo lead ;;
        11) echo node+lead ;;
        *) echo none ;;
    esac
}

# The agent's own status (fleet/status.py), as JSON; empty when it is not
# running. Read-only: `exec` into the running container, nothing started.
fleet_agent_status() {
    profile_on fleet || return 0
    compose exec -T fleet-agent python -m fleet.status 2>/dev/null || true
}

# The lead's own status, the same way; empty when it is off or not running.
fleet_lead_status() {
    profile_on fleet-lead || return 0
    compose exec -T fleet-lead python -m fleet.status 2>/dev/null || true
}

fleet_status() {
    local json=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --json) json=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    fleet_ensure_node_id >&2 || return 1
    local id name site urls mode role agent_json lead_json port
    id="$(env_get FLEET_NODE_ID)"
    name="$(env_get FLEET_NODE_NAME)"; name="${name:-node-${id:0:8}}"
    site="$(env_get FLEET_SITE_NAME)"; site="${site:-default}"
    urls="$(env_get FLEET_LEAD_URLS)"
    mode="$(env_get FLEET_LEAD_MODE)"; mode="${mode:-node}"
    role="$(fleet_role)"
    agent_json="$(fleet_agent_status)"
    lead_json="$(fleet_lead_status)"
    port="$(env_get FLEET_LEAD_PORT)"; port="${port:-8443}"
    # One parser for both outputs: the agent's and the lead's JSON are
    # read, never interpolated, and every value leaves through json.dumps
    # or print.
    FLEET_ID="$id" FLEET_NAME="$name" FLEET_SITE="$site" FLEET_URLS="$urls" \
    FLEET_MODE="$mode" FLEET_ROLE="$role" FLEET_AGENT="$agent_json" FLEET_JSON="$json" \
    FLEET_AGENT_ON="$(profile_on fleet && echo 1 || echo 0)" FLEET_CLI="$(cli_name)" \
    FLEET_LEAD="$lead_json" FLEET_PORT="$port" FLEET_HOST_ROLE="$(host_role)" \
    python3 - <<'PY'
import json, os, time


def fleet_status_verified(data, size):
    """The 'verified:' line: how far the lead confirmed its copy of this
    node (shared/modules/fleet/fleet/reconcile.py)."""
    rec = data.get("reconcile") if isinstance(data.get("reconcile"), dict) else None
    if rec is None:
        if data.get("store_id"):
            print("  verified:   not yet: no lead has asked to verify its copy (a lead of an "
                  "older release never does)")
        return
    text = (f"the lead's copy is complete up to {rec.get('verified_through')} "
            f"(from {rec.get('since')}; as of {rec.get('as_of') or '?'})")
    if rec.get("spool") and not rec.get("verified_through") and not rec.get("error"):
        text = (f"nothing yet: the lead's copy counts from {rec.get('since')}, and its first "
                f"hour has not settled (as of {rec.get('as_of') or '?'})")
    parts = []
    if rec.get("starts_late"):
        parts.append("what this probe measured before that went to the lead of that time, and "
                     "this probe keeps no copy to send (docs/fleet.md, \"Probes with no store\")")
    if rec.get("waiting"):
        parts.append(f"{rec['waiting']} h counted, waiting for the lead's answer")
    if rec.get("missing"):
        parts.append(f"{rec['missing']} h missing on the lead, being sent again (oldest "
                     f"{rec.get('oldest_hole') or '?'}, found {rec.get('hole_found_at') or '?'})")
    if rec.get("unrepairable"):
        parts.append(f"{rec['unrepairable']} h the lead still lacks after 3 tries (tried "
                     "again daily; smoking-pi logs fleet-agent)")
    if rec.get("repaired"):
        parts.append(f"{rec['repaired']} h repaired so far ({size(rec.get('repair_bytes'))})")
    if rec.get("lead_more"):
        parts.append(f"{rec['lead_more']} h where the lead holds more than this node (kept)")
    if rec.get("error"):
        parts.append(f"counting paused: {rec['error']}")
    print(f"  verified:   {text}" + ("; " + "; ".join(parts) if parts else ""))


e = os.environ
urls = [u.strip() for u in e["FLEET_URLS"].split(",") if u.strip()]
role = e["FLEET_ROLE"]
agent_on = e["FLEET_AGENT_ON"] == "1"
try:
    agent = json.loads(e["FLEET_AGENT"]) if e["FLEET_AGENT"].strip() else {}
except ValueError:
    agent = {}
if not agent_on:
    agent_state, enrolled = "off", None
elif not agent.get("state"):
    agent_state, enrolled = "not_running", None
else:
    agent_state = str(agent["state"])
    # A corrupt or mismatched enrollment is not "no": it waits for a person.
    enrolled = (None if agent_state in ("state_corrupt", "identity_mismatch")
                else bool(agent.get("enrolled")))
# The agent's own report of its link to the lead (fleet/status.py FIELDS):
# read, never interpolated into a command.
link = {k: agent.get(k) for k in ("lead_link", "lead_in_use", "last_heartbeat",
                                  "next_heartbeat", "failures", "last_error",
                                  "cert_not_after", "renew_after", "revoked_at",
                                  "detail", "site_id", "store_received")}
# The data plane (fleet/agent.py data_report): read the same way.
data = agent.get("data") if isinstance(agent.get("data"), dict) else {}
agent_urls = agent.get("lead_urls") if isinstance(agent.get("lead_urls"), list) else None
out = {
    "node_id": e["FLEET_ID"],
    "node_name": e["FLEET_NAME"],
    "site_name": e["FLEET_SITE"],
    "role": role,
    # What this host is for (`smoking-pi role`): all, lead (a dedicated
    # lead, which measures nothing) or probe (a light probe, no Grafana).
    "host_role": e["FLEET_HOST_ROLE"],
    "lead_mode": e["FLEET_MODE"] if "lead" in role else None,
    "lead_urls": urls,
    "agent": agent_state,
    "enrolled": enrolled,
    "fleet_id": agent.get("fleet_id") if enrolled else None,
    "site_id": link["site_id"] if enrolled else None,
    # The list the agent holds (a lead may have replaced the one joined with).
    "agent_lead_urls": agent_urls if enrolled else None,
    # The link to the lead (ok, failing, idle); the container's own health
    # is only whether the agent process is alive.
    "lead_link": link["lead_link"],
    "lead_in_use": link["lead_in_use"],
    "last_heartbeat": link["last_heartbeat"],
    "next_heartbeat": link["next_heartbeat"],
    "failures": link["failures"],
    "last_error": link["last_error"],
    "cert_not_after": link["cert_not_after"],
    "renew_after": link["renew_after"],
    "revoked_at": link["revoked_at"],
    "store_received": link["store_received"],
    # Whether its lead alerts for the probes that keep no store, as the
    # lead's last heartbeat answer said (true, false: said no or too old to
    # say, null: no answer yet). What `role probe --no-store` checks.
    "lead_alerts": (agent.get("lead_alerts") if isinstance(agent.get("lead_alerts"), bool)
                    else None) if enrolled else None,
    # With no store and a path meter: whether the lead says when a loss
    # episode is under way here, so the path meter traces it (null: not
    # such a probe, or no answer yet).
    "episodes_told": (agent.get("episodes_told") if isinstance(agent.get("episodes_told"), bool)
                      else None) if enrolled else None,
    # What leaves this node: the store as applied, the replication's
    # queue, the history seed (docs/fleet-reference.md, "Data: what a node sends").
    "data": data if enrolled else None,
}
# The lead side: what its own status file says (fleet/lead.py).
try:
    lead = json.loads(e["FLEET_LEAD"]) if e["FLEET_LEAD"].strip() else {}
except ValueError:
    lead = {}
if "lead" in role:
    facts = lead.get("lead") if isinstance(lead.get("lead"), dict) else {}
    out["lead"] = {
        "state": str(lead["state"]) if lead.get("state") else "not_running",
        "fleet_id": lead.get("fleet_id"),
        "fleet_name": facts.get("fleet_name"),
        "nodes": facts.get("nodes"),
        "root_key_online": facts.get("root_key_online"),
        "root_sha256": facts.get("root_sha256"),
        # Its place in the fleet's lead roster and the lead list it
        # publishes (fleet/roster.py; absent from a lead of v2.58 or older).
        "role": facts.get("role"),
        # A standby's copy of the active lead's registry (fleet/standby.py),
        # and on the active lead its standbys.
        "copy": facts.get("copy") if isinstance(facts.get("copy"), dict) else None,
        "standbys": facts.get("standbys") if isinstance(facts.get("standbys"), list) else None,
        "epoch": facts.get("epoch"),
        "superseded": facts.get("superseded") if isinstance(facts.get("superseded"), dict)
        else None,
        # The active lead said this lead was removed (fleet/roster.py mark_removed).
        "removed": facts.get("removed") if isinstance(facts.get("removed"), dict) else None,
        "nodes_ahead": facts.get("nodes_ahead"),
        # Probes on another lead's list at this very epoch (fleet/service.py _beside).
        "nodes_other_list": facts.get("nodes_other_list"),
        # The lead this one replaced still publishes: two leads serve (roster.catch_up).
        "replaced_publishing": facts.get("replaced_publishing")
        if isinstance(facts.get("replaced_publishing"), dict) else None,
        # Other leads that also serve, each listing this one retired, as its
        # last check saw them, and why it does not resolve (fleet/stepdown.py).
        "two_leads": facts.get("two_leads") if isinstance(facts.get("two_leads"), list)
        else None,
        # This lead stepped down by itself: to whom, and why (fleet/roster.py step_down).
        "stepped_down": facts.get("stepped_down")
        if isinstance(facts.get("stepped_down"), dict) else None,
        # What leads that stepped down to this one had that it does not
        # (fleet/differences.py): shown, never applied.
        "differences": facts.get("differences")
        if isinstance(facts.get("differences"), list) else None,
        # The one lead that may read the history here (fleet/settings.py HistoryReader).
        "history_reader": facts.get("history_reader")
        if isinstance(facts.get("history_reader"), dict) else None,
        # The store nodes replicate to (fleet/store.py facts; no secret).
        "store": facts.get("store") if isinstance(facts.get("store"), dict) else None,
        # Whether this lead's alerter alerts for the probes with no store,
        # and those probes, by name (fleet/lead.py; absent from an older lead).
        "alerts_for_probes": facts.get("alerts_for_probes"),
        "probes_with_no_store": facts.get("probes_with_no_store")
        if isinstance(facts.get("probes_with_no_store"), list) else None,
        # When the lead service wrote these facts (every minute, fleet/lead.py
        # housekeeping): a standby's list changes only at its registry copy,
        # so a status read just after a copy may still show the one before.
        "as_of": lead.get("at") if isinstance(lead.get("at"), (int, float)) else None,
        "port": int(e["FLEET_PORT"]) if e["FLEET_PORT"].isdigit() else e["FLEET_PORT"],
        "problems": [str(p) for p in lead.get("problems") or []],
    }
else:
    out["lead"] = None
if e["FLEET_JSON"] == "1":
    print(json.dumps(out, indent=1))
    raise SystemExit(0)

cli = e["FLEET_CLI"]
roles = {
    "none": f"none (Fleet is off: {cli} enable fleet)",
    "node": "node (the fleet agent is on)",
    "lead": "lead",
    "node+lead": "node and lead",
}
if "lead" in role:
    mode = out["lead_mode"]
    roles[role] += f", lead mode {mode}"
    # The lead measures either way (docs/fleet.md, "Limits"); the mode only
    # says whether its own data is in the Fleet views. Its own agent is not
    # needed for that, so no next step is suggested here.
    roles[role] += (" (its own measurements are in the Fleet views)" if mode == "node"
                    else " (its own measurements stay out of the Fleet views)")
_lead_now = out.get("lead") or {}
_not_active = bool(_lead_now.get("role") not in (None, "active") or _lead_now.get("superseded")
                   or _lead_now.get("removed"))
_place_unknown = not _not_active and _lead_now.get("role") is None
if (role == "lead" and agent_state == "off" and out["lead_mode"] == "node"
        and _lead_now.get("role") == "active" and not _lead_now.get("superseded")
        and not _lead_now.get("removed")):
    # Its data is in the Fleet views while it leads, from its own bucket;
    # without its agent in the fleet and on, it would not follow a move of
    # the role. (Whether an agent that is off is enrolled is not known here.)
    enrolled_text = (f"no, or its agent is off: its own measurements would not follow the "
                     f"lead role to another Pi ('{cli} fleet join --self' does both)")
elif role == "lead" and agent_state == "off" and e["FLEET_HOST_ROLE"] == "lead":
    enrolled_text = "not needed (this host measures nothing)"
elif role == "lead" and agent_state == "off" and (_not_active or _place_unknown) and (
        out["lead_mode"] == "dedicated"):
    enrolled_text = ("not needed (FLEET_LEAD_MODE=dedicated: this host's own measurements stay out "
                     "of the fleet)")
elif role == "lead" and agent_state == "off" and _not_active:
    # Not the lead any more, or not yet: like any probe's, its measurements
    # get to the lead through its agent alone.
    enrolled_text = (f"no, or its agent is off: this host is not the fleet's active lead, so its "
                     f"own measurements reach that lead only through its agent (sudo {cli} enable "
                     "fleet, then look at this line again)")
elif role == "lead" and agent_state == "off" and _place_unknown:
    enrolled_text = ("not known: this host's lead service does not say now whether this host is "
                     "the fleet's active lead. Look at this line again when it does")
elif role == "lead" and agent_state == "off":
    enrolled_text = "not needed (this host is the lead)"
elif agent_state == "off":
    enrolled_text = "not known (the fleet agent is off)"
elif agent_state == "not_running":
    enrolled_text = f"not known (the fleet agent is not running: {cli} up)"
elif agent_state == "state_corrupt":
    enrolled_text = "not known: the agent's enrollment file is corrupt (docs/fleet.md)"
elif agent_state == "identity_mismatch":
    enrolled_text = ("not as this node: the agent is enrolled under another node id "
                     "(docs/fleet.md, \"Two installations, one node id\")")
elif agent_state == "revoked":
    enrolled_text = (f"revoked from fleet {out['fleet_id'] or '?'} at {link['revoked_at'] or '?'}: "
                     f"nothing is sent; '{cli} fleet leave' clears it")
elif agent_state == "cert_expired":
    enrolled_text = (f"yes, fleet {out['fleet_id'] or '?'}, but the certificate expired "
                     f"({link['cert_not_after'] or '?'}): re-join with '{cli} fleet leave "
                     f"--force' then '{cli} fleet join'")
elif enrolled:
    enrolled_text = f"yes, fleet {out['fleet_id'] or '?'}"
else:
    enrolled_text = "no"
print("Fleet (docs/fleet.md)")
print(f"  node id:    {out['node_id']}")
print(f"  node name:  {out['node_name']}")
print(f"  site:       {out['site_name']}")
lead_facts = out.get("lead") or {}
# What the lead is now, from the facts its lead service reports (the same
# source as the "lead:" and "lead list:" lines below): a lead that stepped
# down, or was removed, is not called a lead by the first line.
probe = ("probe and " if role == "node+lead" else "")
agent_too = ("its agent reports and sends its data to the active lead like any probe; "
             if role == "node+lead" else "")
if lead_facts.get("removed"):
    roles[role] = (f"{probe}removed lead: {agent_too}the active lead removed it from the "
                   f"fleet's leads, so it takes no role ({cli} fleet lead leave turns it off)")
elif lead_facts.get("role") == "standby":
    # A standby lead: say both roles plainly (docs/fleet.md, "A second lead").
    roles[role] = (f"{probe}standby lead: {agent_too}its lead service serves no probe, and "
                   "keeps a copy of the active lead's registry")
elif lead_facts.get("role") == "retired":
    roles[role] = (f"{probe}retired lead: {agent_too}the role moved to another Pi; its lead "
                   "service serves no probe, and tells each where the active lead is")
elif lead_facts.get("role") == "unlisted":
    roles[role] = (f"{probe}lead no longer in its fleet's leads: {agent_too}its lead service "
                   "serves no probe")
elif lead_facts.get("role") == "active" and lead_facts.get("superseded"):
    roles[role] = roles[role].replace("lead, lead mode", "replaced lead (it serves no probe: "
                                      "see lead list below), lead mode", 1)
elif lead_facts.get("role") == "active":
    roles[role] = roles[role].replace("lead, lead mode", "active lead, lead mode", 1)
print(f"  role:       {roles[role]}")
if e["FLEET_HOST_ROLE"] == "lead":
    print(f"  host role:  lead: a dedicated lead, it stores, leads and shows, and measures nothing"
          f" ({cli} role)")
elif e["FLEET_HOST_ROLE"] == "probe":
    print(f"  host role:  probe: a light probe, it measures and sends, and shows nothing of its own:"
          f" its dashboards are the lead's ({cli} role)")
if not urls:
    print("  leads:      none set")
elif role == "none":
    # Neither a lead nor a node now: the setting is kept (for 'enable
    # fleet-lead' to resume, or 'enable fleet' on a node that is still
    # enrolled), but nothing uses it.
    print(f"  leads:      none in use (FLEET_LEAD_URLS keeps {', '.join(urls)} for when Fleet is"
          " turned on again)")
else:
    print(f"  leads:      {', '.join(urls)}")
print(f"  enrolled:   {enrolled_text}")
if agent_state not in ("off", "not_running"):
    print(f"  agent:      {agent_state}"
          + (f" (link to the lead: {link['lead_link']})" if link["lead_link"] else ""))
if enrolled:
    if agent_urls and agent_urls != urls:
        print(f"  lead list:  {', '.join(agent_urls)} (the lead's latest; the agent uses it)")
    if agent_state == "stopped" and link["detail"]:
        print(f"  stopped:    {link['detail']}")
    print(f"  lead now:   {link['lead_in_use'] or 'none answered yet'}")
    print(f"  heartbeat:  last {link['last_heartbeat'] or 'never (since the agent started)'}"
          + (f", next {link['next_heartbeat']}" if link["next_heartbeat"] else ""))
    if link["failures"]:
        print(f"  failing:    {link['failures']} attempt(s): {link['last_error'] or '?'}"
              " (the node keeps measuring on its own)")
    if link["cert_not_after"]:
        print(f"  cert until: {link['cert_not_after']} (renews from {link['renew_after']})")
    def size(n):
        if not isinstance(n, int):
            return "?"
        for unit, b in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
            if n >= b:
                return f"{n / b:.1f} {unit}"
        return f"{n} bytes"
    rep = data.get("replication") if isinstance(data.get("replication"), dict) else None
    seed = data.get("seed") if isinstance(data.get("seed"), dict) else None
    if data and data.get("capable") is False:
        print(f"  data:       not sent: {data.get('why_not') or '?'}")
    elif data:
        fwd = data.get("forwarder") if isinstance(data.get("forwarder"), dict) else {}
        if not data.get("store_id"):
            store_text = "none named by the lead yet (nothing leaves this node)"
        elif data.get("local"):
            store_text = "this host's own InfluxDB: nothing to send"
        elif data.get("applied"):
            # The store as the forwarder last reached it: the lead named one
            # URL, and the forwarder tries it first, then the same path under
            # the lead's other addresses (store_targets). A lead publishes
            # several addresses (LAN, overlay) and a probe at another site
            # reaches only some: one that does not answer while another
            # takes the writes is a fact about the network, not a fault.
            # "Works" needs the lead to have taken the last write (a 2xx,
            # last_accepted_at), not just answered it; "not reaching" needs
            # a few writes in a row lost (unreachable_streak), not one cut.
            # Times are the agent's own RFC 3339 UTC strings: they compare
            # as text.
            enrolled = data.get("store_url") or "?"
            in_use = fwd.get("last_store") or enrolled
            bucket = data.get("bucket_name") or "?"
            reached_at, cut_at = fwd.get("last_at"), fwd.get("last_unreachable_at")
            accepted_at = fwd.get("last_accepted_at")
            streak = fwd.get("unreachable_streak")
            streak = streak if isinstance(streak, int) else 0
            answered = fwd.get("store_answered_at")
            answered = answered if isinstance(answered, dict) else {}
            since = data.get("applied_at") or "?"
            cut_last = bool(cut_at and (not reached_at or cut_at > reached_at))
            if cut_last and streak >= 3:
                store_text = (f"{enrolled} (bucket {bucket}), set up since {since}; NOT "
                              f"REACHING THE LEAD: the last {streak} writes got through to "
                              "none of its addresses (no connection, or cut on the way; last "
                              f"at {cut_at}); the measurements stay queued on this node and "
                              "InfluxDB keeps retrying")
                if fwd.get("last_store") and reached_at:
                    store_text += f" (last through {fwd['last_store']} at {reached_at})"
            else:
                store_text = (f"{in_use} (bucket {bucket}), "
                              f"{'replicating' if reached_at else 'set up'} since {since}")
                if in_use != enrolled:
                    if accepted_at and reached_at and accepted_at >= reached_at:
                        store_text += ": replication works through this address of the lead."
                    else:
                        store_text += (": the lead answers through this address, but did not "
                                       "take the last write (HTTP "
                                       f"{fwd.get('last_lead_status') or '?'}).")
                    store_text += f" The address the lead gave, {enrolled}, "
                    if answered.get(enrolled):
                        store_text += (f"answered until {answered[enrolled]} and not since; "
                                       "the writes take this one meanwhile")
                    else:
                        store_text += ("has not answered from this node since the agent "
                                       "started; nothing to fix if it is on a network this "
                                       "site does not reach")
                if cut_last:
                    store_text += (f"; the last write did not get through (at {cut_at}), "
                                   "InfluxDB sends it again")
        else:
            store_text = "received, not set up yet"
        print(f"  store:      {store_text}")
        la = out.get("lead_alerts")
        print("  lead alerts: " + ("yes, for this probe when it keeps no store" if la is True
                                   else "no (a dedicated lead, alerts off there, or a lead "
                                        "too old to say)" if la is False
                                   else "not known yet (no answer from the lead)"))
        told = out.get("episodes_told")
        if told is not None:
            print("  episode traces: " + ("yes, when the lead sees a loss episode here" if told
                                          else "no (the lead does not say when a loss episode "
                                               "is under way: it does not alert for this "
                                               "probe, or is too old to say)"))
        if data.get("error"):
            print(f"  data error: {data['error']}")
        # A probe with no store (MEASUREMENT_SINK=spool): its queue is the
        # spool the fleet agent ships (shared/modules/fleet/fleet/shipper.py).
        spool = data.get("spool") if isinstance(data.get("spool"), dict) else None
        if rep:
            code = rep.get("latest_response_code")
            answer = ("?" if not isinstance(code, int) else f"{code}" if code
                      else "none (the store cannot be reached)" if rep.get("latest_error")
                      else "none yet (nothing sent so far)")
            print(f"  queue:      {size(rep.get('remaining_bytes'))} waiting, limit "
                  f"{size(rep.get('max_queue_bytes'))}; "
                  f"{'the store' if spool else 'InfluxDB'}'s last answer: {answer}"
                  + (f" (as of {rep['as_of']}; looked at once a minute)"
                     if rep.get("as_of") and not spool else
                     f" (as of {rep['as_of']})" if rep.get("as_of") else ""))
            if rep.get("queue_full"):
                print("  QUEUE FULL: the newest measurements are not kept for the store until "
                      "it is reachable (they stay on this node)")
            if rep.get("latest_error") and code != 204:
                print(f"  last error: {rep['latest_error']}")
            if rep.get("stalled_since"):
                why = ("the lead does not answer this node (see failing: below)"
                       if link.get("lead_link") == "failing" else
                       "the lead answers this node's reports, but the queue does not move")
                print(f"  STALLED:    nothing has reached the lead since {rep['stalled_since']}, "
                      f"while {size(rep.get('remaining_bytes'))} wait here: {why}. The lead's "
                      "copy is behind; this node's own data is complete (docs/fleet.md, \"A "
                      "probe sends nothing\")")
        if spool and spool.get("error"):
            print(f"  spool:      {spool['error']} ({spool.get('path') or '?'}); the queue "
                  "and verified hours cannot be shown (smoking-pi logs fleet-agent)")
        elif spool:
            print(f"  spool:      {spool.get('pending_lines') or 0} line(s) to send, oldest "
                  f"point {spool.get('oldest_point') or '-'}; {spool.get('acked_lines') or 0} "
                  "stored on the lead since the agent started"
                  + (f"; waiting: {spool['waiting_because']}"
                     if spool.get("waiting_because") else ""))
            if spool.get("dead_lines"):
                print(f"  dead letters: {spool['dead_lines']} line(s) the lead refused as "
                      f"invalid ({spool.get('dead_hours') or '?'} h, oldest "
                      f"{spool.get('oldest_dead_point') or '?'}): missing from the lead's "
                      "copy, kept in this node's spool, never sent again "
                      "(smoking-pi logs fleet-agent)")
        if data.get("token_refused"):
            print(f"  token:      the lead's InfluxDB refused this node's token or bucket "
                  f"(HTTP {data['token_refused']}); writes stay queued, and the lead is asked "
                  "for a new token")
        if fwd.get("rejected"):
            print(f"  rejected:   {fwd['rejected']} batch(es) the lead's InfluxDB refused as "
                  f"invalid points, last at {fwd.get('rejected_last_at') or '?'}: missing from "
                  "the lead's copy, still on this node (smoking-pi logs fleet-agent)")
        if fwd.get("local_refused"):
            print(f"  turned away: {fwd['local_refused']} request(s) from this node's InfluxDB "
                  f"the forwarder refused, last {fwd.get('last_local_status') or '?'} at "
                  f"{fwd.get('last_local_at') or '?'} (smoking-pi logs fleet-agent)")
        if fwd.get("cut_by_influxdb"):
            print(f"  cut:        {fwd['cut_by_influxdb']} write(s) from this node's InfluxDB "
                  f"cut short or unreadable, last at {fwd.get('last_cut_at') or '?'}; "
                  "InfluxDB sends them again (smoking-pi logs fleet-agent)")
        if fwd.get("unreachable"):
            print(f"  unreachable: {fwd['unreachable']} write(s) no lead could take (no "
                  f"connection, or cut on the way), last at "
                  f"{fwd.get('last_unreachable_at') or '?'}; they stay queued")
        if fwd.get("busy"):
            print(f"  busy:       {fwd['busy']} write(s) asked to come back in a few seconds "
                  "(normal under load)")
        if fwd.get("saturated"):
            print(f"  saturated:  {fwd['saturated']} connection(s) from this node's InfluxDB "
                  f"closed unanswered (too many open at once), last at "
                  f"{fwd.get('last_saturated_at') or '?'}; InfluxDB retries them "
                  "(smoking-pi logs fleet-agent)")
        if fwd.get("last_refused"):
            # A refusal older than the lead's last accepted write is past:
            # shown with its time, never as the current state. Both times
            # are the agent's own RFC 3339 UTC strings, so they compare as text.
            accepted, refused_at = fwd.get("last_accepted_at"), fwd.get("last_refused_at")
            if accepted and refused_at and accepted > refused_at:
                print(f"  refused:    last at {refused_at} ('{fwd['last_refused']}'), "
                      f"recovered: the lead takes this node's writes again (last at "
                      f"{accepted})")
            else:
                print(f"  refused:    the lead last refused this node's writes "
                      f"('{fwd['last_refused']}') at {refused_at or '?'}; "
                      "they stay queued here")
        if seed:
            state = seed.get("state")
            text = (f"{state} (as of {seed.get('as_of') or '?'}), {seed.get('since')} to "
                    f"{seed.get('until')}, copied up to "
                    f"{seed.get('cursor') or seed.get('since')}, {size(seed.get('bytes_sent'))} "
                    f"sent at most {size(seed.get('rate'))}/s")
            if seed.get("rejected_batches"):
                text += f", {seed['rejected_batches']} batch(es) rejected"
            if state == "failed":
                text += f" (error id {seed.get('error_id') or '?'}: {seed.get('detail') or '?'})"
            elif state in ("paused", "pending") and seed.get("detail"):
                text += f" ({seed['detail']})"
            print(f"  seed:       {text}")
        fleet_status_verified(data, size)
elif "lead" not in role and agent_state in ("off", "not_running", "not_enrolled"):
    # Only on an installation that is neither a lead nor enrolled: a lead
    # does not join (its own data is local either way).
    print(f"Join a fleet: {cli} fleet join (paste the join string '{cli} fleet token' "
          "printed on the lead).")
lead = out["lead"]
if lead is not None:
    state = lead["state"]
    if state == "serving" and lead["role"] == "retired":
        text = (f"retired from fleet {lead['fleet_id']} ({lead['fleet_name'] or 'unnamed'}): "
                "the role moved to another Pi; this lead tells probes where it is, and keeps "
                "its data and keys")
    elif state == "serving" and lead["role"] == "standby":
        text = (f"standby of fleet {lead['fleet_id']} ({lead['fleet_name'] or 'unnamed'}) "
                f"on port {lead['port']}: it tells probes where the active lead is")
    elif state == "serving":
        nodes = lead["nodes"] or {}
        counted = ", ".join(f"{n} {k}" for k, n in sorted(nodes.items())) or "no nodes yet"
        text = (f"serving fleet {lead['fleet_id']} ({lead['fleet_name'] or 'unnamed'}) "
                f"on port {lead['port']}: {counted}")
    elif state == "not_running":
        text = f"not running ({cli} up)"
    elif state == "no_fleet":
        text = f"no fleet yet ({cli} fleet init --url https://<this host>:{lead['port']})"
    elif state == "no_urls":
        text = f"not serving: FLEET_LEAD_URLS is empty ({cli} fleet init --url ...)"
    else:
        text = f"not serving ({state}): " + "; ".join(lead["problems"] or ["see its log"])
    print(f"  lead:       {text}")
    sup = lead["superseded"]
    if state == "serving" and sup:
        print(f"  lead list:  REPLACED: a probe reported epoch {sup.get('epoch')} from lead "
              f"{sup.get('lead_id')}, above this lead's {lead['epoch']}; this lead serves no "
              "probe (docs/fleet.md, \"The doctor's Fleet warnings\")")
    elif state == "serving" and lead["role"] and lead["role"] != "active":
        as_of = (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(lead["as_of"]))
                 if lead.get("as_of") else None)
        print(f"  lead list:  epoch {lead['epoch']}"
              + (f" as of {as_of} (this status is written every minute; the list changes "
                 f"at each copy below; '{cli} fleet lead list' reads it now)" if as_of else "")
              + f"; this lead is {lead['role']}: it serves no probe, and tells each where "
              "the lead is")
        down = lead.get("stepped_down") or {}
        rule = down.get("rule") if isinstance(down.get("rule"), dict) else None
        if down and lead["role"] == "retired":
            to = str(down.get("lead_id") or "?")[:8]
            if rule:
                print(f"  stepped down: at {down.get('at')}, to lead {to}: both served as the "
                      f"fleet's lead, each listing the other retired, and its term began at "
                      f"lead list epoch {rule.get('theirs')}, this lead's at {rule.get('own')} "
                      "(the later term keeps the role; docs/fleet.md, \"Two leads serve\")")
            else:
                print(f"  stepped down: at {down.get('at')}, to lead {to}, which took the role "
                      "while this lead was away (docs/fleet.md, \"When the lead is lost\")")
            term = down.get("term") if isinstance(down.get("term"), dict) else {}
            enrolled = [e for e in term.get("enrolled") or [] if isinstance(e, dict)]
            revoked = [e for e in term.get("revoked") or [] if isinstance(e, dict)]
            more_e = int(term.get("enrolled_not_listed") or 0)
            more_r = int(term.get("revoked_not_listed") or 0)
            if enrolled or revoked or more_e or more_r:
                def names(items):
                    return ", ".join(f"{e.get('node_name')} ({str(e.get('node_id'))[:8]})"
                                     for e in items[:8]) + (" ..." if len(items) > 8 else "")
                print(f"  its term:   since {term.get('since') or 'its first setup'}, this lead "
                      f"enrolled {len(enrolled) + more_e} probe(s)"
                      + (f" ({names(enrolled)})" if enrolled else "")
                      + f" and revoked {len(revoked) + more_r}"
                      + (f" ({names(revoked)})" if revoked else "")
                      + ". Its registry and stores are kept here.")
            notice, digest = down.get("notice"), down.get("digest")
            if notice == "pending":
                print(f"  notice:     NOT DELIVERED YET: lead {to} has not answered that this lead "
                      "stepped down (it keeps warning until it does); this lead sends it again, "
                      "every few minutes, at most an hour apart")
            elif notice == "older_release":
                print(f"  notice:     delivered; lead {to} runs an older release: it compared "
                      f"nothing. Compare '{cli} fleet nodes' on both leads")
            elif notice == "lead_gone":
                print(f"  notice:     not delivered: lead {to} is no longer in this lead's roster. "
                      f"Compare '{cli} fleet nodes' on the leads")
            elif notice == "not_awaited":
                print(f"  notice:     delivered; lead {to} was not waiting for this lead and took "
                      f"none of it. Compare '{cli} fleet nodes' on both leads")
            elif notice == "confirmed":
                if digest == "kept":
                    print(f"  notice:     confirmed; '{cli} fleet status' on lead {to} lists what "
                          "it lacks of this lead's records (DIFFERS)")
                else:
                    print(f"  notice:     confirmed; this lead's registry "
                          + ("was too large to send" if digest in ("too_many", "too_large")
                             else "was not compared there")
                          + f": compare '{cli} fleet nodes' on both leads")
        copy = lead["copy"] or {}
        if copy.get("state") == "ok":
            print(f"  copy:       the active lead's registry ({copy.get('nodes')} node(s)), taken "
                  f"{copy.get('taken_at')} from {copy.get('from')}; again every 10 minutes")
        elif copy.get("state") == "refused":
            print(f"  copy:       REFUSED: {copy.get('last_error')}. If this Pi was removed from "
                  f"the fleet's leads: {cli} fleet lead leave")
        elif copy.get("state") == "failing":
            print(f"  copy:       failing ({copy.get('failures')} attempt(s)): "
                  f"{copy.get('last_error')}; it keeps trying every 10 minutes")
        elif copy:
            print("  copy:       starting (the first one within a minute of the start)")
    elif state == "serving" and lead["epoch"]:
        ahead = lead["nodes_ahead"] or 0
        for sb in lead["standbys"] or []:
            print(f"  standby:    {sb.get('described') or sb.get('name') or sb.get('lead_id', '?')[:8]}"
                  ": registry copied "
                  f"{sb.get('copied_at') or 'not yet'}")
        other = lead.get("nodes_other_list") or 0
        print(f"  lead list:  epoch {lead['epoch']}"
              + (f"; {ahead} probe(s) hold a newer one ({cli} doctor --live)" if ahead else "")
              + (f"; {other} probe(s) hold another lead's list at this epoch ({cli} doctor "
                 "--live)" if other else ""))
        both = lead.get("replaced_publishing")
        if both:
            nodes = [str(n)[:8] for n in both.get("nodes") or [both.get("node_id")] if n]
            print(f"  TWO LEADS:  the lead this one replaced ({both.get('lead_id', '?')[:8]}) "
                  f"still publishes lead lists, by the report of {len(nodes)} probe(s) "
                  f"({', '.join(nodes)}; last at {both.get('at')}, epoch {both.get('epoch')}). "
                  "If that Pi is verifiably off and one probe alone reports it, that probe is "
                  f"the problem: sudo {cli} fleet revoke PROBE. Otherwise two leads serve; keep "
                  f"one: on the other, sudo {cli} disable fleet-lead; then here, sudo {cli} "
                  f"fleet lead remove {both.get('lead_id', '?')[:8]} (docs/fleet.md, \"Two "
                  "leads serve\")")
        why_text = {
            "no_term_here": "this lead's term began before this release, so it does not know when",
            "no_term_there": "the other lead does not say when its term began (an older release, "
                             "or a term begun before it)",
            "term_above_list": "the other lead claims a term above its own lead list",
            "list_far_above": "the other lead's list is more than 8 versions above this lead's",
            "awaited": "the other lead is the one this lead took the role from, and it has not "
                       "said it stepped down",
            "refused": "its answer did not pass this lead's checks (its log says which)",
        }
        for t in lead.get("two_leads") or []:
            if not isinstance(t, dict):
                continue
            other_id = str(t.get("lead_id") or "?")[:8]
            if t.get("why") == "keep":
                print(f"  TWO LEADS:  lead {other_id} also serves as this fleet's lead (seen since "
                      f"{t.get('since')}); its term began earlier (lead list epoch "
                      f"{t.get('theirs')}, this lead's {t.get('own')}), so it steps down by "
                      "itself when it next asks this lead (each lead asks every minute). If this "
                      "line stays, see docs/fleet.md, \"Two leads serve\"")
            else:
                print(f"  TWO LEADS:  lead {other_id} also serves as this fleet's lead (seen since "
                      f"{t.get('since')}), and it does not resolve by itself: "
                      f"{why_text.get(t.get('why'), t.get('why'))}. Keep one: on the other, "
                      f"sudo {cli} disable fleet-lead; then here, sudo {cli} fleet lead remove "
                      f"{other_id} (docs/fleet.md, \"Two leads serve\")")
        for d in lead.get("differences") or []:
            if not isinstance(d, dict):
                continue
            who = str(d.get("lead_id") or "?")[:8]
            print(f"  DIFFERS:    lead {who} stepped down to this one at {d.get('at') or '?'}; "
                  "by its own report, not verified here, it had what this lead does not. "
                  "Nothing of it was applied; check each line before running its command:")
            for e in d.get("unknown_here") or []:
                print(f"    unknown here: {e.get('node_name')} ({str(e.get('node_id'))[:8]}), "
                      f"enrolled on {who}: it must join again ({cli} fleet token, then "
                      f"{cli} fleet join on that probe)")
            for e in d.get("state_there") or []:
                print(f"    {e.get('state')} there: {e.get('node_name')} "
                      f"({str(e.get('node_id'))[:8]}), active here: sudo {cli} fleet revoke "
                      f"{str(e.get('node_id'))[:8]}")
            for e in d.get("named_there") or []:
                import shlex
                name_, site_ = str(e.get("node_name")), e.get("site_name")
                new_site = bool(site_) and site_ != e.get("here_site")
                site = f" --site {shlex.quote(str(site_))}" if new_site else ""
                text = (f"    named there: {e.get('here_name')} ({str(e.get('node_id'))[:8]}) is "
                        f"'{name_}' on {who}" + (f", site '{site_}'" if new_site else ""))
                if name_.startswith("-") or (new_site and str(site_).startswith("-")):
                    # A value that reads as an option: no command to paste.
                    print(text + f": a name starting with '-' is not one {cli} fleet label takes")
                else:
                    print(text + f": to take it, sudo {cli} fleet label "
                          f"{str(e.get('node_id'))[:8]} --name {shlex.quote(name_)}{site}")
            more = sum(int(d.get(k + "_not_listed") or 0)
                       for k in ("unknown_here", "state_there", "named_there"))
            if more:
                print(f"    and {more} more not listed ('{cli} fleet nodes' on both leads)")
            if d.get("malformed"):
                print(f"    {d['malformed']} entr{'y' if d['malformed'] == 1 else 'ies'} not "
                      "shown: malformed")
            if d.get("refused"):
                print(f"    its registry was not looked at (more entries than allowed): "
                      f"compare '{cli} fleet nodes' on both leads")
            print(f"    Each line goes by itself once this lead agrees; the rest: sudo {cli} "
                  f"fleet lead dismiss-differences {who}")
    if lead["history_reader"]:
        print(f"  shared:     its history: {lead['history_reader'].get('said')} "
              f"({cli} fleet lead share-history)")
    store = lead["store"]
    if state == "serving" and store:
        kept = (f"{store.get('retention_days')} days" if store.get("retention_days")
                else "forever")
        if store.get("state") == "ready":
            print(f"  store:      ready: each node in its own bucket node-<id>, kept {kept} "
                  f"({cli} fleet nodes)")
            if store.get("credential") == "operator":
                # docs/fleet-reference.md, "Who holds which credential".
                print(f"  credential: this lead holds InfluxDB's operator token: whoever takes "
                      f"it over administers InfluxDB. Give it its own: sudo {cli} fleet lead "
                      "credential")
            if lead["probes_with_no_store"] and lead["alerts_for_probes"] is False:
                print("  NO ALERTS:  nothing alerts for "
                      + ", ".join(map(str, lead["probes_with_no_store"]))
                      + ": a probe with no store runs no alerter, and "
                      + ("this dedicated lead runs none either. To have alerts, give the probe "
                         f"its store again: on it, {cli} role probe --store, then {cli} enable "
                         "alerts if it says that its own are off"
                         if e["FLEET_HOST_ROLE"] == "lead" else
                         f"alerts are off on this lead: {cli} enable alerts")
                      + " (docs/probe-no-store.md, \"Who alerts\")")
            # The node directory the Fleet views read (docs/fleet.md, "Seeing the fleet").
            directory = store.get("directory") or {}
            for gone in directory.get("no_new_data") or []:
                newest = gone.get("newest_point")
                when = (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(newest))
                        if isinstance(newest, int) else "never")
                print(f"  no data:    {gone.get('node_name') or gone.get('node_id')} reports in, "
                      f"but nothing new from it here since {when}; this lead cannot tell why: "
                      "'fleet status' on it says whether it sends or measures (docs/fleet.md, "
                      "\"A probe sends nothing\")")
            partial = [h for h in directory.get("history") or [] if isinstance(h, dict)]
            if partial:
                def when_(text):
                    return str(text or "?")[:16].replace("T", " ")
                def part(h):
                    said = [f"starts {when_(h['starts'])}"] if h.get("starts") else []
                    lacks = h.get("missing") or []
                    said += [f"lacks {when_(m.get('since'))} to {when_(m.get('until'))}"
                             + (f" and {len(lacks) - 1} more" if len(lacks) > 1 else "")
                             for m in lacks[:1]]
                    return f"{h.get('node_name') or h.get('node_id')} ({', '.join(said)})"
                print(f"  history:    not all here for {', '.join(map(part, partial))}: no store "
                      f"on the probe when the lead role moved. '{cli} fleet lead copy-history' "
                      "brings over what the lead that led then holds, and says why the rest stays "
                      "on this record (docs/fleet.md, \"Bringing the history over\")")
            if directory.get("state") == "failing":
                ids = ", ".join(directory.get("error_ids") or []) or "see its log"
                nodes = directory.get("nodes_failing") or 0
                print(f"  directory:  {', '.join(directory.get('failing') or [])} failing"
                      + (f" for {nodes} node(s)" if nodes else "")
                      + f": the Fleet views lack it (error id {ids}; {cli} logs fleet-lead)")
            elif directory.get("state") == "ok":
                print("  directory:  written every minute for the Fleet views (Grafana, folder Fleet)")
            elif directory.get("state") == "starting":
                print("  directory:  starting (first write within a minute)")
        elif store.get("state") == "not_used":
            print(f"  store:      not used: {store.get('detail')}")
        elif store.get("state") == "off":
            print("  store:      none: this lead runs ClickHouse, and Fleet's data plane is "
                  "InfluxDB (nodes enroll and heartbeat; no data is collected)")
        else:
            print(f"  store:      {store.get('state')}: {store.get('detail') or 'see its log'}")
    if lead["root_key_online"]:
        print(f"  root key:   on this lead; take it offline: {cli} fleet ca offline-root FILE")
    elif lead["root_key_online"] is False:
        print("  root key:   offline")
PY
}

# After `disable fleet-lead`: Grafana, recreated without the Fleet provider,
# drops the Fleet dashboards but keeps their folder. The folder is found by
# its title, "Fleet" (Grafana gives a provisioned folder no other mark), so
# it is deleted only when empty: no dashboard, no subfolder, no alert rule
# and no library panel in it. Fleet's own dashboards (uid fleet-*, the
# generated ones) are waited for, up to a minute (Grafana unprovisions them
# on its first scan, which can land after its API answers); anything else
# keeps the folder at once. Every way out says what happened.
fleet_views_folder_cleanup() {
    has_service grafana || return 0
    local manual="if it is empty, delete it in Grafana (Dashboards, folder Fleet)"
    local GRAFANA_USER GRAFANA_PASSWORD
    GRAFANA_PASSWORD="$(env_get GF_SECURITY_ADMIN_PASSWORD)"
    if [ -z "$GRAFANA_PASSWORD" ] || ! command -v python3 >/dev/null; then
        echo "Could not check Grafana's Fleet folder; $manual." >&2; return 0
    fi
    GRAFANA_USER="$(env_get GF_SECURITY_ADMIN_USER)"; GRAFANA_USER="${GRAFANA_USER:-admin}"
    local listing code uid answer verdict try=0
    while :; do
        listing="$(grafana_api GET /api/folders)"; code="${listing##*$'\n'}"
        case "$code" in
            200) break ;;
            401|403) echo "Could not check Grafana's Fleet folder (Grafana refused the admin login, HTTP $code); $manual." >&2
                     return 0 ;;
        esac
        try=$((try + 1))
        if [ "$try" -ge 6 ]; then
            echo "Could not check Grafana's Fleet folder (Grafana did not answer); $manual." >&2
            return 0
        fi
        sleep 5
    done
    uid="$(printf '%s' "${listing%$'\n'*}" | python3 -c '
import json, sys
for f in json.load(sys.stdin):
    if f.get("title") == "Fleet" and f.get("uid"):
        print(f["uid"]); break' 2>/dev/null)" || uid=""
    [ -n "$uid" ] || return 0   # no folder: nothing to do
    try=0
    while :; do
        answer="$(grafana_api GET "/api/search?folderUIDs=$uid")"
        if [ "${answer##*$'\n'}" != 200 ]; then
            echo "Could not look inside Grafana's Fleet folder (HTTP ${answer##*$'\n'}); $manual." >&2
            return 0
        fi
        # empty, fleet (only Fleet's own dashboards, still going) or other.
        verdict="$(printf '%s' "${answer%$'\n'*}" | python3 -c '
import json, sys
items = json.load(sys.stdin)
if not items:
    print("empty")
elif all(i.get("type") == "dash-db" and str(i.get("uid", "")).startswith("fleet-") for i in items):
    print("fleet")
else:
    print("other")' 2>/dev/null)" || verdict=""
        case "$verdict" in
            empty) break ;;
            fleet) try=$((try + 1))
                   if [ "$try" -ge 12 ]; then
                       echo "Grafana still lists the Fleet dashboards in their folder; once they are gone, delete the folder in Grafana (Dashboards, folder Fleet)." >&2
                       return 0
                   fi
                   sleep 5 ;;
            other) echo "The Grafana folder Fleet holds dashboards of yours: it stays."; return 0 ;;
            *) echo "Could not read Grafana's Fleet folder; $manual." >&2; return 0 ;;
        esac
    done
    # Alert rules and library panels do not show in the search, and deleting
    # a folder takes them with it: asked for, and any keeps the folder.
    answer="$(grafana_api GET /api/v1/provisioning/alert-rules)"
    if [ "${answer##*$'\n'}" != 200 ] || ! printf '%s' "${answer%$'\n'*}" | FOLDER="$uid" python3 -c '
import json, os, sys
sys.exit(1 if any(r.get("folderUID") == os.environ["FOLDER"] for r in json.load(sys.stdin) or []) else 0)' 2>/dev/null; then
        echo "The Grafana folder Fleet holds alert rules, or Grafana did not say: it stays; $manual." >&2
        return 0
    fi
    answer="$(grafana_api GET "/api/library-elements?folderFilterUIDs=$uid&perPage=1")"
    if [ "${answer##*$'\n'}" != 200 ] || ! printf '%s' "${answer%$'\n'*}" | python3 -c '
import json, sys
sys.exit(0 if (json.load(sys.stdin).get("result") or {}).get("totalCount", 1) == 0 else 1)' 2>/dev/null; then
        echo "The Grafana folder Fleet holds library panels, or Grafana did not say: it stays; $manual." >&2
        return 0
    fi
    answer="$(grafana_api DELETE "/api/folders/$uid?forceDeleteRules=false")"
    if [ "${answer##*$'\n'}" = 200 ]; then
        echo "Removed the empty Grafana folder Fleet."
    else
        echo "The empty Grafana folder Fleet could not be removed (Grafana answered ${answer##*$'\n'}); delete it in Grafana (Dashboards, folder Fleet)." >&2
    fi
}

# --- The questions (docs/fleet.md, "Setting up a lead", "Joining a fleet") ----
# Asked by `fleet init` and `fleet join` on a terminal, and by `install`
# when its Fleet screen is answered: one copy of each, here. Prompts and
# advice go to stderr, the answer to stdout, so `$( )` takes the answer.

# fleet_valid url|name VALUE: checked as the fleet itself checks it
# (fleet/protocol.py: stdlib only, and in every tree the command runs from).
# A host whose python3 cannot import it (older than 3.10) gets a stricter
# check here instead, never none: the value goes into the env file (through
# awk, which reads backslashes) and into the fleet's requests. A name
# holding a quote cannot be written to the env file at all (env_quote).
fleet_valid() {
    local kind="$1" value="$2" lib="$SMOKING_PI_HOME/shared/modules/fleet" rc=0
    case "$kind:$value" in name:*"'"*) return 1 ;; esac
    { [ -f "$lib/fleet/protocol.py" ] && command -v python3 >/dev/null 2>&1; } \
        || { fleet_valid_strict "$kind" "$value"; return; }
    FLEET_LIB="$lib" FLEET_KIND="$kind" FLEET_VALUE="$value" PYTHONDONTWRITEBYTECODE=1 python3 -c '
import os, sys
sys.path.insert(0, os.environ["FLEET_LIB"])
try:
    from fleet.protocol import valid_https_url, valid_name
except Exception:
    sys.exit(3)
check = valid_https_url if os.environ["FLEET_KIND"] == "url" else valid_name
sys.exit(0 if check(os.environ["FLEET_VALUE"]) else 1)
' || rc=$?
    case "$rc" in
        0) return 0 ;;
        1) return 1 ;;
        *) fleet_valid_strict "$kind" "$value" ;;
    esac
}

# The fallback: letters, digits, spaces and . _ - ( ) for a name (any
# script's letters, as the fleet allows); https://host[:port][/path] in
# plain characters for a URL. Nothing that awk or a shell would read.
fleet_valid_strict() {
    local re
    case "$1" in
        # Byte-wise, whatever the locale: ASCII letters and digits, and any
        # byte of a non-ASCII (UTF-8) character, which is a letter of some
        # script or is refused by the fleet itself; never a control or a sign.
        name) local LC_ALL=C hi=$'\x80'-$'\xff'
              re="^[A-Za-z0-9_$hi][A-Za-z0-9 ._()$hi-]{0,63}\$"
              [[ "$2" =~ $re ]] && [ "${2% }" = "$2" ] ;;
        *) local LC_ALL=C
           re='^https://([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$'
           [[ "$2" =~ $re ]] ;;
    esac
}

# Why a lead URL cannot work for the other probes, or nothing (status 1).
# A .local name: the fleet agent runs in a container, and containers do not
# resolve multicast DNS. Loopback and "localhost": each probe would reach
# itself. (fleet/protocol.py allows loopback, for a node on the lead's own
# host; one Smoking Pi per host makes that useless here, so no override.)
fleet_lead_url_problem() {
    local host="${1#*://}"
    host="${host%%/*}"
    if [[ "$host" == \[* ]]; then host="${host#[}"; host="${host%%]*}"; else host="${host%%:*}"; fi
    host="$(printf '%s' "$host" | tr 'A-Z' 'a-z')"; host="${host%.}"
    case "$host" in
        *.local) echo "a .local name does not reach a lead: the fleet agent runs in a container, which cannot resolve it; use the address (192.168.1.10) or a name your DNS answers." ;;
        localhost|*.localhost|127.*|::1|0:0:0:0:0:0:0:1) echo "that is each probe itself, not this Pi; use an address the other probes reach." ;;
        *) return 1 ;;
    esac
}

# What a person types for the lead's address, as a lead URL: a URL as it
# is; a host, an IPv4 or IPv6 address, or host:port, as https on the
# lead's port.

# A lead URL as it may be shown back: without credentials (user:pw@).
fleet_url_shown() {
    local v="$1" scheme="" rest
    case "$v" in *://*) scheme="${v%%://*}://"; rest="${v#*://}" ;; *) rest="$v" ;; esac
    case "${rest%%/*}" in *@*) rest="<credentials removed>@${rest#*@}" ;; esac
    printf '%s%s\n' "$scheme" "$rest"
}
fleet_url_from() {
    local v="$1" port
    port="$(fleet_lead_port)"
    case "$v" in
        *://*) printf '%s\n' "$v" ;;
        # A bare token with a path or credentials is no form of an address:
        # nothing, which no check accepts (never "https://host/x:8443").
        */*|*@*) printf '\n' ;;
        \[*\]:*) printf 'https://%s\n' "$v" ;;
        \[*\]) printf 'https://%s:%s\n' "$v" "$port" ;;
        *:*:*) printf 'https://[%s]:%s\n' "$v" "$port" ;;
        *:*) printf 'https://%s\n' "$v" ;;
        *) printf 'https://%s:%s\n' "$v" "$port" ;;
    esac
}

# fleet_ask url|name QUESTION DEFAULT [SHOWN]: one answer, asked on the
# terminal until it checks out; Enter takes DEFAULT (SHOWN in brackets, the
# default itself unless given; an empty DEFAULT leaves the setting empty).
# No terminal: DEFAULT, unasked. Fails after five wrong answers, or at the
# end of input.
fleet_ask() {
    local kind="$1" question="$2" default="$3" shown="${4-$3}" answer tries=0
    if [ ! -t 0 ]; then printf '%s\n' "$default"; return 0; fi
    while [ "$tries" -lt 5 ]; do
        IFS= read -r -p "$question${shown:+ [$shown]}: " answer || { echo >&2; return 1; }
        answer="${answer#"${answer%%[![:space:]]*}"}"; answer="${answer%"${answer##*[![:space:]]}"}"
        [ -n "$answer" ] || answer="$default"
        if [ -z "$answer" ]; then echo; return 0; fi
        [ "$kind" != url ] || answer="$(fleet_url_from "$answer")"
        local why=""
        if [ "$kind" = url ] && fleet_valid url "$answer" && why="$(fleet_lead_url_problem "$answer")"; then
            echo "  Not $answer: $why" >&2
            tries=$((tries + 1)); continue
        fi
        if fleet_valid "$kind" "$answer"; then printf '%s\n' "$answer"; return 0; fi
        case "$kind" in
            url) echo "  Not an address other probes can use: a name or an IP address (not link-local fe80::), or https://HOST:PORT." >&2 ;;
            *) echo "  1 to 64 letters, digits, spaces and . _ - ( ), no quotes." >&2 ;;
        esac
        tries=$((tries + 1))
    done
    return 1
}

# Where the other probes reach this lead. This host's address on its
# network is offered: right for probes in the same house. Not its .local
# name: the fleet agent runs in a container, and containers do not resolve
# multicast DNS names, so a node would never find a lead named that way.
fleet_ask_lead_url() {
    local here
    here="$(lead_host_address)"
    [ "$here" != localhost ] || here=""
    {
        echo "Where will the other probes reach this lead? This Pi's address on this network"
        echo "works for probes in this house; for probes in other places, a name or address"
        echo "they can reach (docs/fleet.md, \"Reaching the lead\"). Port $(fleet_lead_port) unless you type one."
    } >&2
    fleet_ask url "Address or name" "$here"
}

# What an empty name means: node-<first 8 of the id>, or that rule in
# words before the id exists (it is created only when something is done).
fleet_default_name() {
    local id; id="$(env_get FLEET_NODE_ID)"
    if [ -n "$id" ]; then echo "node-${id:0:8}"; else echo "node-<the first 8 characters of its id>"; fi
}

# This Pi's names in the fleet. SHOWN is what an empty answer means
# (node-<first 8 of the id>, or before the id exists, that rule in words).
fleet_ask_node_name() {
    fleet_ask name "This Pi's name in the fleet" "" "$1"
}

fleet_ask_site() {
    fleet_ask name "Its site (a house, an office, a city)" "" default
}

# What joining shares with the lead (docs/fleet-reference.md, "What leaves the node, and
# what never does"; docs/fleet.md, "One probe's own views, on the lead").
fleet_join_shares() {
    cat >&2 <<EOF
Joining a fleet shares with its lead (docs/fleet.md, "What joining shares"):
  - every measurement this Pi records from now on (latency, loss, DNS and HTTP
    timings, Wi-Fi link, the gateway (CPE), traffic counters, alerts' records),
    exactly as stored;
  - once, its history from before it joined (the last 30 days unless the lead
    asks for another span);
  - what its Overview shows, in the lead's Grafana: its public address, its
    network (ISP) and approximate location, its uplink and Wi-Fi network.
    Whoever can open the lead's Grafana sees them;
  - a heartbeat every minute or so: its name, site, version, services, and how
    its copy to the lead is going.
Never its passwords, the env file, its private key, its Grafana, PostgreSQL
(targets, settings, alert rules), logs, or the DNS observer's queries.
Deleting data here does not delete the lead's copy. This Pi keeps measuring on
its own whatever the lead does; '$(cli_name) fleet leave' ends it.
EOF
}

# The list, then a yes or no, on the terminal only: nothing is shared on a
# default answer.
fleet_confirm_join() {
    local answer
    fleet_join_shares
    [ -t 0 ] || return 1
    read -r -p "Join, and share this with the lead? [y/N] " answer || answer=""
    case "$answer" in y|Y|yes|Yes|YES) return 0 ;; esac
    return 1
}

# What a new lead's operator does next: the first join string, where the
# views are, and the port every node must reach.
fleet_lead_next() {
    local port cli
    port="$(fleet_lead_port)"; cli="$(cli_name)"
    echo "  $cli fleet token --name NAME    a join string for the first probe (single use,"
    echo "      15 minutes); on that probe: $cli fleet join, and paste it."
    echo "  The views: this Pi's Grafana ($(grafana_at)), folder Fleet."
    echo "  Port $port (FLEET_LEAD_PORT) must be reachable from every probe. In one house it"
    echo "  is: probes on this network connect directly. From other places it is not until"
    echo "  you make it so (forward port $port on this network's router to this Pi, or join"
    echo "  the networks with a VPN), and their join uses the name or address they reach"
    echo "  (docs/fleet.md, \"Reaching the lead\")."
}

# --- join and leave (the node's side; docs/fleet.md, "Joining a fleet") ------

# The enrollment runs in the fleet image, not on the host: that is where the
# key is generated and kept (the agent's volume, as the agent's user) and
# where `cryptography` is. `compose run` of the agent's service gets the join
# string on its stdin: the string carries a single-use token, so it never
# goes in an argument (every user on the host sees arguments in `ps`, and
# the shell keeps them in its history), the environment, the env file or a
# log. fleet/join.py says the rest.
fleet_run() {
    # fleet_run MODULE [ARGS...]: python -m fleet.MODULE in a one-off agent
    # container, stdin passed through; its stdout is the result (JSON).
    compose run --rm --no-deps -T fleet-agent python -m "fleet.$1" "${@:2}"
}

# The agent's state volume by its Docker name (pro_fleet-agent-state, or
# whatever the project is called), by Compose's own labels; empty when it
# does not exist.
fleet_agent_volume() {
    local proj
    proj="$(project 2>/dev/null)" || proj=""
    [ -n "$proj" ] || return 0
    docker volume ls -q --filter "label=com.docker.compose.project=$proj" \
        --filter "label=com.docker.compose.volume=fleet-agent-state" 2>/dev/null | head -1 || true
}

# Whether this node's fleet agent volume holds an enrollment (the file
# whose presence is "enrolled": fleet/layout.py), read in a one-off agent
# container: yes, no (the container ran and said so), or unknown (it did
# not run, or said something else).
fleet_enrollment_state() {
    local out rc=0
    out="$(compose run --rm --no-deps -T fleet-agent python -c \
        'from fleet.layout import node_paths; print("enrolled" if node_paths().enrollment.exists() else "no")' \
        </dev/null 2>/dev/null)" || rc=$?
    if [ "$rc" -ne 0 ]; then echo unknown; return 0; fi
    case "$out" in
        enrolled) echo yes ;;
        no) echo no ;;
        *) echo unknown ;;
    esac
}

# Enrolled, clearly: for what to tell the person (install's "an enrollment
# is left"). Never the test for deleting anything: see below.
fleet_enrolled() {
    [ "$(fleet_enrollment_state)" = yes ]
}

# A join that did not complete leaves the agent's volume that its one-off
# container created, empty but for what the attempt wrote. Removed, so that
# "nothing was changed" holds; only called when the volume was not there
# before the attempt, and removed only on a clear "no enrollment": a check
# that could not run keeps it (it may hold an enrolled node's key).
fleet_drop_agent_volume() {
    local vol state
    vol="$(fleet_agent_volume)"
    [ -n "$vol" ] || return 0
    state="$(fleet_enrollment_state)"
    case "$state" in
        no) docker volume rm "$vol" >/dev/null 2>&1 \
                || echo "Note: the empty volume $vol could not be removed (docker volume rm $vol)." >&2 ;;
        yes) ;;
        *) echo "Note: the volume $vol is kept: whether it holds an enrollment could not be checked." >&2
           echo "If '$(cli_name) fleet status' shows this Pi not enrolled, remove it: docker volume rm $vol" >&2 ;;
    esac
}

# On the fleet's active lead (lead mode node), whether its own agent may
# join the fleet it leads (fleet join --self): 0 yes (not enrolled), 10
# enrolled and on (nothing to do; an enrolled agent whose `fleet` profile was
# off is turned on here first), 1 refused or not known (said), 3 enrolled
# but its agent did not start (said, with the command).
fleet_join_self_check() {
    local mode self cli state
    cli="$(cli_name)"
    mode="$(env_get FLEET_LEAD_MODE)"; mode="${mode:-node}"
    if [ "$mode" != node ]; then
        echo "This lead is dedicated (FLEET_LEAD_MODE=$mode): its own measurements stay out of the fleet by choice, so its agent does not join it. Nothing was changed." >&2
        return 1
    fi
    self="$(fleet_admin lead-self </dev/null 2>/dev/null)" || self=""
    if [ "$(fleet_json_get "$self" state)" != lead ] || [ "$(fleet_json_get "$self" role)" != active ] \
            || [ "$(fleet_json_get "$self" superseded)" = True ]; then
        echo "Only the fleet's active lead joins its own fleet this way. On any other Pi: '$cli fleet token' on the active lead, then '$cli fleet join' here. Nothing was changed." >&2
        return 1
    fi
    # No agent volume: never enrolled (and the check below would create one).
    [ -n "$(fleet_agent_volume)" ] || return 0
    state="$(fleet_enrollment_state)"
    case "$state" in
        no) return 0 ;;
        yes) ;;
        *)
            echo "Whether this Pi's fleet agent is enrolled could not be checked (its one-off container did not run): nothing was tried. '$cli fleet status' says where it stands; then '$cli fleet join --self' again." >&2
            return 1 ;;
    esac
    if profile_on fleet; then
        echo "This Pi's fleet agent is already enrolled and on: nothing to do ('$cli fleet status')."
        return 10
    fi
    echo "This Pi's fleet agent is enrolled but turned off: turning it on, so its measurements follow the lead role if it moves."
    if ! FLEET_JUST_JOINED=1 cmd_services enable fleet; then
        echo "The fleet agent did not start (see above): $cli up" >&2
        return 3
    fi
    return 10
}

# fleet_lead_own_join: on a lead that just started serving (fleet init,
# fleet lead promote), its own agent joins the fleet it leads, unless it is
# enrolled and on already, or the lead is dedicated. While this Pi leads,
# its data stays its own bucket (a lead never gives its own node a store);
# once the role moves, its agent follows the lead list like any probe's and
# its measurements reach the new lead (docs/fleet.md, "The old lead's own
# probe"). Each outcome is said, with the step left; it never fails the
# caller.
fleet_lead_own_join() {
    local mode rc=0 cli
    cli="$(cli_name)"
    mode="$(env_get FLEET_LEAD_MODE)"; mode="${mode:-node}"
    [ "$mode" = node ] || return 0
    if [ -n "$(fleet_agent_volume)" ] && [ "$(fleet_enrollment_state)" = yes ] \
            && profile_on fleet; then
        return 0
    fi
    echo "This Pi's own fleet agent joins the fleet it leads: while it leads, its measurements stay in its own bucket; if the lead role moves to another Pi, they follow it there."
    fleet_join --self </dev/null || rc=$?
    case "$rc" in
        0) return 0 ;;
        3) echo "Note: this Pi's own agent is in the fleet, but the step above is left: until it is done, its measurements would not follow the lead role to another Pi." >&2 ;;
        *) echo "Note: this Pi's own agent is not in the fleet (see above). Its measurements are in the Fleet views while it leads, but would not follow the lead role to another Pi: '$cli fleet join --self' once what is said above is fixed." >&2 ;;
    esac
    return 1
}

# fleet_self_token: a single-use join string from this lead for its own
# agent, on stdout (captured by the caller, held in memory and piped to the
# enrollment: never shown or written); empty when the lead gave none.
fleet_self_token() {
    local js
    js="$(fleet_admin token </dev/null 2>/dev/null)" || js=""
    js="${js//[[:space:]]/}"
    case "$js" in spfleet1_*) printf '%s' "$js" ;; esac
}

fleet_join() {
    local js="" out rc=0 yes=0 self=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes|-y) yes=1; shift ;;
            --self) self=1; yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            spfleet*)
                echo "Not as an argument: the join string holds a token, and arguments show in 'ps' and the shell's history." >&2
                echo "Run '$(cli_name) fleet join' and paste it when asked, or pipe it in: $(cli_name) fleet join < file" >&2
                return 2 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    # A dedicated lead is no probe (cli/lib/role.sh): its agent does not
    # run here. Checked first, so the refusal changes nothing.
    if [ "$(host_role)" = lead ]; then
        echo "This host is a dedicated lead (SMOKING_PI_ROLE=lead): it measures nothing, so it joins no fleet as a probe. Nothing was changed." >&2
        echo "A probe is another host: '$(cli_name) fleet token' here, then '$(cli_name) fleet join' there." >&2
        return 1
    fi
    # --self: checked before anything else (the node id included), so a
    # refusal changes nothing.
    if [ "$self" = 1 ]; then
        rc=0; fleet_join_self_check || rc=$?
        case "$rc" in 0) ;; 10) return 0 ;; *) return "$rc" ;; esac
        rc=0
    fi
    # On a terminal, what is missing is asked, and what joining shares is
    # shown and agreed to; --yes (or no terminal: a script) skips both.
    # Before the node id is created: a "no" leaves the env file untouched.
    local name="" site=""
    if [ -t 0 ] && [ "$yes" = 0 ]; then
        if [ -z "$(env_get FLEET_NODE_NAME)" ]; then
            name="$(fleet_ask_node_name "$(fleet_default_name)")" || return 1
        fi
        if [ -z "$(env_get FLEET_SITE_NAME)" ]; then
            site="$(fleet_ask_site)" || return 1
        fi
        if ! fleet_confirm_join; then
            echo "Not joined. Nothing was changed." >&2
            return 1
        fi
    fi
    fleet_ensure_node_id >&2 || return 1
    if [ "$self" = 1 ]; then
        # A single-use join string from this lead, for its own agent.
        js="$(fleet_self_token)"
        if [ -z "$js" ]; then
            echo "This lead gave no join string for its own agent ('$(cli_name) fleet token' says why). Nothing was changed." >&2
            return 1
        fi
    elif [ -t 0 ]; then
        printf 'Paste the join string (from %s fleet token on the lead; it is not shown): ' "$(cli_name)" >&2
        IFS= read -rs js || true
        echo >&2
    else
        IFS= read -r js || true
    fi
    js="${js//[[:space:]]/}"
    case "$js" in
        spfleet1_*) ;;
        "") echo "No join string given." >&2; return 2 ;;
        *) echo "That is not a join string (it starts with spfleet1_). Copy it again from '$(cli_name) fleet token' on the lead." >&2; return 2 ;;
    esac
    if [ "$self" = 1 ]; then
        echo "Joining this lead's own fleet: its agent enrolls here like any probe (its key is made here and never leaves it); this lead gives it no store, since its data is this lead's own bucket."
    else
        echo "Joining: the lead's root is checked against the join string, then this node enrolls (its key is made here and never leaves it)."
    fi
    # The names go with the enrollment, which reads them from the env file.
    [ -z "$name" ] || env_set FLEET_NODE_NAME "$name" || return 1
    [ -z "$site" ] || env_set FLEET_SITE_NAME "$site" || return 1
    # Whether the agent's volume was there before: the one-off container
    # below creates it, and a join that does not complete removes only a
    # volume it created (fleet_drop_agent_volume).
    local vol_before
    vol_before="$(fleet_agent_volume)"
    local tries=0 released=0 code=""
    while :; do
        rc=0
        out="$(printf '%s\n' "$js" | fleet_run join)" || rc=$?
        [ "$rc" -ne 0 ] && [ "$self" = 1 ] || break
        code="$(fleet_json_get "$out" code)"
        case "$code" in
            # A lead just started (fleet init, fleet lead promote) may not
            # answer for a few seconds: its own agent tries again with the
            # same string, 5 more times, 6 s apart.
            unreachable|lead_unavailable)
                if [ "$tries" -lt 5 ]; then
                    tries=$((tries + 1))
                    echo "The lead does not answer yet (it may still be starting): trying again in 6 s." >&2
                    sleep 6
                    continue
                fi ;;
            # After such a retry: an attempt whose answer was lost (a read
            # timeout once the lead had enrolled it) may have used the
            # string and enrolled this node, which holds nothing of it. On
            # this lead, this Pi's own node id is released (revoked: a
            # revoked node may enroll again) and joined once more, with a
            # new string. Only then: a first attempt refused so is another
            # installation's business, said below.
            token_invalid|node_exists)
                if [ "$tries" -gt 0 ] && [ "$released" = 0 ]; then
                    released=1
                    echo "An earlier attempt may have enrolled this Pi and lost the lead's answer: this lead releases its own node id ($(cli_name) fleet revoke) and the join is made once more, with a new join string." >&2
                    if fleet_admin revoke "$(env_get FLEET_NODE_ID)" </dev/null >/dev/null 2>&1; then
                        js="$(fleet_self_token)"
                        [ -z "$js" ] || continue
                    fi
                    echo "That did not work: '$(cli_name) fleet revoke $(env_get FLEET_NODE_ID)' here, then '$(cli_name) fleet join --self'." >&2
                fi ;;
        esac
        break
    done
    js=""
    if [ "$rc" -ne 0 ]; then
        [ -z "$name" ] || env_set FLEET_NODE_NAME ""
        [ -z "$site" ] || env_set FLEET_SITE_NAME ""
        [ -n "$vol_before" ] || fleet_drop_agent_volume
        [[ "$out" == *'"joined"'* ]] || echo "The join could not run (see above). Nothing was changed." >&2
        if [ "$self" = 1 ]; then
            if [ "$code" = unreachable ] && [ -n "$(compose ps -q --status running fleet-lead 2>/dev/null)" ]; then
                echo "This lead's service runs, but its own agent could not reach it at $(env_get FLEET_LEAD_URLS) after 6 attempts, 6 s apart: from a container on this Pi, this host's firewall or the route to that address is the likely cause. This lead's own address must answer from its own containers (docs/fleet.md, \"Reaching the lead\")." >&2
            fi
            echo "The join string made for it stays unused on this lead until it expires (15 minutes)." >&2
        fi
        return 1
    fi
    local urls summary
    if ! urls="$(FLEET_OUT="$out" python3 -c 'import json, os; print(",".join(json.loads(os.environ["FLEET_OUT"])["lead_urls"]))' 2>/dev/null)" || [ -z "$urls" ]; then
        echo "The join answered something unexpected; '$(cli_name) fleet status' shows where the node stands." >&2
        return 1
    fi
    summary="$(FLEET_OUT="$out" python3 -c '
import json, os
d = json.loads(os.environ["FLEET_OUT"])
fleet, node, lead, until = d["fleet_id"], d["node_id"], d["lead_in_use"], d["not_after"]
print(f"Joined fleet {fleet} as node {node}, through {lead}.")
print(f"Its certificate is valid until {until} and renews by itself.")
if d.get("store_received"):
    print("The lead named a store: the agent sets up the replication to it once it starts.")
')"
    echo "$summary"
    # Enrolled from here on: a step that fails now is said, with the command
    # that finishes it, and returns 3 ("joined, not running"), never 0.
    if fleet_lead_host; then
        # A Pi that runs a lead (active, standby or retired; `fleet join
        # --self` included), or whose lead service is off but kept (its
        # state volume: `disable fleet-lead` keeps the setting for `enable`).
        # There FLEET_LEAD_URLS is that lead's own addresses, read at each
        # start of its service, never the fleet's lead list (the rule `fleet
        # leave` keeps too). The agent needs no setting: it follows the list
        # held in its enrollment, and FLEET_LEAD_URLS is only its last
        # resort, after that list.
        echo "FLEET_LEAD_URLS kept: $(env_get FLEET_LEAD_URLS) (this Pi's own lead addresses; its agent follows the lead list it was given)"
        if profile_on fleet; then
            compose up -d --no-deps fleet-agent >/dev/null 2>&1 \
                || { echo "Joined, but the fleet agent did not start: $(cli_name) up" >&2; return 3; }
        elif ! FLEET_JUST_JOINED=1 cmd_services enable fleet; then
            echo "Joined, but the fleet agent did not start (see above): $(cli_name) up" >&2
            return 3
        fi
        echo "The node keeps measuring as before; '$(cli_name) fleet status' shows its heartbeats."
        return 0
    fi
    if ! env_set FLEET_LEAD_URLS "$urls"; then
        echo "Joined, but FLEET_LEAD_URLS could not be written: $(cli_name) config set FLEET_LEAD_URLS $urls, then $(cli_name) enable fleet" >&2
        return 3
    fi
    echo "FLEET_LEAD_URLS=$urls"
    if profile_on fleet; then
        config_apply FLEET_LEAD_URLS || { echo "Joined, but the fleet agent was not restarted: $(cli_name) up" >&2; return 3; }
    # Joined: `enable fleet`'s "the agent idles until this node joins" is
    # not for this node.
    elif ! FLEET_JUST_JOINED=1 cmd_services enable fleet; then
        echo "Joined, but the fleet agent did not start (see above): $(cli_name) up" >&2
        return 3
    fi
    echo "The node keeps measuring as before; '$(cli_name) fleet status' shows its heartbeats."
}

fleet_leave() {
    local force=() wait=900 out rc=0 was_on=0 drained=() drain_out="" drc=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --force) force=(--force); shift ;;
            --wait)
                [[ "${2:-}" =~ ^[0-9]+$ ]] || { echo "--wait takes whole seconds" >&2; return 2; }
                wait="$2"; shift 2 ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    # A light probe's data is seen only on its lead (cli/lib/role.sh).
    if role_refuses_probe_off "$(cli_name) fleet leave"; then return 1; fi
    if profile_on fleet; then
        was_on=1
        # Removing the replication drops its queue, and only the running
        # agent sends it (its forwarder): wait for it to empty first,
        # bounded, with progress on the terminal (fleet/drain.py).
        if [ "${#force[@]}" -eq 0 ] \
            && [ -n "$(compose ps -q --status running fleet-agent 2>/dev/null)" ]; then
            echo "Sending what is still queued for the fleet store first (at most ${wait} s; --force skips this)."
            drain_out="$(compose exec -T fleet-agent python -m fleet.drain --timeout "$wait")" || drc=$?
            # What the wait saw, passed on: --drained, or --remaining BYTES.
            read -r -a drained <<<"$(FLEET_OUT="$drain_out" python3 -c '
import json, os
try:
    d = json.loads(os.environ["FLEET_OUT"])
except ValueError:
    d = {}
r = d.get("remaining_bytes")
if d.get("drained"):
    print("--drained")
elif isinstance(r, int) and not isinstance(r, bool) and r >= 0:
    print("--remaining", r)
' 2>/dev/null)"
            [ "$drc" -eq 0 ] || echo "The queue did not empty in ${wait} s." >&2
        fi
        # The agent and the leave never write the enrollment at the same time.
        compose stop fleet-agent >/dev/null 2>&1 || true
    fi
    out="$(fleet_run leave "${force[@]}" "${drained[@]}" </dev/null)" || rc=$?
    if [ "$rc" -ne 0 ]; then
        # Still enrolled: the agent goes back to work.
        [ "$was_on" = 0 ] || compose up -d fleet-agent >/dev/null 2>&1 || true
        [[ "$out" == *'"left"'* ]] || echo "Leaving could not run (see above). Nothing was changed." >&2
        return 1
    fi
    # The lead list was this node's; on a host that is also the lead, it is
    # the lead's own setting too, and stays.
    fleet_lead_host || env_set FLEET_LEAD_URLS ""
    [ "$was_on" = 0 ] || cmd_services disable fleet
    echo "This installation is standalone again. Its measurements and history are untouched."
}

# --- The lead: init, token, nodes, revoke, ca --------------------------------
# Each runs fleet/admin.py inside the fleet-lead container, where the lead's
# volume and its CA library are: `exec` into the running service, or a
# one-off `run` of it when it is not running (no port is published then).

# fleet_admin [-e VAR=value ...] ARGS...: the admin command's exit status,
# its stdout and stderr passed through.
fleet_admin() {
    local envs=()
    while [ "${1:-}" = -e ]; do envs+=(-e "$2"); shift 2; done
    if [ -n "$(compose ps -q --status running fleet-lead 2>/dev/null)" ]; then
        compose exec -T ${envs[@]+"${envs[@]}"} fleet-lead python -m fleet.admin "$@"
    else
        compose run --rm --no-deps -T ${envs[@]+"${envs[@]}"} fleet-lead python -m fleet.admin "$@"
    fi
}

# Whether a path (or where it would be created) is on a RAM-backed file
# system: by its place (/tmp, /dev/shm, /run), and on Linux by the mount.
# (FLEET_TMPFS_CHECK=off is for cli/tests/cli.bats alone, whose scratch
# directory is under /tmp.)
fleet_on_tmpfs() {
    [ "${FLEET_TMPFS_CHECK:-}" != off ] || return 1
    FLEET_PATH="$1" python3 - <<'PY'
import os, sys
path = os.path.realpath(os.path.dirname(os.path.abspath(os.environ["FLEET_PATH"])))
if any(path == p or path.startswith(p + "/") for p in ("/tmp", "/dev/shm", "/run", "/var/run")):
    sys.exit(0)
best, fstype = "", ""
try:
    with open("/proc/self/mounts") as f:
        for line in f:
            parts = line.split()
            if len(parts) > 2 and (path == parts[1] or path.startswith(parts[1].rstrip("/") + "/")):
                if len(parts[1]) >= len(best):
                    best, fstype = parts[1], parts[2]
except OSError:
    pass
sys.exit(0 if fstype in ("tmpfs", "ramfs") else 1)
PY
}

# fsync a file and its directory.
fleet_fsync() {
    FLEET_PATH="$1" python3 - <<'PY'
import os
path = os.environ["FLEET_PATH"]
for target, flags in ((path, os.O_RDONLY), (os.path.dirname(os.path.abspath(path)), os.O_RDONLY)):
    fd = os.open(target, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
PY
}

fleet_lead_port() {
    local port; port="$(env_get FLEET_LEAD_PORT)"
    echo "${port:-8443}"
}

# fleet_urls_checked URLS WHERE: the comma-separated addresses a person gave
# for a lead, in the forms install's --fleet-url and the prompt take (a
# name, an IPv4 or IPv6 address, or host:port, as https on FLEET_LEAD_PORT;
# a URL as it is), checked before anything is pulled or created; prints
# them as URLs, or says why not (WHERE names where they came from).
fleet_urls_checked() {
    local urls="$1" url_from="$2"
    case "$urls" in
        *"'"*|*" "*) echo "A lead URL holds no spaces or quotes." >&2; return 2 ;;
    esac
    local u v why us=() out=""
    IFS=, read -ra us <<< "$urls"
    for u in "${us[@]}"; do
        [ -n "$u" ] || continue
        v="$(fleet_url_from "$u")"
        if [ -z "$v" ] || ! fleet_valid url "$v"; then
            echo "$url_from $(fleet_url_shown "$u"): not an address other probes can use: a name or an IP address (not link-local fe80::), host:port, or https://HOST:PORT, without a path or credentials." >&2
            return 2
        fi
        if why="$(fleet_lead_url_problem "$v")"; then echo "Warning: $v: $why" >&2; fi
        out="${out:+$out,}$v"
    done
    [ -n "$out" ] || { echo "No lead URL given." >&2; return 2; }
    printf '%s\n' "$out"
}

# `fleet init` where the fleet exists already, led from here: nothing to
# create, and with the same addresses ($1), what a run that was cut may have
# left. Status 4: there is no such fleet, so the caller creates it.
fleet_init_again() {
    local urls="$1" self have id
    { profile_on fleet-lead || [ -n "$(fleet_lead_volume)" ]; } || return 4
    self="$(fleet_admin lead-self </dev/null 2>/dev/null)" || self=""
    [ "$(fleet_json_get "$self" state):$(fleet_json_get "$self" role)" = lead:active ] || return 4
    have="$(fleet_json_get "$self" urls)"
    [ -n "$have" ] || return 4
    id="$(fleet_json_get "$self" fleet_id)"
    if [ "$have" != "$urls" ]; then
        echo "This host already leads fleet $id, at $have. To change its addresses: $(cli_name) fleet lead addresses $urls. Nothing was changed." >&2
        return 1
    fi
    echo "This host already leads fleet $id, at $have: nothing to create."
}

# fleet_init_names NODE SITE: the names a person gave for this host, if any.
fleet_init_names() {
    { [ -z "$1" ] || env_set FLEET_NODE_NAME "$1"; } \
        && { [ -z "$2" ] || env_set FLEET_SITE_NAME "$2"; } \
        || echo "The fleet was created, but this Pi's name or site could not be written: $(cli_name) config set FLEET_NODE_NAME ..." >&2
}

# The end of `fleet init`, of a first run and of one that finishes another's:
# the lead serves, with $1 as its URLs.
fleet_init_done() {
    fleet_lead_own_join || true
    fleet_listen_notice "$1"
    echo "Next:"
    fleet_lead_next
    echo "The fleet's root key stays on this lead until you take it offline. Once the lead is set up:"
    echo "  $(cli_name) fleet ca offline-root FILE   (docs/fleet.md, \"The root key\")"
}

fleet_init() {
    local name="" urls="" url yes=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes|-y) yes=1; shift ;;
            --name) name="${2:-}"; shift 2 || { echo "--name needs a value" >&2; return 2; } ;;
            --url) url="${2:-}"; shift 2 || { echo "--url needs a value" >&2; return 2; }
                   urls="${urls:+$urls,}$url" ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    # A lead shows its fleet in Grafana, which a light probe does not run.
    if role_refuses_lead_here; then return 1; fi
    local url_from=--url
    [ -n "$urls" ] || url_from="FLEET_LEAD_URLS (the env file):"
    urls="${urls:-$(env_get FLEET_LEAD_URLS)}"
    local ask=0
    [ -t 0 ] && [ "$yes" = 0 ] && ask=1
    if [ -z "$urls" ] && [ "$ask" = 1 ]; then
        urls="$(fleet_ask_lead_url)" || return 2
        url_from="The address"
    fi
    if [ -z "$urls" ]; then
        echo "Where do nodes reach this lead? Name it, an address or a name every node can reach:" >&2
        echo "  $(cli_name) fleet init --url https://$(lead_host_address):$(fleet_lead_port)" >&2
        echo "(--url again for each further address; the lead's TLS certificate names them all.)" >&2
        return 2
    fi
    urls="$(fleet_urls_checked "$urls" "$url_from")" || return 2
    # This Pi measures too (FLEET_LEAD_MODE=node): its names, as the lead
    # shows it, asked on a terminal when not set yet.
    local node_name="" site=""
    if [ "$ask" = 1 ]; then
        if [ -z "$(env_get FLEET_NODE_NAME)" ]; then
            node_name="$(fleet_ask_node_name "$(fleet_default_name)")" || return 1
        fi
        if [ -z "$(env_get FLEET_SITE_NAME)" ]; then
            site="$(fleet_ask_site)" || return 1
        fi
    fi
    fleet_ensure_node_id >&2 || return 1
    # A run whose connection dropped may still be at it: two would each find no
    # fleet, and create one.
    stack_lock
    local made again=0
    fleet_init_again "$urls" || again=$?
    if [ "$again" = 0 ]; then
        fleet_init_names "$node_name" "$site"
        fleet_lead_settle "$urls" "The fleet exists" || return
        fleet_init_done "$urls"
        return
    fi
    [ "$again" = 4 ] || return "$again"
    # The URLs go to the one-off command directly: a running lead still has
    # the old list in its environment until it is recreated below.
    made="$(fleet_admin -e "FLEET_LEAD_URLS=$urls" init --name "${name:-fleet}")" || return 1
    # The fleet exists from here on: a step that fails now is said, with the
    # command that finishes it, and returns 3 ("created, not serving").
    local finish="$(cli_name) config set FLEET_LEAD_URLS $urls, then $(cli_name) enable fleet-lead"
    if ! env_set FLEET_LEAD_URLS "$urls"; then
        echo "The fleet was created, but FLEET_LEAD_URLS could not be written: $finish" >&2
        return 3
    fi
    fleet_init_names "$node_name" "$site"
    FLEET_MADE="$made" FLEET_URLS="$urls" python3 - <<'PY'
import json, os
made = json.loads(os.environ["FLEET_MADE"])
print(f"Created fleet {made['fleet_id']} ({made['name']}), led from here.")
print(f"  lead URLs:   {os.environ['FLEET_URLS'].replace(',', ', ')}")
print(f"  root SHA-256: {made['root_sha256']} (every join string carries it)")
PY
    if profile_on fleet-lead; then
        if ! compose up -d --no-deps --force-recreate fleet-lead; then
            echo "The fleet was created, but the lead did not restart (see above): $(cli_name) up" >&2
            return 3
        fi
    elif ! cmd_services enable fleet-lead; then
        echo "The fleet was created, but the lead did not start (see above): $(cli_name) up" >&2
        return 3
    fi
    fleet_init_done "$urls"
}

fleet_token() {
    local args=() tmp join expires
    while [ $# -gt 0 ]; do
        case "$1" in
            --name|--site|--ttl)
                [ $# -ge 2 ] || { echo "$1 needs a value" >&2; return 2; }
                args+=("$1" "$2"); shift 2 ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    tmp="$(mktemp)"
    # stdout is the join string alone; what to say about it comes on stderr.
    if ! join="$(fleet_admin token ${args[@]+"${args[@]}"} 2>"$tmp")"; then
        cat "$tmp" >&2; rm -f "$tmp"; return 1
    fi
    expires="$(sed -n 's/.*"expires_at": "\([0-9TZ:-]*\)".*/\1/p' "$tmp" | tail -1)"
    rm -f "$tmp"
    profile_on fleet-lead || echo "Note: the lead is off ($(cli_name) enable fleet-lead): nodes cannot enroll until it runs." >&2
    echo "Join string (single use, expires ${expires:-soon}; shown once, never stored):" >&2
    printf '%s\n' "$join"
    echo "On the node: run '$(cli_name) fleet join' and paste it when asked (never as an argument)." >&2
}

# fleet_key_stdin: the root key from this command's standard input, kept in
# FLEET_KEY (memory: never a file, an argument or the environment) so the
# docker calls before the one that needs it cannot swallow it. FLEET_KEY is
# the caller's: it declares `export -n FLEET_KEY; local FLEET_KEY=""` (a
# plain `local` keeps the export flag of an inherited FLEET_KEY, and would
# hand the key to every child). Refused on a terminal (a key is never typed
# or pasted where it echoes), when nothing came (an empty item, or sudo that
# wanted a password), and at the size cap (a key is ~250 bytes: more is not
# one key, and cutting it would only hide that).
FLEET_KEY_MAX=16384
fleet_key_stdin() {
    FLEET_KEY=""
    if [ -t 0 ]; then
        echo "With -, the root key comes on standard input from a pipe (your password manager's command | ssh ... '$(cli_name) ... -'), never typed or pasted on a terminal. Nothing changed." >&2
        return 1
    fi
    FLEET_KEY="$(head -c "$((FLEET_KEY_MAX + 1))")"
    if [ "${#FLEET_KEY}" -ge "$FLEET_KEY_MAX" ]; then
        FLEET_KEY=""
        echo "More than $FLEET_KEY_MAX bytes came on standard input: that is not one key. Nothing changed." >&2
        return 1
    fi
    if [ -z "${FLEET_KEY//[[:space:]]/}" ]; then
        FLEET_KEY=""
        echo "Nothing came on standard input (did the password manager print the key?). Nothing changed." >&2
        return 1
    fi
}

# fleet_key_send ARGS...: fleet.admin ARGS with FLEET_KEY on its stdin.
fleet_key_send() {
    local rc=0
    printf '%s\n' "$FLEET_KEY" | fleet_admin "$@" || rc=$?
    FLEET_KEY=""
    return "$rc"
}

fleet_ca() {
    local action="${1:-}" file="${2:-}"
    export -n FLEET_KEY; local FLEET_KEY=""
    case "$action" in
        status)
            local facts
            facts="$(fleet_admin ca status < /dev/null)" || return 1
            FLEET_FACTS="$facts" FLEET_CLI="$(cli_name)" python3 - <<'PY'
import json, os
f = json.loads(os.environ["FLEET_FACTS"])
cli = os.environ["FLEET_CLI"]
print(f"Fleet {f['fleet_id']} CA (docs/fleet.md, \"The root key\")")
print(f"  root:          SHA-256 {f['root_sha256']}, until {f['root_not_after']}")
print("  root key:      " + ("on this lead; take it offline: "
                             f"{cli} fleet ca offline-root FILE" if f["root_key_online"]
                             else "offline"))
print(f"  intermediate:  this lead's, until {f['intermediate_not_after']}")
PY
            ;;
        offline-root)
            [ -n "$file" ] || { echo "Usage: $(cli_name) fleet ca offline-root FILE" >&2; return 2; }
            if [ "$file" = - ]; then
                echo "offline-root writes a FILE. To keep the key in a password manager instead:" >&2
                echo "  $(cli_name) fleet ca export-root | <store it>, then" >&2
                echo "  <print the stored copy> | $(cli_name) fleet ca remove-root -   (docs/fleet.md, \"The root key\")" >&2
                return 2
            fi
            if [ -e "$file" ]; then echo "$file exists; choose a new file." >&2; return 1; fi
            # The only copy must survive a reboot: never a RAM-backed path.
            if fleet_on_tmpfs "$file"; then
                echo "$file is on a RAM-backed file system (tmpfs): it would vanish at the next" >&2
                echo "reboot, with the only copy of the root key. Choose a disk or a USB stick." >&2
                return 1
            fi
            # Written 0600 from the first byte, flushed to the disk (file and
            # directory), and removed from the lead only after the lead
            # itself checked that this copy is the key.
            ( umask 077; fleet_admin ca export-root-key < /dev/null > "$file" ) || { rm -f "$file"; return 1; }
            if ! grep -q 'BEGIN PRIVATE KEY' "$file"; then
                rm -f "$file"; echo "The root key could not be exported." >&2; return 1
            fi
            if ! fleet_fsync "$file"; then
                echo "Could not flush $file to the disk; the root key stays on the lead." >&2
                return 1
            fi
            if ! fleet_admin ca remove-root-key < "$file"; then
                echo "The root key is still on the lead; the copy in $file is kept." >&2
                return 1
            fi
            echo "The root key is off the lead (the serving lead never loads it, so nothing"
            echo "holds it in memory either). Keep $file offline (a USB stick in a drawer, a"
            echo "password manager): it is the only copy, needed to add or move a lead."
            ;;
        export-root)
            # Step one of two to a password manager: the key to stdout, and
            # still on the lead. Never to a terminal (a screen, a scrollback,
            # a pty that turns its line ends into CRLF).
            [ -z "$file" ] || { echo "Usage: $(cli_name) fleet ca export-root | <your password manager's store command>" >&2; return 2; }
            # (This sees the lead's own stdout: over 'ssh lead ...' without
            # -t it is a pipe even when the person's is a terminal, so the
            # docs say to type the '| <store>' part first.)
            if [ -t 1 ]; then
                echo "export-root writes the root key to standard output: pipe it into your password manager, never to a terminal. Nothing exported." >&2
                echo "  e.g. ssh <lead> 'sudo $(cli_name) fleet ca export-root' | op document create - --title \"Smoking Pi fleet root key\" --file-name fleet-root-key.pem --vault <your vault>" >&2
                return 1
            fi
            # Only through the running lead service ('compose exec'): a
            # one-off 'compose run' container's stdout is its log, which
            # Docker writes to the disk until the container is removed.
            if [ -z "$(compose ps -q --status running fleet-lead 2>/dev/null)" ]; then
                echo "The lead service is not running: start it ('$(cli_name) enable fleet-lead'), then export. (A one-off container would keep the key in its log on the disk.) Nothing exported." >&2
                return 1
            fi
            fleet_admin ca export-root-key < /dev/null || return 1
            echo "The root key went out on standard output and is still on this lead. Whether your password manager stored it is checked by the next step, which takes it off only for an exact stored copy: <print the stored copy> | $(cli_name) fleet ca remove-root -" >&2
            ;;
        remove-root)
            # Step two: delete the lead's key only when the copy kept is
            # offered back and the lead finds it is exactly its root key.
            [ -n "$file" ] || { echo "Usage: $(cli_name) fleet ca remove-root FILE|-   (- reads the stored copy on stdin)" >&2; return 2; }
            if [ "$file" = - ]; then
                fleet_key_stdin || return 1
                fleet_key_send ca remove-root-key || { echo "The root key is still on the lead." >&2; return 1; }
            else
                [ -r "$file" ] || { echo "Cannot read $file." >&2; return 1; }
                fleet_admin ca remove-root-key < "$file" || { echo "The root key is still on the lead." >&2; return 1; }
            fi
            echo "The copy you keep is the only one now: it is needed to add or move a lead ('$(cli_name) fleet ca status' says the key is offline)."
            ;;
        restore-root)
            [ -n "$file" ] || { echo "Usage: $(cli_name) fleet ca restore-root FILE|-   (- reads the key on stdin)" >&2; return 2; }
            if [ "$file" = - ]; then
                fleet_key_stdin || return 1
                fleet_key_send ca restore-root-key
                return
            fi
            [ -r "$file" ] || { echo "Cannot read $file." >&2; return 1; }
            fleet_admin ca restore-root-key < "$file"
            ;;
        ""|-h|--help) command_help fleet ;;
        *) echo "unknown fleet ca command: $action (one of: status, offline-root, export-root, remove-root, restore-root)" >&2; return 2 ;;
    esac
}

# fleet lead catch-up [--yes]: probes hold a newer lead list than this
# lead's (a lead restored from a backup older than more list changes than it
# catches up with by itself: docs/fleet.md, "The doctor's Fleet warnings").
# Shows the probes and the epoch it would publish, asks, stops the lead's
# service (so it never writes fleet.json at the same time), sets the epoch,
# starts it again. Probes queue their data meanwhile.
# --- where the published ports listen (docs/fleet.md, "A lead outside your home")
#
# A lead on a host with a public address -- a rented server -- publishes its
# HTTPS port, Grafana, InfluxDB and the web admin to the Internet, since
# Docker binds them on every address. SMOKING_PI_LISTEN_ADDRESS binds every
# one of them to one address instead: the host's tailnet address (the
# recommended case: a machine outside the tailnet cannot even find them),
# or any address the host holds. FLEET_LEAD_LISTEN_ADDRESS gives the lead's
# port an address of its own: `public` puts it on the host's public address
# and everything else on loopback. `fleet lead listen` is the one way to set
# them: it checks the address is this host's and that the lead URLs probes
# use still reach it, then recreates what publishes ports.

# The ports this host publishes, in words (Pro); --but-lead: all but the
# fleet lead's.
fleet_published_ports() {
    local out="Grafana 3000, InfluxDB 8086"
    [ "$(host_role)" = lead ] || out="$out, the web admin 8080"
    if [ "${1:-}" != --but-lead ] && profile_on fleet-lead; then out="$out, the fleet lead $(fleet_lead_port)"; fi
    case ",$(profiles)," in *,clickhouse,*) out="$out, ClickHouse 8123 and 9000" ;; esac
    printf '%s\n' "$out"
}

# The host of a lead URL: lowercase, brackets and trailing dot dropped.
fleet_url_host() {
    local host="${1#*://}"
    host="${host%%/*}"; host="${host##*@}"
    if [[ "$host" == \[* ]]; then host="${host#[}"; host="${host%%]*}"; else host="${host%%:*}"; fi
    host="$(printf '%s' "$host" | tr 'A-Z' 'a-z')"
    printf '%s\n' "${host%.}"
}

# fleet_url_reach URL ADDRESS: whether URL reaches this host when every
# port listens on ADDRESS only. yes: its host is ADDRESS, or a name this
# host resolves to it; no: another address (an IPv6 one included), or a
# name this host resolves to other addresses only; unknown: a name this
# host cannot resolve (a probe's DNS may still answer it).
fleet_url_reach() {
    local host resolved
    host="$(fleet_url_host "$1")"
    if ipv4_valid "$host"; then
        [ "$host" = "$2" ] && echo yes || echo no
        return 0
    fi
    case "$host" in *:*) echo no; return 0 ;; esac
    resolved="$(getent ahostsv4 "$host" 2>/dev/null | awk '{print $1}' | sort -u)" || resolved=""
    if [ -z "$resolved" ]; then echo unknown
    elif grep -qxF "$2" <<< "$resolved"; then echo yes
    else echo no
    fi
}

# fleet_listen_check_urls ADDRESS URLS: says which lead URLs do not reach
# this host on ADDRESS; fails when none does (every one is an address or a
# name that does not lead here).
fleet_listen_check_urls() {
    local addr="$1" u r reach=0 us=()
    IFS=, read -ra us <<< "$2"
    for u in "${us[@]}"; do
        [ -n "$u" ] || continue
        r="$(fleet_url_reach "$u" "$addr")"
        case "$r" in
            yes) reach=1 ;;
            unknown) reach=1
                     echo "  $(fleet_url_shown "$u"): this host cannot resolve its name, so whether it leads to $addr is not known here." >&2 ;;
            no) echo "  $(fleet_url_shown "$u"): does not lead to $addr, so probes using it would find nothing listening." >&2 ;;
        esac
    done
    [ "$reach" = 1 ]
}

# The host's tailnet IPv4 address, or why not (status 1). $1: the command
# an address is given to instead.
fleet_tailscale_v4() {
    local a
    if ! command -v tailscale >/dev/null 2>&1; then
        echo "Tailscale is not installed on this host. Install it (https://tailscale.com/download) and sign in (sudo tailscale up), then run this again; or name an address: $1 ADDRESS." >&2
        return 1
    fi
    a="$(tailscale ip -4 2>/dev/null | head -1)" || a=""
    if ! ipv4_valid "$a"; then
        echo "Tailscale has no tailnet address on this host: it is logged out or stopped ('tailscale status' says which). Sign in with sudo tailscale up, then run this again. Nothing was changed." >&2
        return 1
    fi
    if ! host_has_v4 "$a"; then
        echo "Tailscale reports $a, but no interface of this host holds it (tailscaled in userspace networking mode?): Docker can only publish on an address the host holds. Nothing was changed." >&2
        return 1
    fi
    printf '%s\n' "$a"
}

# What a listen address is, in words: this host's tailnet address, or not.
fleet_listen_described() {
    local a="$1" ts=""
    case "$a" in 127.*) echo "$a, this host's loopback"; return 0 ;; esac
    if command -v tailscale >/dev/null 2>&1; then ts="$(tailscale ip -4 2>/dev/null | head -1)" || ts=""; fi
    if [ "$a" = "$ts" ]; then echo "$a, this host's tailnet address"
    elif v4_is_public "$a"; then echo "$a, a public address"
    else echo "$a"
    fi
}

# The fleet lead's port and where it listens, or will once a lead runs here:
# `public` gives it an address of its own before there is one.
fleet_lead_port_at() {
    if profile_on fleet-lead; then
        echo "fleet lead's port $(fleet_lead_port) listens on $(fleet_listen_described "$1")"
    else
        echo "fleet lead's port $(fleet_lead_port) will listen on $(fleet_listen_described "$1"), once this host leads a fleet ($(cli_name) fleet init)"
    fi
}

# SmokePing is on the host network: its page is no published port, so no
# listen address closes it. A dedicated lead does not run it.
fleet_listen_smokeping() {
    local pub
    pub="$(public_uplink_v4)"
    [ -n "$pub" ] && [ "$(host_role)" != lead ] || return 0
    echo "Warning: SmokePing's own page (port 80) does not follow that address, and this host's uplink holds the public address $pub: allow port 80 only from your own addresses in the provider's firewall."
}

fleet_listen_show() {
    local cur lead pub urls a what=They
    cur="$(listen_address)"
    lead="$(env_value FLEET_LEAD_LISTEN_ADDRESS)"
    pub="$(public_uplink_v4)"
    echo "Published ports: $(fleet_published_ports)."
    if [ -n "$lead" ]; then
        what="$(fleet_published_ports --but-lead)"
        echo "The $(fleet_lead_port_at "$lead")$(profile_on fleet-lead && v4_is_public "$lead" && echo ": open to the Internet, by your choice")."
    fi
    if [ -z "$cur" ]; then
        echo "$what listen on every address of this host (SMOKING_PI_LISTEN_ADDRESS unset)."
        if [ -n "$pub" ]; then
            echo "This host's uplink holds the public address $pub: they are open to the Internet."
            echo "To publish them on the tailnet only: $(cli_name) fleet lead listen tailscale"
        fi
    else
        echo "$what listen on $(fleet_listen_described "$cur") only."
        if v4_is_public "$cur"; then
            echo "That address is public: they are open to the Internet, by your choice."
        elif [ -n "$pub" ] && [ "$lead" != "$pub" ]; then
            echo "Nothing is published on the uplink's public address $pub."
        fi
        fleet_listen_smokeping
    fi
    for a in $(listen_missing); do
        echo "Warning: this host does not hold $a now: nothing publishing on it can start until it does." >&2
    done
    if profile_on fleet-lead; then
        urls="$(env_get FLEET_LEAD_URLS)"
        if [ -n "$urls" ]; then
            echo "Lead URLs (FLEET_LEAD_URLS): $(printf '%s' "$urls" | sed 's/,/, /g')"
            a="$(lead_listen_address)"
            [ -z "$a" ] || fleet_listen_check_urls "$a" "$urls" 2>&1 || true
        fi
    fi
    echo "Change it: $(cli_name) fleet lead listen tailscale | public | ADDRESS | all"
}

# fleet_listen_notice URLS: what `fleet init` says about exposure. On a
# host whose uplink holds a public address with every port on every
# address, that the lead's port, Grafana, InfluxDB and the web admin are
# open to the Internet, and the command that closes them; with a listen
# address, any URL that does not lead to it. Advisory, never fails.
fleet_listen_notice() {
    local cur at pub
    cur="$(listen_address)"
    at="$(lead_listen_address)"
    pub="$(public_uplink_v4)"
    if [ -z "$cur" ] && [ -n "$pub" ]; then
        echo "Note: this host's uplink holds the public address $pub, and its ports listen on every address: $(fleet_published_ports) are open to the Internet. To publish them on this host's tailnet address only (recommended; docs/fleet.md, \"A lead outside your home\"):"
        echo "  $(cli_name) fleet lead listen tailscale"
    elif [ -n "$at" ] && ! fleet_listen_check_urls "$at" "$1" 2>/dev/null; then
        echo "Warning: this lead listens on $at only ($(cli_name) fleet lead listen), and none of these URLs leads there: probes could not reach this lead. Give it an address on $at (--url https://$at:$(fleet_lead_port)), or: $(cli_name) fleet lead listen all" >&2
    fi
    return 0
}

# fleet_listen_resolve WANT COMMAND: what `tailscale`, `public`, `all` or an
# IPv4 address of this host stands for, or why not (status 1 or 2). One
# line, "GENERAL LEAD": the two settings' values, LEAD only for `public`,
# both empty for `all`. COMMAND is what the caller's person typed before WANT.
fleet_listen_resolve() {
    local want="$1" cmd="$2" uplink
    case "$want" in
        all) echo ;;
        tailscale) fleet_tailscale_v4 "$cmd" ;;
        public)
            uplink="$(uplink_v4)"
            if ! v4_is_public "$uplink"; then
                echo "This host's uplink holds ${uplink:-no IPv4 address}, not a public address: a router, or the provider's address translation, is in front of it. Nothing was changed." >&2
                [ -z "$uplink" ] || echo "To publish there, and let only port $(fleet_lead_port) through that router or the provider's firewall: $cmd $uplink" >&2
                return 1
            fi
            echo "127.0.0.1 $uplink" ;;
        *)
            if ! ipv4_valid "$want"; then
                echo "'$want' is not tailscale, public, all or an IPv4 address of this host (like 100.64.0.7). Nothing was changed." >&2
                return 2
            fi
            if [ "$want" = 0.0.0.0 ]; then
                echo "0.0.0.0 is every address: $cmd all. Nothing was changed." >&2
                return 2
            fi
            if ! host_has_v4 "$want"; then
                echo "$want is not an address of this host ('ip -4 addr' lists them): Docker could publish nothing on it. Nothing was changed." >&2
                return 2
            fi
            printf '%s\n' "$want" ;;
    esac
}

# What a person who chose listen address $1, and $2 for the lead's port when
# it has its own, should know: that it is public, and that nothing waits
# for it at boot when no unit does.
fleet_listen_caveats() {
    [ -n "$1" ] || return 0
    if [ -n "${2:-}" ]; then
        ! profile_on fleet-lead || echo "Note: $2 is a public address: the fleet lead's port is open to the Internet, as you chose. It accepts nothing without a join string or a fleet certificate."
    elif v4_is_public "$1"; then
        echo "Note: $1 is a public address: those ports are open to the Internet, as you chose. Allow only your own addresses in the provider's firewall or the host's DOCKER-USER chain (docs/doctor.md, \"public-address\")."
    fi
    fleet_listen_smokeping
    links_dead_lan
    if ! systemctl is-enabled --quiet smoking-pi 2>/dev/null; then
        echo "Note: no smoking-pi unit is enabled here, so nothing waits for ${2:-$1} at boot: if Docker starts first, the services publishing on it stay down until '$(cli_name) up'. A package install has the unit: sudo systemctl enable smoking-pi"
    fi
}

fleet_lead_listen() {
    local want="" force=0 apply=1 new lead cur cur_lead at urls pub
    while [ $# -gt 0 ]; do
        case "$1" in
            --force) force=1; shift ;;
            --no-apply) apply=0; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) [ -z "$want" ] || { echo "Usage: $(cli_name) fleet lead listen [tailscale | public | ADDRESS | all] [--force] [--no-apply]" >&2; return 2; }
               want="$1"; shift ;;
        esac
    done
    # (Pro only: cmd_fleet refuses the other editions before this.)
    if [ -z "$want" ]; then fleet_listen_show; return 0; fi
    new="$(fleet_listen_resolve "$want" "$(cli_name) fleet lead listen")" || return
    read -r new lead <<< "$new"
    cur="$(listen_address)"
    cur_lead="$(env_value FLEET_LEAD_LISTEN_ADDRESS)"
    if [ "$new $lead" = "$cur $cur_lead" ]; then
        if [ -n "$lead" ]; then
            echo "Set already: the $(fleet_lead_port_at "$lead"), and the others listen on this host's loopback only; nothing to change."
        else
            echo "The published ports already listen on $([ -z "$new" ] && echo "every address of this host" || fleet_listen_described "$new"); nothing to change."
        fi
        return 0
    fi
    at="${lead:-$new}"
    # The lead URLs probes use must still lead here: a lead bound to its
    # tailnet address while its URLs name its LAN address is a lead no
    # probe can reach. Its addresses change first (probes take the new
    # list at their next heartbeat, while the lead still answers on both).
    urls="$(env_get FLEET_LEAD_URLS)"
    if [ -n "$at" ] && profile_on fleet-lead && [ -n "$urls" ]; then
        echo "Checking the lead URLs against $at:"
        if ! fleet_listen_check_urls "$at" "$urls"; then
            if [ "$force" = 1 ]; then
                echo "--force: going on although no lead URL leads to $at (something in front of this host, a port forward, must)." >&2
            else
                echo "None of this lead's URLs leads to $at: once it listens there only, no probe could reach it. Give it an address there first, which every probe takes at its next heartbeat:" >&2
                echo "  $(cli_name) fleet lead addresses https://$at:$(fleet_lead_port)   (add the others, comma-separated, to keep them while probes move)" >&2
                echo "then run this again. (--force: something in front of this host forwards to $at.) Nothing was changed." >&2
                return 2
            fi
        fi
    fi
    if [ "$lead" != "$cur_lead" ]; then
        env_set FLEET_LEAD_LISTEN_ADDRESS "$lead" || { echo "FLEET_LEAD_LISTEN_ADDRESS could not be written. Nothing was changed." >&2; return 1; }
    fi
    env_set SMOKING_PI_LISTEN_ADDRESS "$new" || { echo "SMOKING_PI_LISTEN_ADDRESS could not be written; nothing was restarted. Run this again." >&2; return 1; }
    if [ -n "$lead" ]; then
        echo "FLEET_LEAD_LISTEN_ADDRESS=$lead: the $(fleet_lead_port_at "$lead")."
        echo "SMOKING_PI_LISTEN_ADDRESS=$new: $(fleet_published_ports --but-lead) listen on $(fleet_listen_described "$new") only ('$(cli_name) url' says how to open Grafana from your computer)."
    elif [ -z "$new" ]; then
        echo "SMOKING_PI_LISTEN_ADDRESS unset: $(fleet_published_ports) listen on every address of this host."
    else
        echo "SMOKING_PI_LISTEN_ADDRESS=$new: $(fleet_published_ports) listen on $(fleet_listen_described "$new") only."
    fi
    # --no-apply: before a host's first start (nothing to recreate), so
    # that what starts first already listens there.
    if [ "$apply" = 0 ]; then
        echo "Not applied (--no-apply): the next '$(cli_name) up' (or 'role', 'enable') publishes there."
    elif ! config_apply SMOKING_PI_LISTEN_ADDRESS; then
        echo "Written, but not applied (see above): $(cli_name) up" >&2
        return 1
    fi
    pub="$(public_uplink_v4)"
    if [ -z "$new" ] && [ -n "$pub" ]; then
        echo "Warning: this host's uplink holds the public address $pub: those ports are now open to the Internet. To undo: $(cli_name) fleet lead listen tailscale" >&2
    fi
    fleet_listen_caveats "$new" "$lead"
}

fleet_lead() {
    local action="${1:-}"; shift || true
    case "$action" in
        token) fleet_lead_token "$@" ;;
        join) fleet_lead_join "$@" ;;
        approve) fleet_lead_approve "$@" ;;
        remove) fleet_lead_remove "$@" ;;
        list) fleet_lead_list "$@" ;;
        leave) fleet_lead_leave "$@" ;;
        promote) fleet_lead_promote "$@" ;;
        standby) fleet_lead_standby "$@" ;;
        name) fleet_lead_name "$@" ;;
        addresses) fleet_lead_addresses "$@" ;;
        copy-history) fleet_lead_copy_history "$@" ;;
        catch-up) fleet_lead_catch_up "$@" ;;
        dismiss-differences) fleet_lead_dismiss_differences "$@" ;;
        share-history) fleet_lead_share_history "$@" ;;
        credential) fleet_lead_credential "$@" ;;
        listen) fleet_lead_listen "$@" ;;
        ""|-h|--help) command_help fleet ;;
        *) echo "unknown fleet lead command: $action (one of: install, token, join, approve, remove, standby, name, addresses, list, leave, promote, copy-history, catch-up, dismiss-differences, share-history, credential, listen)" >&2; return 2 ;;
    esac
}

# --- the lead's own InfluxDB credential (fleet/credential.py) -----------------
#
# The lead service is the one probes reach, so it never holds the operator
# token: it runs on FLEET_LEAD_INFLUX_TOKEN, a token of InfluxDB user
# smoking-pi-fleet-lead that may create and delete buckets and bucket write
# tokens, and nothing else (docs/fleet-reference.md, "Who holds which
# credential"). It is minted here, as the operator, in a one-off lead
# container: the operator token goes on that container's stdin, never into
# the serving one, an argument or an environment.

# fleet_lead_credential_run ACTION [ARGS...]: python -m fleet.credential,
# on its stdin the operator token, the current lead credential and the
# InfluxDB user recorded for it (FLEET_LEAD_INFLUX_USER, an id: how a
# rotation finds that user whatever it is called now); its stdout (JSON),
# its exit status.
fleet_lead_credential_run() {
    FLEET_OP="$(env_get INFLUX_TOKEN)" FLEET_CUR="$(env_get FLEET_LEAD_INFLUX_TOKEN)" \
    FLEET_USER="$(env_get FLEET_LEAD_INFLUX_USER)" python3 -c '
import json, os
print(json.dumps({"operator": os.environ["FLEET_OP"], "current": os.environ["FLEET_CUR"],
                  "user_id": os.environ["FLEET_USER"]}))
' | compose run --rm --no-deps -T fleet-lead python -m fleet.credential "$@"
}

# fleet_valid_hex16 VALUE: whether VALUE is an InfluxDB id (16 lowercase hex).
fleet_valid_hex16() { [[ "$1" =~ ^[0-9a-f]{16}$ ]]; }

# fleet_lead_credential_ensure [--rotate]: this lead's service on its own
# credential: kept when InfluxDB says it is still the lead user's with the
# permissions this release wants, minted otherwise (written to the env
# file with its user's id, the service recreated on it), then the old ones
# and the probe tokens an earlier release minted as the operator deleted
# (settle: the probes get new ones at their next heartbeat; their writes
# wait queued meanwhile). With --rotate the InfluxDB user itself is
# replaced: the old one is deleted first, with every token it holds and any
# login made with it (docs/fleet-reference.md, "What rotation guarantees").
# Nothing to do (status 0) without the lead profile, on ClickHouse, or with
# InfluxDB not running (said).
fleet_lead_credential_ensure() {
    local out action auth token user users
    profile_on fleet-lead || return 0
    [ "$(env_get TSDB_TYPE)" != clickhouse ] || return 0
    if [ -z "$(compose ps -q --status running influxdb 2>/dev/null)" ]; then
        echo "InfluxDB is not running, so the lead's own InfluxDB credential was not checked: '$(cli_name) fleet lead credential' once it runs." >&2
        return 0
    fi
    if ! out="$(fleet_lead_credential_run ensure "$@")"; then
        if [ -n "$(env_get FLEET_LEAD_INFLUX_TOKEN)" ]; then
            echo "The lead's own InfluxDB credential could not be checked or made (above says why): '$(cli_name) fleet lead credential' tries again." >&2
        else
            echo "The lead's own InfluxDB credential could not be made (above says why): the lead keeps the operator token until '$(cli_name) fleet lead credential' succeeds." >&2
        fi
        return 1
    fi
    action="$(fleet_json_get "$out" action)"
    auth="$(fleet_json_get "$out" auth_id)"
    fleet_valid_hex16 "$auth" || auth=""
    # The InfluxDB user the credential belongs to (an id, not a secret):
    # recorded where the credential cannot change it, so that a rotation
    # finds that user even renamed.
    user="$(fleet_json_get "$out" user_id)"
    fleet_valid_hex16 "$user" || auth=""
    users="$(fleet_json_get "$out" users_deleted)"
    [[ "$users" =~ ^[0-9]+$ ]] || users=0
    case "$action:$auth" in
        kept:?*)
            [ "$(env_get FLEET_LEAD_INFLUX_USER)" = "$user" ] \
                || env_set FLEET_LEAD_INFLUX_USER "$user" ;;
        minted:?*)
            token="$(fleet_json_get "$out" token)"
            if [ -z "$token" ]; then
                echo "The lead's new InfluxDB credential came back empty: nothing changed." >&2
                return 1
            fi
            # The user first: a token recorded with an older user's id would
            # read as the operator's until the next run.
            env_set FLEET_LEAD_INFLUX_USER "$user"
            env_set FLEET_LEAD_INFLUX_TOKEN "$token"
            token="" ;;
        *) echo "The lead's InfluxDB credential: an answer this command does not understand; nothing changed." >&2
           return 1 ;;
    esac
    out=""
    # On the new credential before anything is deleted: recreated when its
    # environment changed, untouched otherwise.
    if [ -n "$(compose ps -q --status running fleet-lead 2>/dev/null)" ] \
            && ! compose up -d --no-deps fleet-lead >/dev/null 2>&1; then
        echo "The lead service could not be restarted on its own InfluxDB credential ('$(cli_name) logs fleet-lead'); the old tokens were left in place." >&2
        return 1
    fi
    if ! out="$(fleet_lead_credential_run settle --keep "$auth")"; then
        echo "The lead runs on its own InfluxDB credential, but older tokens could not be deleted yet: '$(cli_name) fleet lead credential' tries again." >&2
        return 1
    fi
    if [ "$action" = minted ]; then
        echo "The lead service now runs on its own InfluxDB credential, not the operator token."
    fi
    local adopted; adopted="$(fleet_json_get "$out" adopted)"
    if [[ "$adopted" =~ ^[1-9][0-9]*$ ]]; then
        echo "$adopted probe write token(s) made with the operator token were replaced: each probe gets a new one at its next heartbeat; its data waits queued meanwhile."
    fi
    if [ -n "$users" ] && [ "$users" != 0 ]; then
        echo "The lead's former InfluxDB user was deleted, with every token it held (the probes' too: each gets a new one at its next heartbeat; its data waits queued meanwhile) and any login made with it."
    fi
    local evicted; evicted="$(fleet_json_get "$out" evicted)"
    if [[ "$evicted" =~ ^[1-9][0-9]*$ ]]; then
        echo "warning: $evicted token(s) of the lead's InfluxDB user that are neither its credential nor a probe's were deleted. The lead makes no such token: if this lead may have been taken over, run '$(cli_name) fleet lead credential --rotate'." >&2
    fi
}

# fleet_lead_credential_remove: delete the lead's InfluxDB user with every
# token it holds (the lead service off: `disable fleet-lead`, which `fleet
# lead leave` runs): its credential, the probes' tokens, which only the lead
# writes with (enabling it again re-issues each one), and any login made
# with it; then clear the settings. When InfluxDB does not take it, both are
# kept (the recorded id is the only way to a user a holder renamed): the
# next `upgrade` with the lead on, or this again, deletes it.
fleet_lead_credential_remove() {
    local user; user="$(env_get FLEET_LEAD_INFLUX_USER)"
    [ -n "$(env_get FLEET_LEAD_INFLUX_TOKEN)$user" ] || return 0
    if [ -z "$(compose ps -q --status running influxdb 2>/dev/null)" ] \
            || ! fleet_lead_credential_run remove >/dev/null; then
        echo "The lead's own InfluxDB credential could not be deleted (InfluxDB did not take it): it is kept in the env file, unused with the lead off. Delete the InfluxDB user ${user:-smoking-pi-fleet-lead}${user:+ (smoking-pi-fleet-lead)} in InfluxDB, or enable fleet-lead again with InfluxDB running and then disable it." >&2
        return 1
    fi
    env_set FLEET_LEAD_INFLUX_TOKEN ""
    env_set FLEET_LEAD_INFLUX_USER ""
}

# fleet lead credential [--rotate]
fleet_lead_credential() {
    local args=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --rotate) args+=(--rotate); shift ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    if ! profile_on fleet-lead; then
        echo "The lead service is off here ('$(cli_name) enable fleet-lead' turns it on, and gives it its credential)." >&2
        return 1
    fi
    if [ "$(env_get TSDB_TYPE)" = clickhouse ]; then
        echo "This lead runs ClickHouse: it has no store, and holds no InfluxDB credential."
        return 0
    fi
    if [ -z "$(compose ps -q --status running influxdb 2>/dev/null)" ]; then
        echo "InfluxDB is not running: '$(cli_name) up' first." >&2
        return 1
    fi
    fleet_lead_credential_ensure ${args[@]+"${args[@]}"} || return 1
    echo "The lead's own InfluxDB credential is in place (InfluxDB user smoking-pi-fleet-lead)."
}

# --- a second lead (docs/fleet.md, "A second lead") ---------------------------

# The lead's state volume by its Docker name, as fleet_agent_volume.
# fleet_url_keys URL[,URL...]: each lead URL as the lead compares them
# (roster.url_key: host lowercased, default port and trailing / dropped),
# in order: the first is the one the lead list names as current.
fleet_url_keys() {
    printf '%s' "$1" | awk -v RS=, '{
        sub(/\/+$/, ""); i = index($0, "://")
        if (!i) { printf "%s%s", (NR > 1 ? "," : ""), $0; next }  # not a URL: as it is
        rest = substr($0, i + 3)
        j = index(rest, "/"); host = j ? substr(rest, 1, j - 1) : rest
        path = j ? substr(rest, j) : ""; host = tolower(host); sub(/:443$/, "", host)
        printf "%s%s://%s%s", (NR > 1 ? "," : ""), tolower(substr($0, 1, i - 1)), host, path
    }'
}

# True on a Pi that runs a lead, or has one turned off with its state kept:
# there FLEET_LEAD_URLS is that lead's own addresses (`fleet join` and
# `fleet leave` leave it alone).
fleet_lead_host() {
    profile_on fleet-lead || [ -n "$(fleet_lead_volume)" ]
}

fleet_lead_volume() {
    local proj
    proj="$(project 2>/dev/null)" || proj=""
    [ -n "$proj" ] || return 0
    docker volume ls -q --filter "label=com.docker.compose.project=$proj" \
        --filter "label=com.docker.compose.volume=fleet-lead-state" 2>/dev/null | head -1 || true
}

# fleet_confirm_typed WORD WHAT: on a terminal, the person types WORD to go
# ahead; without one, refused unless the caller had --yes.
fleet_confirm_typed() {
    local word="$1" what="$2" answer
    if [ ! -t 0 ]; then
        echo "Not on a terminal: run it again with --yes." >&2
        return 1
    fi
    printf 'Type %s (%s) to go ahead: ' "$what" "$word"
    IFS= read -r answer || answer=""
    if [ "$answer" != "$word" ]; then
        echo "Nothing changed." >&2
        return 1
    fi
}

# fleet_json_get JSON KEY...: one value of a JSON object (nested keys), or
# nothing. Read with python3, never interpolated.
fleet_json_get() {
    local data="$1"; shift
    FLEET_DATA="$data" python3 -c '
import json, os, sys
v = json.loads(os.environ["FLEET_DATA"])
for k in sys.argv[1:]:
    v = v.get(k) if isinstance(v, dict) else None
print("" if v is None else (",".join(v) if isinstance(v, list) else v))
' "$@" 2>/dev/null || true
}

# fleet_lead_ref JSON [KEY]: what a person types to name the lead an admin
# output describes (under KEY, e.g. old_lead; at the top without one): its
# name, or the first 8 characters of its id for a lead without a name
# (every command that takes a lead accepts both).
fleet_lead_ref() {
    local name id
    name="$(fleet_json_get "$1" ${2:+"$2"} name)"
    id="$(fleet_json_get "$1" ${2:+"$2"} lead_id)"
    printf '%s' "${name:-${id:0:8}}"
}

# fleet_lead_self: this host's lead state as fleet.admin lead-self reads it
# from fleet.json alone, as "STATE ROLE JOINED_AS LED" (each "-" when
# unknown; LED is "led" when it ever held the lead role), or "unknown - - -"
# when it could not be read at all. Every command that
# deletes lead state acts only on what this positively says.
fleet_lead_self() {
    local out
    out="$(fleet_admin lead-self </dev/null 2>/dev/null)" || out=""
    printf '%s' "$out" | python3 -c '
import json, sys
try:
    d = json.loads(sys.stdin.read())
except ValueError:
    d = None
if not isinstance(d, dict) or d.get("state") not in ("none", "partial", "corrupt", "lead"):
    print("unknown - - -")
else:
    print(d["state"], d.get("role") or "-", d.get("joined_as") or "-",
          "led" if d.get("has_led") is True else "-")
' 2>/dev/null || echo "unknown - - -"
}

# On a standby (or a retired lead moving back): take the fleet's lead role
# from the active lead (docs/fleet.md, "Moving the lead"). Safe to stop and
# to run again at every step; the steps, and what is true after each:
#   1. read this Pi's lead state (fleet.admin lead-self): active -> only
#      step 5 again; standby/retired -> on; anything else -> refused.
#   2. stop this Pi's lead service (it serves no probe as a standby).
#   3. fleet.promote: the handover (the old lead retires), the registry
#      import, fleet.json last. Failing before the handover: nothing changed;
#      after it: the old lead is retired and this Pi not yet active -- no
#      lead serves, probes queue their data, and running this again finishes
#      it (the old lead answers the same handover again).
#   4. on failure: this Pi's lead service back as it was; say what to do.
#   5. FLEET_LEAD_URLS = this Pi's own lead URLs; this Pi's agent drops its
#      store at the old lead (fleet.dropstore: its data is this lead's own
#      bucket now); the lead service (and the agent) started.
fleet_lead_promote() {
    local yes=0 gone=0 typed="" accept=0 self state role name out rc=0 was_on=0 urls epoch old_desc old_ref plan="" risks=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) yes=1; shift ;;
            --old-lead-gone) gone=1; shift ;;
            --accept-risk) accept=1; shift ;;
            --fleet-name)
                [ $# -ge 2 ] || { echo "--fleet-name needs the fleet's name" >&2; return 2; }
                typed="$2"; shift 2 ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    # A lead shows its fleet in Grafana, which a light probe does not run.
    if role_refuses_lead_here; then return 1; fi
    self="$(fleet_admin lead-self </dev/null 2>/dev/null)" || self=""
    state="$(fleet_json_get "$self" state)"
    role="$(fleet_json_get "$self" role)"
    name="$(fleet_json_get "$self" name)"
    if [ "$state" != lead ]; then
        echo "This Pi is not a lead of a fleet (its lead state reads: ${state:-unreadable}). A Pi becomes a standby first: '$(cli_name) fleet lead join'." >&2
        return 1
    fi
    if [ "$gone" = 1 ] && [ "$role" = active ] && [ -z "$(fleet_json_get "$self" unplanned at)" ]; then
        echo "This Pi is the fleet's active lead: there is no lead to replace. Nothing changed." >&2
        return 1
    fi
    case "$role" in
        active)
            echo "This Pi is already the fleet's lead; finishing its own steps."
            urls="$(fleet_json_get "$self" urls)" ;;
        standby|retired)
            if [ "$gone" = 1 ]; then
                if [ "$yes" = 1 ]; then
                    echo "--yes does not apply to --old-lead-gone: type the fleet's name, or give it with --fleet-name NAME." >&2
                    return 2
                fi
                fleet_lead_promote_gone "$typed" "$accept" || return 1
                out="$FLEET_PROMOTED"
            else
            echo "This makes this Pi${name:+ ($name)} the fleet's lead. The active lead is asked to hand over: it retires (it keeps its data, its keys and its Fleet views as they are), and every probe is handed a lead list naming this Pi, at its next report."
            echo "For a few seconds no lead serves: probes keep their data queued. If this stops half-way, run it again."
            # The probes whose history does not follow the role, from the
            # active lead itself (fleet/promote.py plan): asked before
            # anything stops.
            plan="$(fleet_admin promote-plan </dev/null 2>/dev/null)" || plan=""
            case "$plan" in
                *'"risks"'*) ;;
                *) plan='{"notes": ["which probes keep no measurements of their own could not be asked. If one does (smoking-pi role probe --no-store on it), its history up to the move is on the active lead only: keep that lead'"'"'s InfluxDB and its disk until fleet lead copy-history brought it here."]}' ;;
            esac
            fleet_print_risks "$plan"
            risks="$(fleet_json_get "$plan" risks)"
            if [ -n "$risks" ] && [ "$accept" != 1 ] && [ ! -t 0 ]; then
                echo "Not promoted, nothing changed: the RISK lines above must be accepted. Run it again with --yes --accept-risk." >&2
                return 1
            fi
            if [ "$yes" -ne 1 ]; then fleet_confirm_typed "promote" "the word" || return 1; fi
            [ -z "$risks" ] || fleet_accept_risks "$accept" || return 1
            if [ -n "$(compose ps -q --status running fleet-lead 2>/dev/null)" ]; then
                was_on=1
                fleet_lead_stop || return 1
            fi
            out="$(compose run --rm --no-deps -T fleet-lead python -m fleet.promote </dev/null)" || rc=$?
            if [ "$rc" -ne 0 ] || [ "$(fleet_json_get "$out" promoted)" != True ]; then
                [ "$was_on" = 0 ] || compose up -d --no-deps fleet-lead >/dev/null 2>&1 || true
                echo "Not promoted (see above). This Pi's lead service is as it was." >&2
                return 1
            fi
            fi
            urls="$(fleet_json_get "$out" urls)"
            epoch="$(fleet_json_get "$out" epoch)"
            old_desc="$(fleet_json_get "$out" old_lead described)"
            old_ref="$(fleet_lead_ref "$out" old_lead)" ;;
        *)
            echo "This Pi's lead role is ${role:-unknown}: only a standby, or a retired lead moving back, takes the role. Nothing changed." >&2
            return 1 ;;
    esac
    # This Pi's own lead URLs: what the lead serves under, and its agent's
    # last-resort lead address (it is the lead now).
    if [ -n "$urls" ] && [ "$(env_get FLEET_LEAD_URLS)" != "$urls" ]; then
        env_set FLEET_LEAD_URLS "$urls" || echo "Note: FLEET_LEAD_URLS could not be set to $urls: $(cli_name) config set FLEET_LEAD_URLS $urls" >&2
    fi
    # This Pi's agent, if it is a probe of this fleet: its data is the lead's
    # own bucket now, so its replication to the old lead goes (what was still
    # queued for the old lead stays in this Pi's own data).
    local dropfail="" droperr
    if profile_on fleet && [ -n "$(fleet_agent_volume)" ]; then
        compose stop fleet-agent >/dev/null 2>&1 || true
        if ! droperr="$(compose run --rm --no-deps -T fleet-agent python -m fleet.dropstore --force </dev/null 2>&1 >/dev/null)"; then
            # Not enrolled: nothing to drop. Anything else: say it, below.
            case "$droperr" in *"not enrolled"*) ;; *) dropfail="${droperr:-no reason given}" ;; esac
        fi
    fi
    if ! compose up -d --no-deps --force-recreate fleet-lead >/dev/null 2>&1; then
        echo "Promoted, but the lead's service did not start: $(cli_name) up" >&2
        return 3
    fi
    if profile_on fleet; then compose up -d --no-deps fleet-agent >/dev/null 2>&1 || true; fi
    if [ -n "$dropfail" ]; then
        echo "This Pi leads, but its own fleet agent still sends its data to the old lead: its replication there could not be removed ($dropfail)." >&2
        echo "Run '$(cli_name) fleet lead promote' again here: on a Pi that leads it only finishes this step. Meanwhile its queue for the old lead grows ('$(cli_name) fleet status' here shows it STALLED after 10 minutes); this Pi's own measurements are complete." >&2
        return 3
    fi
    # This Pi leads: its own agent joins the fleet it leads (if it is not a
    # probe already), so its measurements follow the role if it moves again.
    fleet_lead_own_join || true
    [ "$role" = active ] && { echo "Done."; return 0; }
    if [ "$gone" = 1 ]; then
        echo "REVOKE AGAIN, here, any probe you revoked on the old lead after ${FLEET_AS_OF:-the copy}: it is active here ('$(cli_name) fleet revoke NAME'). If the old lead comes back, it reports the revocations made on it; this lead lists them with the lines to run, and never applies them by itself."
        echo "This Pi is the fleet's lead (lead list epoch $epoch), without the old lead. Each probe that cannot reach the old lead tries this Pi (it is in its lead list), takes the new list, and copies its history here at most 64 KiB/s (one with no store has none to copy: here it starts now); a probe the old lead renewed after the copy is adopted ('$(cli_name) fleet nodes' says 'adopted'). A probe that joined after the copy is refused: on it, '$(cli_name) fleet leave', then join again with '$(cli_name) fleet token' here."
        echo "If the old lead${old_desc:+, $old_desc,} is ever started again, it asks this lead, steps down by itself and keeps what it received meanwhile ('$(cli_name) fleet lead copy-history' here brings that over); until then '$(cli_name) doctor' here warns about it. Then: '$(cli_name) fleet lead standby ${old_ref:-NAME}' here makes it a standby again, or '$(cli_name) fleet lead remove ${old_ref:-NAME}' takes it out of the fleet for good."
        return 0
    fi
    echo "This Pi is the fleet's lead (lead list epoch $epoch). Each probe takes the new list at its next report, renews its certificate from this lead, sends its new data here, and copies its history here at most 64 KiB/s ('$(cli_name) fleet nodes', 'seeding NN %')."
    [ -z "$risks" ] || echo "Not the probes in the RISK lines above: their history before this is on the old lead. '$(cli_name) fleet lead copy-history' here brings it over; until then '$(cli_name) fleet nodes' here says from when this Pi has each one. Keep the old lead's InfluxDB and its disk until that copy is done."
    echo "The old lead${old_desc:+, $old_desc,} is retired: keep its Fleet service running until '$(cli_name) fleet lead list' here shows every probe on the new list (it tells late probes where to go). Its data and keys stay there."
    echo "The old lead's own measurements follow it here if its agent is in the fleet ('$(cli_name) fleet nodes' here lists it). A lead set up before this release whose agent never joined: here '$(cli_name) fleet token --name NAME', there '$(cli_name) fleet join'. To move back: '$(cli_name) fleet lead promote' on the old lead."
}

# fleet_print_risks JSON: a promotion's "notes" and "risks", a line each.
fleet_print_risks() {
    FLEET_DATA="$1" python3 -c '
import json, os
data = json.loads(os.environ["FLEET_DATA"])
for n in data.get("notes") or []:
    print("NOTE: " + n)
for r in data.get("risks") or []:
    print("RISK: " + r)
' 2>/dev/null || true
}

# fleet_accept_risks ACCEPTED: the RISK lines printed above, accepted with
# --accept-risk (ACCEPTED is 1) or typed on a terminal.
fleet_accept_risks() {
    local ack
    [ "$1" != 1 ] || return 0
    if [ ! -t 0 ]; then
        echo "The RISK lines above must be accepted: run it again with --accept-risk as well. Nothing changed." >&2
        return 1
    fi
    printf "Type 'accept the risk' to go ahead despite the RISK lines above: "
    IFS= read -r ack || ack=""
    [ "$ack" = "accept the risk" ] || { echo "Nothing changed." >&2; return 1; }
}

# fleet lead promote --old-lead-gone: the active lead is gone for good (dead
# SD card, stolen, burned). Shows what this Pi would lead from and what is
# lost, asks to type the fleet's name (or --fleet-name), then takes the role
# without it (docs/fleet.md, "When the lead is lost"). Refused while the old
# lead answers at any of its addresses. Deletes nothing. Sets FLEET_PROMOTED.
fleet_lead_promote_gone() {
    local typed="$1" accept="$2" preview fleet_name as_of age_text nodes role old_desc epoch
    local needs_ack cstate ctaken cfails cerr rc=0 extra=()
    FLEET_PROMOTED=""
    echo "Checking that the active lead is gone (each of its addresses, 5 s each)..."
    preview="$(compose run --rm --no-deps -T fleet-lead python -m fleet.promote --old-lead-gone </dev/null)" || {
        echo "Not promoted (see above). Nothing changed." >&2
        return 1
    }
    fleet_name="$(fleet_json_get "$preview" fleet_name)"
    as_of="$(fleet_json_get "$preview" as_of)"
    age_text="$(fleet_json_get "$preview" age_text)"
    nodes="$(fleet_json_get "$preview" nodes)"
    role="$(fleet_json_get "$preview" role)"
    epoch="$(fleet_json_get "$preview" known_epoch)"
    needs_ack="$(fleet_json_get "$preview" needs_ack)"
    old_desc="$(fleet_json_get "$preview" old_lead described)"
    # A lead image older than this command says no "described": its URLs.
    [ -n "$old_desc" ] || { old_desc="$(fleet_json_get "$preview" old_lead urls)"; old_desc="${old_desc//,/, }"; }
    echo "No lead of this fleet answers, from this Pi, at the address(es) of the active lead, ${old_desc:-?}."
    if [ "$role" = retired ]; then
        echo "This Pi last knew the fleet at lead list epoch ${epoch:-?}, when it handed the lead role over at ${as_of:-?} ($age_text). It takes the role back from its own records as they were then ($nodes probe(s))."
        echo "LOST: everything only the lead it handed over to knew since (and any lead after it, which this Pi never heard of): probes that joined there must join again; probes revoked there are active here again: REVOKE THEM AGAIN; labels changed there are as they were. Probes it renewed are adopted."
    else
        cstate="$(fleet_json_get "$preview" copy state)"
        ctaken="$(fleet_json_get "$preview" copy taken_at)"
        cfails="$(fleet_json_get "$preview" copy failures)"
        cerr="$(fleet_json_get "$preview" copy last_error)"
        echo "This standby's last copy of the lead's records was taken at ${as_of:-?}: it is $age_text ($nodes probe(s)). Enrollments, labels and REVOCATIONS made on the old lead since then are not on this Pi."
        echo "Its copy loop: ${cstate:-not running}, last success ${ctaken:-never}, ${cfails:-0} failure(s) in a row${cerr:+, last error: $cerr}."
        echo "A copy that worked minutes ago, and a lead that does not answer from here, can be a broken path between these two Pis rather than a dead lead. Check first: on a probe, '$(cli_name) fleet status' (its lead now, its last heartbeat): if probes still reach the old lead, it is alive; from another machine, whether the old lead's port answers."
        echo "LOST: what the old lead did after the copy: probes that joined after it must join again; probes revoked after it are active here again: REVOKE THEM AGAIN; labels changed after it are as they were. Probes it renewed after the copy are adopted."
    fi
    fleet_print_risks "$preview"
    echo "Nothing is deleted, here or anywhere. Probes' data since then comes back from the probes."
    echo "Do this only if the old lead is gone for good, not restarting or cut off for a while: if it is ever started again it steps down by itself, reports the revocations made on it, and keeps what it received meanwhile."
    if [ -z "$typed" ]; then
        if [ ! -t 0 ]; then
            echo "Not on a terminal: run it again with --fleet-name NAME (the fleet's name)$([ "$needs_ack" = True ] && echo " and --accept-risk")." >&2
            return 1
        fi
        printf "Type the fleet's name (%s) to go ahead: " "$fleet_name"
        IFS= read -r typed || typed=""
    fi
    if [ "$typed" != "$fleet_name" ]; then
        echo "That is not the fleet's name. Nothing changed." >&2
        return 1
    fi
    if [ "$needs_ack" = True ]; then
        fleet_accept_risks "$accept" || return 1
        extra=(--accept-risk)
    fi
    if [ -n "$(compose ps -q --status running fleet-lead 2>/dev/null)" ]; then
        fleet_lead_stop || return 1
    fi
    FLEET_PROMOTED="$(compose run --rm --no-deps -T fleet-lead python -m fleet.promote --old-lead-gone --confirm "$typed" ${extra[@]+"${extra[@]}"} </dev/null)" || rc=$?
    if [ "$rc" -ne 0 ] || [ "$(fleet_json_get "$FLEET_PROMOTED" promoted)" != True ]; then
        compose up -d --no-deps fleet-lead >/dev/null 2>&1 || true
        echo "Not promoted (see above). This Pi's lead service is as it was." >&2
        return 1
    fi
    FLEET_AS_OF="$as_of"
}

# Stop this Pi's running lead service before a command rewrites its state.
# A stop that failed: nothing is to be written under a service that may
# still run (fleet.json rewritten under it), so the caller returns.
fleet_lead_stop() {
    compose stop fleet-lead >/dev/null 2>&1 && return 0
    echo "This Pi's lead service did not stop ('$(cli_name) logs fleet-lead' says why): nothing was changed, and it may still be running." >&2
    return 1
}

# fleet lead standby NAME [--yes]: on the active lead, a retired lead (one
# that handed over, or stepped down after an unplanned promotion) becomes a
# standby again: it copies the registry again and can take the role.
fleet_lead_standby() {
    local ref="" yes=0 about lead_id lname ldesc was_on=0 rc=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) [ -z "$ref" ] || { echo "one NAME only" >&2; return 2; }; ref="$1"; shift ;;
        esac
    done
    [ -n "$ref" ] || { echo "Usage: $(cli_name) fleet lead standby NAME [--yes]" >&2; return 2; }
    about="$(fleet_admin lead-standby "$ref")" || return 1
    lead_id="$(fleet_json_get "$about" lead_id)"
    lname="$(fleet_lead_ref "$about")"
    ldesc="$(fleet_json_get "$about" described)"; ldesc="${ldesc:-$lname}"
    fleet_valid_id "$lead_id" || { echo "The lead did not say which lead this is; nothing changed." >&2; return 1; }
    echo "This makes $ldesc (a retired lead; id $lead_id) a standby again: it copies this lead's records every 10 minutes (within 10 minutes of this) and can take the role. This lead's Fleet service restarts (probes keep their data queued)."
    if [ "$yes" -ne 1 ]; then fleet_confirm_typed "$lname" "the lead's $([ "$lname" = "${lead_id:0:8}" ] && echo "short id" || echo name)" || return 1; fi
    if [ -n "$(compose ps -q --status running fleet-lead 2>/dev/null)" ]; then
        was_on=1
        fleet_lead_stop || return 1
    fi
    fleet_admin lead-standby "$lead_id" --confirm "$lead_id" > /dev/null || rc=1
    if [ "$was_on" = 1 ] && ! compose up -d --no-deps fleet-lead >/dev/null 2>&1; then
        echo "The lead's Fleet service did not start again: $(cli_name) up" >&2
        rc=1
    fi
    [ "$rc" -eq 0 ] || return 1
    echo "Done. '$(cli_name) fleet lead list' on $ldesc shows it as a standby once it took its next copy."
}

# fleet lead share-history [--with LEAD_ID:KEY_SHA256 | --stop] [--yes]: who
# may read the history this lead holds of every probe. One lead, named here
# by a person with the id and the key that `fleet lead copy-history` prints on
# it: this lead asks no other who it is, because one that was removed from the
# fleet could answer (docs/fleet-reference.md, "The history another lead
# reads"). fleet.admin makes the setting's value; the lead service reads it at
# its start.
fleet_lead_share_history() {
    local ref="" stop=0 yes=0 about value lname until replaces
    while [ $# -gt 0 ]; do
        case "$1" in
            --with) ref="${2:-}"; [ -n "$ref" ] || { echo "--with needs LEAD_ID:KEY_SHA256 (what '$(cli_name) fleet lead copy-history' prints on the lead that wants to read)" >&2; return 2; }; shift 2 ;;
            --stop) stop=1; shift ;;
            --yes) yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "Usage: $(cli_name) fleet lead share-history [--with LEAD_ID:KEY_SHA256 | --stop] [--yes]" >&2; return 2 ;;
        esac
    done
    if [ "$stop" = 1 ]; then
        [ -z "$ref" ] || { echo "--with or --stop, not both" >&2; return 2; }
        # Applied when nothing is set too: an earlier --stop may have been
        # written and not applied.
        fleet_lead_share_history_set "" || return 1
        echo "No lead may read this one's history."
        return 0
    fi
    about="$(fleet_admin share-history ${ref:+--with "$ref"})" || return 1
    if [ -z "$ref" ]; then
        if [ -z "$(fleet_json_get "$about" reader lead_id)" ]; then
            echo "No lead may read this one's history. '$(cli_name) fleet lead copy-history' on the lead that wants to prints the command to run here."
        else
            echo "This lead's history: $(fleet_json_get "$about" reader said)."
            fleet_lead_id_and_key "$about" reader
        fi
        return 0
    fi
    value="$(fleet_json_get "$about" new value)"
    lname="$(fleet_lead_ref "$about" new)"
    until="$(fleet_json_get "$about" new until)"
    replaces="$(fleet_json_get "$about" new replaces)"
    if [ -z "$value" ] || ! validate_setting FLEET_LEAD_SHARE_HISTORY "$value"; then
        echo "The lead did not say whom this names; nothing changed." >&2
        return 1
    fi
    echo "This lets $(fleet_json_get "$about" new described) read the history this lead holds of every probe, until $until:"
    fleet_lead_id_and_key "$about" new
    echo "Compare the id and the key SHA-256 with what '$(cli_name) fleet lead copy-history' shows on that lead. Whoever has that key reads, and this lead checks nothing else."
    if [ "$(fleet_json_get "$about" new removed)" = True ]; then
        echo "WARNING: that lead was removed from the fleet on this one."
    elif [ -z "$(fleet_json_get "$about" new role)" ]; then
        echo "That lead is not on this one's list of leads, so this one cannot say its name. It is right for a lead that joined after this one handed the role over, or lost it."
    fi
    [ -z "$replaces" ] || echo "One lead reads at a time: this ends it for $replaces."
    echo "This lead's Fleet service restarts (probes keep their data queued)."
    if [ "$yes" -ne 1 ]; then fleet_confirm_typed "$lname" "the lead's name, or the start of its id" || return 1; fi
    fleet_lead_share_history_set "$value" || return 1
    echo "Done: it may read until $until. On that lead: sudo $(cli_name) fleet lead copy-history. To end it before: sudo $(cli_name) fleet lead share-history --stop"
}

# The id and the key of the lead that an admin output describes under $2.
fleet_lead_id_and_key() {
    echo "  its id:          $(fleet_json_get "$1" "$2" lead_id)"
    echo "  its key SHA-256: $(fleet_json_get "$1" "$2" key_sha256)"
}

# Write who may read ("" for nobody), and recreate the lead service with it.
fleet_lead_share_history_set() {
    env_set FLEET_LEAD_SHARE_HISTORY "$1" || { echo "FLEET_LEAD_SHARE_HISTORY could not be written; nothing changed." >&2; return 1; }
    config_apply FLEET_LEAD_SHARE_HISTORY || { echo "Written, but not applied (see above): until '$(cli_name) up' works, this lead goes by who could read before. '$(cli_name) fleet lead share-history' says who that is." >&2; return 1; }
}

# On the active lead: a lead join string for the host that becomes a standby.
fleet_lead_token() {
    local args=() tmp join expires
    while [ $# -gt 0 ]; do
        case "$1" in
            --name|--ttl)
                [ $# -ge 2 ] || { echo "$1 needs a value" >&2; return 2; }
                args+=("$1" "$2"); shift 2 ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    tmp="$(mktemp)"
    if ! join="$(fleet_admin lead-token ${args[@]+"${args[@]}"} 2>"$tmp")"; then
        cat "$tmp" >&2; rm -f "$tmp"; return 1
    fi
    expires="$(sed -n 's/.*"expires_at": "\([0-9TZ:-]*\)".*/\1/p' "$tmp" | tail -1)"
    rm -f "$tmp"
    echo "Lead join string (single use, expires ${expires:-soon}; shown once, never stored):" >&2
    printf '%s\n' "$join"
    echo "On the host that becomes a standby lead: '$(cli_name) fleet lead join --url ITS-ADDRESS'," >&2
    echo "and paste it when asked. Then approve it here: '$(cli_name) fleet lead approve NAME'." >&2
}

# The fleet a lead join string names (a public field), on stdout; empty when
# it cannot be read. On stdin, never in an environment: it holds a token.
fleet_lead_string_fleet() {
    printf '%s\n' "$1" | python3 -c '
import base64, json, sys
b = sys.stdin.readline().strip()[len("spfleetlead1_"):]
print(json.loads(base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)))["fleet_id"])
' 2>/dev/null || true
}

# A lead join string from stdin, without spaces: asked with PROMPT ($1) and
# not shown on a terminal, one line of a pipe otherwise.
fleet_lead_string_read() {
    local js=""
    if [ -t 0 ]; then
        printf '%s' "$1" >&2
        IFS= read -rs js || true
        echo >&2
    else
        IFS= read -r js || true
    fi
    printf '%s\n' "${js//[[:space:]]/}"
}

# Whether $1 is a whole lead join string; otherwise why not, status 2.
fleet_lead_string_check() {
    case "$1" in
        spfleetlead1_*)
            [ -z "$(fleet_lead_string_fleet "$1")" ] || return 0
            echo "That lead join string names no fleet: it looks cut short. Copy all of it again from '$(cli_name) fleet lead token' on the active lead. Nothing was changed." >&2 ;;
        "") echo "No lead join string given. Nothing was changed." >&2 ;;
        *) echo "That is not a lead join string (it starts with spfleetlead1_). Copy it again from '$(cli_name) fleet lead token' on the active lead. Nothing was changed." >&2 ;;
    esac
    return 2
}

# What follows a finished lead join or `fleet init`, whether this run made it
# or an earlier one that stopped half-way: this Pi's own lead URLs ($1) in the
# env file and its lead service running on them. Where both are so already,
# nothing is touched. $2: what is done, for the messages (Joined). 3:
# something is left, said.
fleet_lead_settle() {
    local urls="$1" did="${2:-Joined}" before
    before="$(env_get FLEET_LEAD_URLS)"
    if [ "$before" != "$urls" ]; then
        if ! env_set FLEET_LEAD_URLS "$urls"; then
            echo "$did, but FLEET_LEAD_URLS could not be written: $(cli_name) config set FLEET_LEAD_URLS $urls, then $(cli_name) enable fleet-lead" >&2
            return 3
        fi
        [ -z "$before" ] || ! profile_on fleet || echo "FLEET_LEAD_URLS was $before (the active lead's, for this Pi's agent); it is now this Pi's own lead address, and 'fleet lead leave' puts the agent's list back. The agent keeps using the list the active lead gave it."
    fi
    if ! profile_on fleet-lead; then
        cmd_services enable fleet-lead && return 0
    elif [ "$before" = "$urls" ] && [ "$(fleet_json_get "$(fleet_lead_status)" state)" = serving ]; then
        # Without its own credential it serves on the operator token: an
        # earlier run stopped before that step, or the step failed.
        [ -n "$(env_get FLEET_LEAD_INFLUX_TOKEN)" ] || fleet_lead_credential_ensure || true
        return 0
    # On since `role lead`: it read "no fleet" when it started, and reads its
    # state only then.
    elif compose up -d --no-deps --force-recreate fleet-lead; then
        fleet_lead_credential_ensure || true
        return 0
    fi
    echo "$did, but the lead's service did not start (see above): $(cli_name) up" >&2
    return 3
}

# The one-off container of an earlier lead join, still running after the
# command that started it went away, or nothing.
fleet_lead_join_left() {
    local proj
    proj="$(project 2>/dev/null)" || proj=""
    [ -n "$proj" ] || return 0
    docker ps --no-trunc --filter "label=com.docker.compose.project=$proj" \
        --filter "label=com.docker.compose.service=fleet-lead" --filter "label=com.docker.compose.oneoff=True" \
        --format '{{.ID}} {{.Command}}' 2>/dev/null | awk '/fleet\.standby join/ && !n++ { print $1 }' || true
}

# On the new host: become a standby lead of the fleet the string names.
fleet_lead_join() {
    local urls="" url name="" wait="" yes=0 js out rc=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --url) url="${2:-}"; shift 2 || { echo "--url needs a value" >&2; return 2; }
                   urls="${urls:+$urls,}$url" ;;
            --name) name="${2:-}"; shift 2 || { echo "--name needs a value" >&2; return 2; } ;;
            --wait) wait="${2:-}"; shift 2 || { echo "--wait needs a value" >&2; return 2; } ;;
            --yes|-y) yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            spfleet*)
                echo "Not as an argument: the lead join string holds a token, and arguments show in 'ps' and the shell's history." >&2
                echo "Run '$(cli_name) fleet lead join --url ...' and paste it when asked, or pipe it in." >&2
                return 2 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    # A lead shows its fleet in Grafana, which a light probe does not run.
    if role_refuses_lead_here; then return 1; fi
    if [ "$(env_get TSDB_TYPE)" = clickhouse ]; then
        echo "This Pi runs ClickHouse; a lead keeps the fleet's data in InfluxDB, so it cannot be a standby lead (docs/fleet.md, \"Known limits\")." >&2
        return 2
    fi
    # A second join would be a second request, and the string is for one.
    local left
    left="$(fleet_lead_join_left)"
    if [ -n "$left" ]; then
        echo "An earlier 'fleet lead join' on this host still waits to be approved, and this one waits for it. It said:"
        docker logs "$left" 2>&1 || true
        docker wait "$left" >/dev/null 2>&1 || true
        # Its command may still be here, and finish what follows a join.
        stack_lock
    fi
    # What this host already holds decides, not whether its lead service is
    # on: `role lead` turns that on before any fleet exists here.
    local self state=none vol_before
    vol_before="$(fleet_lead_volume)"
    if profile_on fleet-lead || [ -n "$vol_before" ]; then
        self="$(fleet_admin lead-self </dev/null 2>/dev/null)" || self=""
        state="$(fleet_json_get "$self" state):$(fleet_json_get "$self" role):$(fleet_json_get "$self" joined_as)"
    fi
    case "$state" in
        none*) ;;
        lead:standby:standby)
            local fleet_id their
            fleet_id="$(fleet_json_get "$self" fleet_id)"
            # The string says which fleet the person means. Its token is not
            # used. Enter, on a terminal that has just named the fleet, means
            # this one.
            js="$(fleet_lead_string_read "This Pi is already a standby lead of fleet $fleet_id. Paste the lead join string to check that it is for this fleet (a used one will do; it is not shown), or press Enter to finish this fleet's join: ")"
            if [ -n "$js" ] || [ ! -t 0 ]; then
                fleet_lead_string_check "$js" || return
                their="$(fleet_lead_string_fleet "$js")"
                js=""
                if [ "$their" != "$fleet_id" ]; then
                    echo "This Pi is a standby lead of fleet $fleet_id; the lead join string is for fleet $their. To change fleets it leaves first: '$(cli_name) fleet lead leave'. Nothing was changed." >&2
                    return 1
                fi
            fi
            urls="$(fleet_json_get "$self" urls)"
            echo "This Pi is already a standby lead of fleet $fleet_id, at $urls: nothing to join. Its addresses change on the active lead ('$(cli_name) fleet lead addresses')."
            fleet_lead_settle "$urls"
            return ;;
        ::)
            echo "This Pi's lead state could not be read, so whether it already leads a fleet is not known ('$(cli_name) logs fleet-lead' may say more). Nothing was changed." >&2
            return 1 ;;
        *)
            echo "This Pi already has a lead's state (it leads a fleet, led one, or an unfinished one was left): '$(cli_name) fleet lead list' says which. Nothing was changed." >&2
            return 1 ;;
    esac
    # Its own addresses, never the env file's: on a Pi that is a probe,
    # FLEET_LEAD_URLS holds the active lead's.
    if [ -z "$urls" ] && [ -t 0 ] && [ "$yes" = 0 ]; then
        urls="$(fleet_ask_lead_url)" || return 2
    fi
    if [ -z "$urls" ]; then
        echo "Where would probes reach this Pi as a lead? An address or a name every probe can reach:" >&2
        echo "  $(cli_name) fleet lead join --url https://$(lead_host_address):$(fleet_lead_port)" >&2
        return 2
    fi
    urls="$(fleet_urls_checked "$urls" --url)" || return 2
    case "$wait" in ""|[0-9]*) ;; *) echo "--wait takes seconds" >&2; return 2 ;; esac
    js="$(fleet_lead_string_read "Paste the lead join string (from $(cli_name) fleet lead token on the active lead; it is not shown): ")"
    fleet_lead_string_check "$js" || return
    # The fleet it names (a public field) against this Pi's own enrollment:
    # a probe of another fleet is not made a lead of this one.
    local their mine=""
    their="$(fleet_lead_string_fleet "$js")"
    if [ -n "$(fleet_agent_volume)" ]; then
        mine="$(compose run --rm --no-deps -T fleet-agent python -c \
            'import json; from fleet.layout import node_paths; p = node_paths().enrollment; print(json.loads(p.read_text()).get("fleet_id", "") if p.exists() else "")' \
            </dev/null 2>/dev/null)" || mine=""
        fleet_valid_id "$mine" || mine=""
    fi
    if [ -n "$mine" ] && [ -n "$their" ] && [ "$mine" != "$their" ]; then
        js=""
        echo "This Pi is a probe of fleet $mine; the lead join string is for fleet $their. A Pi can be a lead only of the fleet it reports to. Nothing was changed." >&2
        return 1
    fi
    fleet_ensure_node_id >&2 || return 1
    echo "Joining as a standby lead: the active lead's root is checked against the string, then this Pi asks for its own signing certificate (its key is made here and never leaves it)."
    local args=(--name "${name:-$(env_get FLEET_NODE_NAME)}")
    [ -n "${name:-$(env_get FLEET_NODE_NAME)}" ] || args=()
    [ -z "$wait" ] || args+=(--wait "$wait")
    out="$(printf '%s\n' "$js" | compose run --rm --no-deps -T -e "FLEET_LEAD_URLS=$urls" \
        fleet-lead python -m fleet.standby join ${args[@]+"${args[@]}"})" || rc=$?
    js=""
    if [ "$rc" -ne 0 ]; then
        # Nothing of a join that did not finish is kept: the volume the
        # one-off container created goes too, but only when it positively
        # holds no lead state (never on a guess). One that was there before
        # is the lead service's.
        local vol=""
        [ -n "$vol_before" ] || vol="$(fleet_lead_volume)"
        if [ -n "$vol" ]; then
            self="$(fleet_lead_self)"
            if [ "${self%% *}" = none ]; then
                docker volume rm "$vol" >/dev/null 2>&1 || true
            else
                echo "Note: the volume $vol is kept: it could not be confirmed empty ($self)." >&2
            fi
        fi
        [[ "$out" == *'"joined"'* ]] || echo "The lead join could not run (see above). Nothing was changed." >&2
        return 1
    fi
    local lead_id epoch active
    lead_id="$(fleet_json_get "$out" lead_id)"
    epoch="$(fleet_json_get "$out" epoch)"
    active="$(fleet_json_get "$out" active)"
    echo "Joined as a standby lead (lead id $lead_id). The active lead, $active, now hands its probes lead list epoch $epoch, with this Pi's address after its own."
    fleet_lead_settle "$urls" || return 3
    if [ "$(host_role)" = lead ]; then
        echo "This Pi is a dedicated lead: it measures nothing."
    else
        echo "This Pi keeps measuring, and, if it is a probe of this fleet, keeps reporting to the active lead as before."
    fi
    echo "Its lead service serves no probe: it answers where the lead is, and copies the active lead's registry every 10 minutes ('$(cli_name) fleet status')."
}

# On the active lead: a person approves a waiting standby (the root signs it).
fleet_lead_approve() {
    local ref="" key="" yes=0 confirm="" about lead_id lname online
    export -n FLEET_KEY; local FLEET_KEY=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --root-key) key="${2:-}"; shift 2 || { echo "--root-key needs a FILE (or -, the key on stdin)" >&2; return 2; } ;;
            --confirm) confirm="${2:-}"; shift 2 || { echo "--confirm needs LEAD_ID:KEY_SHA256 (what 'fleet lead approve NAME' shows)" >&2; return 2; } ;;
            --yes) yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) [ -z "$ref" ] || { echo "one NAME only" >&2; return 2; }; ref="$1"; shift ;;
        esac
    done
    [ -n "$ref" ] || { echo "Usage: $(cli_name) fleet lead approve NAME [--root-key FILE] [--yes] | NAME --root-key - --confirm LEAD_ID:KEY_SHA256" >&2; return 2; }
    if [ "$key" = - ]; then
        # Read first: the calls below must not swallow it.
        fleet_key_stdin || return 1
    elif [ -n "$key" ] && [ ! -r "$key" ]; then echo "Cannot read $key." >&2; return 1; fi
    about="$(fleet_admin lead-approve "$ref" < /dev/null)" || { FLEET_KEY=""; return 1; }
    lead_id="$(fleet_json_get "$about" lead_id)"
    lname="$(fleet_json_get "$about" lead_name)"
    online="$(fleet_json_get "$about" root_key_online)"
    fleet_valid_id "$lead_id" || { echo "The lead did not say which request this is; nothing signed." >&2; return 1; }
    echo "Lead $lname ($lead_id) asks to become a standby lead of this fleet:"
    echo "  its addresses:   $(fleet_json_get "$about" urls | sed 's/,/, /g')"
    echo "  asked at:        $(fleet_json_get "$about" requested_at)"
    echo "  its key SHA-256: $(fleet_json_get "$about" key_sha256)"
    echo "Compare the id and the key SHA-256 with what 'fleet lead join' shows on the new lead."
    echo "Approving signs its certificate with the fleet's root key: it can then lead this fleet's probes."
    # What was shown is what gets signed: the lead id and its key's hash.
    local shown="$lead_id:$(fleet_json_get "$about" key_sha256)"
    if [ -z "$key" ] && [ "$online" != True ]; then
        echo "The root key is offline: run it again with --root-key FILE, or with the key on stdin: <print the key> | $(cli_name) fleet lead approve $ref --root-key - --confirm $shown (it is read, used, and never written to this lead)." >&2
        return 1
    fi
    # --confirm says what the person compared: signed only if it is still
    # what this run found (the pending request could have changed since).
    if [ -n "$confirm" ] && [ "$confirm" != "$shown" ]; then
        echo "The request is not the one you compared: --confirm says $confirm, the lead now shows $shown. Look again ('$(cli_name) fleet lead approve $ref'). Nothing signed." >&2
        return 1
    fi
    if [ "$key" = - ] && [ -z "$confirm" ]; then
        # Its stdin is the key: no prompt can be answered, and --yes would
        # sign whatever this run finds. The person says what they compared.
        echo "The root key comes on standard input, so there is no prompt to answer here. Compare the id and the key SHA-256 above with what 'fleet lead join' showed on the new lead, then run it again with --confirm $shown. Nothing signed." >&2
        return 1
    fi
    if [ "$yes" -ne 1 ] && [ -z "$confirm" ]; then fleet_confirm_typed "$lname" "the new lead's name" || return 1; fi
    if [ "$key" = - ]; then
        fleet_key_send lead-approve "$ref" --confirm "$shown" --root-key-stdin > /dev/null || return 1
    elif [ -n "$key" ]; then
        fleet_admin lead-approve "$ref" --confirm "$shown" --root-key-stdin < "$key" > /dev/null || return 1
    else
        fleet_admin lead-approve "$ref" --confirm "$shown" < /dev/null > /dev/null || return 1
    fi
    echo "Approved. The new lead fetches its certificate within seconds; this lead then lists it as a standby and hands its probes a new lead list ('$(cli_name) fleet lead list')."
}

# fleet lead name [LEAD] NEW_NAME: on the active lead, give a lead of the
# roster a name, or another one (this lead without LEAD). Reversible and no
# role changes, so no confirmation word; the lead's service restarts around
# the write, as for standby and remove (docs/fleet.md, "Naming a lead").
fleet_lead_name() {
    local args=() about ref=() new old ldesc was_on=0 rc=0
    while [ $# -gt 0 ]; do
        case "$1" in
            -h|--help) command_help fleet; return 0 ;;
            --) shift; args+=("$@"); break ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) args+=("$1"); shift ;;
        esac
    done
    case "${#args[@]}" in
        1) new="${args[0]}" ;;
        2) ref=(--ref "${args[0]}"); new="${args[1]}" ;;
        *) echo "Usage: $(cli_name) fleet lead name [LEAD] NEW_NAME (quote a name with spaces)" >&2; return 2 ;;
    esac
    about="$(fleet_admin lead-name ${ref[@]+"${ref[@]}"} -- "$new")" || return 1
    old="$(fleet_json_get "$about" name)"
    ldesc="$(fleet_json_get "$about" described)"
    if [ "$(fleet_json_get "$about" unchanged)" = True ]; then
        echo "${ldesc:-That lead} is already called $new: nothing to change."
        return 0
    fi
    if [ -n "$(compose ps -q --status running fleet-lead 2>/dev/null)" ]; then
        was_on=1
        fleet_lead_stop || return 1
    fi
    fleet_admin lead-name --ref "$(fleet_json_get "$about" lead_id)" --apply -- "$new" > /dev/null || rc=1
    if [ "$was_on" = 1 ] && ! compose up -d --no-deps fleet-lead >/dev/null 2>&1; then
        echo "The lead's Fleet service did not start again: $(cli_name) up" >&2
        rc=1
    fi
    [ "$rc" -eq 0 ] || return 1
    echo "Renamed: ${old:-$(fleet_json_get "$about" label) (no name)} -> $new$([ "$(fleet_json_get "$about" this_lead)" = True ] && echo " (this lead)")."
    [ "$was_on" = 0 ] || echo "This lead's Fleet service restarted (probes kept their data queued for those seconds)."
    echo "Standbys show the new name after their next copy of this lead's records (within 10 minutes); commands take it at once ('$(cli_name) fleet lead list')."
}

# fleet lead addresses [LEAD] URL[,URL...] [--yes]: on the active lead,
# replace a lead's addresses (this lead without LEAD) at the next lead list
# epoch, as `fleet lead name` changes a name: no root key (no certificate
# changes; a lead is checked by its pinned signing certificate, never by its
# address). The URLs are checked as `fleet lead join --url` checks them.
# Dropping an address asks first: a probe that took the new list no longer
# tries it. On this lead, FLEET_LEAD_URLS is set to the same (its start
# reads its own addresses from it).
fleet_lead_addresses() {
    local args=() yes=0 about ref=() urls ldesc lname lead_id dropped this was_on=0 rc=0 before
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            --) shift; args+=("$@"); break ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) args+=("$1"); shift ;;
        esac
    done
    case "${#args[@]}" in
        1) urls="${args[0]}" ;;
        2) ref=("--ref=${args[0]}"); urls="${args[1]}" ;;
        *) echo "Usage: $(cli_name) fleet lead addresses [LEAD] URL[,URL...] [--yes] (a LEAD named with a leading - goes after --)" >&2; return 2 ;;
    esac
    if ! profile_on fleet-lead && [ -z "$(fleet_lead_volume)" ]; then
        echo "This Pi is not a lead: run it on the fleet's active lead ('$(cli_name) fleet status' on a probe names it). Nothing was changed." >&2
        return 1
    fi
    urls="$(fleet_urls_checked "$urls" URL)" || return 2
    # This lead's port listens on one address only (`fleet lead listen`):
    # addresses that do not lead there would leave it unreachable.
    local listen; listen="$(lead_listen_address)"
    if [ "${#ref[@]}" = 0 ] && [ -n "$listen" ] && ! fleet_listen_check_urls "$listen" "$urls"; then
        echo "This lead listens on $listen only ($(cli_name) fleet lead listen), and none of these addresses leads there: no probe could reach it. Name one there (https://$listen:$(fleet_lead_port)), or make it listen where they lead first: $(cli_name) fleet lead listen all | ADDRESS. Nothing was changed." >&2
        return 2
    fi
    # Every refusal (a standby, an unknown lead, an address another lead
    # has) comes from the preview, before the lead's service stops.
    about="$(fleet_admin lead-addresses ${ref[@]+"${ref[@]}"} "$urls" < /dev/null)" || return 1
    lead_id="$(fleet_json_get "$about" lead_id)"
    fleet_valid_id "$lead_id" || { echo "The lead did not say which lead this is; nothing changed." >&2; return 1; }
    lname="$(fleet_lead_ref "$about")"
    ldesc="$(fleet_json_get "$about" described)"; ldesc="${ldesc:-$lname}"
    this="$(fleet_json_get "$about" this_lead)"
    if [ "$(fleet_json_get "$about" unchanged)" = True ]; then
        # The roster has them, but this Pi's setting may not: a lead whose
        # FLEET_LEAD_URLS named another lead's address serves under its own
        # anyway and says to run this. Setting it is all that is left.
        if [ "$this" = True ] && [ "$(fleet_url_keys "$(env_get FLEET_LEAD_URLS)")" != "$(fleet_url_keys "$urls")" ]; then
            env_set FLEET_LEAD_URLS "$urls" || {
                echo "FLEET_LEAD_URLS could not be set: '$(cli_name) config set FLEET_LEAD_URLS $urls'." >&2
                return 1
            }
            echo "$ldesc already has exactly these addresses; FLEET_LEAD_URLS on this Pi now names them too (it named others). Nothing restarts: the lead already serves under them."
            return 0
        fi
        echo "$ldesc already has exactly these addresses: nothing to change."
        return 0
    fi
    dropped="$(fleet_json_get "$about" dropped)"
    echo "$ldesc$([ "$this" = True ] && echo " (this lead)") gets the addresses: $(printf '%s' "$urls" | sed 's/,/, /g')."
    if [ -n "$dropped" ]; then
        echo "It drops $(printf '%s' "$dropped" | sed 's/,/, /g'): a probe or standby that took the new lead list no longer tries it there, and one that is off, or a standby that has not copied it yet, reaches this lead only at addresses it already holds."
        if [ "$yes" -ne 1 ]; then fleet_confirm_typed "$lname" "the lead's $([ "$lname" = "${lead_id:0:8}" ] && echo "short id" || echo name)" || return 1; fi
    fi
    if [ -n "$(compose ps -q --status running fleet-lead 2>/dev/null)" ]; then
        was_on=1
        fleet_lead_stop || return 1
    fi
    if fleet_admin lead-addresses --ref "$lead_id" --apply "$urls" < /dev/null > /dev/null; then
        if [ "$this" = True ]; then
            before="$(env_get FLEET_LEAD_URLS)"
            if [ "$before" != "$urls" ] && ! env_set FLEET_LEAD_URLS "$urls"; then
                echo "FLEET_LEAD_URLS could not be set: '$(cli_name) config set FLEET_LEAD_URLS $urls' before this lead starts again, or its start puts its old addresses back." >&2
                rc=1
            fi
        fi
    else
        rc=1
    fi
    if [ "$was_on" = 1 ] && ! compose up -d --no-deps fleet-lead >/dev/null 2>&1; then
        echo "The lead's Fleet service did not start again: $(cli_name) up" >&2
        rc=1
    fi
    [ "$rc" -eq 0 ] || return 1
    echo "Done: the lead list moved to a new epoch with these addresses. Probes take it at their next heartbeat ('$(cli_name) fleet lead list' counts them)."
    if [ "$this" = True ]; then
        echo "Keep a dropped address reachable until every probe and standby holds the new list: one that was off still has only the addresses it held."
    else
        echo "$ldesc takes it with its next copy of this lead's records (within 10 minutes), and its certificate names the new addresses from then on; nothing to run there."
    fi
    [ "$was_on" = 0 ] || echo "This lead's Fleet service restarted (probes kept their data queued for those seconds)."
}

# On the active lead: take a standby out of the fleet.
fleet_lead_remove() {
    local ref="" yes=0 about lead_id lname ldesc was_on=0 rc=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) [ -z "$ref" ] || { echo "one NAME only" >&2; return 2; }; ref="$1"; shift ;;
        esac
    done
    [ -n "$ref" ] || { echo "Usage: $(cli_name) fleet lead remove NAME [--yes]" >&2; return 2; }
    about="$(fleet_admin lead-remove "$ref")" || return 1
    lead_id="$(fleet_json_get "$about" lead_id)"
    lname="$(fleet_lead_ref "$about")"
    ldesc="$(fleet_json_get "$about" described)"; ldesc="${ldesc:-$lname}"
    fleet_valid_id "$lead_id" || { echo "The lead did not say which lead this is; nothing removed." >&2; return 1; }
    echo "This takes $ldesc (id $lead_id) out of the fleet: probes are handed a lead list without it, and it can no longer copy the registry. Its own measurements are not touched. This lead's Fleet service restarts (probes keep their data queued)."
    if [ "$yes" -ne 1 ]; then fleet_confirm_typed "$lname" "the lead's $([ "$lname" = "${lead_id:0:8}" ] && echo "short id" || echo name)" || return 1; fi
    if [ -n "$(compose ps -q --status running fleet-lead 2>/dev/null)" ]; then
        was_on=1
        fleet_lead_stop || return 1
    fi
    fleet_admin lead-remove "$lead_id" --confirm "$lead_id" > /dev/null || rc=1
    if [ "$was_on" = 1 ] && ! compose up -d --no-deps fleet-lead >/dev/null 2>&1; then
        echo "The lead's Fleet service did not start again: $(cli_name) up" >&2
        rc=1
    fi
    [ "$rc" -eq 0 ] || return 1
    echo "Removed. On $ldesc itself, '$(cli_name) fleet lead leave' turns its lead service off and deletes its lead state."
    echo "Wipe that Pi's lead state that way: until then it keeps its signing key and an old copy of this lead's records, and it can still claim the fleet from probes that have not taken the new lead list (they still trust it). When it next reaches this lead, it is told it was removed and refuses to take any role."
}

# On any lead: the fleet's leads, what is waiting, and the probes' lists.
fleet_lead_list() {
    local json=0 out
    while [ $# -gt 0 ]; do
        case "$1" in
            --json) json=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    out="$(fleet_admin lead-list)" || return 1
    if [ "$json" = 1 ]; then printf '%s\n' "$out"; return 0; fi
    FLEET_OUT="$out" FLEET_CLI="$(cli_name)" python3 - <<'PY'
import json, os
d = json.loads(os.environ["FLEET_OUT"])
cli = os.environ["FLEET_CLI"]
p = d["probes"]
src = p.get("source", "registry")
# A lead that serves no probe holds the list its last registry copy carried
# (fleet/standby.py): said with that copy's time, so it is not read as now.
copied = (f" (as of this lead's copy of the active lead's records, taken {p['as_of']})"
          if src == "copy" and p.get("epoch") == d["epoch"] and p.get("as_of") else "")
print(f"Fleet {d['fleet_id']}: lead list epoch {d['epoch']}{copied}")
if d.get("superseded"):
    print("  THIS LEAD WAS REPLACED: it serves no probe (docs/fleet.md, \"The doctor's Fleet warnings\")")
for e in d["leads"]:
    here = " (this Pi)" if e["this_lead"] else ""
    name = e.get("label") or e["name"] or f"lead {e['lead_id'][:8]}"
    extra = ""
    if e["role"] == "standby" and not e["this_lead"]:
        extra = f"; registry copied {e['snapshot_at'] or 'not yet'}"
    print(f"  {e['role']:<8} {name}{here}: {', '.join(e['urls'])}; signs until "
          f"{e['intermediate_not_after'] or '?'}{extra}")
for w in d["waiting"]:
    what = {"pending": f"waiting for approval: {cli} fleet lead approve {w['lead_name']}",
            "approved": "approved, waiting for it to fetch its certificate"}.get(
                w["state"], f"lead join string not used yet (expires {w['expires_at']})")
    print(f"  request  {w['lead_name'] or w['token_id']}: {what}")
if src == "registry":
    if p["active"]:
        print(f"  probes:  {p['on_epoch']} of {p['active']} hold the current lead list")
elif src == "copy":
    # Probes report their list to the lead they heartbeat: this lead's own
    # registry does not see them, the active lead's copy does (as of then).
    if p["active"]:
        print(f"  probes:  {p['on_epoch']} of {p['active']} held lead list epoch "
              f"{p.get('epoch')} when this lead's copy of the active lead's records was "
              f"taken ({p.get('as_of') or '?'}); now: '{cli} fleet lead list' on the active lead")
else:
    print(f"  probes:  this lead serves none and holds no copy of the active lead's records "
          f"to count from: '{cli} fleet lead list' on the active lead")
PY
}

# On a standby, or on the lead that took the role: copy here, one hour at a
# time, the history another lead holds (fleet/copyhistory.py). Safe to stop
# and to run again: it goes on from the hours it has.
fleet_lead_copy_history() {
    local status=0 args=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --from)
                [ $# -ge 2 ] || { echo "--from needs a lead (its name, its id, or the id's first 8 characters)" >&2; return 2; }
                args+=("--from=$2"); shift 2 ;;
            --status) status=1; args+=(--status); shift ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    if ! profile_on fleet-lead; then
        echo "This Pi runs no lead service. The history is copied to a standby ('$(cli_name) fleet lead join' makes this Pi one) or to the lead that took the role. Nothing changed." >&2
        return 1
    fi
    if [ "$status" = 0 ] && [ -z "$(compose ps -q --status running influxdb 2>/dev/null)" ]; then
        echo "InfluxDB is not running here, so there is nowhere to copy to: '$(cli_name) up'. Nothing changed." >&2
        return 1
    fi
    compose run --rm --no-deps -T fleet-lead python -m fleet.copyhistory "${args[@]}" </dev/null
}

# On a standby: stop being one, and delete its lead state. It deletes ONLY
# a lead state it positively reads as a standby that `fleet lead join`
# made (or a volume positively holding no lead state); anything it cannot
# read, or any other role, is refused: the volume of an active lead holds
# the fleet's CA and registry.
fleet_lead_leave() {
    local yes=0 self state role joined led vol agent_urls="" kept_urls
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    vol="$(fleet_lead_volume)"
    if ! profile_on fleet-lead && [ -z "$vol" ]; then
        echo "This Pi is not a lead: nothing to leave." >&2
        return 1
    fi
    self="$(fleet_lead_self)"
    read -r state role joined led <<< "$self"
    case "$state:$role:$joined:$led" in
        # Only a lead that `fleet lead join` made (joined_as standby) and is a
        # standby that never led, or that the active lead said it removed, is
        # deleted here.
        lead:standby:standby:-|lead:removed:standby:-|lead:removed:standby:led) ;;
        none:*) ;;
        lead:standby:standby:led|lead:retired:standby:led|lead:unlisted:standby:led)
            # Deleted only once this Pi itself has heard from the active lead
            # that it was removed (fleet.json ``removed``): a lead that led
            # keeps the key its probe certificates were issued under.
            echo "This Pi's lead role is $role now, but it led the fleet for a while: its lead state holds the signing key it issued probe certificates under, and its records from when it led. A lead that led keeps them (they are how its certificates are checked, adopted and revoked) until the active lead has removed it and this Pi has heard so. Nothing was deleted." >&2
            echo "To delete it all the same:" >&2
            echo "  1. On the active lead: '$(cli_name) fleet lead remove NAME' first (if it is not done yet)." >&2
            echo "  2. This Pi hears it at its next copy of the active lead's records: every 10 minutes while its lead service runs, so up to 10 minutes after the remove ('$(cli_name) restart fleet-lead' here asks at once). '$(cli_name) fleet status' here then says 'removed lead'." >&2
            echo "  3. Then '$(cli_name) fleet lead leave' here again: it deletes it." >&2
            echo "To stop it and keep everything instead: '$(cli_name) disable fleet-lead' (stopped, it never hears that it was removed)." >&2
            return 1 ;;
        lead:standby:*|lead:removed:*)
            echo "This Pi is a $role lead now, but it was not made by '$(cli_name) fleet lead join': it was the fleet's first lead, and its lead state holds the fleet's root certificate, its records of every probe and perhaps the root key. Leaving would delete them. Nothing was deleted. To stop it, '$(cli_name) disable fleet-lead' (it keeps everything); on the active lead, '$(cli_name) fleet lead remove NAME' takes it out of the fleet." >&2
            return 1 ;;
        lead:active:*|lead:retired:*)
            echo "This Pi leads its fleet (role $role): leaving would delete the fleet's certificate authority and its records of every probe. Nothing was deleted. To stop serving, '$(cli_name) disable fleet-lead' (it keeps everything)." >&2
            return 1 ;;
        *)
            echo "Cannot tell that this Pi is only a standby lead (its lead state reads: $self). Nothing was deleted. '$(cli_name) fleet lead list' and '$(cli_name) logs fleet-lead' say more." >&2
            return 1 ;;
    esac
    if [ "$state" = none ]; then
        echo "This Pi's lead volume holds no lead state; it is removed, and the lead service turned off."
    else
        echo "This turns this Pi's lead service off and deletes its lead state (volume ${vol:-fleet-lead-state}: its signing key and certificates, and its copy of the registry). Its own measurements, and its fleet agent if it is a probe, are not touched."
        if [ "$led" = led ]; then
            echo "This Pi led the fleet for a while: its SIGNING KEY, under which it issued probe certificates, and its RECORDS FROM WHEN IT LED are deleted too. The active lead removed it, so the fleet's lead list no longer names that key."
        fi
        echo "On the active lead, '$(cli_name) fleet lead remove NAME' takes it out of the fleet's lead list (before or after this)."
    fi
    if [ "$yes" -ne 1 ]; then fleet_confirm_typed "leave" "the word" || return 1; fi
    if profile_on fleet-lead; then
        cmd_services disable fleet-lead || { echo "The lead service did not stop; nothing deleted." >&2; return 1; }
    fi
    vol="$(fleet_lead_volume)"
    if [ -n "$vol" ] && ! docker volume rm "$vol" >/dev/null 2>&1; then
        echo "The volume $vol could not be removed (is a container still using it?): docker volume rm $vol" >&2
        return 1
    fi
    # FLEET_LEAD_URLS held this Pi's own lead addresses. As a probe it
    # holds the active lead's again: its agent's list. When that list
    # cannot be read, the setting is left as it is and the command says
    # what to set, never emptied on a guess.
    kept_urls="$(env_get FLEET_LEAD_URLS)"
    if profile_on fleet && [ -n "$(fleet_agent_volume)" ]; then
        agent_urls="$(compose run --rm --no-deps -T fleet-agent python -c \
            'import json; from fleet.layout import node_paths; p = node_paths().enrollment; print(",".join(json.loads(p.read_text())["lead_endpoints"]["urls"]) if p.exists() else "")' \
            </dev/null 2>/dev/null)" || agent_urls=""
        case "$agent_urls" in
            https://*) env_set FLEET_LEAD_URLS "$agent_urls" || true
                       config_apply FLEET_LEAD_URLS >/dev/null 2>&1 || true ;;
            *) echo "Note: this Pi's agent list could not be read, so FLEET_LEAD_URLS keeps $kept_urls. Set the active lead's addresses: $(cli_name) config set FLEET_LEAD_URLS https://ACTIVE:PORT" >&2 ;;
        esac
    elif ! profile_on fleet; then
        env_set FLEET_LEAD_URLS "" || true
    fi
    echo "This Pi is no longer a lead${agent_urls:+; as a probe it reports to $agent_urls}."
}

fleet_lead_catch_up() {
    local yes=0 about answer target own was_on=0 rc=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    about="$(fleet_admin catch-up)" || return 1
    IFS=$'\t' read -r own target < <(FLEET_ABOUT="$about" python3 -c '
import json, os
a = json.loads(os.environ["FLEET_ABOUT"])
print("%d\t%d" % (int(a["epoch"]), int(a["target"])))
' 2>/dev/null) || true
    [[ "$target" =~ ^[0-9]+$ ]] || { echo "The lead did not say which epoch; nothing changed." >&2; return 1; }
    echo "This lead publishes lead list epoch $own. Probes that hold a newer one, or another"
    echo "lead's list at this epoch:"
    FLEET_ABOUT="$about" python3 -c '
import json, os
for n in json.loads(os.environ["FLEET_ABOUT"])["nodes"]:
    print("  %s (%s): epoch %d" % (n["node_name"], n["node_id"][:8], int(n["lead_epoch"])))
'
    echo "It will publish epoch $target, one above the highest, and every probe takes it at"
    echo "its next report. Do this only on the fleet's lead: one restored from an older"
    echo "backup, one whose probes still hold the list of a lead it replaced, or after"
    echo "'fleet lead remove'. Never while another lead still serves: run on two serving"
    echo "leads in turn, it raises the epoch by hand without end (docs/fleet.md, \"Two leads"
    echo "serve\"). Its Fleet service restarts (probes keep their data queued)."
    if [ "$yes" -ne 1 ]; then
        if [ ! -t 0 ]; then
            echo "Not on a terminal: run it again with --yes." >&2
            return 1
        fi
        printf 'Type the new epoch (%s) to go ahead: ' "$target"
        IFS= read -r answer || answer=""
        if [ "$answer" != "$target" ]; then
            echo "Nothing changed." >&2
            return 1
        fi
    fi
    if [ -n "$(compose ps -q --status running fleet-lead 2>/dev/null)" ]; then
        was_on=1
        fleet_lead_stop || return 1
    fi
    fleet_admin catch-up --confirm "$target" > /dev/null || rc=1
    if [ "$was_on" = 1 ] && ! compose up -d --no-deps fleet-lead >/dev/null 2>&1; then
        echo "The lead's Fleet service did not start again: $(cli_name) up" >&2
        rc=1
    fi
    [ "$rc" -eq 0 ] || return 1
    echo "This lead now publishes lead list epoch $target."
}

# fleet label NODE [--name NAME] [--site SITE] [--reset]: the lead's own
# labels for a node, which win over what the node calls itself.
# fleet lead dismiss-differences [LEAD] [--yes]: on the active lead, drop
# what leads that stepped down to it had that it does not ('fleet status',
# DIFFERS), once a person compared it: all of it, or one lead's. Nothing of
# it was ever applied; this touches no registry entry and no measurement.
fleet_lead_dismiss_differences() {
    local ref="" yes=0 about args=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) [ -z "$ref" ] || { echo "one LEAD only" >&2; return 2; }
               ref="$1"; shift ;;
        esac
    done
    [ -z "$ref" ] || args=(--lead "$ref")
    about="$(fleet_admin dismiss-differences ${args[@]+"${args[@]}"})" || return 1
    local leads
    leads="$(FLEET_ABOUT="$about" python3 -c '
import json, os
print(" ".join(i[:8] for i in json.loads(os.environ["FLEET_ABOUT"]).get("leads") or []))
' 2>/dev/null)" || leads=""
    if [ -z "$leads" ]; then
        echo "Nothing to dismiss: no lead that stepped down had anything this lead lacks."
        return 0
    fi
    echo "What lead(s) $leads had that this lead does not ('$(cli_name) fleet status', DIFFERS)"
    echo "is dropped from the list. Nothing of it was applied, and nothing is applied now:"
    echo "no probe, revocation, name or measurement changes."
    if [ "$yes" -ne 1 ]; then
        fleet_confirm_typed dismiss "the word" || return 1
    fi
    fleet_admin dismiss-differences ${args[@]+"${args[@]}"} --apply >/dev/null || return 1
    echo "Dismissed."
}

fleet_label() {
    local node="" args=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --name|--site)
                [ $# -ge 2 ] || { echo "$1 needs a value" >&2; return 2; }
                args+=("$1" "$2"); shift 2 ;;
            --reset) args+=(--reset); shift ;;
            -h|--help) command_help fleet; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) [ -z "$node" ] || { echo "one NODE only" >&2; return 2; }
               node="$1"; shift ;;
        esac
    done
    if [ -z "$node" ] || [ ${#args[@]} -eq 0 ]; then
        echo "Usage: $(cli_name) fleet label NODE [--name NAME] [--site SITE] [--reset]" >&2
        return 2
    fi
    fleet_admin label "$node" "${args[@]}"
}

# fleet delete-data NODE [--yes]: delete a revoked or departed node's bucket
# (everything it sent) from the lead's store. Asks for the node's name
# first, unless --yes.
fleet_delete_data() {
    local node="" yes=0 about answer
    while [ $# -gt 0 ]; do
        case "$1" in
            --yes) yes=1; shift ;;
            -h|--help) command_help fleet; return 0 ;;
            -*) echo "unknown option $1" >&2; return 2 ;;
            *) [ -z "$node" ] || { echo "one NODE only" >&2; return 2; }
               node="$1"; shift ;;
        esac
    done
    [ -n "$node" ] || { echo "Usage: $(cli_name) fleet delete-data NODE [--yes]" >&2; return 2; }
    # What would go (nothing is deleted by this call).
    about="$(fleet_admin delete-data "$node")" || return 1
    local id name bucket
    IFS=$'\t' read -r id name bucket < <(FLEET_ABOUT="$about" python3 -c '
import json, os
a = json.loads(os.environ["FLEET_ABOUT"])
print("\t".join(str(a[k]).replace("\t", " ") for k in ("node_id", "node_name", "bucket_name")))
') || true
    fleet_valid_id "$id" || { echo "The lead did not say which node this is; nothing deleted." >&2; return 1; }
    echo "This deletes everything node $id ($name) sent to this lead: bucket $bucket."
    if [ "$(fleet_json_get "$about" frozen)" = True ]; then
        echo "This lead is retired: that bucket is the copy it kept when the lead role moved. The node's data on the current lead is not touched."
    fi
    # A probe with no store has no copy of its own (a lead that cannot say: no line).
    case "$(FLEET_ABOUT="$about" python3 -c 'import json, os; a = json.loads(os.environ["FLEET_ABOUT"]); print(a.get("keeps_history", "older"))' 2>/dev/null)" in
        False) echo "THE ONLY COPY: this node keeps no measurements of its own, so what it sent to this lead may exist nowhere else. It cannot be undone." ;;
        None) echo "This lead does not know whether the node keeps measurements of its own: if it does not (a probe with no store), this may be the only copy. It cannot be undone." ;;
        *) echo "The node's own measurements, on the node, are not touched. It cannot be undone." ;;
    esac
    if [ "$yes" -ne 1 ]; then
        if [ ! -t 0 ]; then
            echo "Not on a terminal: run it again with --yes to delete." >&2
            return 1
        fi
        printf 'Type the node name (%s) to delete its data: ' "$name"
        IFS= read -r answer || answer=""
        if [ "$answer" != "$name" ]; then
            echo "Not deleted." >&2
            return 1
        fi
    fi
    fleet_admin delete-data "$id" --confirm "$id" > /dev/null || return 1
    echo "Deleted bucket $bucket."
}

# fleet doc-images: the Fleet docs' four dashboard images (docs/img/fleet-*.png),
# retaken from invented data on a throwaway stack (fleet_doc_images.py). For
# whoever changes a Fleet dashboard, so only from a repository clone: a
# package has no docs to write into, and the tool reads the clone's
# dashboards and Dockerfiles. Never touches the installed stack: its own
# compose project, loopback ports, everything removed at the end.
fleet_doc_images() {
    local a keep=0 down=0 out="" args=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --keep) keep=1; args+=(--keep) ;;
            --down) down=1; args+=(--down) ;;
            --out|--chromium)
                [ $# -ge 2 ] && [ -n "$2" ] || { echo "$1 needs a value" >&2; return 2; }
                [ "$1" != --out ] || out="$2"
                args+=("$1" "$2"); shift ;;
            --out=?*) out="${1#--out=}"; args+=("$1") ;;
            --chromium=?*) args+=("$1") ;;
            -h|--help)
                usage | awk '/^  [^ ]/ { on = ($0 ~ /^  fleet doc-images/) } on'
                return 0 ;;
            *) echo "unknown option $1 (--keep, --down, --out DIR, --chromium PATH)" >&2; return 2 ;;
        esac
        shift
    done
    if [ "$keep" = 1 ] && [ "$down" = 1 ]; then
        echo "--keep and --down do not go together: --down removes what --keep left up" >&2
        return 2
    fi
    if [ ! -e "$SMOKING_PI_HOME/.git" ] || [ "${SMOKING_PI_PACKAGED:-0}" = 1 ]; then
        echo "fleet doc-images regenerates the repository's docs images, so it runs only from a clone of the repository, not from an installed package." >&2
        return 1
    fi
    # One tree: the tool's code comes from this command's clone (CLI_DIR),
    # and so must what it reads and writes (--root). With SMOKING_PI_HOME
    # at another clone, it would run this clone's code against that one's
    # dashboards and write that one's docs/img, without saying so.
    if [ "$(readlink -f "$CLI_DIR/..")" != "$(readlink -f "$SMOKING_PI_HOME")" ]; then
        echo "fleet doc-images runs on the clone it belongs to ($(readlink -f "$CLI_DIR/..")), not on SMOKING_PI_HOME=$SMOKING_PI_HOME: run that clone's cli/smoking-pi." >&2
        return 1
    fi
    # Checked before anything starts: a directory that cannot take the PNGs
    # would otherwise fail only after the images are pulled and the data
    # is seeded.
    if [ -n "$out" ] && { [ ! -d "$out" ] || [ ! -w "$out" ]; }; then
        echo "--out $out is not a directory this user can write into" >&2
        return 2
    fi
    for a in "$CLI_DIR/lib/fleet_doc_images.py" "$SMOKING_PI_HOME/shared/modules/fleet/fleet/directory.py"; do
        [ -f "$a" ] || { echo "$SMOKING_PI_HOME is not a complete clone: no $a" >&2; return 1; }
    done
    command -v python3 >/dev/null 2>&1 || { echo "fleet doc-images needs python3" >&2; return 1; }
    # exec: a kill (SIGTERM) reaches the tool itself, which tears its stack
    # down; nothing follows it here.
    PYTHONDONTWRITEBYTECODE=1 exec python3 "$CLI_DIR/lib/fleet_doc_images.py" --root "$SMOKING_PI_HOME" ${args[@]+"${args[@]}"}
}

# `fleet dead-letters`: the lines this node's lead refused as content,
# held apart in the spool (never deleted, never sent again by themselves):
# listed with why and since when, and put back in the sending order on
# request (`--requeue --all` or `--hour HOUR`, repeatable). A line the lead
# refuses again goes back among them, its count of refusals one higher.
# Through the running fleet agent (`python -m fleet.deadletters`), which
# holds the spool.
fleet_dead_letters() {
    local json=0 requeue=0 all=0 hours=() cli out rc=0
    cli="$(cli_name)"
    while [ $# -gt 0 ]; do
        case "$1" in
            --json) json=1; shift ;;
            --requeue) requeue=1; shift ;;
            --all) all=1; shift ;;
            --hour)
                # Any spelling of the hour (…T05, …T05:00Z, …T05:00:00Z): the
                # agent takes it whole, as the list shows it.
                [[ "${2:-}" =~ ^([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2})(:00(:00)?)?Z?$ ]] \
                    || { echo "--hour takes an hour in UTC, as the list shows it (2026-01-31T05:00:00Z)" >&2; return 2; }
                hours+=(--hour "${BASH_REMATCH[1]}:00:00Z"); shift 2 ;;
            -h|--help) command_help fleet; return 0 ;;
            *) echo "unknown option $1" >&2; return 2 ;;
        esac
    done
    if [ "$requeue" = 0 ] && { [ "$all" = 1 ] || [ "${#hours[@]}" -gt 0 ]; }; then
        echo "--all and --hour go with --requeue: $cli fleet dead-letters --requeue --all" >&2; return 2
    fi
    if [ "$requeue" = 1 ] && [ "$all" = 1 ] && [ "${#hours[@]}" -gt 0 ]; then
        echo "--requeue takes --all or --hour, not both." >&2; return 2
    fi
    if [ "$requeue" = 1 ] && [ "$all" = 0 ] && [ "${#hours[@]}" -eq 0 ]; then
        echo "--requeue needs what to put back: --all, or --hour HOUR (as the list shows it)." >&2; return 2
    fi
    if ! profile_on fleet || [ -z "$(compose ps -q --status running fleet-agent 2>/dev/null)" ]; then
        echo "The fleet agent is not running here, and it is what holds this node's spool. Start it ($cli up), then try again." >&2
        return 1
    fi
    if [ "$requeue" = 1 ]; then
        if [ "$all" = 1 ]; then
            out="$(compose exec -T fleet-agent python -m fleet.deadletters requeue --all 2>/dev/null)" || rc=$?
        else
            out="$(compose exec -T fleet-agent python -m fleet.deadletters requeue "${hours[@]}" 2>/dev/null)" || rc=$?
        fi
    else
        out="$(compose exec -T fleet-agent python -m fleet.deadletters list 2>/dev/null)" || rc=$?
    fi
    if [ "$json" = 1 ]; then
        printf '%s\n' "$out"
        return "$rc"
    fi
    FLEET_OUT="$out" FLEET_RC="$rc" FLEET_REQUEUE="$requeue" FLEET_CLI="$cli" python3 - <<'PY'
import json, os, sys

def size(n):
    if not isinstance(n, int):
        return "?"
    for unit, b in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if n >= b:
            return f"{n / b:.1f} {unit}"
    return f"{n} bytes"

def clean(v):
    return " ".join(str(v).split())[:120]

WHY = {400: "the lead could not read them (malformed, or a field of another type)",
       413: "too large for the lead to take",
       422: "the lead's store refused their content"}
cli = os.environ["FLEET_CLI"]
try:
    d = json.loads(os.environ.get("FLEET_OUT") or "")
except ValueError:
    d = None
rc = os.environ["FLEET_RC"]
if not isinstance(d, dict) or rc != "0":
    if not isinstance(d, dict):
        # No JSON at all: most likely an agent from before this command.
        print(f"The fleet agent did not answer (exit {rc}). If this host was not upgraded "
              f"since this command came, run '{cli} upgrade' first; otherwise "
              f"'{cli} logs fleet-agent' says why.", file=sys.stderr)
        sys.exit(1)
    err = clean(d.get("error")) if d.get("error") else "no answer"
    if rc == "2":
        print(f"The fleet agent refused that: {err}", file=sys.stderr)
        sys.exit(2)
    print(f"The spool could not be read ({err}). '{cli} fleet status' says where it stands.",
          file=sys.stderr)
    sys.exit(1)
if os.environ["FLEET_REQUEUE"] == "1":
    n = d.get("requeued_lines") or 0
    if not n:
        print("Nothing to put back: no dead letter matches.")
        sys.exit(0)
    hours = ", ".join(clean(h) for h in d.get("hours") or [])
    print(f"Put back in the sending order: {n} lines ({size(d.get('requeued_bytes'))})"
          + (f", hours {hours}" if hours else "") + ".")
    print("The fleet agent sends them with the rest. A line the lead refuses again is held "
          "apart again, its refusals counted; nothing is deleted.")
    print(f"'{cli} fleet dead-letters' shows what remains.")
    sys.exit(0)
groups = d.get("groups") if isinstance(d.get("groups"), list) else []
if not groups:
    print("No dead letters: the lead has taken every line this node sent.")
    sys.exit(0)
print(f"Held apart, never deleted: {d.get('lines') or 0} lines ({size(d.get('bytes'))}) "
      "the lead refused as content. The lead lacks them; nothing sends them again by itself.")
for g in groups:
    st = g.get("status")
    why = WHY.get(st, "the lead refused them")
    tries = g.get("tries") or 1
    print(f"  {clean(g.get('hour'))}  {g.get('lines') or 0} lines ({size(g.get('bytes'))})  "
          f"HTTP {clean(st)}: {why}; held since {clean(g.get('held_since'))}"
          + (f"; refused {tries} times" if tries > 1 else ""))
print(f"To send them again: {cli} fleet dead-letters --requeue --all (or --hour HOUR).")
print("Worth it once the cause is gone (a lead upgraded, a field type fixed): a line refused "
      "again is held apart again.")
PY
}

cmd_fleet() {
    # Not about this installation: one needs a clone, the other an SSH host.
    if [ "${1:-}" = doc-images ]; then shift; fleet_doc_images "$@"; return; fi
    if [ "${1:-}:${2:-}" = lead:install ]; then shift 2; fleet_lead_install "$@"; return; fi
    need_edition
    if ! edition_has_profile fleet; then
        echo "Fleet is part of the Pro edition; this is $SMOKING_PI_EDITION." >&2
        return 2
    fi
    local sub="${1:-}"; shift || true
    case "$sub" in
        status) fleet_status "$@" ;;
        join) fleet_join "$@" ;;
        leave) fleet_leave "$@" ;;
        init) fleet_init "$@" ;;
        token) fleet_token "$@" ;;
        nodes)
            case "${1:-}" in ""|--json) ;; *) echo "unknown option $1" >&2; return 2 ;; esac
            fleet_admin nodes "$@" ;;
        revoke)
            [ $# -eq 1 ] || { echo "Usage: $(cli_name) fleet revoke NODE (its id, 8+ characters of it, or its name)" >&2; return 2; }
            fleet_admin revoke "$1" ;;
        label) fleet_label "$@" ;;
        delete-data) fleet_delete_data "$@" ;;
        dead-letters) fleet_dead_letters "$@" ;;
        ca) fleet_ca "$@" ;;
        lead) fleet_lead "$@" ;;
        ""|-h|--help) command_help fleet ;;
        *) echo "unknown fleet command: $sub (one of: status, join, leave, init, token, nodes, label, revoke, delete-data, dead-letters, ca, lead, doc-images)" >&2; return 2 ;;
    esac
}
