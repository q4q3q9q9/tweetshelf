from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULTS: dict[str, Any] = yaml.safe_load(
    (Path(__file__).resolve().parent.parent / "config.example.yaml").read_text(encoding="utf-8")
) if (Path(__file__).resolve().parent.parent / "config.example.yaml").exists() else {}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def parse_keys_file(path: Path) -> dict[str, str]:
    """KEYS file: alternating 'Label' / 'value' lines (blank lines ignored),
    or 'NAME=value' lines. Returns normalized keys."""
    if not path.exists():
        return {}
    lines = [l.strip() for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    pairs: dict[str, str] = {}
    if lines and all("=" in l for l in lines):
        for l in lines:
            k, v = l.split("=", 1)
            pairs[k.strip()] = v.strip().strip('"')
    else:
        for i in range(0, len(lines) - 1, 2):
            pairs[lines[i]] = lines[i + 1]
    norm = {}
    for k, v in pairs.items():
        kl = k.lower().replace("_", " ")
        if "bearer" in kl:
            norm["bearer_token"] = v
        elif "client id" in kl:
            norm["client_id"] = v
        elif "client secret" in kl:
            norm["client_secret"] = v
        elif "refresh" in kl:
            norm["refresh_token"] = v
        elif "access token" in kl:
            norm["access_token"] = v
    return norm


@dataclass
class Config:
    raw: dict
    base: dict
    root: Path
    data_dir: Path
    keys: dict[str, str] = field(default_factory=dict)
    media_dir: Path | None = None    # media/, thumbs/, avatars/ (default: data_dir)
    backup_dir: Path | None = None   # daily database copies (default: data_dir/backup)

    def __getitem__(self, k):
        return self.raw[k]

    @property
    def proxy(self) -> str | None:
        return os.environ.get("XB_PROXY") or self.raw.get("proxy") or None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "xb.db"

    @property
    def secrets_dir(self) -> Path:
        return self.data_dir / "secrets"


def _dir(root: Path, env: str, value, default: Path) -> Path:
    v = os.environ.get(env) or value
    if not v:
        return default
    p = Path(v)
    return p if p.is_absolute() else (root / p).resolve()


def load_config(path: str | os.PathLike | None = None) -> Config:
    cfg_path = Path(path or os.environ.get("XB_CONFIG", "config.yaml")).resolve()
    user = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    raw = _merge(DEFAULTS, user or {})
    root = cfg_path.parent
    data_dir = Path(os.environ.get("XB_DATA_DIR") or raw.get("data_dir", "./data"))
    if not data_dir.is_absolute():
        data_dir = (root / data_dir).resolve()
    keys_path = Path(raw.get("keys_file", "./KEYS"))
    if not keys_path.is_absolute():
        keys_path = (root / keys_path).resolve()
    keys = parse_keys_file(keys_path)
    from .setup import load_app_keys          # entered on the web page ("连接 X")
    keys.update(load_app_keys(data_dir / "secrets"))
    for env, k in [("X_CLIENT_ID", "client_id"), ("X_CLIENT_SECRET", "client_secret"),
                   ("X_BEARER_TOKEN", "bearer_token")]:
        if os.environ.get(env):
            keys[k] = os.environ[env]
    data_dir.mkdir(parents=True, exist_ok=True)
    media_dir = _dir(root, "XB_MEDIA_DIR", raw.get("media_dir"), data_dir)
    backup_dir = _dir(root, "XB_BACKUP_DIR", raw.get("backup_dir"), data_dir / "backup")
    media_dir.mkdir(parents=True, exist_ok=True)
    return Config(raw=raw, base=raw, root=root, data_dir=data_dir, keys=keys,
                  media_dir=media_dir, backup_dir=backup_dir)
