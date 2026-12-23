"""Persistent settings, edited through the Alpaca setup page."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from typing import List, Optional


@dataclass
class Config:
    asiair_host: str = ""              # IP or hostname of the ASIAIR
    rpc_port: int = 4700
    mount_port: int = 4400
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

    # Optional devices. Off by default: they move or switch real hardware, enable them deliberately.
    enable_telescope: bool = False
    enable_focuser: bool = False
    enable_switch: bool = False
    switch_write: bool = False         # allow Alpaca clients to change power outputs
    # Site used to restore the mount location after attaching (the Air zeroes it). None = read from the Air.
    site_latitude: Optional[float] = None
    site_longitude: Optional[float] = None
    site_elevation: float = 0.0
    min_altitude: float = 5.0          # refuse slews to targets below this altitude (deg)
    focuser_min: Optional[int] = None  # optional hard limits for focuser moves (steps); None = full range
    focuser_max: Optional[int] = None
    # Key used in pi_output_set2 for each power output (same order as pi_output_get2). "" = read-only.
    switch_keys: List[str] = field(default_factory=lambda: ["", "", "", "flat_panel"])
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
