"""Per-user measurement preference shared by Studio and library workers."""
import json
import os
from pathlib import Path

from atomic_json import write_json


MODES = ("auto", "gpu-only")


def settings_path():
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return root / "LumaFrame Studio" / "light-policy.json"


def get_mode():
    error = "片库测光设置无效。请重新选择测光方式。"
    try:
        document = json.loads(settings_path().read_bytes())
    except FileNotFoundError:
        return "auto"
    except (ValueError, UnicodeError) as exc:
        raise ValueError(error) from exc
    if not isinstance(document, dict) or document.get("mode") not in MODES:
        raise ValueError(error)
    return document["mode"]


def set_mode(mode):
    if mode not in MODES:
        raise ValueError("Unknown library light measurement policy")
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {"mode": mode}, durable=True)


def gpu_only():
    return get_mode() == "gpu-only"
