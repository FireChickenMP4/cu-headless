# Changelog

## v0.2.3 (unreleased)

- **`shot --diff-against` cropped references**: when `--crop SPEC` is used, a reference PNG already cropped to that same origin/region is accepted and diff coordinates still map back to global display coordinates; size mismatches now include an actionable hint to use a full-display reference or a reference cropped to the same `--crop` region.
- **Docs**: noted that Wine/Unity windows may re-center once shortly after first mapping, so wait ~1s before running `movewin --fit` after the window appears.

## v0.2.2 (2026-12-22)

- **Scroll rounding**: `scroll` non-integer steps now round half-up (`max(1, int(abs(v) + 0.5))`) instead of truncating; `Session.scroll` accepts `int | float`.
- **Coordinate validation**: `click` / `move` / `drag` / `scroll --at` now fail fast (`die`) with the display bounds when a coordinate is outside `0..w-1` / `0..h-1`, matching `shot --crop` and `movewin` validation.
- **Unchanged diff semantics**: `shot --diff` / `--diff-against` on an unchanged frame prints `(no output written)`, leaves any existing `-o` file untouched, and does not create missing output parent directories.
- **`Session.launch` env parity**: added `env_file` and `inherit_env` arguments matching `launch --env-file` / `--inherit-env` precedence.
- **Bundled skill & `skill-path`**: the wheel installs `share/cu-headless/skills/computer-use/SKILL.md` (the sdist includes `skills/computer-use/SKILL.md`); `cu-headless skill-path` prints the installed skill directory for agent skill symlinks. Added a tag-triggered GitHub Actions workflow that builds wheel/sdist artifacts and automatically creates/uploads the GitHub Release assets using `GITHUB_TOKEN`.
- **Docs**: documented the single-process AT-SPI binding constraint (the default `gi.repository.Atspi` bus binds to the first session used in a process; use independent processes for concurrent multi-session accessibility work).
- **E2E test structure**: `tests/test_e2e.py` is now a `unittest` suite (keeps direct script entry and supports `-k` / class / method filters), with a `CI` Chromium hard assertion and a session `stop` xclip-cleanup regression check.

## v0.2.1 (2026-12-22)

- **Localized diff with `--crop`**: `shot --diff` and `shot --diff-against PATH` now support `--crop SPEC`, restricting pixel comparison to a static UI subregion (ignoring animated backgrounds) while mapping dirty-box coordinates and `--grid` labels back to global display coordinates.
- **`movewin <id> --fit` post-verification**: re-queries actual X11 geometry after `wmctrl` and emits a warning + `[still clipped]` notice when an app (such as fixed-size Wine/Proton windows) ignores the resize request.
- **`launch --audio host|null`**: opt-in audio routing for multi-instance Wine/Proton or audio-sensitive apps (`--audio host` forwards the host PulseAudio/PipeWire socket to avoid ALSA contention; `--audio null` sets `SDL_AUDIODRIVER=dummy` and `PULSE_SERVER=none`).
- **Docs**: added a concise Proton/Unity `--env-file` + `--audio host` example to `skills/computer-use/SKILL.md`.

## v0.2.0 (2026-12-22)

- **Decoupled screenshot diff baselines**: added `shot --no-baseline` (avoid overwriting `last-shot.png` when saving archival screenshots) and `shot --diff-against PATH` (compare the live display against an explicit reference PNG without mutating the rolling baseline).
- **Batch environment forwarding for `launch`**: added repeatable `--inherit-env PATTERN` (supports wildcards such as `STEAM_COMPAT_*` while never overriding protected session-isolation vars) and `--env-file PATH` (precedence: `--inherit-env` < `--env-file` < `--env`).
- **Window clipping visibility & fit**: `ls` / `ls --json` now computes `visible_rect` and `clipped` (annotated with `[clipped]` in text output when a window extends beyond the Xvfb display); added `movewin <id> --fit` (and `Session.fitwin`) to fit oversized windows into the session geometry.
- **Canvas / game visual wait primitives**: added `wait --pixel-change [--crop SPEC]` (and `Session.wait_pixel_change`) plus `wait --stable --crop SPEC` for non-AT-SPI apps (Unity/IMGUI/canvas).
- **Socket path length guard & version check**: `_dbus_socket_path()` automatically falls back to a private `0700` directory (`/tmp/cu-<uid>-*/d<N>.sock`) if `runtime_dir/dbus-<N>.sock` would exceed Linux `SUN_LEN`, and unit tests verify `pyproject.toml` matches `cu_pkg.__version__`.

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
