# Service taxonomy

Every target has a technical `category`: `top_sites`, `netflix_oca`,
`dns_resolvers`, `custom`, `http`, `tcp`, `dns_wizard` or `cpe`. It picks
the SmokePing section and the InfluxDB tag, and it says nothing about the
service. The taxonomy labels each target on two independent axes, and the
category does not change:

- **Service**: what the target is, from rules the project writes. The
  label has a `service` name (`Netflix`, `Google Public DNS`), one or more
  vocabulary `categories` (YouTube is `video` and `social`), and
  `label_source`, `label_confidence` and `label_rule`, which say where it
  came from.
- **Delivery**: who answers, looked up from the target's address: an
  `operator` and its [kind](#delivery).

`www.nytimes.com` is a news site (service) delivered by Fastly (delivery).

## The vocabulary

Sixteen categories and `unknown`. Each answers one network question.

| id | Label | The question |
| --- | --- | --- |
| `video` | Video streaming | Can the line hold a video stream without rebuffering? |
| `audio` | Audio streaming | Does music or podcast playback start and keep playing? |
| `gaming` | Gaming | Is latency low and steady enough for online play and game stores? |
| `realtime_comms` | Calls and conferencing | Are voice and video calls free of loss and jitter? |
| `messaging` | Messaging | Do messages and their notifications get through promptly? |
| `social` | Social media | Do feeds, images and short videos load quickly? |
| `web_search` | Web search | Does search answer fast, the first step of most browsing? |
| `web` | Websites | Does ordinary browsing work (news, reference, shopping, company sites)? |
| `ai_assistant` | AI assistant | Can an AI assistant (chat, code, voice) be reached and answer? |
| `cloud_saas` | Cloud and SaaS | Are cloud storage, office suites and work tools reachable? |
| `software_update` | Software updates | Can operating system, app and game updates download? |
| `cdn` | Content delivery network | How close and how steady is the nearest CDN edge? |
| `dns` | DNS | Do name lookups answer, and how fast? |
| `connectivity` | Connectivity | Is the local network and the way out to the Internet up? |
| `ads_analytics` | Ads and analytics | Are ad and analytics endpoints slowing pages down? |
| `academic` | Academic and research | Are universities and research networks reachable? |
| `unknown` | Unknown | No rule says what this service is yet. |

The vocabulary and the rules live in one file,
`shared/modules/config-manager/templates/taxonomy.yaml`, which ships in the
config-manager image. It is not copied into your config directory and is
not edited per install. To correct a label on your install, use an
[override](#overrides).

## Resolution

Each rule matches on exactly one thing. The most specific match wins:

1. **`name`**: the target's name, or its base name without the probe
   suffix (`Google_h2`, `Google_h3` and `Google_tcp443` all match a
   `Google` rule).
2. **`host_suffix`**: the longest suffix of the host, on label boundaries.
   `meet.google.com` beats `google.com`, and `notnetflix.com` does not
   match `netflix.com`. An IP address matches only itself.
3. **`category`**: the technical bucket, as a last resort. Every
   `netflix_oca` target is Netflix video, and every `dns_resolvers` target
   is DNS.

Label by host. The DNS wizard adopts the same hosts under its own names
(`W_amazon_com_h2` for `www.amazon.com`), and a host rule labels both
copies alike. A `name` rule is only for a host that says nothing, such as
a private address. A website's suffix rule catches every subdomain that no
longer rule claims: `aws.amazon.com` is Amazon `[web, cdn]`, while the
longer rule for `unagi-na.amazon.com` makes Amazon's telemetry
`ads_analytics`.

When nothing matches, the target is `unknown` and its service is its
title. Unknown is allowed. `sudo smoking-pi taxonomy unknown` lists those
targets, and the doctor's `targets-labeled` check warns about them. It
never fails on them.

Each rule records:

| Field | What it says |
| --- | --- |
| `service` | The service name. Absent means the target's title. |
| `categories` | One or more vocabulary ids. Never `unknown`. |
| `source` | The evidence used: `manual`, `adguard`, `ndpi` or `radar`. |
| `confidence` | `high`, `medium` or `low`. |
| `since` | The date the rule was written or last checked. |
| `note` | Optional: why, when it is not obvious. |

## Delivery

The delivery axis is looked up, not written. For each active target, the
InfluxDB exporter resolves the host, finds the address's origin AS in the
routing table the Pi downloads ([Where the networks come
from](path.md#where-the-networks-come-from)), and classifies that AS. The
AS lookup is local: no outside service is asked about an address. The
first source that knows the AS wins:

1. **`KNOWN`**, a short hand table in `shared/modules/common/asn.py`. It
   decides the kinds that matter for measurement on purpose. Netflix's AS
   is an `embedded_cache`. Amazon's AS is split by the CNAME chain:
   CloudFront is a `cdn`, the rest is `cloud_origin`.
2. **`common/data/asn_roles.csv`**, one kind for each of about 880 ASes,
   derived from [Linnaeus](https://github.com/NU-AquaLab/linnaeus)'s
   hand-labeled ASes (Piotto et al., arXiv 2603.13649; MIT, its license
   next to the file).
3. **The AS name.** A university's AS is `academic`. Any other AS is its
   own operator, of kind `other`.

| Kind | What it means for a measurement |
| --- | --- |
| `cdn` | A multi-tenant CDN edge. Its trouble shows on many sites at once. The CDN picks the edge by routing or by DNS, so the edge can change. |
| `content_network` | A content provider's own network (Google, Meta, Apple, Microsoft). |
| `embedded_cache` | A cache inside or next to your ISP, such as Netflix Open Connect. |
| `cloud_origin` | A cloud region, a hosting provider or the service's own servers. |
| `access` | A home, mobile or satellite ISP. |
| `transit` | A transit carrier's network. |
| `dns_infrastructure` | A root, TLD or authoritative DNS operator. |
| `academic` | A university or research network. |
| `local` | An address on your own network, such as the gateway. Not looked up. |
| `other` | An AS neither table classifies. Its operator is the AS name. |
| `unknown` | No IPv4 answer yet, or the lookup has not answered. Not an error. |

The doctor's `targets-labeled` check also names the active targets whose
kind is `unknown`, as a warning. A target whose host is an IPv6 address is
not counted, because the lookup is IPv4 only.

The kind says who delivers a target, not whether its address is anycast.
That comes from a measurement, the LACeS anycast census, which the exporter
writes beside the kind ([The anycast label](anycast.md)). A `cdn` target
can be anycast or pick its edge by DNS, and a target of another kind, such
as a public DNS resolver, can be anycast.

## Overrides

An override is your label for a target the rules get wrong, such as a home
server you added. It replaces the resolved label and reports
`label_source: manual`, `label_rule: override`. Overrides live in the
PostgreSQL `target_labels` table, so they need database mode, which is
how Pro runs.

An override follows its target when you rename it and goes away when you
delete it. Netflix OCA targets keep theirs across an OCA refresh, because
their names are stable.

In the web admin, the **Service label** section of a target's edit dialog
on the **Targets** page has **Save label** and **Reset to default**. The
target list shows **Service** and **Service categories** columns, which
you can filter on and export to CSV.

## The command

```bash
sudo smoking-pi taxonomy list
sudo smoking-pi taxonomy list --json
sudo smoking-pi taxonomy unknown
sudo smoking-pi taxonomy set home_nas "Home NAS" cloud_saas --note "the Synology"
sudo smoking-pi taxonomy reset home_nas
```

It works on Standard and Pro, which run config-manager. `list` and
`unknown` work in YAML and database mode. `set` and `reset` need the
database. `set TARGET SERVICE CATEGORY[,CATEGORY...]` takes the categories
as comma-separated vocabulary ids.

The config-manager API behind it:

| Endpoint | What it does |
| --- | --- |
| `GET /taxonomy` | The version and the vocabulary. |
| `GET /taxonomy/targets` | Every target with its label. |
| `GET /taxonomy/unknown` | The active targets that resolve to `unknown`. |
| `PUT /targets/<id>/labels` | Sets an override: `{"service": ..., "categories": [...], "note": ...}`. |
| `DELETE /targets/<id>/labels` | Goes back to the resolved label. |

`GET /targets` carries `service`, `categories`, `label_source`,
`label_confidence`, `label_rule` and `label_note` on every target.
`PUT /targets/<id>` does not write labels.

## In InfluxDB, Grafana and the assistants

The labels are never tags on `latency`, `dns_latency`, `http_latency`,
`tcp_latency` or `cpe_latency`. A new tag splits a series, so every
relabel would cut a target's history in two. The InfluxDB exporter
(`rrd2influx.py`, Pro) writes them to a measurement of their own:

| Measurement `target_labels` | |
| --- | --- |
| tag `target` | The target's name, the same tag the latency series carry |
| field `service` | The service name |
| field `categories` | The vocabulary ids, sorted and comma-joined (`social,video`) |
| field `label_source` | `manual`, `adguard`, `ndpi` or `radar`; empty for `unknown` |
| field `taxonomy_version` | The rules' `version` the label came from |
| field `operator` | Who runs the network the host answers from, or `unknown` |
| field `kind` | That network's [kind](#delivery), or `unknown` |
| field `asn` | Its origin AS number; 0 when unknown or local |
| field `anycast` | Whether the LACeS census lists the host's addresses: `high`, `comprehensive`, `mixed`, `absent`, `unknown` or `off` |
| fields `anycast_census`, `anycast_addresses`, `anycast_listed`, `anycast_ab`, `anycast_gcd`, `anycast_chaos`, `anycast_sites`, `anycast_partial` | The census date and what it measured on those addresses ([The label on a target](anycast.md#the-label-on-a-target)) |

The exporter reads config-manager's `GET /taxonomy/targets` every five
minutes and writes a point only when a target's label changes or a new
weekly census arrives. The last
point per target is its current label. The dashboards read it over all
time, so they rely on the bucket having no retention period.

ClickHouse mode has no `target_labels` yet ([ClickHouse](clickhouse.md)).

In Grafana, [Connectivity & Quality](connectivity-quality.md) and Side by
Side filter by a **Service category** variable,
[Target Detail](target-detail.md) shows the label in its **Service** and
**Delivered by** tiles, and [Targets by service](targets-by-service.md)
counts the targets per category and per delivery kind.

The MCP server's `list_targets` returns each target's `service` and
`categories` and takes a `service_category` filter. `get_latency_stats`
and `get_loss_events` carry the same two fields. No MCP tool reads the
delivery axis yet.

## Refreshing the rules

`shared/scripts/build-taxonomy.py` is a maintainer tool. It checks the
shipped rules against outside sources and proposes rules for unlabeled
targets. It writes a report and never edits `taxonomy.yaml`, because a
relabel renames a service on every dashboard and a reviewer decides.

```bash
smoking-pi taxonomy list --json > targets.json          # on an install
python3 shared/scripts/build-taxonomy.py --adguard --ndpi --targets targets.json --out report.md
python3 shared/scripts/build-taxonomy.py --adguard --ndpi --check   # before a release
```

Run it before a release, and after the DNS wizard adopts new services.
Each source is off unless its flag is given, and is fetched at run time
into `--cache-dir`, a temporary directory by default.

| Flag | Source | License |
| --- | --- | --- |
| `--adguard [FILE]` | AdGuard HostlistsRegistry `assets/services.json` | GPL-3.0 |
| `--ndpi [FILE]` | nDPI `src/lib/ndpi_content_match.c.inc` (`host_match`) | LGPL-3.0 |
| `--radar` | Cloudflare Radar domain categories; needs `CLOUDFLARE_API_TOKEN` | CC BY-NC 4.0 |

The report has three sections:

1. **Unlabeled targets** from `--targets`, each with a proposed rule at
   `confidence: low`.
2. **Disagreements**: a shipped rule whose own source no longer lists its
   hosts, or puts one in another category.
3. **Stale rules**: `since` older than `--max-age` days (180).

`--check` exits 1 when section 2 or 3 is not empty. Before a proposal
becomes a rule, check it, raise `confidence` to what the check supports,
and set `since` to the day of the check. To confirm a disagreeing rule,
move its `since`, or set its `source` to `manual`.

No outside source gives hostname-to-service categories under a license a
package can ship, so the vocabulary and the rules are the project's own.
The sources are evidence, recorded in each rule's `source`, and none of
their files is copied into the repository. ASdb has no license and
PeeringDB's terms forbid storing its data, so neither is used for the
delivery axis.

The delivery roles file has its own maintainer step. Download a Linnaeus
`labels/hierarchical.csv` and run
`python3 shared/scripts/build-asn-roles.py hierarchical.csv --release <release>`.
`--check` says whether the committed file is current.
