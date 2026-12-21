# Changelog

## v0.1.1 (2026-12-21)

- **Private D-Bus socket placement**: moved each session's `dbus-<N>.sock` into the session's `0700` `XDG_RUNTIME_DIR` (`cache/sessions/<name>/run/`) instead of the session cache directory.
- **Idempotent `Session.start()` defaults**: `Session.start(name)` no longer marks omitted `size` / `a11y_enabled` defaults as explicit flags, so re-attaching to an existing session with custom geometry works without raising a settings conflict.
- **Documentation wording**: tightened `README.md` env-allowlist phrasing from "never leaked" to "not inherited by default" to match the non-sandbox boundary.

## v0.1.0 (2026-12-21)

Initial public release of `cu-headless` (isolated headless X11 + AT-SPI computer-use CLI, Python Code Mode API, and Agent Skill).

- **Tmux-style concurrent sessions**: bare `cu-headless start` allocates a random session hash (`s-<6hex>`) with isolated state, cache, logs, `0700` `XDG_RUNTIME_DIR`, D-Bus socket, `0600` `xauth` cookie, ref cache, and diff baseline. Commands auto-attach when one session is active and fail loudly when two or more exist (`-s <id>` or `CU_SESSION` required).
- **Hardened isolation**: `iso_env()` uses an explicit host-env allowlist (`PATH`, `HOME`, `USER`, `LANG`/`LC_*`, XDG/font/theme vars) with `launch --env KEY=VAL` for explicit forwarding; `Xvfb` `xauth` is fail-closed unless `--allow-no-auth` is passed explicitly; `_display_in_use()` probes live Unix sockets and `alloc_lock()` serializes display allocation (`:100`-`:199`).
- **Session health & lifecycle**: `status` and `sessions` report all daemons (`running` or `degraded` with `dead=...`), `restart` preserves config under a single lock, and `stop --all --purge` cleans active sessions, cache-only remnants, and corrupt/orphan directories.
- **AT-SPI semantic tree & turn-saving primitives**: automatic `org.a11y.Status.IsEnabled=true` on the private bus, GTK4 global coordinate reconstruction (`CoordType.WINDOW` + X11 window origin, with `[rel-coords]` + `Atspi.Action` fallback), Qt5/6 `QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1`, Chromium/Electron noise filtering, `--text ... --nth N` disambiguation, `wait --ax <regex>`, `ax --diff`, and `DEFAULT_MAX_NODES = 2000` (`--max-nodes N`) truncation cap.
- **Structured X11 & reliable input**: window enumeration via `xprop` + `xdotool getwindowgeometry --shell`, `launch --wait` matching `proc.pid` and descendant PIDs, safe `launch --shell` quoting, automatic clipboard paste for CJK/multiline/long text, `shot --diff` dirty-region cropping, collision-avoided `--grid` global coordinates, and uniform Pillow Lanczos `--scale`.
- **Action batching & Python Code Mode**: `cu-headless batch` (line DSL and JSON array with partial output preservation on failure), `cu_pkg.Session` structured Python API, and `cu-headless run [SCRIPT|-]`.
- **Packaging, docs & CI**: `pyproject.toml` (`cu-headless` primary entry point + `cu` alias), English `skills/computer-use/SKILL.md`, reproducible `scripts/bench.py`, unit + multi-toolkit E2E tests (GTK3, GTK4, Qt6, Chromium), and GitHub Actions CI (Python `3.10`/`3.12` `ruff` + unit matrix and isolated E2E).
