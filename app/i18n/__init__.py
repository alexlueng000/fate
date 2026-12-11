"""Localized user-facing messages; domain values remain unchanged."""
import json
from pathlib import Path

_ROOT = Path(__file__).parent
_MESSAGES = json.loads((_ROOT / "zh-Hant.json").read_text(encoding="utf-8"))


def message(key: str, **values: object) -> str:
    return _MESSAGES[key].format(**values)
