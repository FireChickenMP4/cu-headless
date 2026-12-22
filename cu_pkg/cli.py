"""cu-headless CLI dispatch and help text."""
from __future__ import annotations

import os
import sys

from . import __version__, a11y, api, desktop, input_ops, vision
from .core import CuError, die, installed_skill_dir, validate_session

HELP_TEXT = f"""cu-headless {__version__} (alias: cu): isolated headless X11 + AT-SPI computer-use CLI.

Spins up a private Xvfb + openbox session with an isolated D-Bus/AT-SPI bus
so AI agents can inspect widgets, click by ref, diff screenshots, and batch
actions without stealing host Wayland/X11 focus.

Global options:
  -s, --session NAME          Target named session (default: auto-attach if 1 active)
  -V, --version               Print version
  -h, --help                  Print this help

Lifecycle & diagnostics:
  start [--size WxH] [--display :N] [--a11y|--no-a11y] [--allow-no-auth]  (allocates random s-<hex> if no -s)
  stop [--all] [--purge] | restart [...] | status
  sessions [--json]           List active headless sessions
  logs [app|xvfb|openbox|atspi] [-n 40]
  doctor [--json]
  skill-path                  Print installed skill directory (for agent skill symlinks)

Apps & windows:
  launch [--wait] [--timeout S] [--cwd DIR] [--env KEY=VAL] [--env-file PATH] [--inherit-env PAT] [--audio host|null] [--shell] [--] <cmd...>
  wait [--window REGEX | --ax REGEX [--app REGEX] [--interactive] | --pid PID | --stable [--crop SPEC] | --pixel-change [--crop SPEC]] [--timeout S] [--json]
  ls [--json]
  focus <window-id> | --ref <N> | --text <STR> [--nth N]
  close <window-id>
  movewin <window-id> (<x> <y> <w> <h> | --fit)

Accessibility tree (preferred):
  ax [--app REGEX] [--window REGEX] [--depth N] [--max-nodes N] [--interactive] [--all] [--diff] [--json]
  act <ref> [action]

Vision & clipboard:
  shot [-o PATH] [--no-baseline] [--window ID] [--crop WxH+X+Y|x,y,w,h] [--scale S] [--grid [STEP]]
  shot --diff [--diff-against PATH] [--crop SPEC] [--no-baseline] [--pad 24] [--scale S] [--grid [STEP]] [-o PATH]
  ocr <png> [--lang chi_sim+eng]
  clip [get | set <text...> | set -]

Input, batching & Code Mode:
  click [x y | --ref N | --text STR [--nth N]] [--button left|right|middle] [--count N | --double]
  move <x> <y> | --ref <N> | --text <STR> [--nth N]
  drag <x1> <y1> <x2> <y2> [--button left|right|middle] [--steps N]
  scroll <dy> [dx] [--at x,y]
  type [--paste|--no-paste] [--paste-key COMBO] [--enter] <text...> | -
  key <combo>...
  batch [--file PATH] [--json]
  run [SCRIPT|-]              Execute Python Code Mode script with `Session` and `s` pre-bound

Read-only host inspection (optional, niri + grim):
  hostls [--json]
  hostshot [-o PATH] [--crop x,y,w,h] [--scale S]"""


def cmd_skill_path(args: list[str]):
    if args:
        die("usage: cu skill-path")
    print(installed_skill_dir())


COMMANDS = {
    "start": desktop.cmd_start,
    "stop": desktop.cmd_stop,
    "restart": desktop.cmd_restart,
    "status": desktop.cmd_status,
    "sessions": desktop.cmd_sessions,
    "logs": desktop.cmd_logs,
    "doctor": desktop.cmd_doctor,
    "launch": input_ops.cmd_launch,
    "wait": input_ops.cmd_wait,
    "ls": input_ops.cmd_ls,
    "windows": input_ops.cmd_ls,
    "ax": a11y.cmd_ax,
    "act": a11y.cmd_act,
    "shot": vision.cmd_shot,
    "hostshot": vision.cmd_hostshot,
    "hostls": input_ops.cmd_hostls,
    "clip": input_ops.cmd_clip,
    "type": input_ops.cmd_type,
    "key": input_ops.cmd_key,
    "move": input_ops.cmd_move,
    "click": input_ops.cmd_click,
    "drag": input_ops.cmd_drag,
    "scroll": input_ops.cmd_scroll,
    "focus": input_ops.cmd_focus,
    "close": input_ops.cmd_close,
    "movewin": input_ops.cmd_movewin,
    "batch": input_ops.cmd_batch,
    "run": api.cmd_run,
    "ocr": vision.cmd_ocr,
    "skill-path": cmd_skill_path,
}


def parse_global_args(argv: list[str]) -> tuple[str | None, list[str]]:
    """Parse leading global flags such as -s/--session before the subcommand."""
    session = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-s", "--session"):
            if i + 1 >= len(argv):
                raise CuError(f"{a} requires a session name", 2)
            session = validate_session(argv[i + 1])
            i += 2
        elif a.startswith("--session="):
            session = validate_session(a.split("=", 1)[1])
            i += 1
        else:
            break
    return session, argv[i:]


def main():
    try:
        session, rest_argv = parse_global_args(sys.argv[1:])
        if session is not None:
            os.environ["CU_SESSION"] = session
        if not rest_argv or rest_argv[0] in ("-h", "--help", "help"):
            print(HELP_TEXT)
            return
        if rest_argv[0] in ("-V", "--version"):
            print(f"cu-headless {__version__}")
            return
        cmd, rest = rest_argv[0], rest_argv[1:]
        fn = COMMANDS.get(cmd)
        if not fn:
            print(f"[error] unknown command: {cmd}", file=sys.stderr)
            sys.exit(2)
        fn(rest)
    except CuError as e:
        msg = e.msg
        if (
            msg in ("unknown option -s", "unknown option --session")
            or msg.startswith(("unknown option -s ", "unknown option --session ", "unknown option --session="))
        ):
            if msg.endswith(")"):
                msg = f"{msg[:-1]}; pass -s/--session before the subcommand)"
            else:
                msg += " (pass -s/--session before the subcommand)"
        print(f"[error] {msg}", file=sys.stderr)
        sys.exit(e.code)
    except KeyboardInterrupt:
        print("[error] interrupted", file=sys.stderr)
        sys.exit(130)
