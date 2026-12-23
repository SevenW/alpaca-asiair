"""ASCOM ISwitchV2 on top of the ASIAIR power outputs (TCP 4700, pi_output_get2 / pi_output_set2).

Verified on the Air (read side): pi_output_get2 -> [{"type":"dew_heater","state":false,"value":30.0,"is_pwm":true}, ...]
Write side, what the Air accepted: pi_output_set2 with a BARE object keyed by output type,
    {"flat_panel": {"state": true, "value": 100}}
Every top-level value must be an object (else "expected object param"). The Air silently IGNORES unknown
keys, so an accepted call proves nothing: every write is verified by reading the outputs back.
The three dew heaters share the type name; their keys come from config.switch_keys (default read-only
until `python cli.py power-probe` has found them).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import List

from .asiair import AirError
from .config import Config
from .device import AlpacaError, INVALID_OPERATION, INVALID_VALUE, NOT_CONNECTED, NOT_IMPLEMENTED, UNSPECIFIED
from .hub import AirHub

log = logging.getLogger("power")


class SwitchDevice:
    def __init__(self, cfg: Config, hub: AirHub):
        self.cfg, self.hub = cfg, hub
        self.connected = False
        self._lock = threading.RLock()
        self._cache: tuple = (0.0, [])

    # ------------------------------------------------------------ reads
    def outputs(self, fresh: bool = False) -> List[dict]:
        t, v = self._cache
        if not fresh and v and time.time() - t < 1.0:
            return v
        try:
            v = self.hub.rpc().call("pi_output_get2", [], timeout=10) or []
        except AirError as e:
            raise AlpacaError(UNSPECIFIED, f"pi_output_get2: {e}")
        self._cache = (time.time(), v)
        return v

    def require(self) -> None:
        if not self.connected:
            raise AlpacaError(NOT_CONNECTED, "switch is not connected")

    def connect(self) -> None:
        if not self.cfg.asiair_host:
            raise AlpacaError(INVALID_OPERATION, "ASIAIR host is not configured")
        try:
            self.hub.rpc()
        except AirError as e:
            raise AlpacaError(NOT_CONNECTED, f"cannot reach the ASIAIR: {e}")
        self.outputs(fresh=True)
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def count(self) -> int:
        return len(self.outputs())

    def _item(self, i: int) -> dict:
        self.require()
        outs = self.outputs()
        if not 0 <= i < len(outs):
            raise AlpacaError(INVALID_VALUE, f"switch id must be 0..{len(outs) - 1}")
        return outs[i]

    def name(self, i: int) -> str:
        item = self._item(i)
        same = [k for k, o in enumerate(self.outputs()) if o.get("type") == item.get("type")]
        label = str(item.get("type", "output")).replace("_", " ").capitalize()
        return f"{label} {same.index(i) + 1}" if len(same) > 1 else label

    def description(self, i: int) -> str:
        item = self._item(i)
        return f"ASIAIR output '{item.get('type')}'" + (" (PWM, 0-100 %)" if item.get("is_pwm") else " (on/off)")

    def is_pwm(self, i: int) -> bool:
        return bool(self._item(i).get("is_pwm"))

    def state(self, i: int) -> bool:
        return bool(self._item(i).get("state"))

    def value(self, i: int) -> float:
        item = self._item(i)
        if not item.get("state"):
            return 0.0
        return float(item.get("value", 100.0)) if item.get("is_pwm") else 1.0

    def max_value(self, i: int) -> float:
        return 100.0 if self.is_pwm(i) else 1.0

    def key(self, i: int) -> str:
        keys = self.cfg.switch_keys
        return keys[i] if i < len(keys) else ""

    def can_write(self, i: int) -> bool:
        return bool(self.cfg.switch_write and self.key(i))

    # ------------------------------------------------------------ writes
    def set(self, i: int, state: bool, value: float = None) -> None:
        item = self._item(i)
        if not self.cfg.switch_write:
            raise AlpacaError(NOT_IMPLEMENTED, "switch writes are disabled (enable 'Allow power output changes' in the setup page)")
        key = self.key(i)
        if not key:
            raise AlpacaError(NOT_IMPLEMENTED, f"output {i} is read-only: its pi_output_set2 key is not known yet (run 'python cli.py power-probe')")
        with self._lock:
            before = self.outputs(fresh=True)
            val = float(item.get("value", 100.0)) if value is None else float(value)
            try:
                self.hub.rpc().call("pi_output_set2", {key: {"state": bool(state), "value": val}}, timeout=10)
            except AirError as e:
                raise AlpacaError(UNSPECIFIED, f"pi_output_set2: {e}")
            time.sleep(0.4)
            after = self.outputs(fresh=True)
            if bool(after[i].get("state")) != bool(state):
                raise AlpacaError(UNSPECIFIED, f"the ASIAIR accepted the command but output {i} did not change: key '{key}' is probably wrong")
            others = [k for k in range(len(after)) if k != i and after[k] != before[k]]
            if others:
                log.warning("setting output %d also changed outputs %s (key '%s' is shared)", i, others, key)

    def set_value(self, i: int, v: float) -> None:
        mx = self.max_value(i)
        if not 0 <= v <= mx:
            raise AlpacaError(INVALID_VALUE, f"value must be 0..{mx:g}")
        if self.is_pwm(i):
            self.set(i, v > 0, v if v > 0 else None)
        else:
            self.set(i, v >= 1)
