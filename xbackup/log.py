"""Operational logging. Rule: logs carry IDs, counts, endpoints, status codes, costs and
balances only — never post text, media, bios or tokens — so problems can be debugged
without reading anyone's posts."""
from __future__ import annotations

import json
import logging
import logging.handlers
from pathlib import Path

log = logging.getLogger("xb")


def setup(data_dir: Path, verbose: bool = False) -> None:
    if log.handlers:
        return
    d = data_dir / "logs"
    d.mkdir(parents=True, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(d / "xb.log", maxBytes=5_000_000, backupCount=10,
                                              encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    sh = logging.StreamHandler()
    sh.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    sh.setLevel(logging.DEBUG if verbose else logging.WARNING)
    log.addHandler(fh)
    log.addHandler(sh)
    log.setLevel(logging.DEBUG)


def kv(event: str, **fields) -> str:
    """event key=value ... with JSON-encoded values (stable to grep and to parse)."""
    parts = [event]
    for k, v in fields.items():
        if v is None:
            continue
        parts.append(f"{k}={json.dumps(v, ensure_ascii=False, separators=(',', ':'))}")
    return " ".join(parts)


def safe_params(params: dict | None) -> dict:
    """Request params minus noise: field lists dropped, id lists summarized."""
    out = {}
    for k, v in (params or {}).items():
        if k.endswith(".fields") or k == "expansions":
            continue
        if k == "ids":
            ids = str(v).split(",")
            out["ids"] = f"{len(ids)} ids [{ids[0]}..{ids[-1]}]"
        else:
            out[k] = v
    return out


def payload_summary(j: dict) -> dict:
    """IDs and counts only."""
    data = j.get("data")
    items = data if isinstance(data, list) else ([data] if data else [])
    ids = [str(x.get("id")) for x in items if isinstance(x, dict) and x.get("id")]
    inc = j.get("includes") or {}
    errs = j.get("errors") or []
    return {
        "n": len(ids),
        "first_id": ids[0] if ids else None,
        "last_id": ids[-1] if ids else None,
        "inc": {k: len(v) for k, v in inc.items()} or None,
        "meta": {k: v for k, v in (j.get("meta") or {}).items() if k != "next_token"} or None,
        "has_next": bool((j.get("meta") or {}).get("next_token")),
        "errors": [{"id": e.get("resource_id") or e.get("value"), "title": e.get("title"),
                    "type": (e.get("type") or "").rsplit("/", 1)[-1]} for e in errs][:20] or None,
    }
