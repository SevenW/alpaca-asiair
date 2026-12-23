"""Shared connections to the ASIAIR, used by all Alpaca devices.

* 4700 (RSA handshake): camera, focuser, power outputs, device state
* 4400 (no auth):       mount (scope_*) and guiding
Both close idle sockets after ~15 s; AirRPC sends a keepalive so they stay open.
"""
from __future__ import annotations

import threading
from typing import Optional

from .asiair import AirRPC
from .config import Config


class AirHub:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._lock = threading.RLock()
        self._rpc: Optional[AirRPC] = None
        self._mount: Optional[AirRPC] = None

    def rpc(self) -> AirRPC:
        """The shared 4700 connection (re-created if it died)."""
        with self._lock:
            if self._rpc is None or not self._rpc.alive:
                self._rpc = AirRPC(self.cfg.asiair_host, self.cfg.rpc_port, self.cfg.key_path)
            return self._rpc

    def mount_rpc(self) -> AirRPC:
        """The shared 4400 connection (mount + guiding; needs no key)."""
        with self._lock:
            if self._mount is None or not self._mount.alive:
                self._mount = AirRPC(self.cfg.asiair_host, self.cfg.mount_port, "")
            return self._mount

    def close(self) -> None:
        with self._lock:
            for c in (self._rpc, self._mount):
                if c:
                    c.close()
            self._rpc = self._mount = None
