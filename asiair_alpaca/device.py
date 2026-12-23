"""ASCOM ICameraV3 state machine on top of AsiairCamera."""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from typing import Optional

import numpy as np

from .asiair import AirError, AsiairCamera, ExposureAborted, Frame
from .config import Config

log = logging.getLogger("device")

# Alpaca error numbers
NOT_IMPLEMENTED = 0x400
INVALID_VALUE = 0x401
VALUE_NOT_SET = 0x402
NOT_CONNECTED = 0x407
INVALID_OPERATION = 0x40B
UNSPECIFIED = 0x500

# CameraStates
IDLE, WAITING, EXPOSING, READING, DOWNLOAD, ERROR = range(6)


class AlpacaError(Exception):
    def __init__(self, number: int, message: str):
        super().__init__(message)
        self.number, self.message = number, message


class CameraDevice:
    def __init__(self, cfg: Config, hub=None):
        self.cfg = cfg
        self.hub = hub
        self.cam = AsiairCamera(cfg.asiair_host, cfg.key_path, cfg.camera_match, cfg.page,
                                cfg.rpc_port, cfg.image_port, cfg.discard_frames, hub)
        self.lock = threading.RLock()
        self.state = IDLE
        self.gain = cfg.default_gain
        self.offset = cfg.default_offset
        self.binning = 1
        self.start_x = self.start_y = 0
        self.num_x: Optional[int] = None
        self.num_y: Optional[int] = None
        self.image: Optional[np.ndarray] = None        # cropped, shape (h, w)
        self.frame: Optional[Frame] = None             # full frame of last exposure
        self.last_fits_cards: list = []
        self.last_duration = 0.0
        self.last_light = True
        self.last_start_iso = ""
        self.exp_started = 0.0
        self.exp_duration = 0.0
        self.last_error = ""
        self._frac = 0.0
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------ connection
    @property
    def connected(self) -> bool:
        return self.cam.connected

    def apply_config(self, cfg: Config) -> None:
        """Called after the setup page saved new settings."""
        with self.lock:
            was = self.connected
            self.cam.disconnect()
            self.cfg = cfg
            self.cam = AsiairCamera(cfg.asiair_host, cfg.key_path, cfg.camera_match, cfg.page,
                                    cfg.rpc_port, cfg.image_port, cfg.discard_frames, self.hub)
            self.gain, self.offset = cfg.default_gain, cfg.default_offset
        if was:
            try:
                self.connect()
            except AlpacaError as e:
                log.warning("reconnect after config change failed: %s", e.message)

    def connect(self) -> None:
        with self.lock:
            if self.connected:
                return
            if not self.cfg.asiair_host:
                raise AlpacaError(INVALID_OPERATION, "ASIAIR host is not configured (open the setup page)")
            try:
                self.cam.connect()
            except (AirError, OSError) as e:
                self.last_error = str(e)
                raise AlpacaError(NOT_CONNECTED, f"cannot connect to ASIAIR: {e}")
            self.state = IDLE
            self.num_x = self.num_y = None
            self.start_x = self.start_y = 0
            self.binning = 1
            lo, hi = self.cam.control_range("Gain", (0, 500))
            self.gain = int(min(max(self.cfg.default_gain, lo), hi))

    def disconnect(self) -> None:
        with self.lock:
            if self.state in (EXPOSING, READING, DOWNLOAD):
                self.abort()
            self.cam.disconnect()

    def require_connected(self) -> None:
        if not self.connected:
            raise AlpacaError(NOT_CONNECTED, "camera is not connected")

    # ------------------------------------------------------------ static-ish properties
    @property
    def info(self):
        return self.cam.info

    @property
    def max_bin(self) -> int:
        return max(1, self.info.max_bin)

    @property
    def sensor_type(self) -> int:
        return 2 if self.info.is_color else 0           # 2 = RGGB; the actual pattern is in bayer_offset

    @property
    def bayer_offset(self) -> tuple:
        # Alpaca: type RGGB + offset (x,y) describes the real pattern
        return {"RGGB": (0, 0), "GRBG": (1, 0), "GBRG": (0, 1), "BGGR": (1, 1)}.get(self.info.bayer, (0, 0))

    @property
    def exposure_min(self) -> float:
        lo, _ = self.cam.control_range("Exposure", (32, 2_000_000_000))
        return lo / 1e6

    @property
    def exposure_max(self) -> float:
        _, hi = self.cam.control_range("Exposure", (32, 2_000_000_000))
        return hi / 1e6

    @property
    def gain_range(self) -> tuple:
        return self.cam.control_range("Gain", (0, 500))

    @property
    def offset_range(self) -> tuple:
        return self.cam.control_range("Offset", (0, 100))

    def electrons_per_adu(self) -> float:
        # ZWO unity gain = 1 e-/ADU at the 12-bit ADC; frames are scaled to 16 bit (x16).
        return round(0.0625 * 10 ** ((self.info.unity_gain - self.gain) / 200.0), 4)

    # ------------------------------------------------------------ subframe / binning
    def full_x(self) -> int:
        return self.info.width // self.binning

    def full_y(self) -> int:
        return self.info.height // self.binning

    def set_binning(self, b: int) -> None:
        if b < 1 or b > self.max_bin:
            raise AlpacaError(INVALID_VALUE, f"binning must be 1..{self.max_bin}")
        self.binning = b
        self.num_x = self.num_y = None
        self.start_x = self.start_y = 0

    def get_num_x(self) -> int:
        return self.num_x if self.num_x is not None else self.full_x()

    def get_num_y(self) -> int:
        return self.num_y if self.num_y is not None else self.full_y()

    # ------------------------------------------------------------ exposure
    @property
    def image_ready(self) -> bool:
        return self.image is not None and self.state == IDLE

    def percent_completed(self) -> int:
        if self.state == EXPOSING:
            return int(min(99, 100 * self._frac))
        if self.state in (READING, DOWNLOAD):
            return 99
        return 100 if self.image is not None else 0

    def start_exposure(self, duration: float, light: bool) -> None:
        self.require_connected()
        if self.state in (EXPOSING, READING, DOWNLOAD, WAITING):
            raise AlpacaError(INVALID_OPERATION, "an exposure is already in progress")
        if not (self.exposure_min <= duration <= self.exposure_max):
            raise AlpacaError(INVALID_VALUE, f"duration must be {self.exposure_min}..{self.exposure_max} s")
        nx, ny = self.get_num_x(), self.get_num_y()
        if self.start_x + nx > self.full_x() or self.start_y + ny > self.full_y() or nx < 1 or ny < 1:
            raise AlpacaError(INVALID_VALUE, "subframe is outside the sensor")
        with self.lock:
            self.image = None
            self.state = EXPOSING
            self.exp_started = time.time()
            self.exp_duration = duration
            self._frac = 0.0
            self.last_error = ""
            sub = (self.start_x, self.start_y, nx, ny)
            args = (duration, light, self.gain, self.offset, self.binning, sub)
            self._thread = threading.Thread(target=self._run, args=args, daemon=True, name="exposure")
            self._thread.start()

    def _run(self, duration, light, gain, offset, binning, sub) -> None:
        try:
            def prog(stage, frac):
                self._frac = frac
                self.state = EXPOSING if stage == "exposing" else DOWNLOAD

            frame = self.cam.expose(duration, gain, offset, binning, progress=prog)
            sx, sy, nx, ny = sub
            img = frame.data[sy:sy + ny, sx:sx + nx]
            with self.lock:
                self.frame = frame
                self.image = np.ascontiguousarray(img)
                self.last_duration = duration
                self.last_start_iso = dt.datetime.fromtimestamp(
                    frame.start_time, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                self.last_light = light
                self.state = IDLE
            log.info("exposure done: %.3fs %dx%d", duration, img.shape[1], img.shape[0])
        except ExposureAborted:
            log.info("exposure aborted")
            with self.lock:
                self.state = IDLE
        except Exception as e:                       # noqa: BLE001 - surface anything to the client
            log.error("exposure failed: %s", e)
            with self.lock:
                self.last_error = str(e)
                self.state = ERROR

    def abort(self) -> None:
        self.require_connected()
        if self.state in (EXPOSING, READING, DOWNLOAD):
            self.cam.stop()
        # state returns to IDLE from the worker thread

    def clear_error(self) -> None:
        if self.state == ERROR:
            self.state = IDLE

    def image_or_raise(self) -> np.ndarray:
        self.require_connected()
        if self.state == ERROR:
            raise AlpacaError(UNSPECIFIED, f"exposure failed: {self.last_error}")
        if self.image is None:
            raise AlpacaError(VALUE_NOT_SET, "no image available: call startexposure first")
        return self.image
