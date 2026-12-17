"""Read only the Groq key without exporting other local settings."""

import os
from pathlib import Path


def groq_key(directory: Path) -> str:
    if "GROQ_API_KEY" in os.environ:
        return os.environ["GROQ_API_KEY"].strip()
    try:
        lines = (directory / ".env").read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return ""
    for line in lines:
        name, sep, value = line.partition("=")
        if sep and name.strip() == "GROQ_API_KEY":
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                return value[1:-1].strip()
            return value
    return ""
