"""Vision tools: screenshots, unified Pillow scaling, global coordinate grid, frame diff, stability wait, hostshot, OCR."""
from __future__ import annotations

import io
import math
import os
import re
import struct
import subprocess
import time
from pathlib import Path

from .core import (
    MAX_AUTO_SHOTS,
    CuTimeoutError,
    atomic_write_bytes,
    die,
    iso_env,
    list_windows,
    parse_positive_float,
    parse_positive_int,
    paths,
    require_state,
    run,
    warn,
    wid_hex,
)


def png_size(path: Path) -> tuple[int | None, int | None]:
    try:
        with path.open("rb") as f:
            b = f.read(24)
    except OSError:
        return None, None
    if len(b) < 24 or b[:8] != b"\x89PNG\r\n\x1a\n":
        return None, None
    w, h = struct.unpack(">II", b[16:24])
    return w, h


def prune_auto_shots(limit: int = MAX_AUTO_SHOTS):
    shots_dir = paths().shots_dir
    try:
        files = sorted(
            [fp for fp in shots_dir.iterdir() if fp.is_file() and re.match(r"^(shot|host)-\d+\.png$", fp.name)],
            key=lambda fp: fp.stat().st_mtime,
        )
        for old in files[:-limit]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


def parse_crop_box(spec: str) -> tuple[int, int, int, int]:
    """Parse x,y,w,h or WxH+X+Y crop spec into (x, y, w, h)."""
    if "," in spec:
        parts = [p.strip() for p in spec.split(",")]
        if len(parts) != 4:
            die(f"invalid crop spec: {spec} (expected x,y,w,h or WxH+X+Y)")
        try:
            x, y, w, h = (int(p) for p in parts)
        except ValueError:
            die(f"invalid crop spec: {spec}")
    else:
        m = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", spec.strip())
        if not m:
            die(f"invalid crop spec: {spec} (expected x,y,w,h or WxH+X+Y)")
        w, h, x, y = (int(g) for g in m.groups())
    if w <= 0 or h <= 0:
        die(f"crop width and height must be positive integers: {spec}")
    return x, y, w, h


def _import_pil():
    try:
        from PIL import Image, ImageChops, ImageDraw, ImageFont

        return Image, ImageChops, ImageDraw, ImageFont
    except ImportError:
        die("this feature requires Pillow (python-pillow)")


def _load_mono_font(ImageFont, size: int = 12):
    candidates = (
        "/usr/share/fonts/TTF/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSansMono.ttf",
        "/usr/share/fonts/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/liberation/LiberationMono-Regular.ttf",
        "/usr/share/fonts/noto/NotoSansMono-Regular.ttf",
    )
    for fp in candidates:
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _resize_png(out: Path, scale: float):
    """Resize PNG uniformly via Pillow Lanczos for consistent rounding across all shot modes."""
    if abs(scale - 1.0) <= 1e-6:
        return
    Image, _, _, _ = _import_pil()
    with Image.open(out) as raw:
        new_w = max(1, round(raw.width * scale))
        new_h = max(1, round(raw.height * scale))
        resized = raw.resize((new_w, new_h), Image.Resampling.LANCZOS)
        resized.save(out, "PNG")


def render_grid_and_scale(out: Path, origin_x: int, origin_y: int, scale: float | None, grid_step: int):
    """Scale via Pillow then draw collision-avoided global display coordinate grid labels."""
    Image, _, ImageDraw, ImageFont = _import_pil()
    with Image.open(out) as raw:
        img = raw.convert("RGBA")
    base_w, base_h = img.size
    if scale is not None and abs(scale - 1.0) > 1e-6:
        new_w = max(1, round(base_w * scale))
        new_h = max(1, round(base_h * scale))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    w, h = img.size
    sx = w / base_w
    sy = h / base_h
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _load_mono_font(ImageFont, 12)

    line_color = (255, 64, 64, 105)
    bg_color = (0, 0, 0, 175)
    fg_color = (255, 240, 120, 255)
    placed_boxes: list[tuple[int, int, int, int]] = []

    def overlaps(box: tuple[int, int, int, int]) -> bool:
        bx1, by1, bx2, by2 = box
        for px1, py1, px2, py2 in placed_boxes:
            if bx1 < px2 and bx2 > px1 and by1 < py2 and by2 > py1:
                return True
        return False

    start_x = (origin_x // grid_step) * grid_step
    if start_x < origin_x:
        start_x += grid_step
    for gx in range(start_x, origin_x + base_w + 1, grid_step):
        px = round((gx - origin_x) * sx)
        if 0 <= px < w:
            draw.line([(px, 0), (px, h)], fill=line_color, width=1)
            label = str(gx)
            bbox = draw.textbbox((0, 0), label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            lx = min(max(px + 2, 0), max(0, w - tw - 4))
            rect = (lx, 1, lx + tw + 4, th + 5)
            if not overlaps(rect):
                draw.rectangle(rect, fill=bg_color)
                draw.text((lx + 2, 2), label, fill=fg_color, font=font)
                placed_boxes.append(rect)

    start_y = (origin_y // grid_step) * grid_step
    if start_y < origin_y:
        start_y += grid_step
    for gy in range(start_y, origin_y + base_h + 1, grid_step):
        py = round((gy - origin_y) * sy)
        if 0 <= py < h:
            draw.line([(0, py), (w, py)], fill=line_color, width=1)
            label = str(gy)
            bbox = draw.textbbox((0, 0), label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            ly = min(max(py + 2, 0), max(0, h - th - 4))
            rect = (1, ly, tw + 5, ly + th + 4)
            if not overlaps(rect):
                draw.rectangle(rect, fill=bg_color)
                draw.text((3, ly + 1), label, fill=fg_color, font=font)
                placed_boxes.append(rect)

    merged = Image.alpha_composite(img, overlay).convert("RGB")
    merged.save(out, "PNG")


def compute_diff_box(
    prev_img,
    curr_img,
    pad: int = 24,
    noise_threshold: int = 8,
) -> tuple[int, int, int, int] | None:
    """Return padded (x1, y1, x2, y2) bounding box of pixel changes, or None if unchanged."""
    _, ImageChops, _, _ = _import_pil()
    diff = ImageChops.difference(prev_img, curr_img).convert("L")
    mask = diff.point(lambda p: 255 if p > noise_threshold else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return None
    sw, sh = curr_img.size
    return (
        max(0, bbox[0] - pad),
        max(0, bbox[1] - pad),
        min(sw, bbox[2] + pad),
        min(sh, bbox[3] + pad),
    )


def capture_root_png_bytes(st: dict, timeout: float = 15) -> bytes:
    """Capture isolated root window directly into memory as PNG bytes."""
    cmd = ["import", "-display", st["display"], "-window", "root", "png:-"]
    try:
        r = subprocess.run(cmd, env=iso_env(st), capture_output=True, timeout=timeout)
    except FileNotFoundError:
        die("missing command: import")
    except subprocess.TimeoutExpired:
        die(f"import timed out ({timeout}s)")
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", errors="replace").strip()
        die(f"import failed: {err}")
    return r.stdout


def _capture_gray_frame(st: dict, crop_box: tuple[int, int, int, int] | None):
    """Capture root frame as a half-resolution grayscale image, optionally cropped."""
    Image, _, _, _ = _import_pil()
    raw = capture_root_png_bytes(st)
    with Image.open(io.BytesIO(raw)) as im:
        if crop_box is not None:
            cx, cy, cw, ch = crop_box
            box = (max(0, cx), max(0, cy), min(im.width, cx + cw), min(im.height, cy + ch))
            if box[2] - box[0] <= 0 or box[3] - box[1] <= 0:
                die(f"crop region outside display bounds: {crop_box}")
            im = im.crop(box)
        cur = im.convert("L")
        return cur.resize((max(1, cur.width // 2), max(1, cur.height // 2)), Image.Resampling.BILINEAR)


def wait_screen_stable(
    st: dict,
    timeout: float = 5.0,
    interval: float = 0.25,
    threshold: float = 0.001,
    crop: str | None = None,
) -> float:
    """Wait until two consecutive downscaled frames differ by at most `threshold` pixel ratio."""
    if not math.isfinite(timeout) or timeout <= 0:
        die(f"timeout must be a finite number > 0: {timeout}")
    if not math.isfinite(interval) or interval <= 0:
        die(f"interval must be a finite number > 0: {interval}")
    _, ImageChops, _, _ = _import_pil()
    crop_box = None
    if crop is not None:
        crop_box = parse_crop_box(crop)
        cx, cy, _, _ = crop_box
        if cx < 0 or cy < 0:
            die(f"crop does not accept negative offsets: {crop}")
    t0 = time.monotonic()
    deadline = t0 + timeout
    prev_img = None
    stable_hits = 0

    while time.monotonic() < deadline:
        cur = _capture_gray_frame(st, crop_box)
        if prev_img is not None and prev_img.size == cur.size:
            diff = ImageChops.difference(prev_img, cur)
            hist = diff.histogram()
            total = cur.width * cur.height
            changed = sum(hist[7:])
            ratio = changed / total if total else 0.0
            if ratio <= threshold:
                stable_hits += 1
                if stable_hits >= 2:
                    return time.monotonic() - t0
            else:
                stable_hits = 0
        prev_img = cur
        rem = deadline - time.monotonic()
        if rem > 0:
            time.sleep(min(interval, rem))
    raise CuTimeoutError(f"timed out waiting for screen stability ({timeout}s)")


def wait_pixel_change(
    st: dict,
    timeout: float = 10.0,
    interval: float = 0.25,
    threshold: float = 0.001,
    crop: str | None = None,
) -> float:
    """Wait until the screen (or crop region) differs from the initial baseline frame."""
    if not math.isfinite(timeout) or timeout <= 0:
        die(f"timeout must be a finite number > 0: {timeout}")
    if not math.isfinite(interval) or interval <= 0:
        die(f"interval must be a finite number > 0: {interval}")
    _, ImageChops, _, _ = _import_pil()
    crop_box = None
    if crop is not None:
        crop_box = parse_crop_box(crop)
        cx, cy, _, _ = crop_box
        if cx < 0 or cy < 0:
            die(f"crop does not accept negative offsets: {crop}")
    t0 = time.monotonic()
    deadline = t0 + timeout
    base = _capture_gray_frame(st, crop_box)

    while time.monotonic() < deadline:
        rem = deadline - time.monotonic()
        time.sleep(max(0.0, min(interval, rem)))
        cur = _capture_gray_frame(st, crop_box)
        if cur.size != base.size:
            return time.monotonic() - t0
        diff = ImageChops.difference(base, cur)
        hist = diff.histogram()
        total = cur.width * cur.height
        changed = sum(hist[7:])
        ratio = changed / total if total else 0.0
        if ratio > threshold:
            return time.monotonic() - t0
    raise CuTimeoutError(f"timed out waiting for pixel change ({timeout}s)")


def _parse_nonneg_int(val: str, name: str) -> int:
    try:
        num = int(val)
    except ValueError:
        die(f"invalid {name}: {val}")
    if num < 0:
        die(f"{name} cannot be negative: {val}")
    return num


def _handle_diff_shot(
    st: dict,
    out: Path,
    scale: float | None,
    grid_step: int | None,
    pad: int,
    is_auto: bool,
    diff_against: Path | None = None,
    no_baseline: bool = False,
    crop_box: tuple[int, int, int, int] | None = None,
):
    Image, _, _, _ = _import_pil()
    last_fp = paths().last_shot_file
    curr_bytes = capture_root_png_bytes(st)
    with Image.open(io.BytesIO(curr_bytes)) as raw_curr:
        curr_img = raw_curr.convert("RGB")
    sw, sh = curr_img.size
    cx1, cy1, cx2, cy2 = 0, 0, sw, sh
    if crop_box is not None:
        cx1, cy1 = crop_box[0], crop_box[1]
        cx2 = min(sw, crop_box[0] + crop_box[2])
        cy2 = min(sh, crop_box[1] + crop_box[3])
        if cx2 <= cx1 or cy2 <= cy1:
            die(f"crop region outside display bounds: {crop_box}")
    region_w, region_h = cx2 - cx1, cy2 - cy1

    prev_img = None
    prev_cropped = False
    if diff_against is not None:
        if not diff_against.is_file():
            die(f"diff baseline image not found: {diff_against}")
        try:
            with Image.open(diff_against) as raw_prev:
                prev_img = raw_prev.convert("RGB")
        except Exception as e:
            die(f"failed to read diff baseline image {diff_against}: {e}")
        if prev_img.size != curr_img.size:
            if crop_box is not None and prev_img.size == (region_w, region_h):
                prev_cropped = True
            else:
                if crop_box is not None:
                    die(
                        f"diff baseline size {prev_img.size[0]}x{prev_img.size[1]} does not match display {sw}x{sh}; "
                        f"use a full-display reference image or a reference cropped to the same --crop origin/region ({region_w}x{region_h})"
                    )
                die(
                    f"diff baseline size {prev_img.size[0]}x{prev_img.size[1]} does not match display {sw}x{sh}; "
                    "use a full-display reference image (cropped references require the same --crop SPEC)"
                )
    elif last_fp.exists():
        try:
            with Image.open(last_fp) as raw_prev:
                cand = raw_prev.convert("RGB")
                if cand.size == curr_img.size:
                    prev_img = cand
        except Exception:
            prev_img = None

    # Keep the rolling baseline disabled when comparing against an explicit file or --no-baseline
    persist_baseline = diff_against is None and not no_baseline
    if prev_img is None:
        if persist_baseline:
            atomic_write_bytes(last_fp, curr_bytes)
        if crop_box is not None:
            ox, oy, cw, ch = cx1, cy1, cx2 - cx1, cy2 - cy1
            cropped = curr_img.crop((cx1, cy1, cx2, cy2))
        else:
            ox, oy, cw, ch = 0, 0, sw, sh
            cropped = curr_img
        tag = "diff=baseline"
    else:
        if crop_box is not None:
            prev_sub = prev_img if prev_cropped else prev_img.crop((cx1, cy1, cx2, cy2))
            curr_sub = curr_img.crop((cx1, cy1, cx2, cy2))
            sub_box = compute_diff_box(prev_sub, curr_sub, pad=pad)
            if sub_box is None:
                print(f"[unchanged] display={sw}x{sh} crop={cx1},{cy1},{cx2 - cx1},{cy2 - cy1} (no output written)")
                return
            # Map the sub-region box back to global display coordinates
            ox, oy = cx1 + sub_box[0], cy1 + sub_box[1]
            cw, ch = sub_box[2] - sub_box[0], sub_box[3] - sub_box[1]
            cropped = curr_img.crop((ox, oy, ox + cw, oy + ch))
        else:
            box = compute_diff_box(prev_img, curr_img, pad=pad)
            if box is None:
                print(f"[unchanged] display={sw}x{sh} (no output written)")
                return
            x1, y1, x2, y2 = box
            ox, oy, cw, ch = x1, y1, x2 - x1, y2 - y1
            cropped = curr_img.crop(box)
        # Advance baseline only when change exceeds noise threshold to avoid cumulative drift
        if persist_baseline:
            atomic_write_bytes(last_fp, curr_bytes)
        tag = f"diff={ox},{oy},{cw},{ch}"

    out.parent.mkdir(parents=True, exist_ok=True)
    cropped.save(out, "PNG")
    if grid_step is not None:
        render_grid_and_scale(out, ox, oy, scale, grid_step)
    elif scale is not None:
        _resize_png(out, scale)
    if is_auto:
        prune_auto_shots()

    w, h = png_size(out)
    extras = [tag, f"origin={ox},{oy}"]
    if scale is not None:
        extras.append(f"scale={scale:g}")
    if grid_step is not None:
        extras.append(f"grid={grid_step}px(coords=display)")
    print(f"{out} {w}x{h}px display={st['width']}x{st['height']} {' '.join(extras)}")


def cmd_shot(args: list[str]):
    st = require_state()
    scale: float | None = None
    crop: str | None = None
    out: Path | None = None
    win_id: str | None = None
    grid_step: int | None = None
    use_diff = False
    diff_pad = 24
    diff_against: Path | None = None
    no_baseline = False

    i = 0
    while i < len(args):
        a = args[i]
        if a == "--scale":
            if i + 1 >= len(args):
                die("--scale requires a value")
            scale = parse_positive_float(args[i + 1], "--scale")
            i += 2
        elif a == "--crop":
            if i + 1 >= len(args):
                die("--crop requires a value")
            crop = args[i + 1]
            i += 2
        elif a == "--window":
            if i + 1 >= len(args):
                die("--window requires a value")
            win_id = args[i + 1]
            i += 2
        elif a == "--diff":
            use_diff = True
            i += 1
        elif a == "--diff-against":
            if i + 1 >= len(args):
                die("--diff-against requires a value")
            diff_against = Path(args[i + 1])
            use_diff = True
            i += 2
        elif a == "--no-baseline":
            no_baseline = True
            i += 1
        elif a == "--pad":
            if i + 1 >= len(args):
                die("--pad requires a value")
            diff_pad = _parse_nonneg_int(args[i + 1], "--pad")
            i += 2
        elif a == "--grid":
            if i + 1 < len(args) and re.fullmatch(r"\d+", args[i + 1]):
                grid_step = parse_positive_int(args[i + 1], "--grid")
                i += 2
            else:
                grid_step = 100
                i += 1
        elif a in ("-o", "--output"):
            if i + 1 >= len(args):
                die(f"{a} requires a value")
            out = Path(args[i + 1])
            i += 2
        else:
            die(f"unknown option {a}")

    if use_diff and win_id is not None:
        die("--diff/--diff-against cannot be combined with --window")

    diff_crop_box = None
    if use_diff and crop is not None:
        diff_crop_box = parse_crop_box(crop)
        if diff_crop_box[0] < 0 or diff_crop_box[1] < 0:
            die(f"shot --crop does not accept negative offsets: {crop}")

    p = paths()
    is_auto = out is None
    if out is None:
        out = p.shots_dir / f"shot-{int(time.time() * 1000)}.png"

    if use_diff:
        _handle_diff_shot(
            st,
            out,
            scale,
            grid_step,
            diff_pad,
            is_auto,
            diff_against=diff_against,
            no_baseline=no_baseline,
            crop_box=diff_crop_box,
        )
        return

    target_win = "root"
    origin_x, origin_y = 0, 0
    if win_id is not None:
        target_win = wid_hex(win_id)
        target_dec = int(target_win, 16)
        rows, _ = list_windows(st)
        found = False
        for rw in rows:
            if rw["id"] == target_dec:
                origin_x, origin_y = rw["x"], rw["y"]
                found = True
                break
        if not found:
            warn(f"window {target_win} not found in list; grid origin falls back to 0,0")

    crop_box = None
    if crop:
        crop_box = parse_crop_box(crop)
        cx, cy, cw, ch = crop_box
        if cx < 0 or cy < 0:
            die(f"shot --crop does not accept negative offsets: {crop}")
        origin_x += cx
        origin_y += cy

    if win_id is None and crop is None:
        # Capture raw root once so subsequent --diff shares the exact baseline frame
        raw_bytes = capture_root_png_bytes(st)
        if not no_baseline:
            atomic_write_bytes(p.last_shot_file, raw_bytes)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw_bytes)
    else:
        cmd = ["import", "-display", st["display"], "-window", target_win]
        if crop_box is not None:
            cx, cy, cw, ch = crop_box
            cmd += ["-crop", f"{cw}x{ch}+{cx}+{cy}", "+repage"]
        out.parent.mkdir(parents=True, exist_ok=True)
        cmd.append(f"png:{out}")
        r = run(cmd, env=iso_env(st), timeout=20)
        if r.returncode != 0:
            die(f"import failed: {r.stderr.strip()}")

    # Uniformly scale with Pillow in every mode (grid and non-grid) for consistent rounding
    if grid_step is not None:
        render_grid_and_scale(out, origin_x, origin_y, scale, grid_step)
    elif scale is not None:
        _resize_png(out, scale)

    if is_auto:
        prune_auto_shots()

    w, h = png_size(out)
    extras = []
    if win_id is not None or crop_box is not None:
        extras.append(f"origin={origin_x},{origin_y}")
    if crop_box is not None:
        extras.append(f"crop={crop_box[0]},{crop_box[1]},{crop_box[2]},{crop_box[3]}")
    if scale is not None:
        extras.append(f"scale={scale:g}")
    if grid_step is not None:
        extras.append(f"grid={grid_step}px(coords=display)")
    suffix = (" " + " ".join(extras)) if extras else ""
    print(f"{out} {w}x{h}px display={st['width']}x{st['height']}{suffix}")


def cmd_hostshot(args: list[str]):
    if not os.environ.get("WAYLAND_DISPLAY"):
        die("WAYLAND_DISPLAY is not set; cannot capture host Wayland screen")
    scale: float | None = None
    crop: str | None = None
    out: Path | None = None
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--scale":
            if i + 1 >= len(args):
                die("--scale requires a value")
            scale = parse_positive_float(args[i + 1], "--scale")
            i += 2
        elif a == "--crop":
            if i + 1 >= len(args):
                die("--crop requires a value")
            crop = args[i + 1]
            i += 2
        elif a in ("-o", "--output"):
            if i + 1 >= len(args):
                die(f"{a} requires a value")
            out = Path(args[i + 1])
            i += 2
        else:
            die(f"unknown option {a}")

    p = paths()
    p.shots_dir.mkdir(parents=True, exist_ok=True)
    is_auto = out is None
    if out is None:
        out = p.shots_dir / f"host-{int(time.time() * 1000)}.png"
    out.parent.mkdir(parents=True, exist_ok=True)

    cmd = ["grim"]
    if crop:
        cx, cy, cw, ch = parse_crop_box(crop)
        cmd += ["-g", f"{cx},{cy} {cw}x{ch}"]
    if scale is not None:
        cmd += ["-s", f"{scale:g}"]
    cmd.append(str(out))

    r = run(cmd, timeout=15)
    if r.returncode != 0:
        die(f"grim failed: {r.stderr.strip()}")
    if is_auto:
        prune_auto_shots()
    w, h = png_size(out)
    print(f"{out} {w}x{h}px")


def cmd_ocr(args: list[str]):
    lang = "chi_sim+eng"
    pos = []
    i = 0
    while i < len(args):
        if args[i] == "--lang":
            if i + 1 >= len(args):
                die("--lang requires a value")
            lang = args[i + 1]
            i += 2
        else:
            pos.append(args[i])
            i += 1
    if not pos:
        die("usage: cu ocr <image.png> [--lang chi_sim+eng]")
    img = Path(pos[0])
    if not img.is_file():
        die(f"image file not found: {img}")
    r = run(["tesseract", str(img), "stdout", "-l", lang], timeout=60)
    if r.returncode != 0:
        die(f"tesseract failed: {r.stderr.strip()}")
    print(r.stdout.rstrip("\n"))
