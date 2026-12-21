"""Isolated AT-SPI accessibility tree indexing and semantic actions (GTK3/GTK4/Qt/Chromium)."""
from __future__ import annotations

import json
import os
import re
import time
import warnings
from collections import Counter, deque

from .core import CuError, CuTimeoutError, DEFAULT_MAX_NODES, atomic_write_text, die, iso_env, list_windows, parse_positive_int, paths, require_state, warn

IGNORED_APPS = {"xdg-desktop-portal-gtk", "gnome-shell"}

INTERACTIVE_ROLES = {
    "push button",
    "button",
    "toggle button",
    "check box",
    "radio button",
    "text",
    "entry",
    "password text",
    "spin button",
    "combo box",
    "menu",
    "menu item",
    "check menu item",
    "radio menu item",
    "page tab",
    "link",
    "list item",
    "tree item",
    "slider",
    "table cell",
    "icon",
}

TEXT_ROLES = {"text", "entry", "password text", "spin button"}
WINDOW_ROLES = {"frame", "dialog", "window", "alert"}
CONTAINER_ROLES = {
    "panel",
    "filler",
    "section",
    "grouping",
    "scroll pane",
    "viewport",
    "split pane",
    "tool bar",
    "status bar",
    "document web",
    "root pane",
    "layered pane",
    "page tab list",
    "menu bar",
    "scroll bar",
}
NOISE_ACTIONS = {"showcontextmenu", "set focus"}
STRONG_ACTIONS = {"click", "press", "activate", "toggle", "open"}
SKIP_LABEL_ACTION_PREFIXES = ("clipboard.", "selection.", "link.", "menu.popup")
PREFERRED_ACTIONS = ("click", "press", "activate", "dodefault", "toggle", "open")


def classify_interactive(role: str, actions: list[str]) -> tuple[bool, list[str]]:
    """Filter noise actions and classify whether a node should receive a ref."""
    effective_acts = [a for a in actions if a.lower() not in NOISE_ACTIONS]
    has_strong_action = any(a.lower() in STRONG_ACTIONS for a in effective_acts)
    is_interactive = role in INTERACTIVE_ROLES or (
        role not in WINDOW_ROLES
        and role != "label"
        and (has_strong_action if role in CONTAINER_ROLES else bool(effective_acts))
    )
    return is_interactive, effective_acts


def load_atspi(st: dict):
    """Inject isolated display/D-Bus/AT-SPI env before importing gi.repository.Atspi."""
    if not st.get("a11y") or not st.get("atspi_addr"):
        die("isolated AT-SPI is not enabled for this session; run `cu restart` (without --no-a11y)")
    env = iso_env(st)
    for k in (
        "DISPLAY",
        "DBUS_SESSION_BUS_ADDRESS",
        "AT_SPI_BUS_ADDRESS",
        "ACCESSIBILITY_ENABLED",
        "GTK_A11Y",
        "QT_ACCESSIBILITY",
        "QT_LINUX_ACCESSIBILITY_ALWAYS_ON",
        "NO_AT_BRIDGE",
        "XAUTHORITY",
    ):
        if k in env:
            os.environ[k] = env[k]
        else:
            os.environ.pop(k, None)
    warnings.filterwarnings("ignore", category=DeprecationWarning)
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
    except Exception as e:
        die(f"failed to load AT-SPI (gi.repository.Atspi): {e}")
    return Atspi


def _safe_str(fn, default: str = "") -> str:
    try:
        val = fn()
        return val if isinstance(val, str) else default
    except Exception:
        return default


def _get_extents(Atspi, node, coord_type=None) -> tuple[int, int, int, int] | None:
    try:
        comp = node.get_component_iface()
        if not comp:
            return None
        ct = Atspi.CoordType.SCREEN if coord_type is None else coord_type
        r = comp.get_extents(ct)
        if r.x < -100000 or r.y < -100000 or r.width <= 0 or r.height <= 0:
            return None
        return (int(r.x), int(r.y), int(r.width), int(r.height))
    except Exception:
        return None


def match_x11_window(
    x11_wins: list[dict],
    app_pid: int,
    win_name: str,
    win_size: tuple[int, int] | None,
) -> dict | None:
    """Match an AT-SPI top-level window to an X11 window entry."""
    if app_pid > 0 and win_name:
        hits = [w for w in x11_wins if w.get("pid") == app_pid and w.get("title") == win_name]
        if len(hits) == 1:
            return hits[0]
    if app_pid > 0 and win_size:
        ww, wh = win_size
        hits = [
            w for w in x11_wins
            if w.get("pid") == app_pid
            and abs(int(w.get("width", 0)) - ww) <= 4
            and abs(int(w.get("height", 0)) - wh) <= 4
        ]
        if len(hits) == 1:
            return hits[0]
    if win_name and win_size:
        ww, wh = win_size
        hits = [
            w for w in x11_wins
            if w.get("title") == win_name
            and abs(int(w.get("width", 0)) - ww) <= 4
            and abs(int(w.get("height", 0)) - wh) <= 4
            and (app_pid <= 0 or w.get("pid") in (0, None, app_pid))
        ]
        if len(hits) == 1:
            return hits[0]
    return None


def _resolve_gtk4_window_offset(
    Atspi,
    win_node,
    app_pid: int,
    win_name: str,
    x11_wins: list[dict],
) -> tuple[int, int] | None:
    """Reconstruct screen origin offset from CoordType.WINDOW + X11 window position."""
    win_wext = _get_extents(Atspi, win_node, Atspi.CoordType.WINDOW)
    if not win_wext:
        return None
    base_x, base_y, win_w, win_h = win_wext
    checked = 0
    has_delta = False
    queue = deque([win_node])
    while queue and checked < 25:
        cur = queue.popleft()
        wext = _get_extents(Atspi, cur, Atspi.CoordType.WINDOW)
        if wext:
            checked += 1
            if wext[0] != base_x or wext[1] != base_y:
                has_delta = True
                break
        try:
            cnt = min(cur.get_child_count(), 12)
            for i in range(cnt):
                c = cur.get_child_at_index(i)
                if c:
                    queue.append(c)
        except Exception:
            continue
    if not has_delta:
        return None
    matched = match_x11_window(x11_wins, app_pid, win_name, (win_w, win_h))
    if not matched:
        return None
    return (int(matched["x"]) - base_x, int(matched["y"]) - base_y)


def _action_name(ai, k: int) -> str:
    # In PyGObject Atspi 2.0, Action exposes get_action_name(k) while Accessible exposes get_name()
    for fn_name in ("get_action_name", "get_name"):
        fn = getattr(ai, fn_name, None)
        if not fn:
            continue
        try:
            name = fn(k)
            if isinstance(name, str) and name:
                return name
        except TypeError:
            continue
        except Exception:
            break
    return ""


def _get_actions(node, role: str) -> list[str]:
    try:
        ai = node.get_action_iface()
        if not ai:
            return []
        count = ai.get_n_actions()
        acts = []
        for k in range(count):
            name = _action_name(ai, k)
            if not name:
                continue
            if role == "label" and name.startswith(SKIP_LABEL_ACTION_PREFIXES):
                continue
            acts.append(name)
        return acts
    except Exception:
        return []


def _get_text_value(node, role: str) -> str:
    if role not in TEXT_ROLES:
        return ""
    try:
        ti = node.get_text_iface()
        if not ti:
            return ""
        n = ti.get_character_count()
        if n <= 0:
            return ""
        return ti.get_text(0, min(n, 80)).replace("\n", "\\n")
    except Exception:
        return ""


def _is_showing(Atspi, node) -> bool:
    try:
        ss = node.get_state_set()
        return bool(ss and ss.contains(Atspi.StateType.SHOWING))
    except Exception:
        return True


def _detect_gtk4_relative_origin(Atspi, win_node, win_ext: tuple[int, int, int, int] | None) -> bool:
    """Detect toolkits (GTK4 on X11) that report (0, 0) screen origin for window and all children."""
    if not win_ext or (win_ext[0] != 0 or win_ext[1] != 0):
        return False
    checked = 0
    nonzero = 0
    queue = deque([win_node])
    while queue and checked < 25:
        cur = queue.popleft()
        ext = _get_extents(Atspi, cur)
        if ext:
            checked += 1
            if ext[0] != 0 or ext[1] != 0:
                nonzero += 1
                break
        try:
            cnt = min(cur.get_child_count(), 12)
            for i in range(cnt):
                c = cur.get_child_at_index(i)
                if c:
                    queue.append(c)
        except Exception:
            continue
    return checked >= 2 and nonzero == 0


def collect_ax_tree(
    st: dict,
    app_pattern: str | None = None,
    window_pattern: str | None = None,
    max_depth: int = 16,
    interactive_only: bool = False,
    show_all: bool = False,
    save_cache: bool = True,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> dict:
    Atspi = load_atspi(st)
    app_re = re.compile(app_pattern, re.IGNORECASE) if app_pattern else None
    win_re = re.compile(window_pattern, re.IGNORECASE) if window_pattern else None

    desktop = Atspi.get_desktop(0)
    try:
        app_count = desktop.get_child_count()
    except Exception:
        app_count = 0
    if app_count < 0:
        die("AT-SPI failed to list applications; check `cu logs atspi`")

    refs: dict[str, dict] = {}
    apps_out: list[dict] = []
    next_ref = 1
    x11_wins_cache: list[dict] | None = None
    visited_nodes = 0
    truncated = False

    def get_x11_wins() -> list[dict]:
        nonlocal x11_wins_cache
        if x11_wins_cache is None:
            try:
                rows, _ = list_windows(st)
                x11_wins_cache = rows
            except Exception:
                x11_wins_cache = []
        return x11_wins_cache

    def walk(
        node,
        path: list[int],
        depth: int,
        app_name: str,
        app_pid: int,
        win_name: str,
        relative_coords: bool,
        gtk4_offset: tuple[int, int] | None,
    ) -> list[dict]:
        nonlocal next_ref, visited_nodes, truncated
        if visited_nodes >= max_nodes:
            truncated = True
            return []
        visited_nodes += 1
        if depth > max_depth:
            return []
        role = _safe_str(node.get_role_name, "unknown")
        name = _safe_str(node.get_name, "").strip()
        showing = _is_showing(Atspi, node)
        if not show_all and not showing and role != "application":
            return []

        ext = _get_extents(Atspi, node)
        if role in WINDOW_ROLES and depth == 1:
            win_name = name or win_name
            if _detect_gtk4_relative_origin(Atspi, node, ext):
                offset = _resolve_gtk4_window_offset(Atspi, node, app_pid, win_name, get_x11_wins())
                if offset is not None:
                    gtk4_offset = offset
                    relative_coords = False
                else:
                    gtk4_offset = None
                    relative_coords = True
        if gtk4_offset is not None:
            wext = _get_extents(Atspi, node, Atspi.CoordType.WINDOW)
            if wext:
                sx = wext[0] + gtk4_offset[0]
                sy = wext[1] + gtk4_offset[1]
                if -10000 <= sx < 100000 and -10000 <= sy < 100000:
                    ext = (sx, sy, wext[2], wext[3])
                else:
                    ext = None
            else:
                ext = None

        acts = _get_actions(node, role)
        is_interactive, effective_acts = classify_interactive(role, acts)
        value = _get_text_value(node, role)

        # Assign refs in pre-order so [ref=1], [ref=2]... increase cleanly top-down
        bbox_valid = bool(ext and not relative_coords)
        ref_id = None
        if is_interactive:
            ref_id = str(next_ref)
            next_ref += 1
            refs[ref_id] = {
                "ref": int(ref_id),
                "path": path,
                "app": app_name,
                "window": win_name,
                "role": role,
                "name": name,
                "value": value,
                "actions": effective_acts,
                "bbox": [ext[0], ext[1], ext[2], ext[3]] if bbox_valid and ext else None,
                "bbox_valid": bbox_valid,
                "center": [ext[0] + ext[2] // 2, ext[1] + ext[3] // 2] if bbox_valid and ext else None,
            }

        children_out: list[dict] = []
        try:
            cnt = node.get_child_count()
        except Exception:
            cnt = 0
        for idx in range(cnt):
            if truncated:
                break
            try:
                child = node.get_child_at_index(idx)
            except Exception:
                child = None
            if child is not None:
                children_out.extend(
                    walk(child, path + [idx], depth + 1, app_name, app_pid, win_name, relative_coords, gtk4_offset)
                )

        keep = (
            role in WINDOW_ROLES
            or is_interactive
            or bool(value)
            or (not interactive_only and bool(name) and role != "application")
        )
        if not keep:
            return children_out

        item: dict = {"role": role, "name": name}
        if value:
            item["value"] = value
        if not showing:
            item["hidden"] = True
        if effective_acts:
            item["actions"] = effective_acts
        if ext:
            item["size"] = [ext[2], ext[3]]
            if bbox_valid:
                item["bbox"] = [ext[0], ext[1], ext[2], ext[3]]
                item["center"] = [ext[0] + ext[2] // 2, ext[1] + ext[3] // 2]
        if relative_coords and role in WINDOW_ROLES:
            item["coords"] = "relative"
        if ref_id is not None:
            item["ref"] = int(ref_id)
        if children_out:
            item["children"] = children_out
        return [item]

    for a_idx in range(app_count):
        if truncated:
            break
        try:
            app_node = desktop.get_child_at_index(a_idx)
        except Exception:
            app_node = None
        if not app_node:
            continue
        app_name = _safe_str(app_node.get_name, "").strip()
        if app_name in IGNORED_APPS:
            continue
        if app_re and not app_re.search(app_name):
            continue
        try:
            w_count = app_node.get_child_count()
        except Exception:
            w_count = 0
        if w_count <= 0:
            continue

        try:
            app_pid = int(app_node.get_process_id() or 0)
        except Exception:
            app_pid = 0
        win_items: list[dict] = []
        for w_idx in range(w_count):
            if truncated:
                break
            try:
                win_node = app_node.get_child_at_index(w_idx)
            except Exception:
                win_node = None
            if not win_node:
                continue
            w_title = _safe_str(win_node.get_name, "").strip()
            if win_re and not win_re.search(w_title):
                continue
            win_items.extend(walk(win_node, [a_idx, w_idx], 1, app_name, app_pid, w_title, False, None))

        if win_items:
            apps_out.append({"app": app_name, "windows": win_items})

    result: dict = {"display": st["display"], "apps": apps_out, "refs": refs, "truncated": truncated}
    if truncated:
        result["max_nodes"] = max_nodes
    if save_cache:
        atomic_write_text(paths().ax_cache_file, json.dumps(result, ensure_ascii=False, indent=1))
    return result


def format_ax_tree(data: dict) -> str:
    if not data["apps"]:
        if data.get("truncated"):
            return (
                "(no accessible windows)\n"
                f"... [truncated at {data.get('max_nodes', DEFAULT_MAX_NODES)} nodes; "
                "narrow with --app/--window/--depth or raise --max-nodes]"
            )
        return "(no accessible windows)"
    lines: list[str] = []

    def emit(node: dict, indent: int):
        pad = "  " * indent
        parts: list[str] = []
        if "ref" in node:
            parts.append(f"[ref={node['ref']}]")
        parts.append(node["role"])
        if node.get("name"):
            parts.append(f'"{node["name"]}"')
        if node.get("value"):
            parts.append(f'val="{node["value"]}"')
        if node.get("bbox"):
            x, y, w, h = node["bbox"]
            parts.append(f"@{x},{y} {w}x{h}")
        elif node.get("size"):
            w, h = node["size"]
            parts.append(f"({w}x{h})")
        if node.get("coords") == "relative":
            parts.append("[rel-coords]")
        if node.get("hidden"):
            parts.append("[hidden]")
        if node.get("actions"):
            parts.append(f"acts={','.join(node['actions'][:4])}")
        lines.append(pad + " ".join(parts))
        for ch in node.get("children", ()):
            emit(ch, indent + 1)

    for app in data["apps"]:
        lines.append(f"app {app['app']}")
        for win in app["windows"]:
            emit(win, 1)
    if data.get("truncated"):
        lines.append(
            f"... [truncated at {data.get('max_nodes', DEFAULT_MAX_NODES)} nodes; "
            "narrow with --app/--window/--depth or raise --max-nodes]"
        )
    return "\n".join(lines)


def load_ax_cache() -> dict:
    fp = paths().ax_cache_file
    if not fp.exists():
        die("no AT-SPI cache found; run `cu ax` first")
    try:
        return json.loads(fp.read_text(encoding="utf-8"))
    except Exception as e:
        die(f"failed to read AT-SPI cache: {e}")


def resolve_ref(
    st: dict,
    ref_id: int | None = None,
    text_query: str | None = None,
    nth: int | None = None,
) -> dict:
    if ref_id is not None:
        if nth is not None:
            die("--nth can only be used with --text")
        cache = load_ax_cache()
        if cache.get("display") != st.get("display"):
            die(f"AT-SPI cache belongs to {cache.get('display')} (current {st.get('display')}); run `cu ax` again")
        entry = cache.get("refs", {}).get(str(ref_id))
        if not entry:
            die(f"ref={ref_id} not found; run `cu ax` again")
        return entry
    if text_query is not None:
        if not text_query:
            die("--text cannot be empty")
        data = collect_ax_tree(st, interactive_only=True, save_cache=False)
        needle = text_query.lower()
        matches = [
            entry
            for entry in data["refs"].values()
            if needle in (entry.get("name") or "").lower() or needle in (entry.get("value") or "").lower()
        ]
        if not matches:
            die(f"no accessible widget matching text: {text_query!r}")
        if nth is not None:
            if nth < 1 or nth > len(matches):
                die(f"--nth {nth} out of range (found {len(matches)} match(es) for {text_query!r})")
            return matches[nth - 1]
        if len(matches) > 1:
            preview = ", ".join(
                f"#{i}:{m.get('role')}({m.get('name') or m.get('value')!r})"
                for i, m in enumerate(matches[:5], 1)
            )
            warn(f"{len(matches)} widgets matched {text_query!r}; using #1 ({preview}). Pass --nth 1..{len(matches)} to disambiguate.")
        return matches[0]
    die("provide --ref or --text")


def _search_node_fallback(node, role: str, name: str, max_depth: int = 18, limit: int = 10) -> list:
    hits: list = []
    queue = deque([(node, 0)])
    while queue:
        cur, depth = queue.popleft()
        if depth > max_depth:
            continue
        if _safe_str(cur.get_role_name) == role and _safe_str(cur.get_name).strip() == name:
            hits.append(cur)
            if len(hits) >= limit:
                break
        try:
            cnt = cur.get_child_count()
        except Exception:
            cnt = 0
        for i in range(cnt):
            try:
                c = cur.get_child_at_index(i)
            except Exception:
                c = None
            if c:
                queue.append((c, depth + 1))
    return hits


def resolve_node_by_entry(Atspi, entry: dict):
    desktop = Atspi.get_desktop(0)
    cur = desktop
    ok = True
    for idx in entry.get("path", []):
        try:
            nxt = cur.get_child_at_index(idx)
        except Exception:
            nxt = None
        if not nxt:
            ok = False
            break
        cur = nxt
    if ok and _safe_str(cur.get_role_name) == entry.get("role") and _safe_str(cur.get_name).strip() == entry.get("name"):
        return cur

    # Refuse fuzzy fallback for unnamed widgets to avoid acting on the wrong element
    target_name = entry.get("name", "")
    if not target_name:
        return None

    target_app = entry.get("app", "")
    target_win = entry.get("window", "")
    try:
        cnt = desktop.get_child_count()
    except Exception:
        cnt = 0
    for i in range(cnt):
        try:
            app_node = desktop.get_child_at_index(i)
        except Exception:
            continue
        if not app_node or _safe_str(app_node.get_name).strip() != target_app:
            continue
        if target_win:
            try:
                wc = app_node.get_child_count()
            except Exception:
                wc = 0
            for j in range(wc):
                try:
                    win_node = app_node.get_child_at_index(j)
                except Exception:
                    continue
                if win_node and _safe_str(win_node.get_name).strip() == target_win:
                    hits = _search_node_fallback(win_node, entry.get("role", ""), target_name)
                    if hits:
                        if len(hits) > 1:
                            warn(
                                f"ref={entry.get('ref')} path changed; {len(hits)} nodes matched "
                                f"role={entry.get('role')!r} name={target_name!r}, using first match — "
                                f"run `cu ax` to refresh refs"
                            )
                        return hits[0]
        else:
            hits = _search_node_fallback(app_node, entry.get("role", ""), target_name)
            if hits:
                if len(hits) > 1:
                    warn(
                        f"ref={entry.get('ref')} path changed; {len(hits)} nodes matched "
                        f"role={entry.get('role')!r} name={target_name!r}, using first match — "
                        f"run `cu ax` to refresh refs"
                    )
                return hits[0]
    return None


def do_ax_action(st: dict, entry: dict, action_name: str | None = None) -> str:
    Atspi = load_atspi(st)
    node = resolve_node_by_entry(Atspi, entry)
    if not node:
        die(f"could not locate accessible node for ref={entry.get('ref')}; run `cu ax` again")

    if action_name == "focus":
        try:
            comp = node.get_component_iface()
            if not comp:
                die(f"ref={entry.get('ref')} does not support focus interface")
            if not comp.grab_focus():
                die(f"ref={entry.get('ref')} grab_focus returned False")
            return "focus"
        except CuError:
            raise
        except Exception as e:
            die(f"focus failed: {e}")

    try:
        ai = node.get_action_iface()
        if not ai:
            die(f"ref={entry.get('ref')} does not support AT-SPI Action")
        count = ai.get_n_actions()
    except CuError:
        raise
    except Exception as e:
        die(f"failed to query Action interface: {e}")
    if count <= 0:
        die(f"ref={entry.get('ref')} has no available actions")
    available = [(k, _action_name(ai, k)) for k in range(count)]

    chosen = None
    if action_name:
        for k, name in available:
            if name.lower() == action_name.lower():
                chosen = (k, name)
                break
        if chosen is None:
            names = ", ".join(n for _, n in available)
            die(f"ref={entry.get('ref')} does not support action {action_name!r} (available: {names})")
    else:
        for pref in PREFERRED_ACTIONS:
            for k, name in available:
                if name.lower() == pref:
                    chosen = (k, name)
                    break
            if chosen:
                break
        if chosen is None:
            non_noise = [(k, name) for k, name in available if name.lower() not in NOISE_ACTIONS]
            if not non_noise:
                names = ", ".join(n for _, n in available)
                die(f"ref={entry.get('ref')} only exposes non-primary actions ({names}); pass action name explicitly")
            chosen = non_noise[0]

    try:
        ok = ai.do_action(chosen[0])
    except Exception as e:
        die(f"AT-SPI do_action({chosen[1]}) raised: {e}")
    if not ok:
        die(f"AT-SPI do_action({chosen[1]}) returned False")
    return chosen[1]


def _flatten_ax_nodes(data: dict, interactive_only: bool = False) -> list[dict]:
    """Flatten an AX tree or its refs dict into comparable node entries."""
    out: list[dict] = []
    if interactive_only:
        for entry in data.get("refs", {}).values():
            out.append(
                {
                    "app": entry.get("app", ""),
                    "window": entry.get("window", ""),
                    "role": entry.get("role", ""),
                    "name": entry.get("name", ""),
                    "value": entry.get("value", ""),
                    "ref": entry.get("ref"),
                    "bbox": entry.get("bbox"),
                    "center": entry.get("center"),
                }
            )
        return out

    def walk(node: dict, app_name: str, win_name: str):
        role = node.get("role", "")
        name = node.get("name", "")
        val = node.get("value", "")
        cur_win = name if role in WINDOW_ROLES and name else win_name
        if name or val or "ref" in node:
            item: dict = {
                "app": app_name,
                "window": cur_win,
                "role": role,
                "name": name,
                "value": val,
            }
            if "ref" in node:
                item["ref"] = node["ref"]
            if "bbox" in node:
                item["bbox"] = node["bbox"]
            if "center" in node:
                item["center"] = node["center"]
            out.append(item)
        for ch in node.get("children", ()):
            walk(ch, app_name, cur_win)

    for app in data.get("apps", ()):
        app_name = app.get("app", "")
        for win in app.get("windows", ()):
            walk(win, app_name, win.get("name", ""))
    return out


def find_ax_matches(data: dict, pattern: re.Pattern, interactive_only: bool = False) -> list[dict]:
    """Return nodes whose name, value, or role matches `pattern`."""
    hits: list[dict] = []
    for item in _flatten_ax_nodes(data, interactive_only=interactive_only):
        if (
            pattern.search(item.get("name", ""))
            or pattern.search(item.get("value", ""))
            or pattern.search(item.get("role", ""))
        ):
            hits.append(item)
    return hits


def wait_ax(
    st: dict,
    pattern: str,
    *,
    app_pattern: str | None = None,
    window_pattern: str | None = None,
    interactive_only: bool = False,
    timeout: float = 10.0,
    interval: float = 0.25,
) -> list[dict]:
    """Poll the isolated AT-SPI tree until a node matches `pattern`, then persist the ref cache."""
    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        die(f"invalid regex {pattern!r}: {e}")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            data = collect_ax_tree(
                st,
                app_pattern=app_pattern,
                window_pattern=window_pattern,
                interactive_only=interactive_only,
                save_cache=False,
            )
        except re.error as e:
            die(f"invalid regex: {e}")
        hits = find_ax_matches(data, regex, interactive_only=interactive_only)
        if hits:
            atomic_write_text(paths(st.get("session")).ax_cache_file, json.dumps(data, ensure_ascii=False, indent=1))
            return hits
        rem = deadline - time.monotonic()
        if rem > 0:
            time.sleep(min(interval, rem))
    raise CuTimeoutError(f"timed out waiting for accessible node matching {pattern!r} ({timeout}s)")


def compute_ax_diff(prev_data: dict | None, curr_data: dict, interactive_only: bool = False) -> dict:
    """Compute a multiset diff of accessible nodes between previous and current AX snapshots."""
    curr_nodes = _flatten_ax_nodes(curr_data, interactive_only=interactive_only)
    if prev_data is None:
        res_base: dict = {
            "baseline": True,
            "unchanged": False,
            "added": curr_nodes,
            "removed": [],
            "display": curr_data.get("display"),
        }
        if curr_data.get("truncated"):
            res_base["truncated"] = True
            res_base["max_nodes"] = curr_data.get("max_nodes", DEFAULT_MAX_NODES)
        return res_base

    def fp(item: dict) -> tuple[str, str, str, str, str]:
        return (
            item.get("app", ""),
            item.get("window", ""),
            item.get("role", ""),
            item.get("name", ""),
            item.get("value", ""),
        )

    prev_nodes = _flatten_ax_nodes(prev_data, interactive_only=interactive_only)
    prev_counts = Counter(fp(n) for n in prev_nodes)
    added: list[dict] = []
    for item in curr_nodes:
        key = fp(item)
        if prev_counts[key] > 0:
            prev_counts[key] -= 1
        else:
            added.append(item)

    curr_counts = Counter(fp(n) for n in curr_nodes)
    removed: list[dict] = []
    for item in prev_nodes:
        key = fp(item)
        if curr_counts[key] > 0:
            curr_counts[key] -= 1
        else:
            removed.append(item)

    res_diff: dict = {
        "baseline": False,
        "unchanged": not added and not removed,
        "added": added,
        "removed": removed,
        "display": curr_data.get("display"),
    }
    if curr_data.get("truncated") or (prev_data and prev_data.get("truncated")):
        res_diff["truncated"] = True
        res_diff["max_nodes"] = curr_data.get("max_nodes") or prev_data.get("max_nodes", DEFAULT_MAX_NODES)
    return res_diff


def _format_flat_node(prefix: str, item: dict) -> str:
    parts = [prefix]
    if item.get("ref") is not None:
        parts.append(f"[ref={item['ref']}]")
    parts.append(item.get("role", ""))
    if item.get("name"):
        parts.append(f'"{item["name"]}"')
    if item.get("value"):
        parts.append(f'val="{item["value"]}"')
    if item.get("bbox"):
        x, y, w, h = item["bbox"]
        parts.append(f"@{x},{y} {w}x{h}")
    return " ".join(parts)


def format_ax_diff(diff: dict) -> str:
    if diff.get("unchanged"):
        msg = "[unchanged] ax"
        if diff.get("truncated"):
            msg += (
                f"\n... [truncated at {diff.get('max_nodes', DEFAULT_MAX_NODES)} nodes; "
                "diff may be incomplete]"
            )
        return msg
    lines: list[str] = []
    if diff.get("baseline"):
        lines.append("[baseline] ax")
    for item in diff.get("added", ()):
        lines.append(_format_flat_node("+", item))
    removed = diff.get("removed", ())
    for item in removed[:20]:
        lines.append(_format_flat_node("-", item))
    if len(removed) > 20:
        lines.append(f"- ... (+{len(removed) - 20} more removed)")
    if diff.get("truncated"):
        lines.append(
            f"... [truncated at {diff.get('max_nodes', DEFAULT_MAX_NODES)} nodes; "
            "diff may be incomplete]"
        )
    return "\n".join(lines) if lines else "[unchanged] ax"


def cmd_ax(args: list[str]):
    st = require_state()
    app_pattern = None
    window_pattern = None
    max_depth = 16
    max_nodes = DEFAULT_MAX_NODES
    interactive_only = False
    show_all = False
    as_json = False
    as_diff = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--app":
            if i + 1 >= len(args):
                die("--app requires a value")
            app_pattern = args[i + 1]
            i += 2
        elif a == "--window":
            if i + 1 >= len(args):
                die("--window requires a value")
            window_pattern = args[i + 1]
            i += 2
        elif a == "--depth":
            if i + 1 >= len(args):
                die("--depth requires a value")
            max_depth = parse_positive_int(args[i + 1], "--depth")
            i += 2
        elif a == "--max-nodes":
            if i + 1 >= len(args):
                die("--max-nodes requires a value")
            max_nodes = parse_positive_int(args[i + 1], "--max-nodes")
            i += 2
        elif a == "--interactive":
            interactive_only = True
            i += 1
        elif a == "--all":
            show_all = True
            i += 1
        elif a == "--diff":
            as_diff = True
            i += 1
        elif a == "--json":
            as_json = True
            i += 1
        else:
            die(
                f"unknown option {a} (usage: cu-headless ax [--app REGEX] [--window REGEX] "
                "[--depth N] [--max-nodes N] [--interactive] [--all] [--diff] [--json])"
            )

    prev_data = None
    if as_diff:
        fp = paths(st.get("session")).ax_cache_file
        if fp.exists():
            try:
                cand = json.loads(fp.read_text(encoding="utf-8"))
                if cand.get("display") == st.get("display"):
                    prev_data = cand
            except Exception:
                prev_data = None

    try:
        data = collect_ax_tree(
            st,
            app_pattern=app_pattern,
            window_pattern=window_pattern,
            max_depth=max_depth,
            interactive_only=interactive_only,
            show_all=show_all,
            max_nodes=max_nodes,
        )
    except re.error as e:
        die(f"invalid regex: {e}")

    if as_diff:
        diff = compute_ax_diff(prev_data, data, interactive_only=interactive_only)
        if as_json:
            print(json.dumps(diff, ensure_ascii=False))
            return
        print(format_ax_diff(diff))
        return

    if as_json:
        print(json.dumps(data, ensure_ascii=False))
        return
    print(format_ax_tree(data))


def cmd_act(args: list[str]):
    st = require_state()
    if not args:
        die("usage: cu act <ref> [action]  e.g. cu act 3 click | cu act 3 focus")
    ref_id = parse_positive_int(args[0], "ref")
    action_name = args[1] if len(args) > 1 else None
    entry = resolve_ref(st, ref_id=ref_id)
    done = do_ax_action(st, entry, action_name=action_name)
    print(f"acted ref={ref_id} action={done} role={entry.get('role')} name={entry.get('name')!r}")
