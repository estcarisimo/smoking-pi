# What belongs in the command, and what belongs in the API

The `smoking-pi` command owns everything that has to work when the stack does
not. The API and the web admin own everything about what is measured.

The rule follows from one fact: the API is a container in the stack it would
manage. `config-manager` and `web-admin` start and stop with the rest of
Compose. A restart button in the web admin is available only while the stack
runs, which is when you least need it, and an installer inside the API would
have to run before it could install itself.

## Only the command

These need a shell, and most need the stack stopped.

| Command | Why it cannot live in the API |
| --- | --- |
| `install` | Nothing runs yet. It writes the env file the API reads |
| `upgrade` | It recreates the containers, the API's own included |
| `backup`, `restore` | They stop the stack for consistent tarballs; `restore` overwrites the env file |
| `purge` | It deletes the volume the API's database lives in |
| `up`, `down` | `down` would stop the process that serves the request |
| `config` | It writes the env file and recreates the services that read the key, the API included |
| `passwords` | It reads the env file. An HTTP endpoint would be a second way to leak the secrets |
| `doctor` | Its static checks must run with the stack down, which is when they are wanted |
| `paths`, `version` | They describe the installation, not the measurements |

`logs` and `status` belong here too: when something is wrong, the web admin
is often what is wrong. `smoking-pi openclaw` passes the same test. It edits
the env file, starts a service and talks to a gateway on the host, and an
API inside the stack can do none of that.

## Only the API and the web admin

Targets, categories, sources, probes and schedules are rows in PostgreSQL
that config-manager turns into SmokePing configuration.

There is no `smoking-pi add-target`, on purpose. It would be a second writer
to the database, without the API's validation (hostname checks, duplicate
detection, category rules) and without the regeneration step that follows.
The MCP server exposes `add_target`, `remove_target`, `toggle_target` and
`apply_config` through the API: one writer, several front ends. The commands
that touch what is measured, such as `smoking-pi taxonomy set` and
`smoking-pi dns adopt`, run config-manager's own code inside its container,
so config-manager stays the one writer.

## Both, on purpose

`restart` and `status`, and only those.

- `smoking-pi restart` and `status` go through Compose, so they work when the
  API is down.
- The API's `POST /restart` and the web admin's restart button restart
  SmokePing alone, right after a configuration change, from the screen where
  you made it.

They are two different operations that share a word, not duplicated code.

## Before adding a command

1. Does it need to work when the stack is down? Then it is a command.
2. Is it about the measurements rather than the installation? Then it is an
   API endpoint with a UI, and the command does not learn it.
3. Does something already own this state? If PostgreSQL does, the API owns
   it, and a command that writes it is a second writer.
4. If both surfaces need it, is it the same operation? `restart` was not.

This rules out target, category or probe management in the command;
install, upgrade, backup, restore or purge in the API; and a second copy of
the doctor as an endpoint. If a check is useful from a browser, the API
reads the doctor's `--json` output rather than reimplementing the check.

## Container identity: labels, never names

Both sides find containers by their Compose labels, never by name. "Is this
container ours?" is the `com.docker.compose.project` label alone. A name test
would claim an unrelated `prometheus` or `proxy`, since the default project
is `pro`. "Which container is this service?" is the project label and
`com.docker.compose.service`, because a host with two editions has two
containers that answer to `smokeping`, and `POST /restart` must not reach
the other one. Compose labels every container it starts, those with an
explicit `container_name` included. When no container matches, the answer
is that the container is absent.
