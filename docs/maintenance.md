# Maintenance: stuck containers, volumes, cleanup

The `smoking-pi` command runs the lifecycle: `up`, `down`, `restart`,
`status`, `logs`, `upgrade`, `backup`, `restore` and `purge`
([Packaging](packaging.md#the-command)). This page covers what to do when the
stack is in a state the command does not handle, and the Docker commands
behind it.

Compose labels every container, volume and network with the project. The
project name is `COMPOSE_PROJECT_NAME` in the env file, by default the
edition directory's name: `basic`, `standard` or `pro`. Never guess a name;
ask Docker.

## Where things are

```bash
smoking-pi paths            # home, edition, env file, config, output, images, data
smoking-pi status           # docker compose ps for the edition
docker volume ls --filter label=com.docker.compose.project=pro
docker network ls --filter label=com.docker.compose.project=pro
```

Basic and Standard give some resources fixed names, such as
`smokeping-basic-*` and `smokeping-standard-*`. Pro's are
`<project>-<service>-1` and `<project>_<volume>`.

## Stop and start

```bash
smoking-pi down             # stop and remove the containers; volumes stay
smoking-pi up               # start again with the recorded profiles
smoking-pi restart          # restart the running containers in place
```

`restart` does not recreate the containers, so it does not pick up a changed
compose file, image or env file. For those, run `down` and then `up`.

On Pro with InfluxDB, a whole-stack `restart` also checks that InfluxDB
accepts the token in the env file. If it does not, the command adopts the
token InfluxDB proves it accepts and recreates the services that read it. If
Grafana's InfluxDB panels are empty while data arrives, run
`sudo smoking-pi restart` first.

From a clone without the command, run `docker compose down` and
`docker compose up -d` in the edition directory. Pro with ClickHouse also
needs `-f docker-compose.yml -f docker-compose.clickhouse.yml`, and the
packaged layout adds `docker-compose.packaged.yml` last. The command builds
that list from the env file. By hand, a forgotten overlay starts the
InfluxDB stack instead.

## A container that will not stop

```bash
docker compose ps                         # the name, from the edition directory
docker kill <name> && docker rm -f <name> # last resort
smoking-pi up                             # recreate it
```

If `down` says "Network … has active endpoints", something outside Compose
is attached, such as a quick tunnel or a one-off `docker run`.
`smoking-pi tunnel stop` removes the quick tunnels. This names whatever else
is attached:

```bash
docker network inspect <project>_default --format '{{range .Containers}}{{.Name}} {{end}}'
```

Stop it, then run `down` again.

## Data: what is where, and what deletes it

- Measurements (RRD, InfluxDB or ClickHouse, PostgreSQL) live in Docker
  volumes. `down`, `apt remove`, `apt purge` and `git pull` never touch them.
- Secrets are the env file: `.env` beside the edition, or
  `/etc/smoking-pi/env` on a package install. The databases in the volumes
  were initialized with those secrets, so deleting the file without the
  volumes makes the data unreadable
  ([Uninstalling](upgrades.md#uninstalling)).
- Config (`config-manager/config`, or `/etc/smoking-pi/config`) is seeded on
  first start and edited by you. The output directory is regenerated.

```bash
smoking-pi backup                # first: database dump, every volume, env file and config
smoking-pi purge                 # the volumes, after you type the project name
smoking-pi purge --config        # also the env file, config and output: a clean slate
```

Without the command, `docker compose down -v` in the edition directory
removes the containers and this project's volumes. It skips volumes with a
fixed `name:` (Basic, Standard): `docker volume ls` shows what is left, and
`docker volume rm` removes it.

!!! danger "`docker system prune -a --volumes` is not a cleanup for this stack"
    It removes every unused image, network and volume on the host, not only
    this project's. Never run it on a machine that runs anything else.

## Disk

```bash
docker system df -v                              # images, containers, volumes with sizes
sudo du -sh /var/lib/docker/volumes/<volume>/_data
```

The RRD files grow to a fixed size per target and stop. PostgreSQL is small.
InfluxDB keeps everything. ClickHouse deletes rows older than a year
([ClickHouse backend](clickhouse.md)). On Pro, each container's log is
capped at `LOG_MAX_SIZE` × `LOG_MAX_FILE` (10 MB × 3 by default).
`smoking-pi upgrade` removes the images of other releases, and the doctor's
`disk-free` check warns before the disk fills.

## A query refused as too large

A Grafana panel that says `memory allocation limit reached`, or an assistant
that says InfluxDB refused the query, means InfluxDB is protecting the host.
Narrow the range, or ask about one target. The limits, and how to raise them
on a host with memory to spare, are in
[Upgrades](upgrades.md#influxdb-query-limits).

## Emergency recovery

1. `smoking-pi backup`, if the volumes are readable at all. It stops the
   stack for the tarballs; add `--online` if the stack must keep running.
2. `smoking-pi down`, then `smoking-pi up`. Most stuck states are a container
   that Docker's restart policy keeps looping;
   `docker compose logs <service> --tail 100` says why.
3. `smoking-pi upgrade` pulls (package) or rebuilds (clone) the images and
   recreates what changed. The doctor at the end says whether the deployed
   code is the code in the tree.
4. `smoking-pi restore <backup>` replaces the volumes' contents from the
   tarballs, after you type the project name.
