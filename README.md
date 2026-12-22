# cu-headless

Isolated headless X11 + AT-SPI desktop session for AI agents — zero focus stealing on Wayland or X11 hosts.

`cu-headless` launches named, isolated `Xvfb` (`xauth`) + `openbox` sessions paired with private D-Bus and AT-SPI accessibility buses. Multiple agents can run concurrently (`cu-headless -s agent1 ...`, `cu-headless -s agent2 ...`) without stepping on each other's display, clipboard, ref cache, or diff baseline — with no resident MCP server or Docker image.

## Demo

![cu-headless workflow demo](docs/demo.gif)

## Features

- **Tmux-style concurrent sessions**: bare `cu-headless start` creates a fresh random hash session (`s-<6hex>`) with its own state, cache, logs, D-Bus socket, `xauth` cookie, `0700` `XDG_RUNTIME_DIR`, ref cache, and diff baseline. Commands auto-attach when one session is active and fail loudly when two or more exist (`-s <id>` or `CU_SESSION=<id>` required).
- **Private X11 auth (fail-closed)**: launches `Xvfb` with a per-session `0600` `xauth` cookie instead of `-ac`. If `xauth` is missing or fails, startup aborts unless `--allow-no-auth` is passed explicitly.
- **Env allowlist hygiene**: `iso_env()` passes only safe base variables (`PATH`, `HOME`, `USER`, `LANG`/`LC_*`, `XDG_*`, font/theme vars) plus the private display/D-Bus/AT-SPI/`0700` `XDG_RUNTIME_DIR` vars — host API keys, tokens, and agent sockets are not inherited by default. Forward explicit variables via `launch --env KEY=VAL`, `--env-file PATH`, or `--inherit-env PATTERN` (e.g. `STEAM_COMPAT_*`), or the equivalent `Session.launch(..., env_file=..., inherit_env=[...])` API arguments.
- **AT-SPI semantic tree, `wait --ax`, and `ax --diff`**: flips `org.a11y.Status.IsEnabled=true` on the private bus for GTK4/GTK3, reconstructs GTK4 global screen coordinates via `CoordType.WINDOW` + X11 window origin, sets `QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1` for Qt5/6, filters container noise on Chromium/Electron, supports `--text ... --nth N`, polls semantic conditions with `wait --ax`, and emits compact deltas with `ax --diff`.
- **Python Code Mode**: `cu-headless run [SCRIPT|-]` and `from cu_pkg import Session` let capable agents execute branching/looping multi-step GUI workflows in a single turn and single process.
- **Bundled Agent Skill & `skill-path`**: the wheel installs `share/cu-headless/skills/computer-use/SKILL.md` (the sdist includes `skills/computer-use/SKILL.md`); `cu-headless skill-path` prints the installed skill directory so `~/.agents/skills/computer-use` can symlink to the version matching the installed CLI.
- **Pixel-diff cropping, visual waits & global coordinate grid**: `cu-headless shot --diff` returns `[unchanged]` when nothing moved (with `(no output written)` and without touching `-o`) or crops only the changed bounding box; `--no-baseline` and `--diff-against PATH` (full-display or same-`--crop` reference PNG) decouple archival shots from the rolling diff baseline; `wait --pixel-change` and `wait --stable --crop` support non-AT-SPI canvas/game UIs; `--grid` draws collision-avoided display-coordinate labels, and `--scale` uses Pillow Lanczos uniformly across every mode.
- **Structured X11 window enumeration**: queries `xprop` (`_NET_CLIENT_LIST`, `_NET_WM_PID`, `WM_CLASS`, `_NET_WM_NAME`) and `xdotool getwindowgeometry --shell` directly, annotating `clipped`/`visible_rect` when a window exceeds the Xvfb geometry (`movewin <id> --fit` fits it cleanly).
- **Action batching & reliable CJK input**: `cu-headless batch` executes line DSL or JSON arrays in one command with a strict allowlist; non-ASCII, multiline, and long text automatically paste via the isolated clipboard (avoiding `xclip -loops 1` drops). Coordinate inputs outside the session display fail fast with the valid bounds, and non-integer scroll steps round half-up (minimum 1 click).

## Dependencies

Install only the tier you need; run `cu-headless doctor` to inspect what is available.

| Tier | Arch Linux | Debian / Ubuntu | Unlocks |
| --- | --- | --- | --- |
| **Minimal** | `xorg-server-xvfb openbox xdotool wmctrl xclip imagemagick xorg-xprop xorg-xauth` | `xvfb openbox xdotool wmctrl xclip imagemagick x11-utils xauth` | Headless X11 with `xauth`, window ops, input, clipboard, basic screenshots |
| **Recommended** | `dbus at-spi2-core python-gobject python-pillow` | `dbus at-spi2-core libatk-adaptor gir1.2-atspi-2.0 python3-gi python3-pil` | Isolated AT-SPI (`ax`/`act`/`--ref`), `--grid`, `--diff`, `--stable` |
| **Optional** | `tesseract tesseract-data-eng tesseract-data-chi_sim` / `niri grim` / `bubblewrap` | `tesseract-ocr tesseract-ocr-chi-sim` / `grim` / `bubblewrap` | `ocr`, read-only `hostls`/`hostshot` (niri), external sandboxing (`bwrap`) |

## Install

### Option A: `pipx` (recommended)

Pass `--system-site-packages` so the venv reuses distro `python3-gi` / `Atspi`. Note that pipx's Python minor version must match the Python version owning your distro `python3-gi` (pass `--python /usr/bin/python3` if needed; with `uv`, use `uv venv --system-site-packages --python /usr/bin/python3` + `uv pip install`):

```bash
pipx install --system-site-packages --python /usr/bin/python3 git+https://github.com/FireChickenMP4/cu-headless.git
```

This installs **`cu-headless`** as the primary command plus **`cu`** as a short alias (use `cu-headless` if your environment already ships traditional Unix `uucp` `cu`).

Prebuilt wheels and sdists are built by the `Release Artifacts` GitHub Actions workflow; pushing a `v*` tag automatically creates/uploads the GitHub Release assets using the built-in `GITHUB_TOKEN` (workflow dispatch only uploads build artifacts). Install a release wheel into a `--system-site-packages` environment with `pipx install --system-site-packages --python /usr/bin/python3 <wheel-url-or-path>` or `uv pip install`.

Link the bundled Agent Skill to the installed CLI version:

```bash
ln -sfn "$(cu-headless skill-path)" ~/.agents/skills/computer-use
```

### Option B: Clone and symlink (zero install)

```bash
git clone https://github.com/FireChickenMP4/cu-headless.git ~/Projects/cu-headless
ln -sfn ~/Projects/cu-headless/cu-headless ~/.local/bin/cu-headless
# Optional short alias (skip if you use Unix uucp `cu`)
ln -sfn ~/Projects/cu-headless/cu-headless ~/.local/bin/cu
# Optional: link the Agent Skill (repo or installed bundle)
ln -sfn "$(cu-headless skill-path)" ~/.agents/skills/computer-use
```

Verify installation:

```bash
cu-headless --version
cu-headless doctor
```

## Quick Start

```bash
cu-headless start                               # allocates random session (s-<6hex>) + isolated AT-SPI + xauth
cu-headless -s worker1 start --size 1280x800    # named session (auto-assigned :100+)
cu-headless sessions                            # list active and degraded sessions
cu-headless -s worker1 launch --wait mousepad   # pass -s when >=2 sessions are active
cu-headless -s worker1 ax --interactive --diff  # semantic diff against previous AX cache
cu-headless -s worker1 wait --ax "File"         # poll AT-SPI tree until a node matches
cu-headless -s worker1 click --ref 1            # click by ref (GTK4 screen coords reconstructed)
cu-headless -s worker1 run - <<'PY'             # Python Code Mode (single turn & single process)
print(s.ls())
PY
cu-headless stop --all --purge                  # stop all sessions, clean orphan dirs, and remove logs/caches
```

## Measured Performance (Single-Machine Sample)

Single-machine reference sample measured on Arch Linux with `python3 scripts/bench.py --runs 3` (`mousepad`, `1280x800`, Python 3.14.10; not default `1600x1000`, and Chromium DOMs vary). Note `shot --diff` trades ~30 ms extra local CPU to cut pixels sent to a vision model by ~80%:

| Command | Median | Min-Max | Output |
| --- | --- | --- | --- |
| `cu-headless start --size 1280x800 (1x)` | 454 ms | 454 ms | `[ok] session=bench display=:100 1280x800 a11y=on auth=xauth` |
| `cu-headless ax --app mousepad --interactive` | 80 ms | 77-82 ms | 433 bytes / 10 lines |
| `cu-headless shot (full 1280x800)` | 86 ms | 82-88 ms | 1,024,000 px |
| `cu-headless shot --diff (no visual change)` | 116 ms | 116-119 ms | `[unchanged] display=1280x800 (no output written) (0 images sent)` |
| `cu-headless click --ref <File>` | 179 ms | 176-181 ms | menu opened |
| `cu-headless shot --diff --grid 100 (menu open)` | 128 ms | 128-132 ms | `426x465` px (**80.7% fewer pixels**) |

Run `python3 scripts/bench.py --runs 3` (or `--json`) on your own machine to reproduce.

## Toolkit Support

| Toolkit | Status | CI Covered | Notes |
| --- | --- | --- | --- |
| GTK3 (e.g. `mousepad`) | Tested | Yes | Full AT-SPI tree with real screen coordinates |
| GTK4 (e.g. `zenity`) | Tested | Yes | Reconstructs global screen coordinates from `CoordType.WINDOW` + X11 window origin (`xprop`/`xdotool`; falls back to `[rel-coords]` + `Atspi.Action` if unavailable) |
| Chromium / Electron | Tested | Yes | Launch with `--ozone-platform=x11 --disable-gpu --force-renderer-accessibility` (`--no-sandbox` on AppArmor-restricted CI) |
| Qt5 / Qt6 (`PyQt6` / `fcitx5-configtool`) | Tested | Yes | `QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1` injected automatically (`python3-pyqt6` in CI) |

## What Works / What Doesn't

- **Works well**: standard desktop apps running on X11/XWayland (`GTK3`, `GTK4`, `Qt5/6`, `Chromium`/`Electron` with `--ozone-platform=x11`), concurrent multi-agent sessions, CJK clipboard input, and unattended background automation without touching the host compositor.
- **Doesn't fit**:
  - **Not a security sandbox**: `cu-headless` provides display (`xauth`, fail-closed unless `--allow-no-auth`), input, D-Bus, AT-SPI, `XDG_RUNTIME_DIR` (private `0700` dir), session-cache, and env-allowlist isolation. Launched apps still run as your user and inherit access to `$HOME` and network; wrap untrusted binaries with `bwrap` or a container.
  - **Note on isolated `$HOME`**: `cu-headless` resolves `REAL_HOME` via `passwd` so agent shells with custom `$HOME` share the same session registry unless `CU_STATE_DIR`/`CU_CACHE_DIR` are set explicitly.
  - **No GPU acceleration**: Xvfb uses software rendering, so 3D apps, games, and video playback are slow or unsupported.
  - **Wayland-only apps**: apps without an X11 backend cannot run inside Xvfb.
  - **Host observation scope**: optional `hostls` / `hostshot` commands currently target `niri` + `grim`.
  - **In-process AT-SPI concurrency**: `gi.repository.Atspi` binds to the first session's private bus used by a Python process, so `Session`/`run` accesses one session's accessibility tree per process; use independent CLI or Python processes for concurrent multi-session AT-SPI work.

## Tests

```bash
python3 -m unittest discover -s tests -p "test_unit.py" -v   # fast pure-logic unit tests (no Xvfb)
python3 tests/test_e2e.py                                     # isolated :97 + multi-session E2E suite
python3 scripts/bench.py                                      # reproducible local benchmark
```

## License

MIT
