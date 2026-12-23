"""ASCOM IFocuserV3 on top of the ASIAIR EAF focuser (TCP 4700).

Protocol notes (cpius/air-control; the read side was seen on this Air, moves are NOT yet verified):
* get_connected_focuser -> [{"name":"EAF","id":0}];  open_focuser([id]) (by ID, the name gives 524)
* get_focuser_state -> {"state": "close"|"idle"|...};  get_focuser_position -> int (318 if closed)
* move_focuser([absolute_position]);  stop_focuser;  get_focuser_info -> {max_step, ...} once open
* The EAF has ~125-150 steps of backlash and no compensation; this bridge does not add any.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from .asiair import AirError
from .config import Config
from .device import AlpacaError, INVALID_VALUE, NOT_CONNECTED, UNSPECIFIED, INVALID_OPERATION
from .hub import AirHub

log = logging.getLogger("focuser")

DEFAULT_MAX_STEP = 100000


class FocuserDevice:
    def __init__(self, cfg: Config, hub: AirHub):
        self.cfg, self.hub = cfg, hub
        self.connected = False
        self.max_step = DEFAULT_MAX_STEP
        self.name = "EAF"
        self._moving_until = 0.0                 # grace period: state may still read idle right after move_focuser
        self._lock = threading.RLock()

    def _call(self, method: str, params=None, timeout: float = 15.0):
        try:
            return self.hub.rpc().call(method, params if params is not None else [], timeout=timeout)
        except AirError as e:
            if e.code == 318:                                  # device not connected
                self.connected = False
                raise AlpacaError(NOT_CONNECTED, "the ASIAIR reports the focuser is not open")
            raise AlpacaError(UNSPECIFIED, f"{method}: {e}")

    def require(self) -> None:
        if not self.connected:
            raise AlpacaError(NOT_CONNECTED, "focuser is not connected")

    def connect(self) -> None:
        with self._lock:
            if self.connected:
                return
            if not self.cfg.asiair_host:
                raise AlpacaError(INVALID_OPERATION, "ASIAIR host is not configured")
            try:
                devs = self._call("get_connected_focuser") or []
                if not devs:
                    raise AlpacaError(NOT_CONNECTED, "no focuser is attached to the ASIAIR")
                self.name = devs[0].get("name", "EAF")
                state = (self._call("get_focuser_state") or {}).get("state", "close")
                if state == "close":
                    log.info("opening focuser %s", devs[0])
                    self._call("open_focuser", [devs[0].get("id", 0)], timeout=30)
                self._read_info(wait=True)
            except AirError as e:
                raise AlpacaError(NOT_CONNECTED, f"cannot open the focuser: {e}")
            self.connected = True

    def _read_info(self, wait: bool = False) -> dict:
        """get_focuser_info; right after open_focuser it can still say {"state":"close"}, so retry briefly."""
        info: dict = {}
        for _ in range(10 if wait else 1):
            info = self._call("get_focuser_info") or {}
            if info.get("max_step"):
                self.max_step = int(info["max_step"])
                return info
            time.sleep(0.5)
        return info

    def temperature(self) -> float:
        self.require()
        t = self._read_info().get("temperature")
        if t is None:
            raise AlpacaError(UNSPECIFIED, "the EAF did not report a temperature")
        return float(t)

    def disconnect(self) -> None:
        self.connected = False                   # leave it open on the Air: the ASIAIR app may be using it

    def position(self) -> int:
        self.require()
        return int(self._call("get_focuser_position"))

    def is_moving(self) -> bool:
        self.require()
        if time.time() < self._moving_until:
            return True
        st = (self._call("get_focuser_state") or {}).get("state", "idle")
        return st not in ("idle", "close")

    def move(self, pos: int) -> None:
        self.require()
        lo = 0 if self.cfg.focuser_min is None else max(0, int(self.cfg.focuser_min))
        hi = self.max_step if self.cfg.focuser_max is None else min(self.max_step, int(self.cfg.focuser_max))
        if not lo <= pos <= hi:
            raise AlpacaError(INVALID_VALUE, f"position must be {lo}..{hi}" + (" (limited by the focuser limits setting)" if (lo, hi) != (0, self.max_step) else ""))
        self._call("move_focuser", [int(pos)])
        self._moving_until = time.time() + 0.6

    def halt(self) -> None:
        self.require()
        self._call("stop_focuser")
        self._moving_until = 0.0
