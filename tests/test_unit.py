#!/usr/bin/env python3
"""Pure-logic unit tests for cu-headless (no Xvfb required)."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cu_pkg import Session, __version__, a11y, cli, desktop, input_ops  # noqa: E402
from cu_pkg.core import (  # noqa: E402
    CuError,
    _unescape_xprop_str,
    generate_session_id,
    iso_env,
    list_session_names,
    normalize_combo,
    parse_display,
    parse_positive_float,
    parse_positive_int,
    parse_size,
    parse_xprop_root,
    parse_xprop_window,
    paths,
    pid_matches,
    resolve_target_session,
    session_health,
    validate_session,
    wid_hex,
)
from cu_pkg.vision import compute_diff_box, parse_crop_box, render_grid_and_scale  # noqa: E402


class TestCoreAndSessions(unittest.TestCase):
    def test_session_validation_and_isolation(self):
        self.assertEqual(validate_session("agent_1.test-a"), "agent_1.test-a")
        for bad in ("", ".", "..", "../escape", "a/b", "has space", "a" * 49):
            with self.assertRaises(CuError):
                validate_session(bad)

        with mock.patch.dict(os.environ, {"CU_STATE_DIR": "/tmp/s", "CU_CACHE_DIR": "/tmp/c"}, clear=False):
            p1 = paths("alpha")
            p2 = paths("beta")
            self.assertNotEqual(p1.state_file, p2.state_file)
            self.assertNotEqual(p1.ax_cache_file, p2.ax_cache_file)
            self.assertNotEqual(p1.last_shot_file, p2.last_shot_file)
            self.assertNotEqual(p1.xauth_file, p2.xauth_file)
            self.assertEqual(p1.alloc_lock_file, p2.alloc_lock_file)

    def test_parse_global_args(self):
        self.assertEqual(cli.parse_global_args(["-s", "w1", "start"]), ("w1", ["start"]))
        self.assertEqual(cli.parse_global_args(["--session=w2", "ls"]), ("w2", ["ls"]))
        self.assertEqual(cli.parse_global_args(["ls", "--json"]), (None, ["ls", "--json"]))
        with self.assertRaises(CuError):
            cli.parse_global_args(["-s"])
        with self.assertRaises(CuError):
            cli.parse_global_args(["-s", "../bad", "ls"])

    def test_parse_xprop_root(self):
        empty = "_NET_CLIENT_LIST(WINDOW): window id # \n_NET_ACTIVE_WINDOW:  not found.\n"
        self.assertEqual(parse_xprop_root(empty), ([], None))

        populated = (
            "_NET_CLIENT_LIST(WINDOW): window id # 0xa00005, 0x600004\n"
            "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x600004\n"
        )
        self.assertEqual(parse_xprop_root(populated), ([0xA00005, 0x600004], 0x600004))

        zero_active = "_NET_CLIENT_LIST(WINDOW): window id # 0xa00005\n_NET_ACTIVE_WINDOW(WINDOW): window id # 0x0\n"
        self.assertEqual(parse_xprop_root(zero_active), ([0xA00005], None))

    def test_parse_xprop_window_utf8_and_class(self):
        xprop_out = (
            "_NET_WM_PID(CARDINAL) = 12345\n"
            'WM_CLASS(STRING) = "chromium", "Chromium Browser"\n'
            '_NET_WM_NAME(UTF8_STRING) = "测试 \\"引号\\" 窗口"\n'
            'WM_NAME(COMPOUND_TEXT) = "ignored fallback"\n'
            "_NET_FRAME_EXTENTS(CARDINAL) = 1, 1, 22, 1\n"
        )
        geom_out = "WINDOW=10485765\nX=320\nY=320\nWIDTH=640\nHEIGHT=400\nSCREEN=0\n"
        w = parse_xprop_window(10485765, xprop_out, geom_out, active_dec=10485765)
        self.assertEqual(w["hex"], "0x00a00005")
        self.assertEqual(w["pid"], 12345)
        self.assertEqual(w["class"], "chromium.Chromium Browser")
        self.assertEqual(w["title"], '测试 "引号" 窗口')
        # xdotool getwindowgeometry already returns client origin; ignore _NET_FRAME_EXTENTS to avoid double-adding
        self.assertEqual((w["x"], w["y"], w["width"], w["height"]), (320, 320, 640, 400))
        self.assertTrue(w["active"])

        octal_xprop = '_NET_WM_NAME(UTF8_STRING) = "\\346\\265\\213\\350\\257\\225"\n'
        w_oct = parse_xprop_window(1, octal_xprop, geom_out)
        self.assertEqual(w_oct["title"], "测试")
        # Malformed octal > 255 must not raise ValueError
        self.assertEqual(_unescape_xprop_str(r"bad\777ok"), "bad777ok")

    def test_tmux_session_resolution_and_id(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(
                os.environ,
                {"CU_STATE_DIR": f"{td}/s", "CU_CACHE_DIR": f"{td}/c"},
                clear=False,
            ):
                os.environ.pop("CU_SESSION", None)
                sid = generate_session_id()
                self.assertRegex(sid, r"^s-[0-9a-f]{6}$")

                with mock.patch("cu_pkg.core.list_active_sessions", return_value=[]):
                    self.assertIsNone(resolve_target_session(allow_none=True))
                    with self.assertRaises(CuError):
                        resolve_target_session(allow_none=False)

                with mock.patch("cu_pkg.core.list_active_sessions", return_value=[{"session": "s-abc123"}]):
                    self.assertEqual(resolve_target_session(), "s-abc123")

                with mock.patch(
                    "cu_pkg.core.list_active_sessions",
                    return_value=[{"session": "s-111111"}, {"session": "s-222222"}],
                ):
                    with self.assertRaises(CuError) as cm:
                        resolve_target_session()
                    self.assertIn("multiple active sessions", cm.exception.msg)

                with mock.patch.dict(os.environ, {"CU_SESSION": "explicit"}):
                    self.assertEqual(resolve_target_session(), "explicit")

    def test_session_scoped_restores_env(self):
        prev = os.environ.get("CU_SESSION")
        with mock.patch.dict(os.environ, {"CU_SESSION": "outer"}, clear=False):
            s = Session("inner")
            with s._scoped():
                self.assertEqual(os.environ.get("CU_SESSION"), "inner")
            self.assertEqual(os.environ.get("CU_SESSION"), "outer")
        if prev is None:
            self.assertNotIn("CU_SESSION", os.environ)

    def test_session_wait_ax_only_catches_timeout(self):
        from cu_pkg.core import CuTimeoutError

        s = Session("s-test01")
        with (
            mock.patch("cu_pkg.api.require_state", return_value={"display": ":99", "session": "s-test01"}),
            mock.patch("cu_pkg.api.a11y.wait_ax", side_effect=CuTimeoutError("timed out")),
        ):
            self.assertEqual(s.wait_ax("Missing", timeout=0.1, raise_on_timeout=False), [])

        with (
            mock.patch("cu_pkg.api.require_state", return_value={"display": ":99", "session": "s-test01"}),
            mock.patch("cu_pkg.api.a11y.wait_ax", side_effect=CuError("invalid regex")),
        ):
            with self.assertRaises(CuError):
                s.wait_ax("[bad", timeout=0.1, raise_on_timeout=False)

    def test_parse_xprop_window_fallback_name_and_missing_pid(self):
        xprop_out = (
            "_NET_WM_PID:  not found.\n"
            'WM_CLASS(STRING) = "demo", "Demo"\n'
            "_NET_WM_NAME:  not found.\n"
            'WM_NAME(STRING) = "Plain Title"\n'
            "_NET_FRAME_EXTENTS:  not found.\n"
        )
        geom_out = "WINDOW=6291460\nX=10\nY=20\nWIDTH=300\nHEIGHT=200\nSCREEN=0\n"
        w = parse_xprop_window(6291460, xprop_out, geom_out, active_dec=None)
        self.assertEqual(w["pid"], 0)
        self.assertEqual(w["title"], "Plain Title")
        self.assertEqual((w["x"], w["y"]), (10, 20))
        self.assertFalse(w["active"])

    def test_normalize_combo(self):
        self.assertEqual(normalize_combo("enter"), "Return")
        self.assertEqual(normalize_combo("ctrl+c"), "ctrl+c")
        self.assertEqual(normalize_combo("ctrl++"), "ctrl+plus")
        self.assertEqual(normalize_combo("+"), "+")
        self.assertEqual(normalize_combo("win+Left"), "super+Left")
        self.assertEqual(normalize_combo("alt+Tab"), "alt+Tab")

    def test_parsers(self):
        self.assertEqual(parse_display(":99"), (":99", 99))
        self.assertEqual(parse_size("1280x800"), (1280, 800))
        self.assertEqual(parse_positive_float("0.5", "s"), 0.5)
        self.assertEqual(parse_positive_int("42", "n"), 42)
        self.assertEqual(wid_hex("4194309"), "0x400005")
        self.assertEqual(wid_hex("0x00400005"), "0x400005")

        for fn, args in (
            (parse_display, ("99",)),
            (parse_size, ("0x100",)),
            (parse_positive_float, ("nan", "s")),
            (parse_positive_float, ("inf", "s")),
            (parse_positive_float, ("0", "s")),
            (parse_positive_int, ("-1", "n")),
            (wid_hex, ("-1",)),
        ):
            with self.assertRaises(CuError):
                fn(*args)

    def test_pid_matches(self):
        cur_name = Path(sys.executable).name
        self.assertTrue(pid_matches(os.getpid(), cur_name))
        self.assertFalse(pid_matches(os.getpid(), "definitely-not-this-bin"))
        self.assertFalse(pid_matches(0, cur_name))
        self.assertFalse(pid_matches(-1, cur_name))

    def test_is_descendant_pid(self):
        from cu_pkg.core import is_descendant_pid

        me = os.getpid()
        parent = os.getppid()
        self.assertTrue(is_descendant_pid(me, me))
        self.assertFalse(is_descendant_pid(0, me))
        self.assertFalse(is_descendant_pid(me, 0))
        if parent > 0:
            self.assertTrue(is_descendant_pid(me, parent))
            self.assertFalse(is_descendant_pid(parent, me))

    def test_iso_env_isolation(self):
        fake_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/tmp/home",
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
            "WAYLAND_DISPLAY": "wayland-1",
            "NIRI_SOCKET": "/run/user/1000/niri.sock",
            "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
            "SSH_AGENT_PID": "1234",
            "GPG_TTY": "/dev/pts/1",
            "GPG_AGENT_INFO": "/tmp/gpg",
            "PULSE_SERVER": "unix:/run/user/1000/pulse/native",
            "PIPEWIRE_REMOTE": "pipewire-0",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "AWS_SECRET_ACCESS_KEY": "super-secret",
            "GITHUB_TOKEN": "ghp_secret",
            "OPENAI_API_KEY": "sk-secret",
        }
        with mock.patch.dict(os.environ, fake_env, clear=True):
            env = iso_env(
                {"display": ":99", "runtime_dir": "/tmp/cu/run", "xauth_file": "/tmp/cu/xauth"},
                extra_env={"APP_FLAG": "1", "SKIP_ME": None},
            )
        for k in (
            "WAYLAND_DISPLAY",
            "NIRI_SOCKET",
            "SSH_AUTH_SOCK",
            "SSH_AGENT_PID",
            "GPG_TTY",
            "GPG_AGENT_INFO",
            "PULSE_SERVER",
            "PIPEWIRE_REMOTE",
            "AWS_SECRET_ACCESS_KEY",
            "GITHUB_TOKEN",
            "OPENAI_API_KEY",
            "SKIP_ME",
        ):
            self.assertNotIn(k, env)
        self.assertEqual(env["PATH"], "/usr/bin:/bin")
        self.assertEqual(env["HOME"], "/tmp/home")
        self.assertEqual(env["LANG"], "en_US.UTF-8")
        self.assertEqual(env["LC_ALL"], "en_US.UTF-8")
        self.assertEqual(env["APP_FLAG"], "1")
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/tmp/cu/run")
        self.assertEqual(env["XAUTHORITY"], "/tmp/cu/xauth")
        for protected_key in ("DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "AT_SPI_BUS_ADDRESS", "XDG_RUNTIME_DIR"):
            with self.assertRaises(CuError):
                iso_env({"display": ":99", "runtime_dir": "/tmp/cu/run"}, extra_env={protected_key: "override"})

        with mock.patch.dict(os.environ, fake_env, clear=True):
            env_no_rt = iso_env({"display": ":99"})
        self.assertNotIn("XDG_RUNTIME_DIR", env_no_rt)

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(
                os.environ,
                {**fake_env, "CU_STATE_DIR": f"{td}/state", "CU_CACHE_DIR": f"{td}/cache"},
                clear=True,
            ):
                env_legacy = iso_env({"display": ":99", "session": "legacy"})
            rt_dir = Path(td) / "cache/sessions/legacy/run"
            self.assertEqual(env_legacy["XDG_RUNTIME_DIR"], str(rt_dir))
            self.assertTrue(rt_dir.is_dir())
            self.assertEqual(rt_dir.stat().st_mode & 0o777, 0o700)

    def test_list_session_names_include_cache(self):
        with tempfile.TemporaryDirectory() as td:
            s_root = Path(td) / "state"
            c_root = Path(td) / "cache"
            (s_root / "sessions/active").mkdir(parents=True)
            (c_root / "sessions/cache_only").mkdir(parents=True)
            self.assertEqual(list_session_names(s_root, c_root, include_cache=False), ["active"])
            self.assertEqual(
                list_session_names(s_root, c_root, include_cache=True),
                ["active", "cache_only"],
            )

    def test_parse_start_args_allow_no_auth(self):
        disp, size, a11y_on, flags = desktop.parse_start_args(["--allow-no-auth", "--size", "800x600"])
        self.assertIsNone(disp)
        self.assertEqual(size, (800, 600))
        self.assertTrue(a11y_on)
        self.assertIn("allow_no_auth", flags)

    def test_xauth_fail_closed_and_opt_in(self):
        with tempfile.TemporaryDirectory() as td:
            env = {"CU_STATE_DIR": f"{td}/state", "CU_CACHE_DIR": f"{td}/cache"}
            with mock.patch.dict(os.environ, env, clear=False):
                with mock.patch("cu_pkg.desktop.load_state", return_value={}), \
                     mock.patch("cu_pkg.desktop.find_free_display", return_value=(":195", 195)), \
                     mock.patch("cu_pkg.desktop._setup_xauth", return_value=(False, "xauth missing")):
                    with self.assertRaises(CuError) as cm:
                        desktop._start_session_unlocked("s-fail", None, (800, 600), False, set(), allow_no_auth=False)
                    self.assertIn("--allow-no-auth", cm.exception.msg)

    def test_no_session_proxy_raises_cu_error(self):
        from cu_pkg.api import _NoSession

        proxy = _NoSession("no active sessions")
        self.assertFalse(bool(proxy))
        with self.assertRaises(CuError) as cm:
            proxy.click(10, 20)
        self.assertIn("s.click", cm.exception.msg)

    def test_session_start_uses_structured_result(self):
        fake_res = {
            "session": "s-abc123",
            "display": ":101",
            "width": 1280,
            "height": 800,
            "a11y": True,
            "a11y_state": "on",
            "auth": "xauth",
            "xvfb_pid": 100,
            "openbox_pid": 101,
            "already_running": False,
            "healthy": True,
            "dead": [],
        }
        with mock.patch("cu_pkg.desktop.start_session", return_value=fake_res) as m_start:
            s = Session.start(size="1280x800", allow_no_auth=True)
        self.assertEqual(s.name, "s-abc123")
        self.assertTrue(m_start.call_args.kwargs["allow_no_auth"])
        self.assertEqual(m_start.call_args.kwargs["explicit_flags"], {"size", "allow_no_auth"})

        with mock.patch("cu_pkg.desktop.start_session", return_value=fake_res) as m_start2:
            Session.start("s-abc123")
        self.assertEqual(m_start2.call_args.kwargs["explicit_flags"], set())

    def test_target_arg_parser_and_launch_shell_quoting(self):
        opts, pos = input_ops._parse_target_args(["--text", "Save", "--nth", "2"])
        self.assertEqual(opts["text"], "Save")
        self.assertEqual(opts["nth"], 2)
        self.assertEqual(pos, [])
        for bad in (
            ["--ref", "1", "--text", "Save"],
            ["--ref", "1", "10", "20"],
            ["--nth", "2", "10", "20"],
            ["--bogus"],
        ):
            with self.assertRaises(CuError):
                input_ops._parse_target_args(bad)

        with tempfile.TemporaryDirectory() as td:
            env = {"CU_STATE_DIR": f"{td}/state", "CU_CACHE_DIR": f"{td}/cache"}
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch("cu_pkg.input_ops.require_state", return_value={"display": ":99", "runtime_dir": td}), \
                 mock.patch("cu_pkg.input_ops.subprocess.Popen") as m_popen, \
                 mock.patch("cu_pkg.input_ops.time.sleep"):
                m_popen.return_value.pid = 999
                m_popen.return_value.poll.return_value = None
                res = input_ops.launch_app(["echo", "a b"], use_shell=True, extra_env={"FOO": "bar"})
                self.assertEqual(res["pid"], 999)
                popen_cmd = m_popen.call_args.args[0]
                self.assertEqual(popen_cmd, ["/bin/sh", "-c", "echo 'a b'"])
                self.assertEqual(m_popen.call_args.kwargs["env"]["FOO"], "bar")

                input_ops.launch_app(["echo hi && true"], use_shell=True)
                self.assertEqual(m_popen.call_args.args[0], ["/bin/sh", "-c", "echo hi && true"])

    def test_launch_env_validation(self):
        with self.assertRaises(CuError):
            input_ops.cmd_launch(["--env", "NO_EQUALS", "true"])
        with self.assertRaises(CuError):
            input_ops.cmd_launch(["--env", "1BAD=val", "true"])
        with self.assertRaises(CuError):
            input_ops.launch_app([])
        with self.assertRaises(CuError):
            input_ops.launch_app(["true"], cwd="/nonexistent_cu_dir_xyz")
        with self.assertRaises(CuError):
            input_ops.launch_app(["true"], extra_env={"BAD=KEY": "1"})
        with mock.patch("cu_pkg.input_ops.require_state", return_value={"display": ":99"}):
            with self.assertRaises(CuError):
                input_ops.cmd_click(["--double", "--count", "3", "10", "20"])

    def test_batch_partial_output_on_error(self):
        def partial_fail(args):
            print("step-output-before-boom")
            raise CuError("boom-after-print", 3)

        with mock.patch.dict(input_ops.BATCH_DISPATCH, {"pf": partial_fail}, clear=True):
            out = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO('[["pf"]]')), contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as cm:
                    input_ops.cmd_batch(["--json"])
            self.assertEqual(cm.exception.code, 3)
            data = json.loads(out.getvalue())
            self.assertEqual(data["steps"][0]["output"], "step-output-before-boom")

            out_txt = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO('[["pf"]]')), contextlib.redirect_stdout(out_txt):
                with self.assertRaises(CuError) as cm2:
                    input_ops.cmd_batch([])
            self.assertIn("step-output-before-boom", out_txt.getvalue())
            self.assertIn("boom-after-print", cm2.exception.msg)

    def test_ax_max_nodes_truncation(self):
        class FakeNode:
            def __init__(self, role, name, children=None):
                self._role = role
                self._name = name
                self._children = children or []

            def get_role_name(self):
                return self._role

            def get_name(self):
                return self._name

            def get_child_count(self):
                return len(self._children)

            def get_child_at_index(self, idx):
                return self._children[idx]

            def get_component_iface(self):
                return None

            def get_action_iface(self):
                return None

            def get_text_iface(self):
                return None

            def get_state_set(self):
                return None

            def get_process_id(self):
                return 0

        btns = [FakeNode("push button", f"B{i}") for i in range(10)]
        win = FakeNode("frame", "Main", btns)
        app = FakeNode("application", "demo", [win])
        desktop_node = FakeNode("desktop frame", "", [app])

        class FakeAtspi:
            class CoordType:
                SCREEN = 0
                WINDOW = 1

            @staticmethod
            def get_desktop(_idx):
                return desktop_node

        with mock.patch("cu_pkg.a11y.load_atspi", return_value=FakeAtspi):
            tree = a11y.collect_ax_tree(
                {"display": ":99", "a11y": True, "atspi_addr": "x"},
                max_nodes=3,
                show_all=True,
                save_cache=False,
            )
        self.assertTrue(tree["truncated"])
        self.assertEqual(tree["max_nodes"], 3)
        rendered = a11y.format_ax_tree(tree)
        self.assertIn("truncated at 3 nodes", rendered)
        diff = a11y.compute_ax_diff(tree, tree)
        self.assertTrue(diff["truncated"])
        self.assertIn("truncated at 3 nodes", a11y.format_ax_diff(diff))
        self.assertIn("truncated at 3 nodes", a11y.format_ax_tree({"apps": [], "truncated": True, "max_nodes": 3}))

    def test_strict_option_validation(self):
        for fn, bad in (
            (desktop.cmd_status, ["-s", "foo"]),
            (desktop.cmd_doctor, ["--bogus"]),
            (input_ops.cmd_ls, ["--bogus"]),
            (input_ops.cmd_hostls, ["--bogus"]),
        ):
            with self.assertRaises(CuError):
                fn(bad)

    def test_session_health(self):
        st = {
            "xvfb_pid": 1,
            "openbox_pid": 2,
            "dbus_pid": 3,
            "atspi_launcher_pid": 4,
            "atspi_registry_pid": 5,
            "a11y": True,
        }
        with mock.patch("cu_pkg.core.pid_matches", return_value=True):
            h = session_health(st)
        self.assertTrue(h["healthy"])
        self.assertTrue(h["a11y_alive"])
        self.assertEqual(h["dead"], [])

        def only_openbox_dead(_pid, name):
            return name != "openbox"

        with mock.patch("cu_pkg.core.pid_matches", side_effect=only_openbox_dead):
            h2 = session_health(st)
        self.assertFalse(h2["healthy"])
        self.assertTrue(h2["a11y_alive"])
        self.assertEqual(h2["dead"], ["openbox"])

        def atspi_dead(_pid, name):
            return name != "at-spi2-registryd"

        with mock.patch("cu_pkg.core.pid_matches", side_effect=atspi_dead):
            h3 = session_health(st)
        self.assertFalse(h3["healthy"])
        self.assertFalse(h3["a11y_alive"])
        self.assertEqual(h3["dead"], ["atspi-registry"])

        st_no_a11y = {"xvfb_pid": 1, "openbox_pid": 2, "a11y": False}
        with mock.patch("cu_pkg.core.pid_matches", return_value=True):
            h4 = session_health(st_no_a11y)
        self.assertTrue(h4["healthy"])
        self.assertTrue(h4["any_alive"])
        self.assertFalse(h4["a11y_alive"])

        def xvfb_dead(_pid, name):
            return name != "xvfb"

        with mock.patch("cu_pkg.core.pid_matches", side_effect=xvfb_dead):
            h5 = session_health(st)
        self.assertFalse(h5["healthy"])
        self.assertTrue(h5["any_alive"])
        self.assertEqual(h5["dead"], ["xvfb"])

        with mock.patch("cu_pkg.core.pid_matches", return_value=False):
            h6 = session_health(st)
        self.assertFalse(h6["healthy"])
        self.assertFalse(h6["any_alive"])

    def test_parse_start_args_explicit_flags(self):
        disp, size, a11y_on, flags = desktop.parse_start_args(["--size", "1280x800"])
        self.assertIsNone(disp)
        self.assertEqual(size, (1280, 800))
        self.assertTrue(a11y_on)
        self.assertEqual(flags, {"size"})

        disp2, size2, a11y_off, flags2 = desktop.parse_start_args(["--display", ":105", "--no-a11y"])
        self.assertEqual(disp2, ":105")
        self.assertEqual(size2, desktop.DEFAULT_SIZE)
        self.assertFalse(a11y_off)
        self.assertEqual(flags2, {"display", "no_a11y"})

        _, _, a11y_force, flags3 = desktop.parse_start_args(["--a11y"])
        self.assertTrue(a11y_force)
        self.assertEqual(flags3, {"a11y"})

        with self.assertRaises(CuError):
            desktop.parse_start_args(["--a11y", "--no-a11y"])


class TestA11yLogic(unittest.TestCase):
    def test_classify_interactive(self):
        ok, acts = a11y.classify_interactive("button", ["Press", "Set Focus"])
        self.assertTrue(ok)
        self.assertEqual(acts, ["Press"])

        ok_label, _ = a11y.classify_interactive("label", ["click"])
        self.assertFalse(ok_label)

        ok_panel_noise, _ = a11y.classify_interactive("panel", ["doDefault", "showContextMenu"])
        self.assertFalse(ok_panel_noise)

        ok_filler, acts_filler = a11y.classify_interactive("filler", ["Set Focus"])
        self.assertFalse(ok_filler)
        self.assertEqual(acts_filler, [])

        ok_panel_strong, acts_strong = a11y.classify_interactive("panel", ["click", "showContextMenu"])
        self.assertTrue(ok_panel_strong)
        self.assertEqual(acts_strong, ["click"])

    def test_resolve_ref_nth_and_ambiguity_warning(self):
        fake_tree = {
            "display": ":99",
            "apps": [],
            "refs": {
                "1": {"ref": 1, "role": "button", "name": "Save", "value": ""},
                "2": {"ref": 2, "role": "button", "name": "Save As", "value": ""},
            },
        }
        with mock.patch.object(a11y, "collect_ax_tree", return_value=fake_tree):
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                hit1 = a11y.resolve_ref({"display": ":99"}, text_query="save")
            self.assertEqual(hit1["ref"], 1)
            self.assertIn("--nth", err_buf.getvalue())

            hit2 = a11y.resolve_ref({"display": ":99"}, text_query="save", nth=2)
            self.assertEqual(hit2["ref"], 2)

            with self.assertRaises(CuError):
                a11y.resolve_ref({"display": ":99"}, text_query="save", nth=3)

    def test_match_x11_window(self):
        wins = [
            {"pid": 100, "title": "First", "width": 300, "height": 200, "x": 10, "y": 20},
            {"pid": 100, "title": "Second", "width": 400, "height": 250, "x": 50, "y": 60},
            {"pid": 200, "title": "Other", "width": 310, "height": 266, "x": 485, "y": 379},
        ]
        # Priority 1: pid + title
        self.assertEqual(a11y.match_x11_window(wins, 100, "Second", (999, 999))["x"], 50)
        # Priority 2: pid + size within 4px tolerance
        self.assertEqual(a11y.match_x11_window(wins, 100, "Renamed", (302, 198))["x"], 10)
        # Priority 3: title + size
        self.assertEqual(a11y.match_x11_window(wins, 0, "Other", (310, 266))["x"], 485)
        # No PID-only fallback without title/size match
        self.assertIsNone(a11y.match_x11_window(wins, 200, "NoTitle", None))
        # Ambiguous pid with no title/size match
        self.assertIsNone(a11y.match_x11_window(wins, 100, "Unknown", None))

    def test_fallback_ambiguity_warning(self):
        class FakeNode:
            def __init__(self, role, name, children=None):
                self._role = role
                self._name = name
                self._children = children or []

            def get_role_name(self):
                return self._role

            def get_name(self):
                return self._name

            def get_child_count(self):
                return len(self._children)

            def get_child_at_index(self, idx):
                return self._children[idx] if 0 <= idx < len(self._children) else None

        btn1 = FakeNode("button", "OK")
        btn2 = FakeNode("button", "OK")
        win = FakeNode("dialog", "Dlg", [btn1, btn2])
        app = FakeNode("application", "demo", [win])
        desk = FakeNode("desktop frame", "", [app])

        class FakeAtspi:
            @staticmethod
            def get_desktop(_idx):
                return desk

        entry = {"ref": 5, "path": [9, 9], "app": "demo", "window": "Dlg", "role": "button", "name": "OK"}
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            hit = a11y.resolve_node_by_entry(FakeAtspi, entry)
        self.assertIs(hit, btn1)
        self.assertIn("2 nodes matched", err_buf.getvalue())
        self.assertIn("cu ax", err_buf.getvalue())

    def test_find_ax_matches_and_diff(self):
        import re

        prev = {
            "display": ":99",
            "apps": [
                {
                    "app": "demo",
                    "windows": [
                        {
                            "role": "frame",
                            "name": "Main",
                            "children": [
                                {"ref": 1, "role": "button", "name": "File"},
                            ],
                        }
                    ],
                }
            ],
            "refs": {
                "1": {"ref": 1, "app": "demo", "window": "Main", "role": "button", "name": "File", "value": ""},
            },
        }
        curr = {
            "display": ":99",
            "apps": [
                {
                    "app": "demo",
                    "windows": [
                        {
                            "role": "frame",
                            "name": "Main",
                            "children": [
                                {"ref": 1, "role": "button", "name": "File"},
                                {"ref": 2, "role": "menu item", "name": "Save As"},
                            ],
                        }
                    ],
                }
            ],
            "refs": {
                "1": {"ref": 1, "app": "demo", "window": "Main", "role": "button", "name": "File", "value": ""},
                "2": {"ref": 2, "app": "demo", "window": "Main", "role": "menu item", "name": "Save As", "value": ""},
            },
        }
        hits = a11y.find_ax_matches(curr, re.compile("save", re.I), interactive_only=True)
        self.assertEqual([h["name"] for h in hits], ["Save As"])

        same_diff = a11y.compute_ax_diff(prev, prev, interactive_only=True)
        self.assertTrue(same_diff["unchanged"])
        self.assertEqual(a11y.format_ax_diff(same_diff), "[unchanged] ax")

        diff = a11y.compute_ax_diff(prev, curr, interactive_only=True)
        self.assertFalse(diff["unchanged"])
        self.assertEqual([n["name"] for n in diff["added"]], ["Save As"])
        self.assertEqual(diff["removed"], [])
        self.assertIn('[ref=2] menu item "Save As"', a11y.format_ax_diff(diff))

        base = a11y.compute_ax_diff(None, prev, interactive_only=True)
        self.assertTrue(base["baseline"])
        self.assertEqual(len(base["added"]), 1)


class TestVisionAndBatch(unittest.TestCase):
    def test_parse_crop_box(self):
        self.assertEqual(parse_crop_box("10,20,300,200"), (10, 20, 300, 200))
        self.assertEqual(parse_crop_box("300x200+10+20"), (10, 20, 300, 200))
        for bad in ("10,20,300", "10,20,0,200", "bad"):
            with self.assertRaises(CuError):
                parse_crop_box(bad)

    def test_compute_diff_box(self):
        from PIL import Image, ImageDraw

        base = Image.new("RGB", (200, 100), (20, 20, 20))
        same = base.copy()
        self.assertIsNone(compute_diff_box(base, same, pad=10))

        tiny_noise = Image.new("RGB", (200, 100), (24, 24, 24))
        self.assertIsNone(compute_diff_box(base, tiny_noise, pad=10, noise_threshold=8))

        changed = base.copy()
        ImageDraw.Draw(changed).rectangle([10, 5, 30, 25], fill=(200, 200, 200))
        box = compute_diff_box(base, changed, pad=12)
        self.assertEqual(box, (0, 0, 43, 38))

    def test_render_grid_and_scale(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "in.png"
            Image.new("RGB", (400, 300), (32, 32, 32)).save(fp, "PNG")
            render_grid_and_scale(fp, origin_x=100, origin_y=50, scale=0.5, grid_step=100)
            with Image.open(fp) as out:
                self.assertEqual(out.size, (200, 150))

    def test_parse_batch_steps(self):
        dsl = '# comment\nclick --ref 2\ntype "hello world"\n\n'
        self.assertEqual(
            input_ops._parse_batch_steps(dsl),
            [("click", ["--ref", "2"]), ("type", ["hello world"])],
        )
        self.assertEqual(
            input_ops._parse_batch_steps('[["clip", "set", "ok"], {"cmd": "sleep", "args": [0.1]}]'),
            [("clip", ["set", "ok"]), ("sleep", ["0.1"])],
        )
        self.assertEqual(input_ops._parse_batch_steps("# only comment\n"), [])
        for bad in ("[not json", "[123]", '[{"cmd": "a", "args": "str"}]'):
            with self.assertRaises(CuError):
                input_ops._parse_batch_steps(bad)

    def test_cmd_batch_json_contracts(self):
        def ok_fn(args):
            print("done:" + ",".join(args))

        def boom_fn(args):
            raise RuntimeError("boom")

        with mock.patch.dict(input_ops.BATCH_DISPATCH, {"ok": ok_fn, "boom": boom_fn}, clear=True):
            out = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO('[["ok", "1"]]')), contextlib.redirect_stdout(out):
                input_ops.cmd_batch(["--json"])
            data = json.loads(out.getvalue())
            self.assertTrue(data["ok"])
            self.assertEqual(data["steps"][0]["output"], "done:1")

            out_bad = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO('[["unknown"]]')), contextlib.redirect_stdout(out_bad):
                with self.assertRaises(SystemExit) as cm:
                    input_ops.cmd_batch(["--json"])
            self.assertEqual(cm.exception.code, 2)
            bad = json.loads(out_bad.getvalue())
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["failed_step"], 1)

            out_exc = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO('[["boom"]]')), contextlib.redirect_stdout(out_exc):
                with self.assertRaises(SystemExit) as cm2:
                    input_ops.cmd_batch(["--json"])
            self.assertEqual(cm2.exception.code, 1)
            self.assertIn("boom", json.loads(out_exc.getvalue())["steps"][0]["error"])

    def test_v020_env_file_inherit_clipping_and_dbus_sun_len(self):
        from cu_pkg.core import annotate_window_clipping, format_window_row, parse_env_file, select_inherited_env

        with tempfile.TemporaryDirectory() as td:
            ef = Path(td) / "proton.env"
            ef.write_text(
                '# comment\n\nexport PROTON_USE_WINED3D="1"\nWINEDLLOVERRIDES=\'version=n,b\'\nPLAIN=ok\n',
                encoding="utf-8",
            )
            parsed = parse_env_file(ef)
            self.assertEqual(
                parsed,
                {"PROTON_USE_WINED3D": "1", "WINEDLLOVERRIDES": "version=n,b", "PLAIN": "ok"},
            )
            bad_ef = Path(td) / "bad.env"
            bad_ef.write_text("DISPLAY=:0\n", encoding="utf-8")
            with self.assertRaises(CuError):
                parse_env_file(bad_ef)

        base = {
            "STEAM_COMPAT_DATA_PATH": "/tmp/pfx",
            "STEAM_COMPAT_CLIENT_INSTALL_PATH": "/opt",
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-1",
            "XDG_SESSION_TYPE": "wayland",
            "OTHER": "x",
        }
        picked = select_inherited_env(["STEAM_COMPAT_*", "*"], base_env=base)
        self.assertEqual(picked["STEAM_COMPAT_DATA_PATH"], "/tmp/pfx")
        self.assertEqual(picked["OTHER"], "x")
        self.assertNotIn("DISPLAY", picked)
        self.assertNotIn("WAYLAND_DISPLAY", picked)
        self.assertNotIn("XDG_SESSION_TYPE", picked)
        with self.assertRaises(CuError):
            select_inherited_env(["DISPLAY"], base_env=base)
        with self.assertRaises(CuError):
            select_inherited_env(["WAYLAND_DISPLAY"], base_env=base)

        w_fit = annotate_window_clipping({"id": 1, "pid": 2, "x": 10, "y": 20, "width": 600, "height": 400, "class": "a", "title": "t"}, 1280, 720)
        self.assertFalse(w_fit["clipped"])
        self.assertEqual(w_fit["visible_rect"], [10, 20, 600, 400])
        self.assertNotIn("[clipped]", format_window_row(w_fit))

        w_clip = annotate_window_clipping({"id": 1, "pid": 2, "x": 0, "y": 0, "width": 1280, "height": 1024, "class": "a", "title": "game"}, 1280, 720)
        self.assertTrue(w_clip["clipped"])
        self.assertEqual(w_clip["visible_rect"], [0, 0, 1280, 720])
        self.assertIn("[clipped]", format_window_row(w_clip))

        short_rt = Path("/tmp/short/run")
        self.assertEqual(desktop._dbus_socket_path(short_rt, 100), (short_rt / "dbus-100.sock", None))
        long_rt = Path("/tmp/" + "a" * 95 + "/run")
        fb, fb_dir = desktop._dbus_socket_path(long_rt, 100)
        try:
            self.assertIsNotNone(fb_dir)
            self.assertEqual(fb.parent, fb_dir)
            self.assertEqual(fb_dir.stat().st_mode & 0o777, 0o700)
            self.assertLessEqual(len(str(fb).encode("utf-8")), 100)
        finally:
            if fb_dir is not None:
                import shutil

                shutil.rmtree(fb_dir, ignore_errors=True)

    def test_v020_wait_pixel_change_crop_and_movewin_fit(self):
        from PIL import Image
        from cu_pkg import vision
        from cu_pkg.core import CuTimeoutError

        def png_bytes(color):
            buf = io.BytesIO()
            Image.new("RGB", (100, 100), color).save(buf, "PNG")
            return buf.getvalue()

        frames = [png_bytes((10, 10, 10)), png_bytes((10, 10, 10)), png_bytes((220, 220, 220))]
        with mock.patch("cu_pkg.vision.capture_root_png_bytes", side_effect=frames), \
             mock.patch("cu_pkg.vision.time.sleep"):
            elapsed = vision.wait_pixel_change({"display": ":99"}, timeout=2.0, interval=0.05, crop="10,10,40,40")
        self.assertGreaterEqual(elapsed, 0.0)

        same = png_bytes((10, 10, 10))
        with mock.patch("cu_pkg.vision.capture_root_png_bytes", return_value=same), \
             mock.patch("cu_pkg.vision.time.sleep"):
            with self.assertRaises(CuTimeoutError):
                vision.wait_pixel_change({"display": ":99"}, timeout=0.02, interval=0.01)
        with self.assertRaises(CuError):
            vision.wait_pixel_change({"display": ":99"}, timeout=0)
        with self.assertRaises(CuError):
            vision.wait_screen_stable({"display": ":99"}, interval=-1)

        with mock.patch("cu_pkg.input_ops.require_state", return_value={"display": ":99", "width": 1280, "height": 720}):
            with self.assertRaises(CuError):
                input_ops.cmd_wait(["--crop", "0,0,10,10", "--window", "foo"])
            with self.assertRaises(CuError):
                input_ops.cmd_wait(["--stable", "--pixel-change"])
            with mock.patch("cu_pkg.input_ops.run", return_value=mock.Mock(returncode=0, stderr="")) as m_run, \
                 mock.patch("cu_pkg.input_ops.time.sleep"), \
                 mock.patch(
                     "cu_pkg.input_ops.list_windows",
                     return_value=([{"id": 16, "x": 0, "y": 0, "width": 1280, "height": 720, "clipped": False}], 16),
                 ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    input_ops.cmd_movewin(["0x10", "--fit"])
                self.assertIn("fitted 0x10 -> 0,0 1280x720", out.getvalue())
                self.assertNotIn("still clipped", out.getvalue())
                self.assertTrue(any("-e" in call.args[0] and "0,0,0,1280,720" in call.args[0] for call in m_run.call_args_list))

            with mock.patch("cu_pkg.input_ops.run", return_value=mock.Mock(returncode=0, stderr="")), \
                 mock.patch("cu_pkg.input_ops.time.sleep"), \
                 mock.patch(
                     "cu_pkg.input_ops.list_windows",
                     return_value=([{"id": 16, "x": 0, "y": 0, "width": 1280, "height": 1024, "clipped": True}], 16),
                 ):
                out_c, err_c = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out_c), contextlib.redirect_stderr(err_c):
                    input_ops.cmd_movewin(["0x10", "--fit"])
                self.assertIn("[still clipped]", out_c.getvalue())
                self.assertIn("kept size 1280x1024", err_c.getvalue())

    def test_v021_diff_against_crop_and_audio_env(self):
        from PIL import Image, ImageDraw
        from cu_pkg import vision

        with tempfile.TemporaryDirectory() as td:
            ref_png = Path(td) / "ref.png"
            out_png = Path(td) / "out.png"
            base = Image.new("RGB", (200, 200), (20, 20, 20))
            base.save(ref_png, "PNG")

            # Change only outside crop (10..30, 10..30) -> crop (100,100,80,80) must be [unchanged]
            outside_changed = base.copy()
            ImageDraw.Draw(outside_changed).rectangle([10, 10, 30, 30], fill=(240, 240, 240))
            buf_out = io.BytesIO()
            outside_changed.save(buf_out, "PNG")

            st = {"display": ":99", "width": 200, "height": 200}
            with mock.patch.dict(os.environ, {"CU_STATE_DIR": f"{td}/s", "CU_CACHE_DIR": f"{td}/c"}, clear=False), \
                 mock.patch("cu_pkg.vision.require_state", return_value=st), \
                 mock.patch("cu_pkg.vision.capture_root_png_bytes", return_value=buf_out.getvalue()):
                s_unch = io.StringIO()
                with contextlib.redirect_stdout(s_unch):
                    vision.cmd_shot(["--diff-against", str(ref_png), "--crop", "100,100,80,80", "-o", str(out_png)])
                self.assertIn("[unchanged]", s_unch.getvalue())
                self.assertIn("crop=100,100,80,80", s_unch.getvalue())
                self.assertIn("(no output written)", s_unch.getvalue())
                self.assertFalse(out_png.exists())

            # Change inside crop at global (120..130, 140..150) -> global origin must be >= 100
            inside_changed = base.copy()
            ImageDraw.Draw(inside_changed).rectangle([120, 140, 130, 150], fill=(240, 240, 240))
            buf_in = io.BytesIO()
            inside_changed.save(buf_in, "PNG")
            with mock.patch.dict(os.environ, {"CU_STATE_DIR": f"{td}/s", "CU_CACHE_DIR": f"{td}/c"}, clear=False), \
                 mock.patch("cu_pkg.vision.require_state", return_value=st), \
                 mock.patch("cu_pkg.vision.capture_root_png_bytes", return_value=buf_in.getvalue()):
                s_chg = io.StringIO()
                with contextlib.redirect_stdout(s_chg):
                    vision.cmd_shot(["--diff-against", str(ref_png), "--crop", "100,100,80,80", "--pad", "5", "-o", str(out_png)])
                self.assertIn("origin=115,135", s_chg.getvalue())
                self.assertTrue(out_png.is_file())

        self.assertEqual(input_ops._resolve_audio_env("null"), {"SDL_AUDIODRIVER": "dummy", "PULSE_SERVER": "none"})
        with mock.patch.dict(os.environ, {"PULSE_SERVER": "unix:/run/user/1000/pulse/native"}, clear=True):
            self.assertEqual(input_ops._resolve_audio_env("host"), {"PULSE_SERVER": "unix:/run/user/1000/pulse/native"})
        with self.assertRaises(CuError):
            input_ops._resolve_audio_env("bogus")

    def test_v022_fixes_skill_path_and_api_launch_env(self):
        from cu_pkg import vision
        from cu_pkg.core import installed_skill_dir, parse_xy

        st = {"display": ":99", "width": 100, "height": 50}
        self.assertEqual(parse_xy("0", "0", st), (0, 0))
        self.assertEqual(parse_xy("99", "49", st), (99, 49))
        self.assertEqual(parse_xy("99.9", "0.5", st), (99, 0))
        for bad in (("-1", "0"), ("-0.5", "0"), ("0", "-1"), ("100", "0"), ("0", "50")):
            with self.assertRaises(CuError):
                parse_xy(*bad, st)

        with mock.patch("cu_pkg.input_ops.require_state", return_value=st):
            for fn, args in (
                (input_ops.cmd_click, ["-1", "10"]),
                (input_ops.cmd_move, ["-1", "10"]),
                (input_ops.cmd_drag, ["-1", "10", "5", "5"]),
                (input_ops.cmd_scroll, ["1", "--at", "-1,10"]),
                (input_ops.cmd_click, ["100", "10"]),
            ):
                with self.assertRaises(CuError):
                    fn(args)

        with mock.patch("cu_pkg.input_ops.require_state", return_value=st), \
             mock.patch("cu_pkg.input_ops.run", return_value=mock.Mock(returncode=0, stderr="")) as m_run, \
             mock.patch("cu_pkg.input_ops.time.sleep"):
            for val, repeat, btn in (("0.4", "1", "5"), ("1.5", "2", "5"), ("1.9", "2", "5"), ("2.5", "3", "5"), ("-0.4", "1", "4")):
                m_run.reset_mock()
                with contextlib.redirect_stdout(io.StringIO()):
                    input_ops.cmd_scroll([val])
                self.assertEqual(
                    m_run.call_args.args[0],
                    ["xdotool", "click", "--repeat", repeat, "--delay", "40", btn],
                )

        with mock.patch("cu_pkg.api.input_ops.cmd_scroll") as m_scroll:
            Session("s-scr01").scroll(1.5)
            self.assertEqual(m_scroll.call_args.args[0], ["1.5"])

        with tempfile.TemporaryDirectory() as td:
            ref_png = Path(td) / "ref.png"
            base_bytes = io.BytesIO()
            from PIL import Image

            Image.new("RGB", (80, 60), (30, 30, 30)).save(ref_png, "PNG")
            Image.new("RGB", (80, 60), (30, 30, 30)).save(base_bytes, "PNG")
            existing = Path(td) / "existing.png"
            existing.write_bytes(b"keep-me")
            nested = Path(td) / "nested" / "sub" / "out.png"
            st_shot = {"display": ":99", "width": 80, "height": 60}
            with mock.patch.dict(os.environ, {"CU_STATE_DIR": f"{td}/s", "CU_CACHE_DIR": f"{td}/c"}, clear=False), \
                 mock.patch("cu_pkg.vision.require_state", return_value=st_shot), \
                 mock.patch("cu_pkg.vision.capture_root_png_bytes", return_value=base_bytes.getvalue()):
                for target in (existing, nested):
                    out_s = io.StringIO()
                    with contextlib.redirect_stdout(out_s):
                        vision.cmd_shot(["--diff-against", str(ref_png), "-o", str(target)])
                    self.assertIn("[unchanged]", out_s.getvalue())
                    self.assertIn("(no output written)", out_s.getvalue())
                self.assertEqual(existing.read_bytes(), b"keep-me")
                self.assertFalse(nested.parent.exists())

        with tempfile.TemporaryDirectory() as td:
            ef = Path(td) / "launch.env"
            ef.write_text("PLAIN=fromfile\nONLY_FILE=1\n", encoding="utf-8")
            env_patch = {
                "CU_STATE_DIR": f"{td}/state",
                "CU_CACHE_DIR": f"{td}/cache",
                "STEAM_COMPAT_X": "yes",
                "OTHER_SECRET": "no",
            }
            fake = {"pid": 7, "cmd": "true", "window": None}
            with mock.patch.dict(os.environ, env_patch, clear=False), \
                 mock.patch("cu_pkg.api.input_ops.launch_app", return_value=fake) as m_launch:
                res = Session("s-env01").launch(
                    ["true"],
                    wait=False,
                    env_file=str(ef),
                    inherit_env=["STEAM_COMPAT_*"],
                    audio="null",
                    env={"PLAIN": "override", "PULSE_SERVER": "unix:/tmp/pulse"},
                )
                self.assertEqual(res, fake)
                extra = m_launch.call_args.kwargs["extra_env"]
                self.assertEqual(extra["STEAM_COMPAT_X"], "yes")
                self.assertEqual(extra["ONLY_FILE"], "1")
                self.assertEqual(extra["PLAIN"], "override")
                self.assertEqual(extra["SDL_AUDIODRIVER"], "dummy")
                self.assertEqual(extra["PULSE_SERVER"], "unix:/tmp/pulse")
                self.assertNotIn("OTHER_SECRET", extra)
            with mock.patch.dict(os.environ, env_patch, clear=False), \
                 mock.patch("cu_pkg.api.input_ops.launch_app", return_value=fake):
                with self.assertRaises(CuError):
                    Session("s-env02").launch(["true"], wait=False, env_file=str(Path(td) / "missing.env"))

        repo_skill = ROOT / "skills" / "computer-use"
        with tempfile.TemporaryDirectory() as td:
            with mock.patch("cu_pkg.core.sys.prefix", td):
                self.assertEqual(installed_skill_dir(), repo_skill)
            share_skill = Path(td) / "share" / "cu-headless" / "skills" / "computer-use"
            share_skill.mkdir(parents=True)
            (share_skill / "SKILL.md").write_text("---\nname: computer-use\n---\n", encoding="utf-8")
            fake_pkg = Path(td) / "site" / "cu_pkg"
            fake_pkg.mkdir(parents=True)
            fake_core = fake_pkg / "core.py"
            fake_core.write_text("", encoding="utf-8")
            with mock.patch("cu_pkg.core.__file__", str(fake_core)), mock.patch("cu_pkg.core.sys.prefix", td):
                self.assertEqual(installed_skill_dir(), share_skill)
            # Source checkout still wins even if a stale installed share path exists
            with mock.patch("cu_pkg.core.sys.prefix", td):
                self.assertEqual(installed_skill_dir(), repo_skill)

        out_sp = io.StringIO()
        with mock.patch("cu_pkg.cli.installed_skill_dir", return_value=repo_skill), contextlib.redirect_stdout(out_sp):
            cli.cmd_skill_path([])
        self.assertEqual(out_sp.getvalue().strip(), str(repo_skill))
        with self.assertRaises(CuError):
            cli.cmd_skill_path(["extra"])
        r_sp = subprocess.run([str(ROOT / "cu-headless"), "skill-path"], capture_output=True, text=True, check=True)
        self.assertEqual(Path(r_sp.stdout.strip()), repo_skill)
        self.assertTrue((Path(r_sp.stdout.strip()) / "SKILL.md").is_file())

    def test_v023_diff_against_cropped_reference(self):
        from PIL import Image, ImageDraw
        from cu_pkg import vision

        with tempfile.TemporaryDirectory() as td:
            full = Image.new("RGB", (200, 200), (20, 20, 20))
            ref_crop = Path(td) / "ref_crop.png"
            full.crop((100, 100, 180, 180)).save(ref_crop, "PNG")
            wrong_ref = Path(td) / "wrong.png"
            Image.new("RGB", (50, 50), (0, 0, 0)).save(wrong_ref, "PNG")
            out_png = Path(td) / "out.png"
            st = {"display": ":99", "width": 200, "height": 200}

            def shot_bytes(img, args):
                buf = io.BytesIO()
                img.save(buf, "PNG")
                out_s = io.StringIO()
                with mock.patch.dict(os.environ, {"CU_STATE_DIR": f"{td}/s", "CU_CACHE_DIR": f"{td}/c"}, clear=False), \
                     mock.patch("cu_pkg.vision.require_state", return_value=st), \
                     mock.patch("cu_pkg.vision.capture_root_png_bytes", return_value=buf.getvalue()):
                    with contextlib.redirect_stdout(out_s):
                        vision.cmd_shot(args)
                return out_s.getvalue()

            s_unch = shot_bytes(
                full,
                ["--diff-against", str(ref_crop), "--crop", "100,100,80,80", "-o", str(out_png)],
            )
            self.assertIn("[unchanged]", s_unch)
            self.assertIn("crop=100,100,80,80", s_unch)
            self.assertFalse(out_png.exists())

            inside = full.copy()
            ImageDraw.Draw(inside).rectangle([120, 140, 130, 150], fill=(240, 240, 240))
            s_chg = shot_bytes(
                inside,
                ["--diff-against", str(ref_crop), "--crop", "100,100,80,80", "--pad", "5", "-o", str(out_png)],
            )
            self.assertIn("origin=115,135", s_chg)
            self.assertTrue(out_png.is_file())
            before_bytes = out_png.read_bytes()

            outside = full.copy()
            ImageDraw.Draw(outside).rectangle([10, 10, 30, 30], fill=(240, 240, 240))
            s_out = shot_bytes(
                outside,
                ["--diff-against", str(ref_crop), "--crop", "100,100,80,80", "-o", str(out_png)],
            )
            self.assertIn("[unchanged]", s_out)
            self.assertEqual(out_png.read_bytes(), before_bytes)
            self.assertEqual(list(Path(td).rglob("last-shot.png")), [])

            with self.assertRaises(CuError) as cm:
                shot_bytes(full, ["--diff-against", str(wrong_ref), "--crop", "100,100,80,80"])
            self.assertIn("does not match display 200x200", cm.exception.msg)
            self.assertIn("--crop origin/region (80x80)", cm.exception.msg)
            with self.assertRaises(CuError) as cm2:
                shot_bytes(full, ["--diff-against", str(wrong_ref)])
            self.assertIn("full-display reference", cm2.exception.msg)
            self.assertIn("same --crop SPEC", cm2.exception.msg)

    def test_cli_version(self):
        import re

        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), __version__)
        for bin_name in ("cu-headless", "cu"):
            r = subprocess.run([str(ROOT / bin_name), "--version"], capture_output=True, text=True, check=True)
            self.assertIn(__version__, r.stdout)

    def test_cli_trailing_session_error_format(self):
        err_buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["cu-headless", "status", "-s", "foo"]), contextlib.redirect_stderr(err_buf):
            with self.assertRaises(SystemExit) as cm:
                cli.main()
        self.assertEqual(cm.exception.code, 1)
        msg = err_buf.getvalue()
        self.assertIn("pass -s/--session before the subcommand", msg)
        self.assertNotIn(") (", msg)


if __name__ == "__main__":
    unittest.main()
