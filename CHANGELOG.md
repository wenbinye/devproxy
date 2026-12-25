# Changelog

User-visible changes to devproxy. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the version numbers follow
[Semantic Versioning](https://semver.org/).

> There was no formal release before 0.1.0; this file starts at 0.1.0.

中文版：[CHANGELOG.zh-CN.md](CHANGELOG.zh-CN.md)

## [Unreleased]

### Added

- **`devproxy up <name> --daemon -- CMD...`** starts the app under a detached
  supervisor and returns as soon as the route is registered and the port answers.
  The supervisor is devproxy's own code re-invoked in a fresh interpreter, so the
  foreground experience moves with it: the log pump that rotates the app's output
  (`devproxy logs <name>` keeps working, now pointing at the daemon's route log),
  the heartbeat that re-registers a lost route, and the signal forwarding that tears
  the app's process group down. The supervisor's own messages go to
  `<state_dir>/supervisors/<name>.log`; `down`, `prune` and a same-named `up` stop
  the supervisor first and let it take the app down with it. The route table gains
  `supervisor_pid`/`supervisor_process_start` (route tables written with the
  earlier key names still load). Project mode (`devproxy up` without a name)
  rejects `--daemon`; foreground `up` is unchanged.
- **`devproxy trust --orca`** patches the Orca desktop launcher so its embedded
  Electron browser trusts the devproxy CA. Electron verifies certificates against
  Chromium's built-in public root store and reads neither the system trust store nor the
  NSS DB, so even after `devproxy trust` local `*.test` sites showed certificate errors
  inside Orca's embedded browser. The new option adds `--use-system-trust-store` to the
  launcher's exec line (the manual workaround, automated), writes a fresh timestamped
  backup (`<name>.bak-YYYYMMDD-HHMMSS`) before every change and prints the revert
  command, and is idempotent; restart the Orca desktop to apply it.
  `devproxy setup` now prints the same hint when it detects the Orca desktop, and a
  missing launcher or a launcher whose script changed shape (the script is regenerated
  by every desktop release) each get their own readable message with the manual fix --
  neither is passed off as a silent success.

- **Optional HTTP health checks**: a route can declare `health_check = "/health"` (a path or a
  full http(s) URL) in `devproxy.toml`, and `devproxy up` gains a matching `--health-check`
  option for the foreground mode. Until now, "ready" meant "the port accepts a connection" --
  which also passes when the app started but its dependencies are broken, or when another
  process grabbed the port. With a health check, the route only becomes ready after the app
  actually answers with **2xx**; the check is retried until `ready_timeout` runs out, and a
  failing check fails the `up` (the child is killed, no route is registered) with the reason
  printed:

  ```
  devproxy: health check did not pass within the ready timeout: http://127.0.0.1:41001/api/v1/health (HTTP 503)
  ```

  Routes without a `health_check` behave exactly as before.

- **`devproxy prune`**: remove stale route records -- entries whose app process is dead and
  whose port no longer answers (the `⛔ unreachable` rows in `devproxy ls`). They pile up
  after reboots, `SIGKILL`ed workers, or deleted worktrees, and there was no way to act on
  them. Routes whose process is still alive are kept (an app starting up or stuck is not
  garbage), and expose routes are only counted in the output by default (their upstream is an
  external service that may just be paused); `--expose` removes the ones whose upstream
  stopped answering as well. Removal goes through the route-table transaction, so the domains
  disappear from the gateway in the same step; nothing is killed. Asks for confirmation
  interactively; `--yes` for scripts, exit code 4 when run non-interactively without it.

- **`devproxy ls` shows the PID** of the process devproxy started for each `up` route. A pid
  that no longer belongs to the app (the process exited, or the system reused the number) is
  shown as `12345 (dead)` instead of as if it were running -- same identity check
  (`proc_start`) the rest of the tool uses. `expose` routes have no managed process, so
  their cell is `-`.

- **`devproxy ls` names the process holding a wanted port.** The route table records what
  devproxy registered; the OS knows who is actually listening. When a port this project
  declares (or has registered) is held by a process outside this project's app tree, `ls`
  now prints the port, the route that wanted it, and the holder's pid and command line --
  plus which project registered the holder when it is another project's app:

  ```
  (no routes)

  Ports wanted by this project but held by another process (starting the route will fail):
  ┌───────┬───────────┬─────────┬────────────────────────┬───────────────────────┐
  │ PORT  │ WANTED BY │ PID     │ HOLDER                 │ OWNER                 │
  │ 18180 │ my-probe  │ 2725303 │ uvicorn wcode.main:app │ project: /other/devproxy.toml │
  └───────┴───────────┴─────────┴────────────────────────┴───────────────────────┘
  ```

  That is the answer to "who took my port?" -- a bare `port N is already in use` never
  gave it, and the route table alone cannot: a port held by a hand-started process is not
  in the table at all. The lookup is best effort and read-only (Linux reads `/proc`, macOS
  uses `lsof`); when the holder cannot be identified, nothing is reported rather than a
  wrong answer.

- **A "port is already in use" error names the holder**: `devproxy up --port 18180` now
  fails with `port 18180 is already in use (held by pid 4242: uvicorn wcode.main:app)`
  instead of a bare port number, so the reader does not have to go looking with `ss`.

- **`devproxy ls --all` (`-a`) lists every route on the machine.** Inside a project `ls`
  shows only the routes registered from that `devproxy.toml` (the same `source` rule `down`
  and `prune` apply) and summarizes the rest as `N other route(s) ... hidden`; `--all`
  lifts that filter and lists everything. Because the table then mixes projects, it gains
  a `PROJECT` column saying which `devproxy.toml` registered each route (`(manual)` for
  routes started with `devproxy up`) -- without it the list cannot be read, since two
  projects may well declare the same route name. The home directory is shortened to `~` to
  keep the column narrow. `ps` takes the same flag.

### Changed

- **`devproxy ls` no longer prints the `UPSTREAM` column**: it always reads
  `127.0.0.1:<port>`, i.e. the same number as the `PORT` column next to it. Dropping it
  makes room for the PID column without truncating the rest of the table.

- **Project-mode `devproxy ls` filters by registration source** (the same rule `down` and
  `prune` apply): only routes registered from this `devproxy.toml` are listed, so another
  project's same-name route no longer masquerades as this project's, and this project's
  manual `up` routes are not misattributed. Routes that do not belong to the project are
  summarized below the table (`N other route(s) ... hidden`) instead of vanishing silently;
  outside a project every route is still listed.

- **Project-mode `devproxy up` no longer borrows a route name registered by another
  project.** `up` matched existing routes by name alone, so a same-named route owned by a
  different `devproxy.toml` was reported as `skipped -- already up to date (port N)` --
  while `ls` / `down` (source-filtered) could neither show nor stop it. It is now reported
  as a conflict naming the owning project, with the fix in the hint (`devproxy down <name>`
  releases the name globally, or rename the route in this file). Routes registered by this
  project and manual `up` routes (no source) behave as before.

- **The redirected-environment guard now also covers `trust --orca` and real NSS writes,
  and the definition of "sandbox" gained a config dimension.** `trust --orca` used to patch
  the real `~/.local/bin/orca-ide-app` *before* the guard ran; it now runs after it, and is
  refused (exit 4) in a redirected environment unless `--allow-ephemeral-trust` is given.
  Non-privileged NSS repairs are equally covered: when the NSS DB sits outside the
  redirected tree, `trust` refuses even when no step needs sudo. `ephemeral_environment()`
  additionally treats an effective `config.storage_path` that differs from the machine
  default **and** resolves under the system temp directory as a sandbox; a persistent
  custom storage elsewhere is unaffected.

- **`routes.json` and the app logs are now mode 0600**: the route table records every
  app's full command argv, and the logs echo argv and environment -- both can carry
  tokens. Fresh files are created 0600; an existing looser file is tightened on the next
  write (tightening is safe).

- **The Caddy Admin API probe bypasses `http_proxy`**: it always talks to a local
  address, and an unreachable developer proxy used to turn every `up` / `sync` /
  `expose` into "Caddy is not running" (exit 3) with the real cause invisible. The
  selftest's admin wait uses the same direct connection.

### Fixed

- **`devproxy prune` (and `up --prune` / `sync --prune`) no longer delete records that
  came back during the confirmation window.** The stale classification ran before the
  question, and the removal matched by name -- a route re-upped while the confirmation
  was on screen was deleted anyway. The removal now re-validates every record inside the
  store transaction (`devproxy prune` re-runs the staleness checks; `prune_routes`
  compares the record against the confirmed snapshot) and reports what it skipped.

- **A malformed `health_check` URL is rejected at declaration time.** `http://127.0.0.1:abc/x`
  and `http://[::1` passed the prefix check and blew up inside `probe()` -- the foreground
  `up` with a traceback, a project-mode worker silently. `devproxy.toml` parsing and the
  CLI option now both refuse them with the usual usage/config error. The readiness wait
  also switched to the monotonic clock (a wall-clock jump no longer skews the timeout),
  and the probe reads at most 4 KiB of the response body instead of draining an
  unbounded download.

- **Empty `DEVPROXY_*_DIR` values count as unset everywhere.** `default_paths()` read
  `config_dir` / `data_dir` with `os.environ.get(var, default)`, so an empty value
  became `Path("")` -- the current working directory; `state_dir` and the ephemeral
  check already treated `""` as unset. All of them now agree.

- **A redirected-environment `setup` no longer runs the legacy migration before refusing.**
  The migration reads the **real** `~/.config/systemd/user/caddy.service` (the
  `DEVPROXY_*_DIR` variables do not redirect it), so in a sandbox tree with a hand-written
  legacy unit, `setup --yes` used to back up, rewrite, and restart the real unit and only
  then exit 4. The check now runs before the migration and names the real unit path;
  `--allow-ephemeral-trust` still opts in, and isolated runs without a legacy unit are
  unaffected. **`uninstall` gained the same guard**: it refuses (exit 4) when the plan
  would touch machine-wide targets that the redirection does not cover (service units,
  DNS drop-ins, system CA) and lists them; `--dry-run` still previews.

- **Project-mode `devproxy down` only stops routes registered from that `devproxy.toml`.**
  It matched routes by name alone, so stopping project B's `web` also removed project A's
  running `web` **and sent SIGTERM to its process group** -- contrary to the documented
  "other projects' routes are never touched". The route's `source` must now point at this
  project file (same rule `sync`'s prune uses); manual routes (`source` unset) stay alone.

- **`uninstall --purge` refuses dangerous `storage` / `caddy_bin` paths.** Both come from
  `config.toml`, which only checked that they were strings: a typo (`/`, `~`, `/home`, a
  relative path, a mount point) made the recursive delete wipe an unrelated tree. The
  filesystem root, the home directory, its parent, **every direct child of the home
  directory** (`~/Documents`, `~/Downloads`), relative paths, and too-shallow paths
  are now refused with a readable error and nothing is deleted; every deleted target is
  printed with its **resolved** absolute path in the apply output, and an `rmtree` that
  fails halfway is reported as `partially deleted <path>: <reason>` instead of a bare
  failure message.

- **`setup` / `trust` refuse to run machine-wide steps in a redirected environment.** The
  `DEVPROXY_CONFIG_DIR` / `DEVPROXY_STATE_DIR` / `DEVPROXY_DATA_DIR` env vars redirect the
  storage into a temporary tree (tests, one-off agent runs), and a fresh Caddy storage
  mints a **brand-new root CA** (random serial) -- but the machine-wide trust stores are
  *not* redirected, so installing the CA there left one garbage root per sandbox behind in
  `/usr/local/share/ca-certificates` (this actually happened: two agent sessions on one
  morning left two dead CA files in the system bundle). `setup` and `trust` now refuse
  those steps with a readable reason and exit 4; `--allow-ephemeral-trust` is the explicit
  escape hatch. A value that merely points at the default location does not trip the check.

## [0.1.1] - 2026-10-30

### Added

- `devproxy init` generates **two routes** for a repository that has a frontend next to
  the API, and wires them together: the frontend's command receives the API's dynamic
  port (`DEVPROXY_<API>_PORT`) in the variable its own config reads, plus its domain in
  `__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS` (Vite 6 answers 403 for unknown Host
  headers). The frontend is looked for in `frontend/` / `web/` / `client/` / `ui/` and
  becomes a `<api-name>-web` route.

- **Sibling route ports**: every app of a project receives the port of every other
  route of the same `devproxy.toml` as `DEVPROXY_<NAME>_PORT` (e.g. `api` →
  `DEVPROXY_API_PORT`). The ports of a project are now allocated **before** any app
  starts, so a frontend can point at its API without a hardcoded port:

  ```toml
  [[routes]]
  name = "api"
  command = ["sh", "-c", "uv run uvicorn app:app --port $PORT"]

  [[routes]]
  name = "web"
  command = ["sh", "-c", "cd frontend && BACKEND_PORT=$DEVPROXY_API_PORT npm run dev"]
  ```

- A command that references a route the file does not declare is **rejected** while the
  file is read (`route 'web' uses $DEVPROXY_API_PORT, but no route 'api' is declared in
  this file (devproxy only exports the ports of this project's routes)`).
- When a referenced sibling's port changed, the app holding the stale pointer is
  **restarted** with the new port (`↻ restarted web -- sibling port changed
  (DEVPROXY_API_PORT: 49435 -> 51717)`) instead of silently proxying to a dead port.
  Such an app is broken, not "different from the declaration", so `up` converges it
  instead of asking the user to run `down` + `up`. A *declaration* change (different
  command, pinned port) is still only reported: replacing a running app because its
  definition changed is the user's call.

### Fixed

- `devproxy init` no longer replaces a dev script that runs **several** commands
  (`concurrently 'vite …' 'node server.js'`) with a plain vite call -- the second
  process was dropped without a word. Such a script is now started as-is, with a note
  that the appended `--port` may not override a hardcoded port.
- Foreground `devproxy up` warns when the command uses a `DEVPROXY_<NAME>_PORT` variable
  that no registered route provides: the variable would expand to an empty string, and
  the app would point nowhere.

- `devproxy init` no longer writes a file that devproxy itself refuses to load: a
  project with no guessable command got `command = []`, and `devproxy up` rejected it
  with "command must be a non-empty array". The generated file now contains a
  placeholder command (`python3 -m http.server` on `$PORT`), so it is always loadable
  and startable.
- `devproxy init` calls vite directly when the project's dev script runs vite
  (`"dev": "vite --port 5174"`): appending `--port $PORT` to such a script does not
  reliably override the hardcoded port, while the CLI flag always does.

- `devproxy up` never hands the same port to two routes of one batch -- the OS may
  hand a port out again right after it was released, and the second app would fail
  to bind.
- `devproxy init --name <name>` no longer writes a file that points at the old
  (directory-derived) route names: devproxy rejected such a file as referring to a
  route that does not exist.
- `devproxy trust` now removes the root-only CA copy the predecessor `devp` script
  left in the trust store staging directory. It was installed with `cp`, so it
  carried the source file's 0600 -- every tool that walks the trust store
  directory (mise reads every `*.pem`) failed on it with "permission denied",
  while the fingerprint check kept saying "already trusted".
- The PyPI page renders correctly again: the README's images and documentation
  links are absolute URLs now (relative paths have no base on PyPI).

## [0.1.0] - 2026-10-27

### Added

- `devproxy logs <name> --edit` (short option `-e`): open the log file with `$EDITOR`.
  When neither `EDITOR` nor `VISUAL` is set it probes `vim` / `vi` / `nano` in turn.
- `devproxy logs --list` prints the **full path** of every log file (no more assembling
  it by hand).
- `devproxy ls` / `ps` sort by **app name** — the route table is a set, so the output is
  now stable and predictable.
- Shell completion: `devproxy --install-completion` (bash / zsh / fish / powershell), with
  value completion for `logs` / `down` (route names and service names).
- `devproxy uninstall`: stop services, remove units, delete the DNS route, optionally the
  CA too (`--remove-ca` / `--purge`); conservative by default, keeping your config and
  personal sites.
- `devproxy init`: generate a `devproxy.toml` in the project (works for PHP / Node /
  Makefile projects).

### Changed

- **The default language is now English**: CLI output, error messages, comments, and
  documentation are all English. Chinese documentation is still maintained as a full
  mirror under `docs/zh-CN/` (and `README.zh-CN.md`).
- The command surface now mirrors **docker compose**: project-level operations are
  `up` / `down` / `ps` / `logs`; the old `sync` / `stop` were folded into `up` / `down`.
- Bare `devproxy logs` inside a project follows **every app in the project** (with a
  coloured tag per line when there are several).

### Fixed

- **macOS**: `sync` no longer tears down and rebuilds apps that are still running --
  the liveness check read `/proc`, which macOS does not have, so every live app looked
  dead.
- **macOS**: grandchildren of a backgrounded app are cleaned up again. The group
  cleanup was skipped entirely there (no `WNOWAIT`, so the leader was reaped before
  the group was signaled), leaving stray processes behind.
- **Verified on a real Mac** (2026-10-26 / 10-27): the whole real-machine checklist for
  macOS was run against a macOS 26.1 machine, and every item now has a conclusion. Two
  behaviour notes came out of it: `security add-trusted-cert` cannot set the trust flag
  without a graphical session -- so `devproxy trust` has to be run in the Mac's own
  terminal -- and once it has been, the keychain is the **single** trust store: the
  bundled `curl` trusts the CA from it too (no need to touch `/etc/ssl/cert.pem`).
- Site blocks now carry `X-Forwarded-Port`, so an app's absolute URLs no longer include
  the dynamic port.
- Subprocess calls have a timeout: something like `certutil` stuck on a password prompt
  can no longer write to disk without bound (it once filled `/home` to 100%).
- Domain-suffix allowlist: prevents hijacking all machine-wide resolution onto an
  unexpected suffix (such as `.com`).
