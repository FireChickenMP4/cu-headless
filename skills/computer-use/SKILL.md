---
name: computer-use
description: "Read and drive Linux desktop GUIs in an isolated headless X11 session without disturbing the user's Wayland session. Use for desktop app automation, multi-session isolation, AT-SPI accessibility tree indexing, semantic ref clicking, screenshot diffing and coordinate grids, typing, dragging, isolated clipboard, batch actions, or optional read-only host inspection via `cu-headless` (alias `cu`)."
---

# computer-use

Prefer the least intrusive interface for the task. If `cu-headless` is not on `PATH` (for example in an isolated `$HOME` or non-login shell), invoke `~/.local/bin/cu-headless` from your real home directory (`cu-headless` resolves `REAL_HOME` via `passwd` so session state stays shared).

1. **CLI / TUI**: Prefer command-line tools for files, git, services, and HTTP tasks.
2. **Browser / Electron**: Prefer headless browser automation (DOM/AX tree) over desktop vision guessing.
3. **Isolated headless desktop (`cu-headless`)**: Launches `Xvfb` (with private `0600` `xauth` cookie) + `openbox` + isolated D-Bus/AT-SPI buses per session. Bare `cu-headless start` allocates a fresh random session hash (`s-<6hex>`). Commands auto-attach when exactly one session is active, and fail loudly when two or more are active — pass `-s <id>` before the subcommand or set `CU_SESSION=<id>`. Note: `cu` is a short alias when it does not conflict with Unix `uucp` `cu`.
4. **Read-only host observation (optional)**: Requires `niri` + `grim`. Use `cu-headless hostls` first, then `cu-headless hostshot --crop` only when you actually need to inspect the host desktop.

## Recommended Workflow (Semantic -> Visual Fallback -> Batching)

1. **Check and start**: Run `cu-headless doctor`, then `cu-headless start` (or `cu-headless -s agent1 start`, which auto-assigns a free display in `:100`-`:199`).
2. **Prefer semantic targeting**: Once a window appears, run `cu-headless ax --interactive` (or `--window <regex>`) to obtain short `[ref=N]` handles, then act with `cu-headless click --ref N`, `cu-headless click --text "Save" --nth 1`, `cu-headless act N click`, or `cu-headless focus --ref N`.
   - GTK3 / Qt / Chromium expose real global screen coordinates directly.
   - GTK4 on X11 reconstructs global screen coordinates from `Atspi.CoordType.WINDOW` + X11 client window origin (supporting `click`, `move`, right-click, and `--double`), falling back to `[rel-coords]` + `Atspi.Action` if offsets cannot be resolved.
3. **Visual fallback & token savings**: For canvas/custom-drawn widgets, use `cu-headless shot --grid` or `cu-headless shot --window <id> --grid`. Between steps, prefer `cu-headless ax --diff` (only added/removed accessible nodes) and `cu-headless shot --diff --grid` (unchanged frames return `[unchanged]` with `(no output written)` and touch no file; changed frames crop only the dirty box with global display coords).
4. **Minimize LLM turns (Batching & Code Mode)**:
   - Use `cu-headless wait --ax <regex>` + `cu-headless batch` for short deterministic micro-steps (click -> wait for widget -> type -> wait stable -> diff).
   - Use `cu-headless run -` (Python Code Mode with pre-bound `s` / `Session`) for loops, branches, retries, or multi-step workflows in a single turn and single process.

## Command Reference

### Lifecycle, Multi-Session & Diagnostics
```bash
cu-headless doctor [--json]
cu-headless [-s NAME] start [--size WxH] [--display :N] [--a11y|--no-a11y] [--allow-no-auth]
cu-headless [-s NAME] status                # reports running or degraded (dead=...)
cu-headless sessions [--json]               # lists active and half-dead sessions
cu-headless [-s NAME] restart [...]         # preserves size/a11y/display unless overridden
cu-headless [-s NAME] logs [app|xvfb|openbox|atspi] -n 40
cu-headless skill-path                      # print installed skill directory (for agent skill symlink)
cu-headless [-s NAME] stop [--all] [--purge]
```

### Apps, Windows & Accessibility Tree
```bash
cu-headless launch --wait mousepad          # supports --timeout S --cwd DIR --env KEY=VAL --env-file PATH --inherit-env PAT --audio host|null --shell
cu-headless wait --window "pattern"         # regex on title/class, or --pid PID
cu-headless wait --ax "Confirm" --interactive --timeout 5
cu-headless wait --stable [--crop x,y,w,h] --timeout 5      # wait until frame pixels settle
cu-headless wait --pixel-change [--crop x,y,w,h] --timeout 10  # wait for canvas/game UI change
cu-headless ls [--json]                     # * marks focused window; [clipped] / visible_rect flags oversized windows
cu-headless ax [--app REGEX] [--window REGEX] [--interactive] [--depth N] [--max-nodes N] [--all] [--diff] [--json]
cu-headless act <ref> [action]              # AT-SPI action (click/press/activate/toggle/focus)
cu-headless focus <window-id> | --ref N | --text STR [--nth N]
cu-headless movewin <id> (<x> <y> <w> <h> | --fit)  # -1 keeps field unchanged; --fit scales to display geometry
cu-headless close <id>
```

### Screenshots, Clipboard & OCR
```bash
cu-headless shot --grid                     # overlay global display coordinates (default step 100)
cu-headless shot -o step1.png --no-baseline --grid  # save archival shot without overwriting diff baseline
cu-headless shot --window <id> --grid 50    # single window, labels remain global coords
cu-headless shot --diff --pad 24 --grid     # dirty region only; returns [unchanged] (no output written) if idle
cu-headless shot --diff-against step1.png --crop 800,0,480,720 --grid  # localized diff (ref may be full-display or pre-cropped to the same --crop)
cu-headless shot --crop 400,300,800,500 --scale 0.5 --grid
cu-headless clip get                        # read isolated clipboard (prefer ctrl+a ctrl+c + clip get)
cu-headless clip set "text"                 # write isolated clipboard (supports set - from stdin)
cu-headless ocr <png> --lang chi_sim+eng    # optional helper; reading images directly is more reliable
```

Inspect PNG paths returned by `cu-headless shot` with your image-reading tool. Grid labels map back to global display coordinates across `--window`, `--crop`, `--diff`, and `--scale`.

### Input, Batching & Python Code Mode
```bash
cu-headless click 705 594                   # or --ref N / --text "Save" --nth 1; --button/--count/--double
cu-headless move 705 594                    # or --ref N / --text STR [--nth N]
cu-headless drag 300 300 600 300 --steps 10
cu-headless scroll -5 --at 705,594          # dy<0 scrolls up, dy>0 scrolls down; non-integer steps round half-up (min 1)
cu-headless type "hello 世界"               # non-ASCII, multiline, or long text auto-pastes via clipboard
cu-headless type --paste-key ctrl+shift+v --enter "ls -la"
cu-headless type -                          # read text from stdin
cu-headless key ctrl+c Return alt+Tab
printf 'click --ref 2\ntype --enter "hi"\nwait --stable\nshot --diff --grid\n' | cu-headless batch
cu-headless run - <<'PY'
for item in s.ax(interactive=True)["refs"].values():
    if "Pending" in item["name"]:
        s.click(ref=item["ref"])
        if s.wait_ax("Confirm", timeout=2, raise_on_timeout=False):
            s.click(text="Confirm")
print(s.ax(diff=True))
PY
```

### Read-Only Host Inspection (Optional)
```bash
cu-headless hostls [--json]
cu-headless hostshot --crop 0,0,1280,800 --scale 0.5
```

## Boundaries & Caveats

- **Isolation scope**: Isolates display (`xauth`, fail-closed unless `--allow-no-auth` is passed), input, D-Bus/AT-SPI buses, session caches, and `XDG_RUNTIME_DIR` (private `0700` dir). Launched apps receive an explicit env allowlist (`PATH`, `HOME`, `LANG`/`LC_*`, `XDG_*`, theme/font vars) rather than the full host environment; forward specific vars with `launch --env KEY=VAL`. It is **not** an OS security sandbox — wrap untrusted binaries with `bwrap` or a container.
- **Rendering & compatibility**: `Xvfb` uses software rendering (no GPU). Wayland-only apps cannot run inside `Xvfb`. Check `cu-headless logs app` and `cu-headless logs atspi` when troubleshooting.
- **Chromium / Electron**: Launch with `--ozone-platform=x11 --disable-gpu --force-renderer-accessibility` to expose web/app AT-SPI trees.
- **Global flags**: Always pass `-s` / `--session` **before** the subcommand (e.g. `cu-headless -s worker1 status`).
- **Python Code Mode concurrency**: `gi.repository.Atspi` binds its default bus to the first session used inside a process; in-process `Session`/`run` works for one accessible session at a time. For concurrent multi-session AT-SPI work, use independent CLI or Python processes per session.
- **Coordinates & diff outputs**: `click`, `move`, `drag`, and `scroll --at` reject coordinates outside the session display with the valid bounds. `shot --diff` / `--diff-against` on an unchanged frame does not write or delete the `-o` target and does not create its parent directory. `--diff-against` accepts a full-display reference or a reference already cropped to the same `--crop` origin and region.
- **Proton / Wine & canvas apps**: Forward bulk env vars via `launch --env-file proton.env --audio host` (e.g. `PROTON_USE_WINED3D=1`, `WINEDLLOVERRIDES=...`, and pass `-screen-width 1280 -screen-height 720 -screen-fullscreen 0` to Unity). Using `--audio host` (or `--env PULSE_SERVER=unix:/run/user/$(id -u)/pulse/native`) prevents multi-instance Wine/FMOD ALSA deadlocks when private `XDG_RUNTIME_DIR` hides the host PulseAudio socket; use `--audio null` for silent headless runs. Unity/IMGUI/canvas apps have no AT-SPI tree — use `shot --grid`, `shot --diff-against <ref> --crop ...`, `wait --pixel-change`, `ls` (`[clipped]`), and `movewin <id> --fit` (for Wine/Unity windows, wait ~1s after the window first maps before fitting because Wine may re-center once). Note that injected keys (`cu-headless key F8`) reach the app's own native shortcut handlers as well as any mods/overlays.
- **Host safety**: Never inject input or change focus on the host Wayland session; `hostshot` may capture sensitive content, so prefer `--crop`.
