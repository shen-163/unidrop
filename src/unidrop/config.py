# SPDX-License-Identifier: GPL-2.0-only
"""Settings and relay rules, as one JSON file per user."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import paths
from .router import Rule


@dataclass
class Settings:
    device_name: str = ""
    save_folder: str = ""
    ask: bool = True
    #: Which backends to start; a missing one is skipped with a reason.
    #: AirDrop is on by default because it costs nothing when owly is absent:
    #: `available()` says why, the router skips it, the others keep running.
    protocols: list[str] = field(default_factory=lambda: ["localsend", "airdrop"])
    localsend_port: int = 53317
    mta_enabled: bool = False
    #: The owly binary to drive, and the interface its radio lease creates.
    owly_binary: str = "owly"
    awdl_interface: str = "awdl0"
    #: Relay rules, stored as plain dicts so the file stays readable.
    rules: list[dict] = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        import platform

        return self.device_name.strip() or platform.node().split(".")[0] or "unidrop"

    @property
    def folder(self) -> Path:
        return Path(self.save_folder).expanduser() if self.save_folder.strip() \
            else paths.resolve().downloads

    def relay_rules(self) -> list[Rule]:
        rules = []
        for entry in self.rules:
            if isinstance(entry, dict):
                rules.append(Rule(**{k: v for k, v in entry.items()
                                     if k in Rule.__dataclass_fields__}))
        return rules

    @classmethod
    def load(cls, path: Path | None = None) -> "Settings":
        path = path or paths.resolve().config / "settings.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError):
            return cls()
        if not isinstance(raw, dict):
            return cls()
        known = {f.name for f in fields(cls)} - {"extra"}
        values = {k: v for k, v in raw.items() if k in known}
        values["extra"] = {k: v for k, v in raw.items() if k not in known}
        return cls(**values)

    def save(self, path: Path | None = None) -> Path:
        path = path or paths.resolve().config / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = asdict(self)
        extra = data.pop("extra", {}) or {}
        payload = {**extra, **data}
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(path)
        return path
