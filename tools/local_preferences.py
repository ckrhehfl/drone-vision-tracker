"""Atomic writes for desktop settings kept in this checkout."""

import json
import tempfile
from pathlib import Path

LOCAL_CONFIG = Path(__file__).resolve().parents[1] / "config/local"


def write_preference(path, values):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as file:
            temporary = Path(file.name)
            json.dump(values, file, allow_nan=False)
            file.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
