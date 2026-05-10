from __future__ import annotations

import re


def snake_case(name: str) -> str:
    s = str(name).strip()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[-\s]+", "_", s)
    s = re.sub(r"_+", "_", s)
    return s.lower().strip("_") or "column"


def dedupe_columns(cols: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out: list[str] = []
    for c in cols:
        base = c
        n = seen.get(base, 0)
        if n:
            out.append(f"{base}_{n}")
        else:
            out.append(base)
        seen[base] = n + 1
    return out
