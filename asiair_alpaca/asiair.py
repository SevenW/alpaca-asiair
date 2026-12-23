"""ASIAIR protocol client: JSON-RPC on TCP 4700, image download on TCP 4800.

Protocol notes (from github.com/cpius/air-control and StefanDorresteijn/asiair-dashboard,
NOT verified against hardware yet):

* 4700  newline(\\r\\n)-delimited JSON.  Request {"id":N,"method":"x","params":[...]}
        Reply {"id":N,"result":...,"code":0} or {"id":N,"error":"...","code":318}.
        Unsolicited messages carry an "Event" key (Exposure, SaveImage, PiStatus ...).
        Newer firmware (7.18+) ignores most methods until an RSA challenge handshake
        is done (get_verify_str -> sign -> verify_client).
        The Air drops a socket that is idle for ~15 s -> we send test_connection every 4 s.
* 4800  same JSON request framing, but replies are an 80-byte big-endian header
        (magic 963) followed by `length` payload bytes.  For get_current_img the payload
        is a ZIP archive holding the raw uint16 frame.  Needs a heartbeat every ~4 s.
"""
from __future__ import annotations

import base64
import collections
import io
import json
import logging
import socket
import struct
import threading
import time
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import numpy as np

log = logging.getLogger("asiair")

RPC_PORT = 4700
IMAGE_PORT = 4800
IMG_MAGIC = 963
IMG_HDR = 80
KEEPALIVE_S = 4.0


class AirError(RuntimeError):
    """The ASIAIR returned an error, or did not answer."""

    def __init__(self, message: str, code: Optional[int] = None, method: str = ""):
        super().__init__(message)
        self.code = code
        self.method = method


# --------------------------------------------------------------------------- 4700
def sign_challenge(key_path: str, challenge: str) -> str:
    """RSA PKCS#1 v1.5 / SHA-1 signature, base64 (needs the `cryptography` package)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    with open(key_path, "rb") as f:
        key = serialization.load_pem_private_key(f.read(), password=None)
    sig = key.sign(challenge.encode(), padding.PKCS1v15(), hashes.SHA1())
    return base64.b64encode(sig).decode()


class AirRPC:
    """Thread-safe JSON-RPC connection to port 4700 with keepalive and event queue."""

    def __init__(self, host: str, port: int = RPC_PORT, key_path: str = "",
                 connect_timeout: float = 8.0):
        self.host, self.port = host, port
        try:
            self.sock = socket.create_connection((host, port), timeout=connect_timeout)
        except OSError as e:
            raise AirError(f"cannot connect to {host}:{port}: {e}") from e
        self.sock.settimeout(None)
        self._id = 0
        self._buf = b""
        self._slots: dict[int, list] = {}
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._events: collections.deque = collections.deque(maxlen=500)
        self._ev_seq = 0
        self._ev_cond = threading.Condition()
        self.alive = True
        self.verified = False
        self._rx = threading.Thread(target=self._reader, daemon=True, name="air-rx")
        self._rx.start()
        self._ka = threading.Thread(target=self._keepalive, daemon=True, name="air-ka")
        self._ka.start()
        if key_path:
            self.verify(key_path)

    # -- plumbing
    def _reader(self) -> None:
        while self.alive:
            try:
                chunk = self.sock.recv(65536)
            except OSError:
                break
            if not chunk:
                break
            self._buf += chunk
            while b"\n" in self._buf:
                line, self._buf = self._buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "Event" in msg:
                    with self._ev_cond:
                        self._ev_seq += 1
                        self._events.append((self._ev_seq, msg))
                        self._ev_cond.notify_all()
                    continue
                with self._lock:
                    slot = self._slots.get(msg.get("id"))
                if slot:
                    slot[1] = msg
                    slot[0].set()
        if self.alive:
            log.warning("ASIAIR closed the 4700 connection")
        self.alive = False
        with self._ev_cond:
            self._ev_cond.notify_all()

    def _keepalive(self) -> None:
        while self.alive:
            time.sleep(KEEPALIVE_S)
            if not self.alive:
                return
            try:
                self._send("test_connection", None)
            except OSError:
                return

    def _send(self, method: str, params, want_reply: bool = False):
        with self._lock:
            self._id += 1
            rid = self._id
            slot = [threading.Event(), None]
            if want_reply:
                self._slots[rid] = slot
        req = {"id": rid, "method": method}
        if params is not None:
            req["params"] = params
        with self._send_lock:
            self.sock.sendall((json.dumps(req) + "\r\n").encode())
        return rid, slot

    # -- public
    def call(self, method: str, params=None, timeout: float = 15.0) -> Any:
        """Send a request and return its `result`. Raises AirError on error/timeout."""
        if not self.alive:
            raise AirError("connection to ASIAIR is closed", method=method)
        try:
            rid, slot = self._send(method, params, want_reply=True)
        except OSError as e:
            self.alive = False
            raise AirError(f"send failed: {e}", method=method) from e
        got = slot[0].wait(timeout)
        with self._lock:
            self._slots.pop(rid, None)
        if not got:
            hint = ""
            if not self.verified:
                hint = " (firmware 7.18+ ignores requests until the RSA handshake is done: set key_path)"
            raise AirError(f"no reply to {method!r} within {timeout:.0f}s{hint}", method=method)
        msg = slot[1]
        if msg.get("error") or msg.get("code", 0) not in (0, None):
            raise AirError(str(msg.get("error", "error")), code=msg.get("code"), method=method)
        return msg.get("result")

    def verify(self, key_path: str) -> bool:
        vs = self.call("get_verify_str", [], timeout=8)
        challenge = vs.get("str") if isinstance(vs, dict) else None
        if not challenge:
            raise AirError(f"no challenge from get_verify_str: {vs!r}")
        sig = sign_challenge(key_path, challenge)
        self.call("verify_client", [sig, challenge], timeout=8)
        self.verified = bool(self.call("pi_is_verified", [], timeout=8))
        if not self.verified:
            raise AirError("RSA handshake completed but pi_is_verified is False")
        log.info("4700 handshake OK")
        return True

    def event_seq(self) -> int:
        with self._ev_cond:
            return self._ev_seq

    def wait_event(self, pred: Callable[[dict], bool], timeout: float, after_seq: int = 0,
                   abort: Optional[threading.Event] = None) -> Optional[dict]:
        """Wait for an event matching `pred` that arrived after sequence number `after_seq`."""
        end = time.time() + timeout
        seen = after_seq
        with self._ev_cond:
            while True:
                for seq, msg in self._events:
                    if seq > seen:
                        seen = seq
                        if pred(msg):
                            return msg
                left = end - time.time()
                if left <= 0 or not self.alive or (abort is not None and abort.is_set()):
                    return None
                self._ev_cond.wait(min(left, 0.25))

    def close(self) -> None:
        self.alive = False
        try:
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- 4800
def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(min(262144, n - len(buf)))
        if not chunk:
            raise AirError(f"image socket closed after {len(buf)} of {n} bytes")
        buf += chunk
    return bytes(buf)


def parse_image_header(h: bytes) -> dict:
    magic = struct.unpack(">H", h[0:2])[0]
    if magic != IMG_MAGIC:
        raise AirError(f"bad image header magic {magic} (expected {IMG_MAGIC})")
    return {
        "version": struct.unpack(">H", h[2:4])[0],
        "length": struct.unpack(">i", h[6:10])[0],
        "big_endian": bool(h[12]), "img_type": h[13], "data_type": h[14], "id": h[15],
        "width": struct.unpack(">H", h[16:18])[0],
        "height": struct.unpack(">H", h[18:20])[0],
        "can_debayer": struct.unpack(">H", h[26:28])[0],
        "image_id": struct.unpack(">H", h[28:30])[0],
    }


@dataclass
class RawFrame:
    header: dict
    data: np.ndarray            # (height, width) uint16, native byte order
    payload_name: str = ""


def fetch_current_image(host: str, port: int = IMAGE_PORT, method: str = "get_current_img",
                        wait: float = 120.0) -> Optional[RawFrame]:
    """Download the Air's current frame. Returns None if the Air has no image ('there is no image now')."""
    try:
        sock = socket.create_connection((host, port), timeout=10)
    except OSError as e:
        raise AirError(f"cannot connect to image port {host}:{port}: {e}") from e
    sock.settimeout(wait)
    stop = threading.Event()
    lock = threading.Lock()

    def heartbeat():
        while not stop.wait(KEEPALIVE_S):
            try:
                with lock:
                    sock.sendall(b'{"id":1,"method":"test_connection"}\r\n')
            except OSError:
                return

    threading.Thread(target=heartbeat, daemon=True, name="img-hb").start()
    try:
        with lock:
            sock.sendall(('{"id":0,"method":"%s"}\r\n' % method).encode())
        t0 = time.time()
        while time.time() - t0 < wait:
            hdr = parse_image_header(_recv_exact(sock, IMG_HDR))
            payload = _recv_exact(sock, hdr["length"]) if hdr["length"] > 0 else b""
            if hdr["id"] == 1:                       # heartbeat echo
                continue
            if hdr["width"] == 0 or hdr["height"] == 0:
                if b"no image" in payload:
                    return None
                log.debug("status frame on 4800: %r", payload[:40])
                continue
            name = "<raw>"
            if payload[:2] == b"PK":
                with zipfile.ZipFile(io.BytesIO(payload)) as z:
                    name = z.namelist()[0]
                    payload = z.read(name)
            return RawFrame(hdr, _to_array(hdr, payload), name)
        raise AirError("timed out waiting for an image frame")
    finally:
        stop.set()
        try:
            sock.close()
        except OSError:
            pass


def _to_array(hdr: dict, raw: bytes) -> np.ndarray:
    w, h = hdr["width"], hdr["height"]
    if len(raw) != w * h * 2:
        # Not a raw uint16 frame (JPEG/PNG preview?). Keep the bytes for diagnosis.
        try:
            with open("unexpected_payload.bin", "wb") as f:
                f.write(raw)
        except OSError:
            pass
        raise AirError(f"unexpected image payload: {len(raw)} bytes for {w}x{h} "
                       f"(expected {w*h*2}); header={hdr}; head={raw[:16]!r} "
                       f"- saved to unexpected_payload.bin")
    arr = np.frombuffer(raw, dtype=">u2" if hdr["big_endian"] else "<u2").reshape(h, w)
    return arr.astype(np.uint16)


# --------------------------------------------------------------------------- camera
_BAYER = {"RG": "RGGB", "BG": "BGGR", "GR": "GRBG", "GB": "GBRG"}


def normalize_bayer(s: str) -> str:
    """The Air reports 2-letter patterns ('RG' for the ASI183MC); FITS/ASCOM want the 4-letter one."""
    s = (s or "").strip().upper()
    return _BAYER.get(s, s)


@dataclass
class CameraInfo:
    name: str = ""
    width: int = 5496
    height: int = 3672
    pixel_um: float = 2.4
    unity_gain: int = 111
    has_cooler: bool = False
    is_color: bool = True
    bayer: str = "RGGB"
    max_bin: int = 4
    controls: dict = field(default_factory=dict)      # name -> {min,max,read_only}
    raw_info: dict = field(default_factory=dict)


@dataclass
class Frame:
    data: np.ndarray            # (h, w) uint16
    exposure_s: float
    gain: int
    offset: int
    binning: int
    start_time: float
    temperature: Optional[float] = None


class ExposureAborted(Exception):
    pass


class AsiairCamera:
    """High-level main-camera control over 4700 (control) and 4800 (image)."""

    def __init__(self, host: str, key_path: str = "", camera_match: str = "",
                 page: str = "preview", rpc_port: int = RPC_PORT, image_port: int = IMAGE_PORT,
                 discard_frames: int = 0, hub=None):
        self.hub = hub                     # AirHub: shared 4700 connection; None = own connection
        self.host, self.key_path, self.camera_match = host, key_path, camera_match
        self.page, self.rpc_port, self.image_port = page, rpc_port, image_port
        self.discard_frames = discard_frames
        self.rpc: Optional[AirRPC] = None
        self.info = CameraInfo()
        self._last_sig = None
        self.abort_evt = threading.Event()

    # -- connection
    @property
    def connected(self) -> bool:
        return self.rpc is not None and self.rpc.alive

    def connect(self) -> CameraInfo:
        self.disconnect()
        self.rpc = self.hub.rpc() if self.hub else AirRPC(self.host, self.rpc_port, self.key_path)
        self.rpc.call("test_connection")
        cams = self.rpc.call("get_connected_cameras") or []
        if not cams:
            raise AirError("ASIAIR reports no camera attached (get_connected_cameras is empty)")
        pick = None
        for c in cams:
            if self.camera_match and self.camera_match.lower() in str(c.get("name", "")).lower():
                pick = c
                break
        pick = pick or cams[0]
        self.info.name = pick.get("name", "")
        try:
            state = self.rpc.call("get_camera_state") or {}
        except AirError:
            state = {}
        if not state.get("name"):                       # not open yet (error 318 / empty)
            self.rpc.call("open_camera", [self.info.name], timeout=30)
        self._read_info(pick)
        log.info("connected to %s %dx%d", self.info.name, self.info.width, self.info.height)
        return self.info

    def _read_info(self, listed: dict) -> None:
        i = self.info
        if listed.get("chip_size"):
            i.width, i.height = listed["chip_size"][:2]
        try:
            ci = self.rpc.call("get_camera_info") or {}
            i.raw_info = ci
            if ci.get("chip_size"):
                i.width, i.height = ci["chip_size"][:2]
            i.pixel_um = float(ci.get("pixel_size_um", i.pixel_um))
            i.unity_gain = int(ci.get("unity_gain") or i.unity_gain)   # Air reports 0 on the 183: keep default 111
            i.has_cooler = bool(ci.get("has_cooler", i.has_cooler))
            i.is_color = bool(ci.get("is_color", i.is_color))
            i.bayer = normalize_bayer(str(ci.get("debayer_pattern") or i.bayer))
            bins = ci.get("bins")
            if isinstance(bins, list) and bins:
                i.max_bin = int(max(bins))
        except AirError as e:
            log.warning("get_camera_info failed: %s", e)
        try:
            ctrls = self.rpc.call("get_controls") or []
            i.controls = {c["name"]: c for c in ctrls if isinstance(c, dict) and "name" in c}
        except AirError as e:
            log.warning("get_controls failed: %s", e)

    def disconnect(self) -> None:
        if self.rpc:
            if not self.hub:               # a shared connection belongs to the hub
                self.rpc.close()
            self.rpc = None

    def control_range(self, name: str, default: tuple) -> tuple:
        c = self.info.controls.get(name)
        if c and "min" in c and "max" in c:
            return c["min"], c["max"]
        return default

    # -- device reads
    def get_control(self, name: str):
        r = self.rpc.call("get_control_value", [name, True])
        return r.get("value") if isinstance(r, dict) else r

    def set_control(self, name: str, value: int) -> None:
        self.rpc.call("set_control_value", [name, int(value)])

    def get_status(self) -> dict:
        """Camera properties for display (camera state, gain, offset, temperature)."""
        out: dict = {"state": None}
        try:
            out["state"] = self.rpc.call("get_camera_state")
        except AirError as e:
            out["state_error"] = str(e)
        for name in ("Gain", "Offset", "Temperature"):
            try:
                out[name] = self.get_control(name)
            except AirError as e:
                out[name + "_error"] = str(e)
        return out

    def temperature_c(self) -> Optional[float]:
        """Sensor temperature. ASI SDK reports 0.1 C units; air-control warns the value is
        unreliable on some firmware, so treat as indicative only."""
        try:
            v = self.get_control("Temperature")
            return None if v is None else float(v) / 10.0
        except AirError:
            return None

    # -- cooler (ASI183MC Pro: controls CoolerOn, TargetTemp [C], CoolPowerPerc [%])
    def cooler_on(self) -> bool:
        return bool(self.get_control("CoolerOn"))

    def set_cooler(self, on: bool) -> None:
        self.set_control("CoolerOn", 1 if on else 0)

    def target_temp(self) -> float:
        return float(self.get_control("TargetTemp"))

    def set_target_temp(self, celsius: float) -> None:
        self.set_control("TargetTemp", int(round(celsius)))

    def cooler_power(self) -> float:
        return float(self.get_control("CoolPowerPerc"))

    # -- capture
    def stop(self) -> None:
        self.abort_evt.set()
        if self.connected:
            try:
                self.rpc.call("stop_exposure", timeout=8)
            except AirError as e:
                log.debug("stop_exposure: %s", e)

    def expose(self, seconds: float, gain: int, offset: int, binning: int = 1,
               progress: Optional[Callable[[str, float], None]] = None) -> Frame:
        """Take one exposure and return the frame. Blocks; call from a worker thread.

        progress(stage, fraction) stage in {"exposing","downloading"}.
        """
        if not self.connected:
            raise AirError("not connected")
        prog = progress or (lambda *_: None)
        self.abort_evt.clear()
        rpc = self.rpc
        t_start = time.time()
        try:
            # stop_exposure first: an abandoned capture wedges the Air (see air-control docs)
            try:
                rpc.call("stop_exposure", timeout=8)
            except AirError:
                pass
            time.sleep(0.5)
            rpc.call("set_page", [self.page])
            rpc.call("set_camera_bin", [int(binning)])
            self.set_control("Exposure", int(round(seconds * 1_000_000)))
            self.set_control("Gain", gain)
            self.set_control("Offset", offset)
            seq = rpc.event_seq()
            t_start = time.time()
            rpc.call("start_exposure")

            # Wait out the exposure (the 'Exposure complete' event is only a hint; on some
            # pages it never arrives, so we always fall back to the clock).
            while True:
                elapsed = time.time() - t_start
                if self.abort_evt.is_set():
                    raise ExposureAborted()
                if elapsed >= seconds:
                    break
                prog("exposing", elapsed / max(seconds, 1e-6))
                time.sleep(min(0.1, seconds - elapsed))
            rpc.wait_event(lambda m: m.get("Event") == "Exposure" and m.get("state") == "complete",
                           timeout=min(10.0, 2 + seconds * 0.1), after_seq=seq, abort=self.abort_evt)

            # Download until we hold a frame whose content differs from the previous one.
            prog("downloading", 1.0)
            deadline = time.time() + max(45.0, seconds * 3 + 20)
            skip = self.discard_frames
            while time.time() < deadline:
                if self.abort_evt.is_set():
                    raise ExposureAborted()
                rf = fetch_current_image(self.host, self.image_port)
                if rf is not None:
                    sig = hash(rf.data.ravel()[::4001].tobytes())
                    if sig != self._last_sig:
                        self._last_sig = sig
                        if skip > 0:
                            skip -= 1
                            continue
                        return Frame(rf.data, seconds, gain, offset, binning, t_start,
                                     temperature=self.temperature_c())
                time.sleep(0.3)
            raise AirError("no fresh frame arrived from the ASIAIR "
                           "(same image served repeatedly, or none available)")
        finally:
            try:
                rpc.call("stop_exposure", timeout=8)     # never leave the Air free-running
            except AirError:
                pass
