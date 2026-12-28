"""Standalone Wayland/Wayfire screen recording, virtual camera streaming & screenshot backend.

Uses pure Python 3 standard library + native Wayland CLI tools:
wf-recorder, grim, slurp, wl-copy, wpctl (PipeWire), and v4l2loopback.
Zero GTK/UI dependencies required (optional GLib main-loop dispatch if present).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

VIRTUAL_CAM_LABEL = "Turing Screen Stream"
VIRTUAL_CAM_DEFAULT_NR = 10

RECORDINGS_DIR = Path.home() / "Videos" / "Grabaciones"
SCREENSHOTS_DIR = Path.home() / "Pictures" / "Capturas"
_STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))) / "turing-recorder"
PREFS_FILE = _STATE_DIR / "screen_recorder.json"
ADVANCED_PREFS_FILE = _STATE_DIR / "capture_settings.json"
RUNTIME_STATE_FILE = (
    Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/runtime-{os.getuid()}"))
    / "turing-recorder.json"
)

DEFAULT_RECORDER_PREFS: dict[str, Any] = {
    "area": "fullscreen",
    "audio": "system",
    "fps": 30,
    "countdown": 0,
}

DEFAULT_RECORDER_CODEC = "libx264"
DEFAULT_RECORDER_RATE_CONTROL = "crf"
DEFAULT_RECORDER_CRF = 26
DEFAULT_RECORDER_BITRATE_KBPS = 4000
DEFAULT_RECORDER_PRESET = "faster"
DEFAULT_RECORDER_TUNE = "film"
DEFAULT_RECORDER_BFRAMES = 2
DEFAULT_RECORDER_PIXFMT = "yuv420p"
DEFAULT_RECORDER_AUDIO_BITRATE_KBPS = 128

QUALITY_PROFILES: dict[str, dict[str, Any]] = {
    "rapido": {
        "label": "Rápido",
        "codec": "libx264",
        "rate_control": "crf",
        "crf": 30,
        "preset": "superfast",
        "tune": "film",
        "bframes": 2,
        "pixel_format": "yuv420p",
        "no_damage": False,
        "audio_bitrate_kbps": 96,
    },
    "medio": {
        "label": "Medio",
        "codec": "libx264",
        "rate_control": "crf",
        "crf": 26,
        "preset": "faster",
        "tune": "film",
        "bframes": 2,
        "pixel_format": "yuv420p",
        "no_damage": False,
        "audio_bitrate_kbps": 128,
    },
    "calidad": {
        "label": "Calidad",
        "codec": "libx264",
        "rate_control": "crf",
        "crf": 22,
        "preset": "fast",
        "tune": "film",
        "bframes": 3,
        "pixel_format": "yuv420p",
        "no_damage": False,
        "audio_bitrate_kbps": 192,
    },
    "placebo": {
        "label": "Placebo",
        "codec": "libx264",
        "rate_control": "crf",
        "crf": 18,
        "preset": "slow",
        "tune": "film",
        "bframes": 4,
        "pixel_format": "yuv420p",
        "no_damage": False,
        "audio_bitrate_kbps": 256,
    },
}
VALID_QUALITY_PROFILES = ("rapido", "medio", "calidad", "placebo", "custom")

DEFAULT_CAPTURE_SETTINGS: dict[str, Any] = {
    "quality_profile": "medio",
    "codec": DEFAULT_RECORDER_CODEC,
    "rate_control": DEFAULT_RECORDER_RATE_CONTROL,
    "crf": DEFAULT_RECORDER_CRF,
    "bitrate_kbps": DEFAULT_RECORDER_BITRATE_KBPS,
    "preset": DEFAULT_RECORDER_PRESET,
    "tune": DEFAULT_RECORDER_TUNE,
    "bframes": DEFAULT_RECORDER_BFRAMES,
    "pixel_format": DEFAULT_RECORDER_PIXFMT,
    "no_damage": False,
    "audio_bitrate_kbps": DEFAULT_RECORDER_AUDIO_BITRATE_KBPS,
    "recordings_dir": str(RECORDINGS_DIR),
    "screenshot_area": "region",
    "screenshot_countdown": 0,
    "screenshot_format": "png",
    "screenshot_jpeg_quality": 92,
    "screenshot_png_level": 6,
    "screenshot_include_cursor": False,
    "screenshot_copy": True,
    "screenshot_save": True,
    "screenshots_dir": str(SCREENSHOTS_DIR),
}

VALID_AREAS = ("fullscreen", "region")
VALID_AUDIO_MODES = ("system", "mic", "none")
VALID_FPS = (24, 30, 60)
VALID_COUNTDOWNS = (0, 3, 5)
VALID_CODECS = ("libx264", "libx265")
VALID_RATE_CONTROLS = ("crf", "crf_capped", "cbr")
VALID_PRESETS = ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow")
VALID_TUNES = ("film", "stillimage", "animation", "zerolatency", "none")
VALID_PIXFMTS = ("yuv420p", "yuv444p")
VALID_SCREENSHOT_FORMATS = ("png", "jpeg")

_AUDIO_LABELS = {
    "system": "Audio del sistema",
    "mic": "Micrófono",
    "none": "Sin audio",
}
_AREA_LABELS = {
    "fullscreen": "Pantalla completa",
    "region": "Región",
}


# ---------------------------------------------------------------------------
# Zero-dependency subprocess, environment & optional GLib dispatch helpers
# ---------------------------------------------------------------------------

def _default_path_prefixes() -> list[str]:
    home = Path.home()
    user = os.environ.get("USER") or home.name
    candidates = [
        str(home / ".local" / "bin"),
        "/run/wrappers/bin",
        str(home / ".nix-profile" / "bin"),
        str(home / ".local" / "state" / "nix" / "profile" / "bin"),
        f"/etc/profiles/per-user/{user}/bin",
        "/nix/var/nix/profiles/default/bin",
        "/run/current-system/sw/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    return [p for p in candidates if os.path.isdir(p)]


def _merge_path(path_value: str, extra_prefixes: list[str]) -> str:
    parts = [p for p in extra_prefixes + path_value.split(":") if p]
    seen: set[str] = set()
    ordered: list[str] = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            ordered.append(p)
    return ":".join(ordered)


def build_clean_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build subprocess environment with LC_ALL=C and clean PATH."""
    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    env["LC_ALL"] = "C"
    env["LANG"] = "C.UTF-8"
    env["PATH"] = _merge_path(env.get("PATH", ""), _default_path_prefixes())
    if extra_env:
        env.update(extra_env)
    return env


def build_gui_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build subprocess environment preserving user locale and Wayland variables."""
    env = os.environ.copy()
    for var in ("LD_PRELOAD", "ADW_DISABLE_PORTAL"):
        env.pop(var, None)
    env["PATH"] = _merge_path(env.get("PATH", ""), _default_path_prefixes())
    if extra_env:
        env.update(extra_env)
    return env


def run_cmd(
    args: list[str] | str,
    timeout: float = 5.0,
    shell: bool = False,
    extra_env: dict[str, str] | None = None,
) -> tuple[bool, str, str]:
    """Execute a command synchronously and return (ok, stdout, stderr)."""
    try:
        proc = subprocess.run(
            args,
            shell=shell,
            env=build_clean_env(extra_env),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return (proc.returncode == 0, proc.stdout.strip(), proc.stderr.strip())
    except Exception as exc:
        return (False, "", str(exc))


def launch_detached(
    args: list[str],
    extra_env: dict[str, str] | None = None,
    cwd: str | None = None,
) -> bool:
    """Launch an external process detached in its own session."""
    try:
        subprocess.Popen(
            args,
            env=build_gui_env(extra_env),
            cwd=cwd if (cwd and os.path.isdir(cwd)) else None,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False


def _dispatch_callback(fn: Callable[[], None]) -> None:
    """Marshal callback to GLib main loop when active; otherwise invoke directly."""
    glib = sys.modules.get("gi.repository.GLib")
    if glib is not None:
        try:
            ctx = glib.MainContext.default()
            if not ctx.acquire():
                glib.idle_add(lambda: (fn(), False)[1])
                return
            ctx.release()
        except Exception:
            pass
    try:
        fn()
    except Exception:
        pass


def _hyprctl_json(subcmd: str, timeout: float = 0.5) -> Any:
    """Query Hyprland IPC UNIX socket directly if running under Hyprland."""
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    if sig:
        xdg = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        sock_path = os.path.join(xdg, "hypr", sig, ".socket.sock")
        if os.path.exists(sock_path):
            sock: socket.socket | None = None
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(timeout)
                sock.connect(sock_path)
                sock.sendall(f"j/{subcmd}".encode("utf-8"))
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks).decode("utf-8", errors="replace")
                if raw:
                    return json.loads(raw)
            except Exception:
                pass
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
    if shutil.which("hyprctl"):
        ok, out, _ = run_cmd(["hyprctl", "-j", subcmd], timeout=2.0)
        if ok and out:
            try:
                return json.loads(out)
            except Exception:
                pass
    return None


# ---------------------------------------------------------------------------
# Configuration sanitization & persistence
# ---------------------------------------------------------------------------

def _clamp_int(raw_val: Any, default: int, lo: int, hi: int) -> int:
    try:
        val = int(round(float(raw_val)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def _sanitize_dir(raw_val: Any, default: str) -> str:
    if isinstance(raw_val, str):
        stripped = raw_val.strip()
        if stripped:
            return str(Path(os.path.expanduser(stripped)))
    return default


def sanitize_recorder_prefs(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate and normalize quick screen recorder preferences."""
    src = raw if isinstance(raw, dict) else {}
    area = src.get("area")
    if area not in VALID_AREAS:
        area = DEFAULT_RECORDER_PREFS["area"]

    audio = src.get("audio")
    if audio not in VALID_AUDIO_MODES:
        audio = DEFAULT_RECORDER_PREFS["audio"]

    try:
        fps = int(src.get("fps", DEFAULT_RECORDER_PREFS["fps"]))
    except (TypeError, ValueError):
        fps = DEFAULT_RECORDER_PREFS["fps"]
    if fps not in VALID_FPS:
        fps = DEFAULT_RECORDER_PREFS["fps"]

    try:
        countdown = int(src.get("countdown", DEFAULT_RECORDER_PREFS["countdown"]))
    except (TypeError, ValueError):
        countdown = DEFAULT_RECORDER_PREFS["countdown"]
    if countdown not in VALID_COUNTDOWNS:
        countdown = DEFAULT_RECORDER_PREFS["countdown"]

    return {
        "area": area,
        "audio": audio,
        "fps": fps,
        "countdown": countdown,
    }


def detect_quality_profile(settings: dict[str, Any]) -> str:
    """Return matching named profile key or `custom` if settings diverged."""
    for key, prof in QUALITY_PROFILES.items():
        if (
            settings.get("codec") == prof["codec"]
            and settings.get("rate_control") == prof["rate_control"]
            and int(settings.get("crf", -1)) == prof["crf"]
            and settings.get("preset") == prof["preset"]
            and settings.get("tune") == prof["tune"]
            and int(settings.get("bframes", -1)) == prof["bframes"]
            and settings.get("pixel_format") == prof["pixel_format"]
            and bool(settings.get("no_damage", False)) == prof["no_damage"]
            and int(settings.get("audio_bitrate_kbps", -1)) == prof["audio_bitrate_kbps"]
        ):
            return key
    return "custom"


def apply_quality_profile(settings: dict[str, Any], profile_key: str) -> dict[str, Any]:
    """Return sanitized settings updated with a named quality profile."""
    merged = dict(settings)
    prof = QUALITY_PROFILES.get(profile_key)
    if prof:
        for k, v in prof.items():
            if k != "label":
                merged[k] = v
        merged["quality_profile"] = profile_key
    return sanitize_capture_settings(merged)


def sanitize_capture_settings(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate and normalize advanced video encoding & screenshot settings."""
    src = raw if isinstance(raw, dict) else {}
    d = DEFAULT_CAPTURE_SETTINGS

    codec = src.get("codec") if src.get("codec") in VALID_CODECS else d["codec"]
    rate_control = src.get("rate_control") if src.get("rate_control") in VALID_RATE_CONTROLS else d["rate_control"]
    preset = src.get("preset") if src.get("preset") in VALID_PRESETS else d["preset"]
    tune = src.get("tune") if src.get("tune") in VALID_TUNES else d["tune"]
    pixel_format = src.get("pixel_format") if src.get("pixel_format") in VALID_PIXFMTS else d["pixel_format"]
    ss_area = src.get("screenshot_area") if src.get("screenshot_area") in VALID_AREAS else d["screenshot_area"]
    ss_fmt = src.get("screenshot_format") if src.get("screenshot_format") in VALID_SCREENSHOT_FORMATS else d["screenshot_format"]

    try:
        ss_countdown = int(src.get("screenshot_countdown", d["screenshot_countdown"]))
    except (TypeError, ValueError):
        ss_countdown = d["screenshot_countdown"]
    if ss_countdown not in VALID_COUNTDOWNS:
        ss_countdown = d["screenshot_countdown"]

    clean = {
        "quality_profile": d["quality_profile"],
        "codec": codec,
        "rate_control": rate_control,
        "crf": _clamp_int(src.get("crf", d["crf"]), d["crf"], 16, 38),
        "bitrate_kbps": _clamp_int(src.get("bitrate_kbps", d["bitrate_kbps"]), d["bitrate_kbps"], 500, 25000),
        "preset": preset,
        "tune": tune,
        "bframes": _clamp_int(src.get("bframes", d["bframes"]), d["bframes"], 0, 4),
        "pixel_format": pixel_format,
        "no_damage": bool(src.get("no_damage", d["no_damage"])),
        "audio_bitrate_kbps": _clamp_int(src.get("audio_bitrate_kbps", d["audio_bitrate_kbps"]), d["audio_bitrate_kbps"], 64, 320),
        "recordings_dir": _sanitize_dir(src.get("recordings_dir"), d["recordings_dir"]),
        "screenshot_area": ss_area,
        "screenshot_countdown": ss_countdown,
        "screenshot_format": ss_fmt,
        "screenshot_jpeg_quality": _clamp_int(src.get("screenshot_jpeg_quality", d["screenshot_jpeg_quality"]), d["screenshot_jpeg_quality"], 50, 100),
        "screenshot_png_level": _clamp_int(src.get("screenshot_png_level", d["screenshot_png_level"]), d["screenshot_png_level"], 0, 9),
        "screenshot_include_cursor": bool(src.get("screenshot_include_cursor", d["screenshot_include_cursor"])),
        "screenshot_copy": bool(src.get("screenshot_copy", d["screenshot_copy"])),
        "screenshot_save": bool(src.get("screenshot_save", d["screenshot_save"])),
        "screenshots_dir": _sanitize_dir(src.get("screenshots_dir"), d["screenshots_dir"]),
    }
    clean["quality_profile"] = detect_quality_profile(clean)
    return clean


def _atomic_json_write(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def load_recorder_prefs(path: Path = PREFS_FILE) -> dict[str, Any]:
    """Load persisted quick screen recorder preferences from disk."""
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return sanitize_recorder_prefs(data)
    except Exception:
        pass
    return dict(DEFAULT_RECORDER_PREFS)


def save_recorder_prefs(prefs: dict[str, Any], path: Path = PREFS_FILE) -> dict[str, Any]:
    """Sanitize and atomically save quick screen recorder preferences to disk."""
    clean = sanitize_recorder_prefs(prefs)
    _atomic_json_write(path, clean)
    return clean


def load_capture_settings(path: Path = ADVANCED_PREFS_FILE) -> dict[str, Any]:
    """Load persisted advanced recording & screenshot settings from disk."""
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return sanitize_capture_settings(data)
    except Exception:
        pass
    return dict(DEFAULT_CAPTURE_SETTINGS)


def save_capture_settings(settings: dict[str, Any], path: Path = ADVANCED_PREFS_FILE) -> dict[str, Any]:
    """Sanitize and atomically save advanced recording & screenshot settings to disk."""
    clean = sanitize_capture_settings(settings)
    _atomic_json_write(path, clean)
    return clean


# ---------------------------------------------------------------------------
# Compositor detection & output discovery (Wayfire, Hyprland, Sway, wlroots)
# ---------------------------------------------------------------------------

def detect_compositor() -> str:
    """Detect active wlroots/Wayland compositor ('wayfire' | 'hyprland' | 'sway' | 'wlroots')."""
    if os.environ.get("WAYFIRE_SOCKET"):
        return "wayfire"
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return "hyprland"
    if os.environ.get("SWAYSOCK"):
        return "sway"
    desktop = (os.environ.get("XDG_CURRENT_DESKTOP") or "").lower()
    if "wayfire" in desktop:
        return "wayfire"
    if "hyprland" in desktop:
        return "hyprland"
    if "sway" in desktop:
        return "sway"
    return "wlroots"


def wayfire_ipc_request(method: str, data: dict[str, Any] | None = None, timeout: float = 0.5) -> Any:
    """Query Wayfire IPC Unix socket using its 4-byte LE length-prefixed JSON protocol."""
    sock_path = os.environ.get("WAYFIRE_SOCKET")
    if not sock_path or not os.path.exists(sock_path):
        return None
    payload = json.dumps({"method": method, "data": data or {}}).encode("utf-8")
    frame = struct.pack("<I", len(payload)) + payload
    sock: socket.socket | None = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(sock_path)
        sock.sendall(frame)
        hdr = b""
        while len(hdr) < 4:
            chunk = sock.recv(4 - len(hdr))
            if not chunk:
                return None
            hdr += chunk
        msg_len = struct.unpack("<I", hdr)[0]
        if msg_len == 0 or msg_len > 2_000_000:
            return None
        body = b""
        while len(body) < msg_len:
            chunk = sock.recv(min(65536, msg_len - len(body)))
            if not chunk:
                break
            body += chunk
        return json.loads(body.decode("utf-8", errors="replace"))
    except Exception:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def query_compositor_outputs() -> list[dict[str, Any]]:
    """Return normalized output dicts [{'name', 'width', 'height', 'focused'}] across Wayfire/Hyprland/Sway/wlroots."""
    comp = detect_compositor()

    # 1. Wayfire IPC (window-rules/get-focused-output + window-rules/list-outputs)
    if comp == "wayfire" or os.environ.get("WAYFIRE_SOCKET"):
        focused_info = wayfire_ipc_request("window-rules/get-focused-output")
        focused_name = ""
        focused_entry: dict[str, Any] | None = None
        if isinstance(focused_info, dict):
            inner = focused_info.get("info") if isinstance(focused_info.get("info"), dict) else focused_info
            focused_name = str(inner.get("name") or "")
            geom = inner.get("geometry") if isinstance(inner.get("geometry"), dict) else {}
            if focused_name and geom.get("width") and geom.get("height"):
                focused_entry = {
                    "name": focused_name,
                    "width": int(geom["width"]),
                    "height": int(geom["height"]),
                    "focused": True,
                }
        listed = wayfire_ipc_request("window-rules/list-outputs")
        items = listed if isinstance(listed, list) else (listed.get("outputs") if isinstance(listed, dict) else None)
        if isinstance(items, list) and items:
            out: list[dict[str, Any]] = []
            for o in items:
                if not isinstance(o, dict):
                    continue
                name = str(o.get("name") or "")
                geom = o.get("geometry") if isinstance(o.get("geometry"), dict) else {}
                if name:
                    out.append({
                        "name": name,
                        "width": int(geom.get("width") or o.get("width") or 1920),
                        "height": int(geom.get("height") or o.get("height") or 1080),
                        "focused": bool(name == focused_name or (not focused_name and len(items) == 1)),
                    })
            if out:
                return out
        if focused_entry is not None:
            return [focused_entry]

    # 2. Hyprland IPC
    if comp == "hyprland":
        mons = _hyprctl_json("monitors")
        if isinstance(mons, list) and mons:
            out = []
            for m in mons:
                if not isinstance(m, dict):
                    continue
                name = str(m.get("name") or "")
                if not name:
                    continue
                out.append({
                    "name": name,
                    "width": int(m.get("width") or 1920),
                    "height": int(m.get("height") or 1080),
                    "focused": bool(m.get("focused", False)),
                })
            if out:
                return out

    # 3. Sway IPC
    if comp == "sway" and shutil.which("swaymsg"):
        ok, raw, _ = run_cmd(["swaymsg", "-t", "get_outputs"], timeout=1.5)
        if ok and raw:
            try:
                data = json.loads(raw)
                if isinstance(data, list):
                    out = []
                    for o in data:
                        if not isinstance(o, dict) or not o.get("active", True):
                            continue
                        mode = o.get("current_mode") if isinstance(o.get("current_mode"), dict) else {}
                        name = str(o.get("name") or "")
                        if name:
                            out.append({
                                "name": name,
                                "width": int(mode.get("width") or 1920),
                                "height": int(mode.get("height") or 1080),
                                "focused": bool(o.get("focused", False)),
                            })
                    if out:
                        return out
            except Exception:
                pass

    # 4. Generic wlroots via wlr-randr --json
    if shutil.which("wlr-randr"):
        ok, raw, _ = run_cmd(["wlr-randr", "--json"], timeout=1.5)
        if ok and raw:
            try:
                data = json.loads(raw)
                if isinstance(data, list):
                    out = []
                    for o in data:
                        if not isinstance(o, dict) or not o.get("enabled", True):
                            continue
                        name = str(o.get("name") or "")
                        modes = o.get("modes") if isinstance(o.get("modes"), list) else []
                        cur = next((m for m in modes if isinstance(m, dict) and m.get("current")), modes[0] if modes else {})
                        if name:
                            out.append({
                                "name": name,
                                "width": int((cur or {}).get("width") or 1920),
                                "height": int((cur or {}).get("height") or 1080),
                                "focused": len(out) == 0,
                            })
                    if out:
                        return out
            except Exception:
                pass

    # 5. Fallback via wf-recorder -L (pure Wayland wl_output list)
    if shutil.which("wf-recorder"):
        ok, raw, _ = run_cmd(["wf-recorder", "-L"], timeout=1.5)
        if ok and raw:
            out = []
            for line in raw.splitlines():
                # Formats vary across versions: "DP-1" or "Name: DP-1 Description: ..."
                line = line.strip()
                if not line:
                    continue
                m = re.match(r"^(?:Name:\s*)?([A-Za-z0-9_.-]+)", line)
                if m:
                    name = m.group(1)
                    if name.lower() not in ("available", "outputs", "output"):
                        out.append({
                            "name": name,
                            "width": 1920,
                            "height": 1080,
                            "focused": len(out) == 0,
                        })
            if out:
                return out

    # 6. Optional GDK fallback (only if GTK4/Gdk is already loaded by caller UI)
    gdk = sys.modules.get("gi.repository.Gdk")
    if gdk is not None:
        try:
            disp = gdk.Display.get_default()
            if disp is not None:
                model = disp.get_monitors()
                out = []
                for i in range(model.get_n_items()):
                    mon = model.get_item(i)
                    if mon is None:
                        continue
                    name = str(mon.get_connector() or "")
                    geom = mon.get_geometry()
                    scale = max(1, int(mon.get_scale_factor() or 1))
                    if name:
                        out.append({
                            "name": name,
                            "width": int(geom.width * scale) if geom.width > 0 else 1920,
                            "height": int(geom.height * scale) if geom.height > 0 else 1080,
                            "focused": i == 0,
                        })
                if out:
                    return out
        except Exception:
            pass

    return []


def resolve_focused_output() -> str | None:
    """Return the connector name of the currently focused output."""
    mons = query_compositor_outputs()
    if mons:
        focused = next((m.get("name") for m in mons if m.get("focused")), None)
        if isinstance(focused, str) and focused:
            return focused
        first = mons[0].get("name")
        if isinstance(first, str) and first:
            return first
    return None


def _active_monitor_resolution() -> tuple[int, int]:
    mons = query_compositor_outputs()
    if mons:
        focused = next((m for m in mons if m.get("focused")), mons[0])
        try:
            w = int(focused.get("width") or 1920)
            h = int(focused.get("height") or 1080)
            if w > 0 and h > 0:
                return w, h
        except (TypeError, ValueError):
            pass
    return 1920, 1080


# ---------------------------------------------------------------------------
# Bitrate / file-size estimation & formatting
# ---------------------------------------------------------------------------

def _preset_size_factor(preset: str) -> float:
    return {
        "ultrafast": 1.45,
        "superfast": 1.25,
        "veryfast": 1.12,
        "faster": 1.0,
        "fast": 0.94,
        "medium": 0.88,
        "slow": 0.82,
    }.get(preset, 1.0)


def estimate_mb_per_minute(
    prefs: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
    *,
    resolution: tuple[int, int] | None = None,
) -> str:
    """Estimate approximate output size in MB/min calibrated for desktop screen capture."""
    p = sanitize_recorder_prefs(prefs if prefs is not None else load_recorder_prefs())
    s = sanitize_capture_settings(settings if settings is not None else load_capture_settings())

    audio_kbps = 0 if p["audio"] == "none" else int(s["audio_bitrate_kbps"])
    rc = s["rate_control"]
    if rc == "cbr":
        total_kbps = int(s["bitrate_kbps"]) + audio_kbps
        mb = total_kbps * 60.0 / 8.0 / 1024.0
        return f"~{mb:.0f} MB/min" if mb >= 10 else f"~{mb:.1f} MB/min"

    w, h = resolution if resolution is not None else _active_monitor_resolution()
    res_factor = max(0.25, min(6.0, (w * h) / (1920.0 * 1080.0)))
    fps_factor = (max(1, int(p["fps"])) / 30.0) ** 0.72
    crf_factor = 2.0 ** ((26.0 - float(s["crf"])) / 6.0)
    codec_factor = 0.70 if s["codec"] == "libx265" else 1.0
    preset_factor = _preset_size_factor(s["preset"])
    latency_factor = 1.35 if s["codec"] == "libx264" and (s["tune"] == "zerolatency" or int(s["bframes"]) == 0) else 1.0
    pixfmt_factor = 1.25 if s["pixel_format"] == "yuv444p" else 1.0
    damage_factor = 1.30 if s["no_damage"] else 1.0

    mult = res_factor * fps_factor * crf_factor * codec_factor * preset_factor * latency_factor * pixfmt_factor
    low_video_kbps = 600.0 * mult * damage_factor
    high_video_kbps = 2400.0 * mult
    if rc == "crf_capped":
        cap = float(s["bitrate_kbps"])
        low_video_kbps = min(low_video_kbps, cap)
        high_video_kbps = min(high_video_kbps, cap)

    low_mb = (low_video_kbps + audio_kbps) * 60.0 / 8.0 / 1024.0
    high_mb = (high_video_kbps + audio_kbps) * 60.0 / 8.0 / 1024.0
    lo_r = max(1, int(round(low_mb)))
    hi_r = max(lo_r, int(round(high_mb)))
    if lo_r == hi_r:
        return f"~{lo_r} MB/min"
    return f"~{lo_r}–{hi_r} MB/min"


def format_capture_profile_summary(
    prefs: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
) -> str:
    """Return a concise summary like `Medio · 30 FPS · ~5–18 MB/min`."""
    p = sanitize_recorder_prefs(prefs if prefs is not None else load_recorder_prefs())
    s = sanitize_capture_settings(settings if settings is not None else load_capture_settings())
    prof_key = s.get("quality_profile", "custom")
    if prof_key in QUALITY_PROFILES:
        prof_lbl = QUALITY_PROFILES[prof_key]["label"]
    else:
        rc = s["rate_control"]
        if rc == "cbr":
            prof_lbl = f"CBR {s['bitrate_kbps'] / 1000:.1f} Mbps"
        else:
            prof_lbl = f"CRF {s['crf']}"
    est = estimate_mb_per_minute(p, s)
    return f"{prof_lbl} · {p['fps']} FPS · {est}"


def format_duration(seconds: float) -> str:
    """Format elapsed seconds as MM:SS or H:MM:SS."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


# ---------------------------------------------------------------------------
# PipeWire audio & v4l2loopback virtual camera helpers
# ---------------------------------------------------------------------------

def parse_wpctl_node_name(inspect_output: str) -> str | None:
    """Extract PipeWire `node.name` from `wpctl inspect` output."""
    if not inspect_output:
        return None
    m = re.search(r'node\.name\s*=\s*"([^"]+)"', inspect_output)
    return m.group(1).strip() if m and m.group(1).strip() else None


def resolve_default_audio_device(audio_mode: str) -> str | None:
    """Resolve the Pulse/PipeWire source device name for `system`, `mic`, or `none`."""
    if audio_mode == "none":
        return None
    if audio_mode == "system":
        ok, out, _ = run_cmd(["wpctl", "inspect", "@DEFAULT_AUDIO_SINK@"], timeout=2.5)
        if not ok:
            return None
        node = parse_wpctl_node_name(out)
        return f"{node}.monitor" if node else None
    if audio_mode == "mic":
        ok, out, _ = run_cmd(["wpctl", "inspect", "@DEFAULT_AUDIO_SOURCE@"], timeout=2.5)
        if not ok:
            return None
        return parse_wpctl_node_name(out)
    return None


def find_virtual_camera_device() -> tuple[str, str] | None:
    """Locate an active v4l2loopback device for screen streaming, returning (device_path, label)."""
    sys_v4l = Path("/sys/class/video4linux")
    preferred: tuple[str, str] | None = None
    fallback: tuple[str, str] | None = None
    try:
        if sys_v4l.is_dir():
            for entry in sorted(sys_v4l.iterdir()):
                if not entry.name.startswith("video"):
                    continue
                dev_path = f"/dev/{entry.name}"
                if not os.path.exists(dev_path):
                    continue
                label_file = entry / "name"
                label = label_file.read_text(encoding="utf-8", errors="ignore").strip() if label_file.is_file() else ""
                low = label.lower()
                if VIRTUAL_CAM_LABEL.lower() in low or "turing" in low or "screen" in low:
                    preferred = (dev_path, label or VIRTUAL_CAM_LABEL)
                    break
                if "loopback" in low or "virtual" in low or entry.name == f"video{VIRTUAL_CAM_DEFAULT_NR}":
                    if fallback is None:
                        fallback = (dev_path, label or "Cámara virtual")
    except OSError:
        pass
    if preferred is not None:
        return preferred
    if fallback is not None:
        return fallback
    default_dev = f"/dev/video{VIRTUAL_CAM_DEFAULT_NR}"
    if os.path.exists(default_dev):
        return (default_dev, VIRTUAL_CAM_LABEL)
    return None


# ---------------------------------------------------------------------------
# Command builders (wf-recorder record, wf-recorder v4l2 stream, grim)
# ---------------------------------------------------------------------------

def build_wf_stream_cmd(
    device: str,
    *,
    geometry: str | None = None,
    output_name: str | None = None,
    fps: int = 30,
) -> list[str]:
    """Build a wf-recorder command that streams Wayland screen frames into a v4l2loopback device."""
    clean_fps = max(10, min(60, int(fps)))
    cmd = [
        "wf-recorder",
        "-m",
        "v4l2",
        "-c",
        "rawvideo",
        "-x",
        "yuv420p",
        "-D",
        "-r",
        str(clean_fps),
        "-f",
        device,
    ]
    if geometry:
        cmd.extend(["-g", geometry])
    elif output_name:
        cmd.extend(["-o", output_name])
    return cmd


def build_wf_recorder_cmd(
    output_file: Path | str,
    *,
    geometry: str | None = None,
    output_name: str | None = None,
    audio_device: str | None = None,
    fps: int = 30,
    audio_backend: str | None = None,
    codec: str = DEFAULT_RECORDER_CODEC,
    rate_control: str = DEFAULT_RECORDER_RATE_CONTROL,
    crf: int = DEFAULT_RECORDER_CRF,
    bitrate_kbps: int = DEFAULT_RECORDER_BITRATE_KBPS,
    preset: str = DEFAULT_RECORDER_PRESET,
    tune: str | None = DEFAULT_RECORDER_TUNE,
    bframes: int = DEFAULT_RECORDER_BFRAMES,
    pixel_format: str = DEFAULT_RECORDER_PIXFMT,
    no_damage: bool = False,
    audio_bitrate_kbps: int = DEFAULT_RECORDER_AUDIO_BITRATE_KBPS,
    threads: int = 4,
) -> list[str]:
    """Build a wf-recorder CLI command with configurable rate control, profiles & low-RAM threading."""
    clean_codec = codec if codec in VALID_CODECS else DEFAULT_RECORDER_CODEC
    clean_rc = rate_control if rate_control in VALID_RATE_CONTROLS else DEFAULT_RECORDER_RATE_CONTROL
    clean_pixfmt = pixel_format if pixel_format in VALID_PIXFMTS else DEFAULT_RECORDER_PIXFMT
    clean_preset = preset if preset in VALID_PRESETS else DEFAULT_RECORDER_PRESET
    clean_crf = _clamp_int(crf, DEFAULT_RECORDER_CRF, 16, 38)
    clean_kbps = _clamp_int(bitrate_kbps, DEFAULT_RECORDER_BITRATE_KBPS, 500, 25000)
    clean_bframes = _clamp_int(bframes, DEFAULT_RECORDER_BFRAMES, 0, 4)
    clean_audio_kbps = _clamp_int(audio_bitrate_kbps, DEFAULT_RECORDER_AUDIO_BITRATE_KBPS, 64, 320)
    clean_threads = _clamp_int(threads, 4, 1, 16)

    cmd = [
        "wf-recorder",
        "-y",
        "-x",
        clean_pixfmt,
        "-c",
        clean_codec,
        "-p",
        f"preset={clean_preset}",
    ]

    if clean_rc in ("crf", "crf_capped"):
        cmd.extend(["-p", f"crf={clean_crf}"])

    if clean_codec == "libx264":
        cmd.extend(["-p", f"threads={clean_threads}"])
        if tune and tune != "none" and tune in VALID_TUNES:
            cmd.extend(["-p", f"tune={tune}"])
        if clean_rc == "cbr":
            cmd.extend(["-p", f"x264-params=bitrate={clean_kbps}:vbv-maxrate={clean_kbps}:vbv-bufsize={clean_kbps * 2}"])
        elif clean_rc == "crf_capped":
            cmd.extend(["-p", f"x264-params=vbv-maxrate={clean_kbps}:vbv-bufsize={clean_kbps * 2}"])
        cmd.extend(["-b", str(clean_bframes)])
    else:
        # wf-recorder 0.6.0 fails on libx265 when -b is forced alongside preset/crf
        if clean_rc == "cbr":
            cmd.extend(["-p", f"x265-params=bitrate={clean_kbps}:vbv-maxrate={clean_kbps}:vbv-bufsize={clean_kbps * 2}"])
        elif clean_rc == "crf_capped":
            cmd.extend(["-p", f"x265-params=vbv-maxrate={clean_kbps}:vbv-bufsize={clean_kbps * 2}"])

    cmd.extend(["-r", str(int(fps))])
    if no_damage:
        cmd.append("-D")

    if geometry:
        cmd.extend(["-g", geometry])
    elif output_name:
        cmd.extend(["-o", output_name])

    if audio_device:
        cmd.append(f"--audio={audio_device}")
        if audio_backend:
            cmd.append(f"--audio-backend={audio_backend}")
        cmd.extend(["-C", "aac", "-P", f"b={clean_audio_kbps}k"])

    cmd.extend(["-f", str(output_file)])
    return cmd


def build_grim_cmd(
    output_file: Path | str,
    *,
    geometry: str | None = None,
    output_name: str | None = None,
    fmt: str = "png",
    jpeg_quality: int = 92,
    png_level: int = 6,
    include_cursor: bool = False,
) -> list[str]:
    """Build a grim CLI command for fullscreen or region screenshots."""
    clean_fmt = fmt if fmt in VALID_SCREENSHOT_FORMATS else "png"
    cmd = ["grim", "-t", clean_fmt]
    if clean_fmt == "jpeg":
        cmd.extend(["-q", str(_clamp_int(jpeg_quality, 92, 50, 100))])
    else:
        cmd.extend(["-l", str(_clamp_int(png_level, 6, 0, 9))])
    if include_cursor:
        cmd.append("-c")
    if geometry:
        cmd.extend(["-g", geometry])
    elif output_name:
        cmd.extend(["-o", output_name])
    cmd.append(str(output_file))
    return cmd


def _format_mode_summary(area: str, audio: str, fps: int) -> str:
    area_lbl = _AREA_LABELS.get(area, "Pantalla completa")
    audio_lbl = _AUDIO_LABELS.get(audio, "Sin audio")
    return f"{area_lbl} · {audio_lbl} · {int(fps)} FPS"


def _send_notification(
    app_name: str,
    summary: str,
    body: str = "",
    *,
    icon: str = "media-record-symbolic",
    transient: bool = False,
    expire_ms: int | None = None,
) -> None:
    if not shutil.which("notify-send", path=build_gui_env().get("PATH", "")):
        return
    cmd = ["notify-send", "-a", app_name, "-i", icon]
    if transient:
        cmd.append("-e")
    if expire_ms is not None:
        cmd.extend(["-t", str(int(expire_ms))])
    cmd.append(summary)
    if body:
        cmd.append(body)
    try:
        subprocess.Popen(
            cmd,
            env=build_gui_env(),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Screenshots
# ---------------------------------------------------------------------------

def open_screenshots_folder() -> bool:
    """Ensure configured screenshots directory exists and open it."""
    folder = Path(load_capture_settings()["screenshots_dir"])
    folder.mkdir(parents=True, exist_ok=True)
    return launch_detached(["xdg-open", str(folder)])


def take_screenshot(
    *,
    area: str | None = None,
    countdown: int | None = None,
    fmt: str | None = None,
    include_cursor: bool | None = None,
    copy_to_clipboard: bool | None = None,
    save_to_disk: bool | None = None,
    output_file: Path | str | None = None,
    output_name: str | None = None,
    notify: bool = True,
    on_before_capture: Callable[[], None] | None = None,
    on_done: Callable[[dict[str, Any]], None] | None = None,
    blocking: bool = False,
) -> bool:
    """Capture a screenshot via grim/slurp/wl-copy."""
    settings = load_capture_settings()
    eff_area = area if area in VALID_AREAS else settings["screenshot_area"]
    eff_countdown = int(countdown) if countdown in VALID_COUNTDOWNS else int(settings["screenshot_countdown"])
    eff_fmt = fmt if fmt in VALID_SCREENSHOT_FORMATS else settings["screenshot_format"]
    eff_cursor = settings["screenshot_include_cursor"] if include_cursor is None else bool(include_cursor)
    eff_copy = settings["screenshot_copy"] if copy_to_clipboard is None else bool(copy_to_clipboard)
    eff_save = settings["screenshot_save"] if save_to_disk is None else bool(save_to_disk)

    if output_file is not None:
        eff_save = True
    if not eff_copy and not eff_save:
        eff_copy = True

    gui_env = build_gui_env()
    path_env = gui_env.get("PATH", "")
    if not shutil.which("grim", path=path_env):
        if notify:
            _send_notification("Captura de pantalla", "Error al capturar", "No se encontró grim en PATH.", icon="camera-photo-symbolic")
        return False
    if eff_area == "region" and not shutil.which("slurp", path=path_env):
        if notify:
            _send_notification("Captura de pantalla", "Error al capturar", "No se encontró slurp para seleccionar región.", icon="camera-photo-symbolic")
        return False
    if eff_copy and not shutil.which("wl-copy", path=path_env):
        eff_copy = False
        if not eff_save:
            if notify:
                _send_notification("Captura de pantalla", "Error al capturar", "No se encontró wl-copy para copiar la imagen.", icon="camera-photo-symbolic")
            return False

    result_ok = True

    def _worker() -> None:
        nonlocal result_ok
        if on_before_capture is not None:
            _dispatch_callback(on_before_capture)
            time.sleep(0.24)

        geometry: str | None = None
        target_output: str | None = output_name
        if eff_area == "region":
            try:
                slurp_proc = subprocess.run(
                    ["slurp"],
                    env=gui_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
            except OSError as exc:
                result_ok = False
                if notify:
                    _send_notification("Captura de pantalla", "Error al capturar", str(exc), icon="camera-photo-symbolic")
                return
            geom = (slurp_proc.stdout or "").strip()
            if slurp_proc.returncode != 0 or not geom:
                result_ok = False
                return
            geometry = geom
            time.sleep(0.12)
        elif not target_output:
            target_output = resolve_focused_output()

        if eff_countdown > 0:
            for rem in range(eff_countdown, 0, -1):
                if notify:
                    _send_notification(
                        "Captura de pantalla",
                        "Captura de pantalla",
                        f"Tomando captura en {rem}…",
                        icon="camera-photo-symbolic",
                        transient=True,
                        expire_ms=1000,
                    )
                time.sleep(1.0)

        ext = "jpg" if eff_fmt == "jpeg" else "png"
        out_path: Path | None = None
        if eff_save:
            if output_file is not None:
                out_path = Path(output_file)
                out_path.parent.mkdir(parents=True, exist_ok=True)
            else:
                target_dir = Path(settings["screenshots_dir"])
                try:
                    target_dir.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    result_ok = False
                    if notify:
                        _send_notification("Captura de pantalla", "Error al guardar", str(exc), icon="camera-photo-symbolic")
                    return
                ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                out_path = target_dir / f"Captura_{ts}.{ext}"

            grim_cmd = build_grim_cmd(
                out_path,
                geometry=geometry,
                output_name=target_output,
                fmt=eff_fmt,
                jpeg_quality=settings["screenshot_jpeg_quality"],
                png_level=settings["screenshot_png_level"],
                include_cursor=eff_cursor,
            )
            res = subprocess.run(grim_cmd, env=gui_env, capture_output=True, text=True, check=False)
            if res.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
                result_ok = False
                msg = (res.stderr or "").strip() or "grim no pudo generar la captura"
                if notify:
                    _send_notification("Captura de pantalla", "Error al capturar", msg, icon="camera-photo-symbolic")
                return

        copied = False
        if eff_copy:
            mime = "image/jpeg" if eff_fmt == "jpeg" else "image/png"
            try:
                if out_path is not None and out_path.exists():
                    img_bytes = out_path.read_bytes()
                    cp = subprocess.run(["wl-copy", "--type", mime], input=img_bytes, env=gui_env, check=False)
                    copied = cp.returncode == 0
                else:
                    grim_cmd = build_grim_cmd(
                        "-",
                        geometry=geometry,
                        output_name=target_output,
                        fmt=eff_fmt,
                        jpeg_quality=settings["screenshot_jpeg_quality"],
                        png_level=settings["screenshot_png_level"],
                        include_cursor=eff_cursor,
                    )
                    gr = subprocess.run(grim_cmd, env=gui_env, capture_output=True, check=False)
                    if gr.returncode == 0 and gr.stdout:
                        cp = subprocess.run(["wl-copy", "--type", mime], input=gr.stdout, env=gui_env, check=False)
                        copied = cp.returncode == 0
            except OSError:
                copied = False

        if on_done is not None:
            payload = {"file": str(out_path) if out_path else None, "copied": copied}
            if blocking:
                on_done(payload)
            else:
                _dispatch_callback(lambda: on_done(payload))

        if not notify:
            return

        if out_path is not None:
            body = out_path.name + (" · Copiada al portapapeles" if copied else "")
            if blocking:
                _send_notification("Captura de pantalla", "Captura guardada", body, icon="camera-photo-symbolic")
            elif shutil.which("notify-send", path=path_env):
                cmd = [
                    "notify-send",
                    "-a",
                    "Captura de pantalla",
                    "-i",
                    "camera-photo-symbolic",
                    "-A",
                    "open=Abrir imagen",
                    "-A",
                    "folder=Abrir carpeta",
                    "Captura guardada",
                    body,
                ]
                try:
                    proc = subprocess.Popen(
                        cmd,
                        env=gui_env,
                        start_new_session=True,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                    )
                    out, _ = proc.communicate(timeout=120)
                    action = (out or "").strip()
                    if action == "open":
                        launch_detached(["xdg-open", str(out_path)])
                    elif action == "folder":
                        launch_detached(["xdg-open", str(out_path.parent)])
                except Exception:
                    pass
        elif copied:
            _send_notification(
                "Captura de pantalla",
                "Captura copiada",
                "La imagen está lista en el portapapeles.",
                icon="camera-photo-symbolic",
                transient=True,
                expire_ms=3000,
            )

    if blocking:
        _worker()
        return result_ok
    threading.Thread(target=_worker, daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# ScreenRecorder lifecycle controller (recording + v4l2 virtual camera stream)
# ---------------------------------------------------------------------------

class ScreenRecorder:
    """Thread-safe controller managing wf-recorder lifecycle, countdowns & virtual camera streaming."""

    def __init__(
        self,
        recordings_dir: Path | None = None,
        prefs_file: Path = PREFS_FILE,
        runtime_state_file: Path = RUNTIME_STATE_FILE,
        settings_file: Path = ADVANCED_PREFS_FILE,
        notifications: bool = True,
    ) -> None:
        self._explicit_recordings_dir = recordings_dir
        self.recordings_dir = recordings_dir if recordings_dir is not None else RECORDINGS_DIR
        self.prefs_file = prefs_file
        self.settings_file = settings_file
        self.runtime_state_file = runtime_state_file
        self.notifications = notifications

        self._lock = threading.Lock()
        self._callbacks: list[Callable[[dict[str, Any]], None]] = []
        self._state: str = "idle"
        self._mode: str = "record"  # "record" | "stream"
        self._stream_device: str | None = None
        self._stream_label: str | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._active_notif_proc: subprocess.Popen[str] | None = None
        self._started_at: float | None = None
        self._output_file: Path | None = None
        self._mode_summary: str = ""
        self._countdown_remaining: int = 0
        self._cancel_event = threading.Event()
        self._last_file: Path | None = None
        self._last_error: str | None = None
        self._session_id: int = 0

    def _effective_recordings_dir(self, settings: dict[str, Any] | None = None) -> Path:
        if self._explicit_recordings_dir is not None:
            return self._explicit_recordings_dir
        cfg = settings if settings is not None else load_capture_settings(self.settings_file)
        return Path(cfg["recordings_dir"])

    def on_state_changed(self, callback: Callable[[dict[str, Any]], None]) -> None:
        """Register a state listener (dispatched on GLib loop if active, else directly)."""
        with self._lock:
            if callback not in self._callbacks:
                self._callbacks.append(callback)

    def _emit_state(self) -> None:
        status = self.get_status()
        with self._lock:
            cbs = list(self._callbacks)

        def _deliver() -> None:
            for cb in cbs:
                try:
                    cb(status)
                except Exception:
                    pass

        _dispatch_callback(_deliver)

    def _write_runtime_state(self, status: dict[str, Any]) -> None:
        try:
            self.runtime_state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "state": status["state"],
                "mode": status["mode"],
                "recording": status["recording"],
                "streaming": status["streaming"],
                "stream_device": status["stream_device"],
                "output_file": status["output_file"],
                "mode_summary": status["mode_summary"],
                "pid": self._proc.pid if self._proc and self._proc.poll() is None else None,
                "updated_at": time.time(),
            }
            tmp = self.runtime_state_file.with_suffix(f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self.runtime_state_file)
        except Exception:
            pass

    @staticmethod
    def _has_external_wf_recorder() -> bool:
        ok, _, _ = run_cmd(["pgrep", "-x", "wf-recorder"], timeout=1.5)
        return ok

    def is_recording(self) -> bool:
        """Return True if a managed or external wf-recorder instance is currently running."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            if self._state in ("selecting", "countdown", "recording", "stopping"):
                return True
        return self._has_external_wf_recorder()

    def is_streaming(self) -> bool:
        st = self.get_status()
        return bool(st.get("streaming"))

    def get_status(self) -> dict[str, Any]:
        """Return a snapshot dict describing the current recorder state."""
        with self._lock:
            proc_alive = self._proc is not None and self._proc.poll() is None
            state = self._state
            if state == "idle" and proc_alive:
                state = "recording"
            elapsed = (
                max(0.0, time.monotonic() - self._started_at)
                if self._started_at is not None and state in ("recording", "stopping")
                else 0.0
            )
            return {
                "state": state,
                "mode": self._mode,
                "recording": (state in ("recording", "stopping") or proc_alive) and self._mode == "record",
                "streaming": (state in ("recording", "stopping") or proc_alive) and self._mode == "stream",
                "busy": state in ("selecting", "countdown", "recording", "stopping") or proc_alive,
                "stream_device": self._stream_device,
                "stream_label": self._stream_label,
                "elapsed_sec": elapsed,
                "output_file": str(self._output_file) if self._output_file else None,
                "mode_summary": self._mode_summary,
                "countdown_remaining": self._countdown_remaining,
                "last_file": str(self._last_file) if self._last_file else None,
                "last_error": self._last_error,
            }

    def open_recordings_folder(self) -> bool:
        """Ensure recordings directory exists and open it in the file manager."""
        folder = self._effective_recordings_dir()
        folder.mkdir(parents=True, exist_ok=True)
        return launch_detached(["xdg-open", str(folder)])

    def _notify(
        self,
        summary: str,
        body: str = "",
        *,
        icon: str = "media-record-symbolic",
        transient: bool = False,
        expire_ms: int | None = None,
    ) -> None:
        if not self.notifications:
            return
        _send_notification(
            "Grabación de pantalla",
            summary,
            body,
            icon=icon,
            transient=transient,
            expire_ms=expire_ms,
        )

    def _dismiss_active_notif(self) -> None:
        with self._lock:
            np = self._active_notif_proc
            self._active_notif_proc = None
        if np is not None and np.poll() is None:
            try:
                np.terminate()
            except OSError:
                pass

    def _spawn_recording_notification(self, summary_text: str, session_id: int, *, streaming: bool = False) -> None:
        if not self.notifications or not shutil.which("notify-send", path=build_gui_env().get("PATH", "")):
            return

        def _worker() -> None:
            title = "Transmitiendo pantalla a apps" if streaming else "Grabando pantalla"
            icon = "video-display-symbolic" if streaming else "media-record-symbolic"
            cmd = [
                "notify-send",
                "-a",
                "Captura de pantalla",
                "-i",
                icon,
                "-A",
                "stop=Detener",
                title,
                summary_text,
            ]
            try:
                np = subprocess.Popen(
                    cmd,
                    env=build_gui_env(),
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
            except OSError:
                return
            with self._lock:
                if self._session_id != session_id or self._state != "recording":
                    try:
                        np.terminate()
                    except OSError:
                        pass
                    return
                self._active_notif_proc = np
            try:
                out, _ = np.communicate()
                if out.strip() == "stop":
                    self.stop()
            except Exception:
                pass
            finally:
                with self._lock:
                    if self._active_notif_proc is np:
                        self._active_notif_proc = None

        threading.Thread(target=_worker, daemon=True).start()

    def _spawn_saved_notification(self, out_file: Path, duration_str: str) -> None:
        if not self.notifications or not shutil.which("notify-send", path=build_gui_env().get("PATH", "")):
            return

        def _worker() -> None:
            cmd = [
                "notify-send",
                "-a",
                "Grabación de pantalla",
                "-i",
                "folder-videos-symbolic",
                "-A",
                "open=Abrir video",
                "-A",
                "folder=Abrir carpeta",
                "Grabación guardada",
                f"{out_file.name} ({duration_str})",
            ]
            try:
                proc = subprocess.Popen(
                    cmd,
                    env=build_gui_env(),
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                out, _ = proc.communicate(timeout=120)
                action = (out or "").strip()
                if action == "open":
                    launch_detached(["xdg-open", str(out_file)])
                elif action == "folder":
                    launch_detached(["xdg-open", str(out_file.parent)])
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def start(
        self,
        area: str | None = None,
        audio: str | None = None,
        fps: int | None = None,
        countdown: int | None = None,
        profile: str | None = None,
        output_file: Path | str | None = None,
        output_name: str | None = None,
        on_before_capture: Callable[[], None] | None = None,
    ) -> bool:
        """Start screen recording using saved or profile-selected encoding settings."""
        existing = load_recorder_prefs(path=self.prefs_file)
        prefs = save_recorder_prefs(
            {
                "area": existing["area"] if area is None else area,
                "audio": existing["audio"] if audio is None else audio,
                "fps": existing["fps"] if fps is None else fps,
                "countdown": existing["countdown"] if countdown is None else countdown,
            },
            path=self.prefs_file,
        )
        adv = load_capture_settings(path=self.settings_file)
        if profile in QUALITY_PROFILES:
            adv = apply_quality_profile(adv, profile)

        area = prefs["area"]
        audio = prefs["audio"]
        fps = prefs["fps"]
        countdown = prefs["countdown"]
        target_dir = self._effective_recordings_dir(adv)

        gui_env = build_gui_env()
        path_env = gui_env.get("PATH", "")
        if not shutil.which("wf-recorder", path=path_env):
            with self._lock:
                self._last_error = "wf-recorder no está instalado en el sistema"
            self._notify("Error al grabar", "No se encontró wf-recorder en PATH.")
            self._emit_state()
            return False

        if area == "region" and not shutil.which("slurp", path=path_env):
            with self._lock:
                self._last_error = "slurp no está instalado para seleccionar región"
            self._notify("Error al grabar", "No se encontró slurp para seleccionar región.")
            self._emit_state()
            return False

        with self._lock:
            if self._state != "idle" or (self._proc is not None and self._proc.poll() is None):
                return False
            if self._has_external_wf_recorder():
                return False
            self._session_id += 1
            session_id = self._session_id
            self._mode = "record"
            self._stream_device = None
            self._stream_label = None
            self._cancel_event.clear()
            self._last_error = None
            self._countdown_remaining = 0
            self._mode_summary = _format_mode_summary(area, audio, fps)
            self._state = "selecting" if area == "region" else ("countdown" if countdown > 0 else "recording")

        self._emit_state()

        def _workflow() -> None:
            if on_before_capture is not None:
                _dispatch_callback(on_before_capture)
                time.sleep(0.22)

            if self._cancel_event.is_set():
                self._reset_to_idle(session_id)
                return

            geometry: str | None = None
            if area == "region":
                with self._lock:
                    if self._session_id != session_id:
                        return
                    self._state = "selecting"
                self._emit_state()
                try:
                    slurp_proc = subprocess.run(
                        ["slurp"],
                        env=gui_env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                except OSError as exc:
                    self._fail_and_reset(session_id, f"No se pudo ejecutar slurp: {exc}")
                    return

                geom = (slurp_proc.stdout or "").strip()
                if slurp_proc.returncode != 0 or not geom:
                    self._reset_to_idle(session_id)
                    return
                geometry = geom

            if self._cancel_event.is_set():
                self._reset_to_idle(session_id)
                return

            if countdown > 0:
                for rem in range(countdown, 0, -1):
                    if self._cancel_event.is_set():
                        self._reset_to_idle(session_id)
                        return
                    with self._lock:
                        if self._session_id != session_id:
                            return
                        self._state = "countdown"
                        self._countdown_remaining = rem
                    self._emit_state()
                    self._notify(
                        "Grabación de pantalla",
                        f"Iniciando en {rem}…",
                        transient=True,
                        expire_ms=1000,
                    )
                    if self._cancel_event.wait(1.0):
                        self._reset_to_idle(session_id)
                        return

            audio_device = resolve_default_audio_device(audio)
            resolved_out = None if geometry else (output_name or resolve_focused_output())

            if output_file is not None:
                out_path = Path(output_file)
                try:
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    self._fail_and_reset(session_id, f"No se pudo crear la carpeta destino: {exc}")
                    return
            else:
                try:
                    target_dir.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    self._fail_and_reset(session_id, f"No se pudo crear la carpeta de grabaciones: {exc}")
                    return
                ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
                out_path = target_dir / f"Grabacion_{ts}.mp4"

            cmd = build_wf_recorder_cmd(
                out_path,
                geometry=geometry,
                output_name=resolved_out,
                audio_device=audio_device,
                fps=fps,
                codec=adv["codec"],
                rate_control=adv["rate_control"],
                crf=adv["crf"],
                bitrate_kbps=adv["bitrate_kbps"],
                preset=adv["preset"],
                tune=adv["tune"],
                bframes=adv["bframes"],
                pixel_format=adv["pixel_format"],
                no_damage=adv["no_damage"],
                audio_bitrate_kbps=adv["audio_bitrate_kbps"],
            )

            try:
                proc = subprocess.Popen(
                    cmd,
                    env=gui_env,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            except OSError as exc:
                self._fail_and_reset(session_id, f"No se pudo iniciar wf-recorder: {exc}")
                return

            time.sleep(0.35)
            if proc.poll() is not None:
                _, stderr_txt = proc.communicate()
                msg = (stderr_txt or "").strip().splitlines()[-1] if stderr_txt else "wf-recorder falló al iniciar"
                self._fail_and_reset(session_id, msg)
                return

            with self._lock:
                if self._session_id != session_id:
                    try:
                        proc.send_signal(signal.SIGINT)
                    except OSError:
                        pass
                    return
                self._proc = proc
                self._output_file = out_path
                self._started_at = time.monotonic()
                self._countdown_remaining = 0
                self._state = "recording"

            status = self.get_status()
            self._write_runtime_state(status)
            self._emit_state()
            self._spawn_recording_notification(self._mode_summary, session_id)

            _, stderr_txt = proc.communicate()
            duration_sec = 0.0
            with self._lock:
                if self._started_at is not None:
                    duration_sec = max(0.0, time.monotonic() - self._started_at)
                if self._proc is proc:
                    self._proc = None
                self._started_at = None
                self._output_file = None
                self._countdown_remaining = 0
                self._state = "idle"
                saved_ok = out_path.exists() and out_path.stat().st_size > 0
                if saved_ok:
                    self._last_file = out_path
                    self._last_error = None
                else:
                    err_line = (stderr_txt or "").strip().splitlines()[-1] if stderr_txt else "La grabación no produjo archivo"
                    self._last_error = err_line

            self._dismiss_active_notif()
            self._write_runtime_state(self.get_status())
            self._emit_state()

            if saved_ok:
                self._spawn_saved_notification(out_path, format_duration(duration_sec))
            else:
                self._notify("Error al grabar", self._last_error or "No se pudo guardar el video.")

        threading.Thread(target=_workflow, daemon=True).start()
        return True

    def start_stream(
        self,
        area: str | None = None,
        fps: int | None = None,
        device: str | None = None,
        output_name: str | None = None,
        on_before_capture: Callable[[], None] | None = None,
    ) -> bool:
        """Stream live Wayland screen (monitor or region) to a v4l2loopback virtual camera."""
        existing = load_recorder_prefs(path=self.prefs_file)
        area_eff = existing["area"] if area is None else area
        fps_eff = min(60, max(15, int(existing["fps"] if fps is None else fps)))

        gui_env = build_gui_env()
        path_env = gui_env.get("PATH", "")
        if not shutil.which("wf-recorder", path=path_env):
            with self._lock:
                self._last_error = "wf-recorder no está instalado en el sistema"
            self._notify("Error al transmitir", "No se encontró wf-recorder en PATH.")
            self._emit_state()
            return False

        if area_eff == "region" and not shutil.which("slurp", path=path_env):
            with self._lock:
                self._last_error = "slurp no está instalado para seleccionar región"
            self._notify("Error al transmitir", "No se encontró slurp para seleccionar región.")
            self._emit_state()
            return False

        if device:
            dev_path = device
            card_label = VIRTUAL_CAM_LABEL
        else:
            vcam = find_virtual_camera_device()
            if vcam is None:
                msg = "Cámara virtual no activa (carga v4l2loopback con exclusive_caps=1)"
                with self._lock:
                    self._last_error = msg
                self._notify(
                    "Cámara virtual no disponible",
                    'Ejecuta: sudo modprobe v4l2loopback video_nr=10 card_label="Turing Screen Stream" exclusive_caps=1',
                    icon="video-display-symbolic",
                )
                self._emit_state()
                return False
            dev_path, card_label = vcam

        with self._lock:
            if self._state != "idle" or (self._proc is not None and self._proc.poll() is None):
                return False
            if self._has_external_wf_recorder():
                return False
            self._session_id += 1
            session_id = self._session_id
            self._mode = "stream"
            self._stream_device = dev_path
            self._stream_label = card_label
            self._cancel_event.clear()
            self._last_error = None
            self._countdown_remaining = 0
            area_lbl = "Región" if area_eff == "region" else "Pantalla"
            self._mode_summary = f"{card_label} ({dev_path}) · {area_lbl} · {fps_eff} FPS"
            self._state = "selecting" if area_eff == "region" else "recording"

        self._emit_state()

        def _workflow() -> None:
            if on_before_capture is not None:
                _dispatch_callback(on_before_capture)
                time.sleep(0.22)

            if self._cancel_event.is_set():
                self._reset_to_idle(session_id)
                return

            geometry: str | None = None
            if area_eff == "region":
                try:
                    slurp_proc = subprocess.run(
                        ["slurp"],
                        env=gui_env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                except OSError as exc:
                    self._fail_and_reset(session_id, f"No se pudo ejecutar slurp: {exc}")
                    return

                geom = (slurp_proc.stdout or "").strip()
                if slurp_proc.returncode != 0 or not geom:
                    self._reset_to_idle(session_id)
                    return
                geometry = geom

            if self._cancel_event.is_set():
                self._reset_to_idle(session_id)
                return

            resolved_out = None if geometry else (output_name or resolve_focused_output())
            cmd = build_wf_stream_cmd(
                dev_path,
                geometry=geometry,
                output_name=resolved_out,
                fps=fps_eff,
            )

            try:
                proc = subprocess.Popen(
                    cmd,
                    env=gui_env,
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            except OSError as exc:
                self._fail_and_reset(session_id, f"No se pudo iniciar la transmisión: {exc}")
                return

            time.sleep(0.35)
            if proc.poll() is not None:
                _, stderr_txt = proc.communicate()
                msg = (stderr_txt or "").strip().splitlines()[-1] if stderr_txt else "wf-recorder falló al transmitir a v4l2"
                self._fail_and_reset(session_id, msg)
                return

            with self._lock:
                if self._session_id != session_id:
                    try:
                        proc.send_signal(signal.SIGINT)
                    except OSError:
                        pass
                    return
                self._proc = proc
                self._output_file = None
                self._started_at = time.monotonic()
                self._countdown_remaining = 0
                self._state = "recording"

            status = self.get_status()
            self._write_runtime_state(status)
            self._emit_state()
            self._spawn_recording_notification(self._mode_summary, session_id, streaming=True)

            proc.communicate()
            with self._lock:
                if self._proc is proc:
                    self._proc = None
                self._started_at = None
                self._output_file = None
                self._stream_device = None
                self._stream_label = None
                self._mode = "record"
                self._countdown_remaining = 0
                self._state = "idle"
                self._last_error = None

            self._dismiss_active_notif()
            self._write_runtime_state(self.get_status())
            self._emit_state()

        threading.Thread(target=_workflow, daemon=True).start()
        return True

    def _reset_to_idle(self, session_id: int) -> None:
        with self._lock:
            if self._session_id != session_id:
                return
            self._state = "idle"
            self._countdown_remaining = 0
            self._started_at = None
            self._output_file = None
        self._write_runtime_state(self.get_status())
        self._emit_state()

    def _fail_and_reset(self, session_id: int, message: str) -> None:
        with self._lock:
            if self._session_id != session_id:
                return
            self._last_error = message
            self._state = "idle"
            self._countdown_remaining = 0
            self._started_at = None
            self._output_file = None
        self._notify("Error al grabar", message)
        self._write_runtime_state(self.get_status())
        self._emit_state()

    def stop(self) -> None:
        """Stop an active recording/stream cleanly via SIGINT (or cancel countdown)."""
        with self._lock:
            self._cancel_event.set()
            proc = self._proc
            state = self._state
            if state in ("selecting", "countdown"):
                self._state = "idle"
                self._countdown_remaining = 0
                self._emit_state()
                return
            if proc is not None and proc.poll() is None:
                self._state = "stopping"

        if proc is not None and proc.poll() is None:
            self._emit_state()

            def _stop_proc() -> None:
                try:
                    proc.send_signal(signal.SIGINT)
                except OSError:
                    return
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        return
                    time.sleep(0.1)
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except Exception:
                        try:
                            proc.kill()
                        except OSError:
                            pass

            threading.Thread(target=_stop_proc, daemon=True).start()
            return

        if self._has_external_wf_recorder():
            def _stop_ext() -> None:
                run_cmd(["pkill", "-INT", "-x", "wf-recorder"], timeout=3.0)
                time.sleep(0.3)
                self._emit_state()

            threading.Thread(target=_stop_ext, daemon=True).start()
