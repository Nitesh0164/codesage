# Deployment

The steps in order. **Nothing of this was done yet**: there is no server, no domain and no
certificate. What was tried on a development machine, and what was not, is at the end.

Each step says who does it, what it costs and how to check it. "Owner" is the person who
owns the accounts. Nobody else makes accounts, enters keys or opens something.

After step 8 CodeSage runs, and **sign-in is closed**, the sandbox is off and no call to
OpenAI is possible. Opening each of these is a step of its own (9, 10, 11).

Commands for the server are for its shell (Linux), not for PowerShell.

## 1. The machine

Who: owner. Cost: free (Oracle Always Free, Ampere A1, ARM64). Check in the console that the
shape is marked "Always Free-eligible" before it is made.

- Ubuntu LTS for ARM64. **Never the machine on which another project runs.**
- Ports that are open to the internet: 80 and 443 (TCP). 22 only for your own address.
  Both in the security list of Oracle and in the firewall of the machine.
- Docker Engine **28 or newer** with the Compose plugin, from Docker's own package source
  (the network of the sandbox needs it). gVisor (`runsc`) from its own source, registered
  with `sudo runsc install`, then `sudo systemctl restart docker`.
- Switch off version 1 of the metadata service: in Oracle's console, on the page of the
  instance, "Instance metadata service", allow **version 2 only**. Version 1 tells everybody
  on the machine who asks. Version 2 wants a header. The firewall of step 6 keeps
  containers away from both.

Check:

- `sudo docker version --format '{{.Server.Version}}'` is 28 or more, and `uname -m`
  prints `aarch64`.
- `sudo docker run --rm --runtime=runsc hello-world` prints its greeting.
- `curl -s -o /dev/null -w '%{http_code}\n' http://169.254.169.254/opc/v1/instance/` does
  not print 200. With `/opc/v2/instance/` and `-H 'Authorization: Bearer Oracle'` it does.

## 2. The name

Who: owner. Cost: a domain you have, or a free subdomain. Do not buy one for this without
deciding so.

- One `A` record to the address of the machine. **No `AAAA` record**: over IPv6 Docker
  would show Caddy its own address instead of the one of the caller, and then all callers
  share one rate limit.

Check: `nslookup <domain>` shows this one address.

## 3. The files

Who: owner. Cost: free.

```sh
sudo git clone https://github.com/<owner>/<repository>.git /opt/codesage
sudo groupadd --gid 10001 codesage-key
sudo install -d -m 0750 -o root -g codesage-key /etc/codesage
```

The number matters: the user in the containers has the group 10001 and reads the key with
it.

## 4. The GitHub App for production

Who: owner. Cost: free. An App of its own, not the one for development. Permissions are
those of the README ("GitHub App (development)").

- Callback: `https://<domain>/auth/github/callback`
- Webhook: `https://<domain>/webhooks/github`, with a new secret
- Events: pull request, installation, **repository** (it says when a repository becomes
  public, which ends its approval for the sandbox)

Copy the private key to the server and give it to root and that group only:

```sh
sudo install -m 0440 -o root -g codesage-key <downloaded file> /etc/codesage/github-app.pem
```

Then delete the downloaded file, on both machines.

## 5. The settings

Who: owner. Cost: free. The file is closed before anything secret is in it:

```sh
cd /opt/codesage
sudo install -m 0600 .env.example .env
sudo nano .env
```

New values for everything that is secret; nothing is copied from development.

| Name | Value |
| --- | --- |
| `APP_ENV` | `production`. Compose and the sandbox worker set it themselves; this is for what is started by hand |
| `APP_BASE_URL` | `https://<domain>`, no port, no path. Caddy gets its certificate for it |
| `POSTGRES_PASSWORD`, `REDIS_PASSWORD` | 32 characters or more each, as in the README |
| `CODESAGE_RESTART_POLICY` | `unless-stopped` |
| `GITHUB_APP_...`, `GITHUB_WEBHOOK_SECRET` | from step 4 |
| `GITHUB_APP_PRIVATE_KEY_PATH` | `/etc/codesage/github-app.pem` |
| `TOKEN_ENCRYPTION_KEYS` | a new one. Keep a copy somewhere else: without it the stored GitHub tokens are lost |
| `ADMIN_GITHUB_IDS` | your own GitHub id |
| `OPENAI_LIVE`, `REVIEW_GENERATE_TESTS`, `PUBLIC_SIGN_IN_ENABLED` | leave them `false` |
| `OPENAI_API_KEY` | leave it empty until step 10 |

Hosts, ports and `TRUSTED_PROXY_IP` are set by `docker-compose.yml` for the
containers.

Check: `sudo docker compose --profile prod config --quiet` prints nothing. Never leave out
`--quiet`: it would print the secrets.

## 6. Start

Who: owner. Cost: free. First the firewall: no container may ask for the metadata of the
machine, and nothing from the sandbox may pass the proxy.

```sh
cd /opt/codesage
sudo install -m 0644 infra/codesage-firewall.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now codesage-firewall
sudo docker compose --profile prod up --detach --build --wait
```

`migrate` brings the database up to date and ends. Only then the others start. If a
setting is missing, the container that needs it says which one and ends:
`sudo docker compose logs <service>`.

Check: `sudo docker compose --profile prod ps --all` shows `migrate` as `Exited (0)` and
all others running. `sudo sh infra/sandbox-firewall.sh --check` says that all rules are
there, in the right order. And no container gets to the metadata, while names still work:

```sh
sudo docker exec codesage_worker python -c "import socket; socket.create_connection(('169.254.169.254', 80), 5)"
sudo docker exec codesage_worker python -c "import socket; print(socket.gethostbyname('api.github.com'))"
```

The first one has to end with an error (timed out), the second prints an address.

## 7. Look at it from outside

Who: owner. Cost: free. From your own computer, not from the server.

- `curl -I http://<domain>/` answers 308 to https.
- `curl -I https://<domain>/` has `Strict-Transport-Security`, `Content-Security-Policy`,
  `X-Frame-Options: DENY`, `X-Content-Type-Options` and `Referrer-Policy`.
- `curl https://<domain>/api/v1/health` says `ok`.
- `curl -i https://<domain>/auth/github/login` answers 404: sign-in is closed.
- Ports 8100, 55432 and 56379 do not answer.
- In the settings of the GitHub App, "Recent Deliveries": the ping was answered with 2xx.

Each caller has a limit of its own, and nobody can write another address. Send more than
3000 requests within one minute:

```sh
seq 3200 | xargs -P 40 -I{} curl -s -o /dev/null -w '%{http_code}\n' -X POST https://<domain>/webhooks/github | sort | uniq -c
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'X-Forwarded-For: 203.0.113.9' https://<domain>/webhooks/github
```

Check: 401 first and 429 at the end; the second command, with a forged `X-Forwarded-For`,
still gets 429; and another computer on another connection gets 401 in the same minute. If
that one gets 429 too, all callers are counted as one: **do not go on to step 9.**

## 8. Backups

Who: owner. Cost: free (a file on the same machine). The copies are encrypted, and for that
there is a passphrase. **Keep it somewhere else as well.** Without it no copy can be read.

```sh
sudo sh -c 'umask 077; head -c 32 /dev/urandom | base64 > /etc/codesage/backup.key'
sudo sh -c 'echo BACKUP_KEY_FILE=/etc/codesage/backup.key > /etc/codesage/backup.env'
sudo install -m 0644 infra/codesage-backup.service infra/codesage-backup.timer /etc/systemd/system/
sudo install -d -m 0700 /var/backups/codesage
sudo systemctl daemon-reload
sudo systemctl enable --now codesage-backup.timer
sudo systemctl start codesage-backup.service
```

Without the passphrase the script stops. A copy that is not encrypted is made only with
`BACKUP_PLAIN=yes`.

Check: `sudo ls -l /var/backups/codesage` shows a file that ends with `.dump.gpg`. Then restore it **into a second
database**, never over the real one:

```sh
sudo docker exec codesage_postgres createdb -U codesage restore_check
sudo gpg --batch --pinentry-mode loopback --passphrase-file /etc/codesage/backup.key --decrypt /var/backups/codesage/<file> | sudo docker exec -i codesage_postgres pg_restore -U codesage -d restore_check --exit-on-error --single-transaction
sudo docker exec codesage_postgres psql -U codesage -d restore_check -c "select version_num from alembic_version"
sudo docker exec codesage_postgres dropdb -U codesage restore_check
```

The script sends nothing anywhere. If the disk is lost, so are the copies: take one away
from time to time. **Using a backup for real is more than this:** see "Restoring a backup"
in `docs/runbook.md`.

## 9. Open the sign-in

Who: **owner only**, as a decision of its own. Cost: free. Only when every check of step 7
was right, the rate limits above all.

The cookies cannot be seen before sign-in is open. That they are `Secure`, `HttpOnly` and
`__Host-` under https is covered by the tests, and is looked at once more right after.

1. Close CodeSage for everybody but the administrators (`ADMIN_GITHUB_IDS`), **before**
   sign-in opens. It has to print `UPDATE 1`:

   ```sh
   sudo docker exec codesage_postgres psql -U codesage -d codesage -c "UPDATE app_settings SET signups_enabled = false"
   ```

2. In `.env`: `PUBLIC_SIGN_IN_ENABLED=true`.
3. `sudo docker compose --profile prod up --detach`. The API refuses to start if the proxy
   is not named or the address is not https.
4. Sign in yourself. In the browser's tools, under cookies, each cookie of this site is
   marked `Secure` and `HttpOnly`. If one of them is not: set `PUBLIC_SIGN_IN_ENABLED` back
   to `false`, repeat point 3, and stop here.
5. With a second GitHub account that is no administrator: the sign-in is refused.
6. Only now, and only if others are meant to use it: open it for new people on the admin
   page.

## 10. Reviews with OpenAI

Who: **owner only**. Cost: **this is the one step that costs money**, up to the budgets in
`.env`. OpenAI can bill more than the prepaid credit.

1. In the OpenAI dashboard: a project of its own, auto-recharge **off**, a budget alert.
2. Enter the price as read on OpenAI's page:
   `sudo docker compose --profile prod exec api python -m app.cli.model_prices --help`.
   Without a price no call is made.
3. Put the key into `.env`, set `OPENAI_LIVE=true`, start again as in step 9. Only the
   review worker (and the sandbox worker, if there is one) gets the key. With
   `OPENAI_LIVE=true` and no key they do not start, and say so in their log. The sandbox
   worker reads `.env` only when it starts, so if there is one:
   `sudo systemctl restart codesage-sandbox-worker`.
4. Switch AI on in the admin pages. That is also how it is switched off at once.

Check: one review of a repository of your own, then its cost on its page and in the OpenAI
dashboard.

## 11. The sandbox

Who: **owner only**. Cost: free. It can stay off; everything else works without it.

It runs on the machine and not in a container, because it starts containers. Its user is
in the group `docker`, and **that is as much as root**.

```sh
cd /opt/codesage
sudo docker build --tag codesage_sandbox:local sandbox-image
sudo docker create --name codesage_uv ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8
sudo docker cp codesage_uv:/uv /usr/local/bin/uv
sudo docker container rm codesage_uv
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin codesage-sandbox
cd backend
sudo env UV_PYTHON_INSTALL_DIR=/opt/codesage-python uv sync --frozen --no-dev
```

(`uv` installs Python and the packages. It is one file, and it is taken out of the image
that `backend/Dockerfile` uses as well, with the same digest. The
folder for Python is named because the one in `/root` cannot be read by that user.)

First the proof that it holds, with gVisor. This needs the development packages, so do it
in a second copy of the repository:

```sh
CODESAGE_SANDBOX_TESTS=1 CODESAGE_SANDBOX_RUNTIME=runsc uv run pytest tests/test_sandbox_docker.py
```

These tests make a network of their own. So look at the **real** one too, from inside:

```sh
cd /opt/codesage
sudo docker run --rm --interactive --runtime=runsc --network codesage_sandbox_egress --user 10001:10001 --read-only --cap-drop ALL --security-opt no-new-privileges codesage_sandbox:local python -I - < infra/check-egress.py; echo "ends with $?"
```

It also looks up a foreign name, which has to fail. **If one of the tests fails or is skipped, or if this does not end with 0, stop here.** Then:

```sh
sudo install -m 0644 infra/codesage-sandbox-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now codesage-sandbox-worker
```

Check: `sudo sh infra/sandbox-firewall.sh --check` says that all rules are there, also
after a restart of the machine; `systemctl status codesage-sandbox-worker` is active; and
`sudo journalctl -u codesage-sandbox-worker | grep sandbox_worker_started` names the
runtime `runsc`.

Only then switch the sandbox on in the admin pages, and approve **one** private demo
repository there. That the log says `runsc` is not enough: look at a real container of the
service. That needs a generated test, so step 10 and `REVIEW_GENERATE_TESTS=true` in
`.env`. Start this, then open a pull request in the demo repository. It prints one line for
the first container (then end it with Ctrl+C):

```sh
sudo docker events --filter event=start --filter label=codesage.sandbox=true --format '{{.Actor.ID}}' | head -n 1 | xargs -I{} sudo docker inspect --format '{{.Name}} {{.HostConfig.Runtime}} {{.HostConfig.NetworkMode}}' {}
```

It has to say `runsc`. If it says anything else, **switch the sandbox off on the admin page
at once** and stop the service. (If it says "No such object", the container was already
gone: try once more.)

## A new version

Who: owner. Cost: free. The sandbox worker stops first and starts last: it must never run
old code with a new database. Leave out the lines marked with `# sandbox` if it is not used.

First stop everything that writes, and make a backup:

```sh
cd /opt/codesage
sudo systemctl stop codesage-sandbox-worker                            # sandbox
sudo docker compose --profile prod stop api worker review-worker
sudo systemctl start codesage-backup.service
sudo ls -l /var/backups/codesage
```

**Go on only if `ls` shows a backup of this moment.** If not: `sudo docker compose --profile
prod start api worker review-worker`, and find out why.

```sh
sudo git pull --ff-only
sudo docker compose --profile prod up --detach --build --wait
sudo docker build --tag codesage_sandbox:local sandbox-image           # sandbox
(cd backend && sudo env UV_PYTHON_INSTALL_DIR=/opt/codesage-python uv sync --frozen --no-dev)   # sandbox
sudo install -m 0644 infra/codesage-firewall.service infra/codesage-backup.service infra/codesage-backup.timer /etc/systemd/system/
sudo install -m 0644 infra/codesage-sandbox-worker.service /etc/systemd/system/   # sandbox
sudo systemctl daemon-reload
sudo systemctl restart codesage-firewall codesage-backup.timer
sudo systemctl start codesage-sandbox-worker                           # sandbox
```

`up --build` also builds the image of the egress proxy, which is the second one of the
sandbox. In between GitHub gets an error for its events. It does not send them again by
itself: "Recent Deliveries" in the settings of the GitHub App can.

**The way back:** a migration is not taken back by going to an older version. It takes the
backup, with the API and all workers stopped first, and it closes everything that people
had opened: "Restoring a backup" in `docs/runbook.md`.

Never `docker compose down -v` (deletes the database), never `docker system prune`.

## What was tried, and what was not

Tried on a development machine (Docker Desktop, amd64), with throwaway values:

- both images, and the whole stack but the egress proxy together: read-only, without
  capabilities; the migrations first, then the others. The egress proxy on its own, with
  the same limits: it lets pypi.org through and refuses another name;
- Caddy in front of the real API: headers, limits for bodies, 308 to https, 404 for the
  sign-in, one limit per caller also with forged headers, and no address in the log when
  the API is down;
- the built pages in a browser (Edge) under the strict policy, with a stand-in API. Each
  dialog causes one message in the console: a library wants to add a style element, which
  is blocked on purpose. What it was for is in `index.css`;
- refusals: a wrong address for Caddy, missing secrets, a missing key file;
- a backup and a restore into a second database;
- `infra/check-egress.py` in the real network of the sandbox, with Docker's normal runtime: it
  ends with 0;
- `infra/after-restore.sql` against a real PostgreSQL with all triggers, twice in a row;
- the order of the firewall rules and the failures of the backup with stand-ins for
  `iptables` and `docker` (`backend/tests/test_machine_scripts.py`);
- the systemd units with `systemd-analyze verify`, in an earlier version and without
  `codesage-firewall.service`. None was started.

**Not tried:** ARM64 beyond CI (which builds both images there and looks if they start), a real
certificate and a real domain, callers from the internet and the address Caddy sees for
them, GitHub's webhooks and sign-in at a public address, the rights of the key file on
Linux, the systemd units at work, the firewall rules with the real `iptables`, the metadata
service of Oracle, gVisor, a new version over an
old one, and a restart of the machine.
