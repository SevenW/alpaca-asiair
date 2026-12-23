"""Persistent settings, edited through the Alpaca setup page."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields


@dataclass
class Config:
    asiair_host: str = ""              # IP or hostname of the ASIAIR
    rpc_port: int = 4700
    image_port: int = 4800
    key_path: str = ""                 # RSA PEM for the 4700 handshake (firmware 7.18+); blank = none
    camera_match: str = "183"          # substring of the camera name to pick when several are attached
    page: str = "preview"              # ASIAIR page used for capture: preview (full frame) | focus (centre crop)
    discard_frames: int = 0            # extra fresh frames to discard after changing settings
    default_gain: int = 111            # ASI183 unity gain
    default_offset: int = 10
    alpaca_port: int = 11111
    bind: str = "0.0.0.0"
    server_name: str = "ASIAIR Alpaca Bridge"
    location: str = ""
    path: str = "config.json"          # not saved in the file

    def save(self) -> None:
        data = {k: v for k, v in asdict(self).items() if k != "path"}
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    @classmethod
    def load(cls, path: str = "config.json") -> "Config":
        cfg = cls(path=path)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            names = {f.name for f in fields(cls)}
            for k, v in data.items():
                if k in names and k != "path":
                    setattr(cfg, k, v)
        return cfg
