"""ASCOM Alpaca server (Camera, device 0) + setup UI + UDP discovery."""
from __future__ import annotations

import collections
import datetime as dt
import io
import itertools
import logging
import socket
import struct
import threading
import uuid
import zlib
from types import SimpleNamespace

import numpy as np
from flask import Flask, Response, jsonify, redirect, request, render_template_string

from . import __version__
from .config import Config
from .device import (AlpacaError, CameraDevice, DOWNLOAD, ERROR, EXPOSING, IDLE, INVALID_VALUE,
                     NOT_IMPLEMENTED, READING, UNSPECIFIED, WAITING)
from .fits import fits_bytes, frame_cards
from .asiair import AirError
from .alpaca_extra import build_focuser, build_switch, build_telescope
from .focuser import FocuserDevice
from .hub import AirHub
from .mount import MountDevice
from .power import SwitchDevice

log = logging.getLogger("alpaca")

UNIQUE_ID = str(uuid.uuid5(uuid.NAMESPACE_DNS, "asiair-alpaca-camera-0"))
IMAGEBYTES = "application/imagebytes"


class LogBuffer(logging.Handler):
    def __init__(self, n: int = 300):
        super().__init__()
        self.lines: collections.deque = collections.deque(maxlen=n)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record):
        self.lines.append(self.format(record))


def create_app(cfg: Config) -> Flask:
    app = Flask(__name__)
    hub = AirHub(cfg)
    dev = CameraDevice(cfg, hub)
    mount, focus, switch = MountDevice(cfg, hub), FocuserDevice(cfg, hub), SwitchDevice(cfg, hub)
    extra = {"telescope": mount, "focuser": focus, "switch": switch}
    txn = itertools.count(1)
    logbuf = LogBuffer()
    logging.getLogger().addHandler(logbuf)

    @app.after_request
    def log_request(resp):
        if request.path != "/setup/status":                 # polled by the setup page every 1.5 s
            log.info("%s %s %s -> %s", request.remote_addr, request.method,
                     request.full_path.rstrip("?"), resp.status_code)
        return resp

    # ---------------------------------------------------------------- helpers
    def prm() -> dict:
        return {k.lower(): v for k, v in request.values.items()}

    def client_txn(p: dict) -> int:
        try:
            return int(p.get("clienttransactionid", 0))
        except ValueError:
            return 0

    def envelope(p, value=None, err=0, msg="", with_value=True) -> dict:
        d = {"ClientTransactionID": client_txn(p), "ServerTransactionID": next(txn),
             "ErrorNumber": err, "ErrorMessage": msg}
        if with_value:
            d["Value"] = value
        return d

    def as_bool(v: str) -> bool:
        if str(v).strip().lower() in ("true", "1"):
            return True
        if str(v).strip().lower() in ("false", "0"):
            return False
        raise AlpacaError(INVALID_VALUE, f"'{v}' is not a boolean")

    def as_int(p: dict, key: str) -> int:
        if key not in p:
            raise AlpacaError(INVALID_VALUE, f"missing parameter {key}")
        try:
            return int(float(p[key]))
        except ValueError:
            raise AlpacaError(INVALID_VALUE, f"{key} must be an integer")

    def as_float(p: dict, key: str) -> float:
        if key not in p:
            raise AlpacaError(INVALID_VALUE, f"missing parameter {key}")
        try:
            return float(p[key])
        except ValueError:
            raise AlpacaError(INVALID_VALUE, f"{key} must be a number")

    def notimpl(*_):
        raise AlpacaError(NOT_IMPLEMENTED, "property or method not implemented")

    def conn(fn):
        def wrapped(p):
            dev.require_connected()
            return fn(p)
        return wrapped

    # ---------------------------------------------------------------- management API
    @app.get("/management/apiversions")
    def apiversions():
        return jsonify(envelope(prm(), [1]))

    @app.get("/management/v1/description")
    def description():
        return jsonify(envelope(prm(), {"ServerName": cfg.server_name, "Manufacturer": "asiair-alpaca",
                                        "ManufacturerVersion": __version__, "Location": cfg.location}))

    @app.get("/management/v1/configureddevices")
    def configured():
        name = (dev.info.name or "ASIAIR camera") if dev.connected else "ASIAIR camera"
        out = [{"DeviceName": name, "DeviceType": "Camera", "DeviceNumber": 0, "UniqueID": UNIQUE_ID}]
        for dtype, label in (("telescope", "ASIAIR mount"), ("focuser", "ASIAIR EAF focuser"),
                             ("switch", "ASIAIR power outputs")):
            if getattr(cfg, "enable_" + dtype):
                out.append({"DeviceName": label, "DeviceType": dtype.capitalize(), "DeviceNumber": 0,
                            "UniqueID": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"asiair-alpaca-{dtype}-0"))})
        return jsonify(envelope(prm(), out))

    # ---------------------------------------------------------------- GET / PUT tables
    G = {}   # property name -> fn(params) -> value
    P = {}   # method/property name -> fn(params) -> None|value

    # common
    G["connected"] = lambda p: dev.connected
    G["description"] = lambda p: "ZWO ASIAIR camera exposed through ASCOM Alpaca"
    G["driverinfo"] = lambda p: f"asiair-alpaca {__version__} (ASIAIR protocol bridge)"
    G["driverversion"] = lambda p: __version__
    G["interfaceversion"] = lambda p: 3
    G["name"] = lambda p: (dev.info.name or "ASIAIR camera")
    G["supportedactions"] = lambda p: []

    def put_connected(p):
        if as_bool(p.get("connected", "")):
            dev.connect()
        else:
            dev.disconnect()
    P["connected"] = put_connected

    # camera constants / capabilities
    G["bayeroffsetx"] = conn(lambda p: dev.bayer_offset[0])
    G["bayeroffsety"] = conn(lambda p: dev.bayer_offset[1])
    G["sensortype"] = conn(lambda p: dev.sensor_type)
    G["sensorname"] = conn(lambda p: dev.info.name)
    G["cameraxsize"] = conn(lambda p: dev.info.width)
    G["cameraysize"] = conn(lambda p: dev.info.height)
    G["pixelsizex"] = conn(lambda p: dev.info.pixel_um)
    G["pixelsizey"] = conn(lambda p: dev.info.pixel_um)
    G["maxadu"] = conn(lambda p: 65535)
    G["fullwellcapacity"] = conn(lambda p: 15000.0)
    G["electronsperadu"] = conn(lambda p: dev.electrons_per_adu())
    G["maxbinx"] = conn(lambda p: dev.max_bin)
    G["maxbiny"] = conn(lambda p: dev.max_bin)
    G["canasymmetricbin"] = conn(lambda p: False)
    G["canabortexposure"] = conn(lambda p: True)
    G["canstopexposure"] = conn(lambda p: False)
    G["canfastreadout"] = conn(lambda p: False)
    G["canpulseguide"] = conn(lambda p: False)
    G["cangetcoolerpower"] = conn(lambda p: dev.info.has_cooler)
    G["cansetccdtemperature"] = conn(lambda p: dev.info.has_cooler)
    G["hasshutter"] = conn(lambda p: False)
    G["exposuremin"] = conn(lambda p: dev.exposure_min)
    G["exposuremax"] = conn(lambda p: dev.exposure_max)
    G["exposureresolution"] = conn(lambda p: 1e-6)
    G["readoutmodes"] = conn(lambda p: ["Normal"])
    G["readoutmode"] = conn(lambda p: 0)
    G["fastreadout"] = notimpl
    G["subexposureduration"] = notimpl
    G["gains"] = notimpl
    G["offsets"] = notimpl
    G["heatsinktemperature"] = notimpl

    def cooler_get(fn):
        def f(p):
            dev.require_connected()
            if not dev.info.has_cooler:
                raise AlpacaError(NOT_IMPLEMENTED, "this camera has no cooler")
            try:
                return fn()
            except AirError as e:
                raise AlpacaError(UNSPECIFIED, str(e))
        return f

    G["cooleron"] = cooler_get(lambda: dev.cam.cooler_on())
    G["coolerpower"] = cooler_get(lambda: dev.cam.cooler_power())
    G["setccdtemperature"] = cooler_get(lambda: dev.cam.target_temp())
    G["ispulseguiding"] = conn(lambda p: False)

    def put_cooleron(p):
        cooler_get(lambda: None)(p)
        on = as_bool(p.get("cooleron", ""))
        try:
            dev.cam.set_cooler(on)
        except AirError as e:
            raise AlpacaError(UNSPECIFIED, str(e))
    P["cooleron"] = put_cooleron

    def put_settemp(p):
        cooler_get(lambda: None)(p)
        t = as_float(p, "setccdtemperature")
        lo, hi = dev.cam.control_range("TargetTemp", (-40, 30))
        if not lo <= t <= hi:
            raise AlpacaError(INVALID_VALUE, f"target temperature must be {lo}..{hi} C")
        try:
            dev.cam.set_target_temp(t)
        except AirError as e:
            raise AlpacaError(UNSPECIFIED, str(e))
    P["setccdtemperature"] = put_settemp

    def put_readoutmode(p):
        dev.require_connected()
        if as_int(p, "readoutmode") != 0:
            raise AlpacaError(INVALID_VALUE, "only readout mode 0 exists")
    P["readoutmode"] = put_readoutmode

    def get_temp(p):
        dev.require_connected()
        t = dev.cam.temperature_c()
        if t is None:
            raise AlpacaError(UNSPECIFIED, "temperature not available")
        return t
    G["ccdtemperature"] = get_temp

    # gain / offset
    G["gain"] = conn(lambda p: dev.gain)
    G["gainmin"] = conn(lambda p: dev.gain_range[0])
    G["gainmax"] = conn(lambda p: dev.gain_range[1])
    G["offset"] = conn(lambda p: dev.offset)
    G["offsetmin"] = conn(lambda p: dev.offset_range[0])
    G["offsetmax"] = conn(lambda p: dev.offset_range[1])

    def put_gain(p):
        dev.require_connected()
        v = as_int(p, "gain")
        lo, hi = dev.gain_range
        if not lo <= v <= hi:
            raise AlpacaError(INVALID_VALUE, f"gain must be {lo}..{hi}")
        dev.gain = v

    def put_offset(p):
        dev.require_connected()
        v = as_int(p, "offset")
        lo, hi = dev.offset_range
        if not lo <= v <= hi:
            raise AlpacaError(INVALID_VALUE, f"offset must be {lo}..{hi}")
        dev.offset = v
    P["gain"], P["offset"] = put_gain, put_offset

    # binning / subframe
    G["binx"] = conn(lambda p: dev.binning)
    G["biny"] = conn(lambda p: dev.binning)

    def put_bin(key):
        def f(p):
            dev.require_connected()
            dev.set_binning(as_int(p, key))      # symmetric binning only
        return f
    P["binx"], P["biny"] = put_bin("binx"), put_bin("biny")
    G["numx"] = conn(lambda p: dev.get_num_x())
    G["numy"] = conn(lambda p: dev.get_num_y())
    G["startx"] = conn(lambda p: dev.start_x)
    G["starty"] = conn(lambda p: dev.start_y)

    def put_sub(attr, key, upper):
        def f(p):
            dev.require_connected()
            v = as_int(p, key)
            if v < 0 or v > upper():
                raise AlpacaError(INVALID_VALUE, f"{key} out of range")
            setattr(dev, attr, v)
        return f
    P["numx"] = put_sub("num_x", "numx", dev.full_x)
    P["numy"] = put_sub("num_y", "numy", dev.full_y)
    P["startx"] = put_sub("start_x", "startx", dev.full_x)
    P["starty"] = put_sub("start_y", "starty", dev.full_y)

    # state
    G["camerastate"] = conn(lambda p: dev.state)
    G["imageready"] = conn(lambda p: dev.image_ready)
    G["percentcompleted"] = conn(lambda p: dev.percent_completed())
    G["lastexposureduration"] = conn(lambda p: _need(dev.image is not None, "no exposure yet") and dev.last_duration)
    G["lastexposurestarttime"] = conn(lambda p: _need(dev.image is not None, "no exposure yet") and dev.last_start_iso)

    def _need(cond, msg):
        if not cond:
            raise AlpacaError(0x402, msg)
        return True

    # methods
    def startexposure(p):
        dev.start_exposure(as_float(p, "duration"), as_bool(p.get("light", "")))
    P["startexposure"] = startexposure
    P["abortexposure"] = lambda p: dev.abort()
    P["stopexposure"] = notimpl
    P["pulseguide"] = notimpl

    # ---------------------------------------------------------------- image
    def want_bytes() -> bool:
        return IMAGEBYTES in request.headers.get("Accept", "")

    def image_response(p):
        img = dev.image_or_raise()
        arr = np.ascontiguousarray(img.T)            # Alpaca order: [x][y] (width is the slow axis)
        if want_bytes():
            hdr = struct.pack("<11i",
                              1,                           # metadata version
                              0,                           # error number
                              client_txn(p), next(txn),
                              44,                          # data start
                              2,                           # image element type: Int32 (ASCOM ImageArray values)
                              8,                           # transmission element type: UInt16
                              2,                           # rank
                              arr.shape[0], arr.shape[1], 0)
            return Response(hdr + arr.astype("<u2").tobytes(), mimetype=IMAGEBYTES)
        body = envelope(p, arr.astype(np.int32).tolist())
        body.update({"Type": 2, "Rank": 2})
        return jsonify(body)

    @app.get("/api/v1/camera/<int:dev_no>/imagearray")
    @app.get("/api/v1/camera/<int:dev_no>/imagearrayvariant")
    def imagearray(dev_no):
        p = prm()
        if dev_no != 0:
            return Response("no such device", status=400)
        try:
            return image_response(p)
        except AlpacaError as e:
            return jsonify(envelope(p, None, e.number, e.message, with_value=False))

    # ---------------------------------------------------------------- dispatch
    def dispatch(table, name, p, is_get):
        fn = table.get(name)
        if fn is None:
            return Response(f"unknown member {name}", status=400)
        try:
            out = fn(p)
            return jsonify(envelope(p, out, with_value=is_get))
        except AlpacaError as e:
            return jsonify(envelope(p, None, e.number, e.message, with_value=False))
        except Exception as e:                        # noqa: BLE001
            log.exception("unhandled error in %s", name)
            return jsonify(envelope(p, None, UNSPECIFIED, f"{type(e).__name__}: {e}", with_value=False))

    H = SimpleNamespace(as_bool=as_bool, as_int=as_int, as_float=as_float, notimpl=notimpl)
    tables = {"camera": (G, P),
              "telescope": build_telescope(mount, H),
              "focuser": build_focuser(focus, H),
              "switch": build_switch(switch, H)}

    def table_for(dtype, dev_no, which):
        """Handler table for a device type, or None if unknown/disabled."""
        dtype = dtype.lower()
        if dev_no != 0 or dtype not in tables or (dtype != "camera" and not getattr(cfg, "enable_" + dtype)):
            return None
        return tables[dtype][which]

    @app.get("/api/v1/<dtype>/<int:dev_no>/<name>")
    def api_get(dtype, dev_no, name):
        t = table_for(dtype, dev_no, 0)
        return dispatch(t, name.lower(), prm(), True) if t is not None else Response("no such device", status=400)

    @app.put("/api/v1/<dtype>/<int:dev_no>/<name>")
    def api_put(dtype, dev_no, name):
        t = table_for(dtype, dev_no, 1)
        return dispatch(t, name.lower(), prm(), False) if t is not None else Response("no such device", status=400)

    # ---------------------------------------------------------------- setup UI
    @app.get("/setup")
    def setup_index():
        return render_template_string(INDEX_HTML, cfg=cfg)

    @app.get("/setup/v1/camera/0/setup")
    def setup_page():
        return render_template_string(SETUP_HTML, cfg=cfg, version=__version__)

    @app.post("/setup/v1/camera/0/setup")
    def setup_save():
        f = request.form
        for key in ("asiair_host", "key_path", "camera_match", "page", "bind", "server_name", "location"):
            if key in f:
                setattr(cfg, key, f[key].strip())
        for key in ("rpc_port", "mount_port", "image_port", "discard_frames", "default_gain", "default_offset",
                    "alpaca_port"):
            if key in f and f[key].strip():
                setattr(cfg, key, int(f[key]))
        if "form_devices" in f:                                    # checkboxes are absent when unticked
            for key in ("enable_telescope", "enable_focuser", "enable_switch", "switch_write"):
                setattr(cfg, key, key in f)
            for key in ("site_latitude", "site_longitude"):
                setattr(cfg, key, float(f[key]) if f.get(key, "").strip() else None)
            for key in ("site_elevation", "min_altitude"):
                if f.get(key, "").strip():
                    setattr(cfg, key, float(f[key]))
            for key in ("focuser_min", "focuser_max"):
                setattr(cfg, key, int(f[key]) if f.get(key, "").strip() else None)
            if "switch_keys" in f:
                cfg.switch_keys = [k.strip() for k in f["switch_keys"].split(",")]
        cfg.save()
        hub.close()                                                # reconnect with the new host/ports/key
        for d in extra.values():
            d.connected = False
        dev.apply_config(cfg)
        return redirect("/setup/v1/camera/0/setup")

    @app.get("/setup/v1/<dtype>/0/setup")
    def setup_other(dtype):
        return redirect("/setup/v1/camera/0/setup")

    @app.post("/setup/device")
    def setup_device():
        dtype, action = request.form.get("device", ""), request.form.get("action", "")
        d = extra.get(dtype)
        if d is None:
            return jsonify(ok=False, error="unknown device")
        try:
            if action == "connect":
                if not getattr(cfg, "enable_" + dtype):
                    return jsonify(ok=False, error=f"{dtype} is not enabled: tick it under Devices and Save")
                d.connect()
            elif action == "disconnect":
                d.disconnect()
            elif action == "abort" and dtype == "telescope":
                d.abort()
            elif action == "halt" and dtype == "focuser":
                d.halt()
            else:
                return jsonify(ok=False, error="unknown action")
            return jsonify(ok=True)
        except AlpacaError as e:
            return jsonify(ok=False, error=e.message)

    def _device_status() -> dict:
        out = {}
        for dtype, d in extra.items():
            st = {"enabled": bool(getattr(cfg, "enable_" + dtype)), "connected": bool(d.connected)}
            if st["connected"]:
                try:
                    if dtype == "telescope":
                        ra, dec, _ = d.ra_dec()
                        st.update(ra=round(ra, 4), dec=round(dec, 3), slewing=d.slewing, parked=d.at_park,
                                  tracking=d.tracking(), error=d.last_error)
                    elif dtype == "focuser":
                        st.update(position=d.position(), moving=d.is_moving(), max_step=d.max_step)
                    else:
                        st.update(outputs=[{"name": d.name(i), "on": d.state(i), "value": d.value(i),
                                            "writable": d.can_write(i)} for i in range(d.count())])
                except AlpacaError as e:
                    st["error"] = e.message
            out[dtype] = st
        return out

    @app.get("/setup/status")
    def setup_status():
        d = {"connected": dev.connected, "state": dev.state, "gain": dev.gain, "offset": dev.offset,
             "binning": dev.binning, "last_error": dev.last_error, "image_ready": dev.image_ready,
             "percent": dev.percent_completed(), "log": list(logbuf.lines)[-60:]}
        d["devices"] = _device_status()
        if dev.connected:
            i = dev.info
            d["camera"] = {"name": i.name, "size": [i.width, i.height], "pixel_um": i.pixel_um,
                           "bayer": i.bayer, "color": i.is_color, "cooler": i.has_cooler,
                           "unity_gain": i.unity_gain, "controls": i.controls}
        return jsonify(d)

    @app.post("/setup/connect")
    def setup_connect():
        try:
            if request.form.get("action") == "disconnect":
                dev.disconnect()
            else:
                dev.connect()
            return jsonify(ok=True)
        except AlpacaError as e:
            return jsonify(ok=False, error=e.message)

    @app.post("/setup/test-exposure")
    def setup_test():
        try:
            dev.start_exposure(float(request.form.get("duration", 1)), True)
            return jsonify(ok=True)
        except (AlpacaError, ValueError) as e:
            return jsonify(ok=False, error=getattr(e, "message", str(e)))

    @app.post("/setup/abort")
    def setup_abort():
        try:
            dev.abort()
            return jsonify(ok=True)
        except AlpacaError as e:
            return jsonify(ok=False, error=e.message)

    @app.get("/setup/last.fits")
    def last_fits():
        fr = dev.frame
        if fr is None or dev.image is None:
            return Response("no image yet", status=404)
        date_obs = dev.last_start_iso
        cards = frame_cards(fr, dev.info.name, dev.info.bayer if dev.info.is_color else "",
                            dev.info.pixel_um, date_obs)
        name = f"asiair_{date_obs.replace(':', '')}.fits"
        return Response(fits_bytes(dev.image, cards), mimetype="application/fits",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/setup/preview.png")
    def preview_png():
        if dev.image is None:
            return Response("no image yet", status=404)
        return Response(_png_preview(dev.image, dev.info.is_color), mimetype="image/png")

    return app, dev


# ------------------------------------------------------------------------ preview PNG
def _png_preview(img: np.ndarray, color: bool, max_w: int = 900) -> bytes:
    """Grayscale auto-stretched preview. Bayer data is binned 2x2 first so it looks sane."""
    a = img.astype(np.float32)
    h, w = a.shape
    if color and h >= 2 and w >= 2:
        a = a[:h // 2 * 2, :w // 2 * 2].reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))
    step = max(1, int(np.ceil(a.shape[1] / max_w)))
    a = a[::step, ::step]
    lo, hi = np.percentile(a, (0.5, 99.5))
    if hi <= lo:
        hi = lo + 1
    g = (np.clip((a - lo) / (hi - lo), 0, 1) ** 0.5 * 255).astype(np.uint8)
    raw = b"".join(b"\x00" + row.tobytes() for row in g)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", g.shape[1], g.shape[0], 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


# ------------------------------------------------------------------------ discovery
def start_discovery(port: int) -> None:
    """Answer Alpaca UDP discovery ('alpacadiscovery1' on 32227)."""
    def loop():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("", 32227))
        except OSError as e:
            log.warning("discovery disabled (cannot bind UDP 32227): %s", e)
            return
        while True:
            data, addr = s.recvfrom(256)
            ok = data.strip().lower().startswith(b"alpacadiscovery1")
            log.info("discovery request from %s:%d (%r) -> %s", addr[0], addr[1], data[:24],
                     "replied" if ok else "ignored")
            if ok:
                s.sendto(('{"AlpacaPort":%d}' % port).encode(), addr)
    threading.Thread(target=loop, daemon=True, name="discovery").start()


# ------------------------------------------------------------------------ HTML
INDEX_HTML = """<!doctype html><title>{{cfg.server_name}}</title>
<body style="font-family:sans-serif;max-width:640px;margin:2em auto">
<h1>{{cfg.server_name}}</h1>
<p>ASCOM Alpaca bridge to a ZWO ASIAIR camera.</p>
<ul><li><a href="/setup/v1/camera/0/setup">Camera 0 setup</a></li>
<li><a href="/management/v1/configureddevices">Configured devices (JSON)</a></li></ul></body>"""

SETUP_HTML = """<!doctype html><meta charset="utf-8"><title>ASIAIR camera setup</title>
<style>
body{font-family:system-ui,sans-serif;max-width:980px;margin:1.5em auto;padding:0 1em;color:#222}
fieldset{margin:1em 0;border:1px solid #bbb;border-radius:6px}
label{display:block;margin:.4em 0}label span{display:inline-block;width:210px}
input,select{padding:.25em .4em}input[type=text]{width:300px}
button{padding:.35em .9em;margin-right:.4em}
.ok{color:#080}.bad{color:#b00}pre{background:#111;color:#ddd;padding:.7em;height:220px;overflow:auto;font-size:12px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:1em}img{max-width:100%;border:1px solid #888}
small{color:#666}
</style>
<h1>ASIAIR camera setup <small>v{{version}}</small></h1>
<div class="grid"><div>
<form method="post"><fieldset><legend>Connection</legend>
<label><span>ASIAIR host / IP</span><input type="text" name="asiair_host" value="{{cfg.asiair_host}}" placeholder="192.168.1.50"></label>
<label><span>Control port (JSON-RPC)</span><input type="number" name="rpc_port" value="{{cfg.rpc_port}}"></label>
<label><span>Image port</span><input type="number" name="image_port" value="{{cfg.image_port}}"></label>
<label><span>RSA key file (optional)</span><input type="text" name="key_path" value="{{cfg.key_path}}" placeholder="embedded_key.pem"></label>
<label><span>Camera name contains</span><input type="text" name="camera_match" value="{{cfg.camera_match}}"></label>
</fieldset>
<fieldset><legend>Capture</legend>
<label><span>ASIAIR page</span><select name="page">
<option value="preview" {{'selected' if cfg.page=='preview'}}>preview (full frame)</option>
<option value="focus" {{'selected' if cfg.page=='focus'}}>focus (centre crop 1472x830)</option></select></label>
<label><span>Frames to discard</span><input type="number" min="0" name="discard_frames" value="{{cfg.discard_frames}}"></label>
<label><span>Default gain</span><input type="number" name="default_gain" value="{{cfg.default_gain}}"></label>
<label><span>Default offset</span><input type="number" name="default_offset" value="{{cfg.default_offset}}"></label>
</fieldset>
<fieldset><legend>Alpaca server <small>(restart required)</small></legend>
<label><span>Name</span><input type="text" name="server_name" value="{{cfg.server_name}}"></label>
<label><span>Location</span><input type="text" name="location" value="{{cfg.location}}"></label>
<label><span>Bind address</span><input type="text" name="bind" value="{{cfg.bind}}"></label>
<label><span>HTTP port</span><input type="number" name="alpaca_port" value="{{cfg.alpaca_port}}"></label>
</fieldset>
<fieldset><legend>Other devices <small>(move or switch real hardware - off by default)</small></legend>
<input type="hidden" name="form_devices" value="1">
<label><input type="checkbox" name="enable_telescope" {{'checked' if cfg.enable_telescope}}> Telescope / mount (port 4400)</label>
<label><input type="checkbox" name="enable_focuser" {{'checked' if cfg.enable_focuser}}> Focuser (EAF)</label>
<label><input type="checkbox" name="enable_switch" {{'checked' if cfg.enable_switch}}> Switch (power outputs, read-only unless allowed)</label>
<label><input type="checkbox" name="switch_write" {{'checked' if cfg.switch_write}}> Allow power output changes</label>
<label><span>Mount channel port</span><input type="number" name="mount_port" value="{{cfg.mount_port}}"></label>
<label><span>Site latitude (blank = from Air)</span><input type="text" name="site_latitude" value="{{'' if cfg.site_latitude is none else cfg.site_latitude}}"></label>
<label><span>Site longitude (blank = from Air)</span><input type="text" name="site_longitude" value="{{'' if cfg.site_longitude is none else cfg.site_longitude}}"></label>
<label><span>Site elevation (m)</span><input type="text" name="site_elevation" value="{{cfg.site_elevation}}"></label>
<label><span>Minimum slew altitude (deg)</span><input type="text" name="min_altitude" value="{{cfg.min_altitude}}"></label>
<label><span>Focuser min position (blank = none)</span><input type="text" name="focuser_min" value="{{'' if cfg.focuser_min is none else cfg.focuser_min}}"></label>
<label><span>Focuser max position (blank = none)</span><input type="text" name="focuser_max" value="{{'' if cfg.focuser_max is none else cfg.focuser_max}}"></label>
<label><span>Power output keys (comma sep.)</span><input type="text" name="switch_keys" value="{{cfg.switch_keys|join(',')}}"></label>
</fieldset><button type="submit">Save</button></form></div>
<div><fieldset><legend>Status</legend>
<div id="st">...</div>
<p><button onclick="post('/setup/connect',{})">Connect</button>
<button onclick="post('/setup/connect',{action:'disconnect'})">Disconnect</button></p></fieldset>
<fieldset><legend>Test exposure</legend>
<label><span>Duration (s)</span><input type="number" id="dur" value="1" step="0.1" min="0.001"></label>
<button onclick="post('/setup/test-exposure',{duration:dur.value})">Expose</button>
<button onclick="post('/setup/abort',{})">Abort</button>
<div id="prog"></div>
<p id="imgbox" hidden><img id="pv" alt="preview"><br><a href="/setup/last.fits">Download FITS</a></p>
</fieldset>
<fieldset><legend>Other devices</legend><div id="devs"><small>(none enabled)</small></div></fieldset></div></div>
<h3>Log</h3><pre id="log"></pre>
<script>
const STATES=['Idle','Waiting','Exposing','Reading','Download','Error'];
async function post(u,d){const r=await fetch(u,{method:'POST',body:new URLSearchParams(d)});
 const j=await r.json();if(!j.ok)alert(j.error);refresh()}
let lastReady=false;
const LBL={telescope:'Telescope',focuser:'Focuser',switch:'Switch'};
function devHtml(k,v){
 if(!v.enabled)return '';
 let h='<p><b>'+LBL[k]+'</b>: '+(v.connected?'<span class="ok">connected</span>':'<span class="bad">not connected</span>');
 if(k=='telescope'&&v.connected&&v.ra!==undefined)h+='<br>RA '+v.ra+' h, Dec '+v.dec+'&deg; &mdash; '+(v.slewing?'slewing':v.parked?'parked':'idle')+', tracking '+v.tracking;
 if(k=='focuser'&&v.connected&&v.position!==undefined)h+='<br>position '+v.position+' / '+v.max_step+(v.moving?' (moving)':'');
 if(k=='switch'&&v.outputs)h+='<br>'+v.outputs.map(o=>o.name+': '+(o.on?'ON '+o.value+'%':'off')+(o.writable?'':' (read-only)')).join('<br>');
 if(v.error)h+='<br><span class="bad">'+v.error+'</span>';
 h+='<br><button onclick="dev(\\''+k+'\\',\\'connect\\')">Connect</button><button onclick="dev(\\''+k+'\\',\\'disconnect\\')">Disconnect</button>';
 if(k=='telescope')h+='<button onclick="dev(\\'telescope\\',\\'abort\\')">Abort slew</button>';
 if(k=='focuser')h+='<button onclick="dev(\\'focuser\\',\\'halt\\')">Halt</button>';
 return h+'</p>';}
async function dev(d,a){const r=await fetch('/setup/device',{method:'POST',body:new URLSearchParams({device:d,action:a})});
 const j=await r.json();if(!j.ok)alert(j.error);refresh()}
async function refresh(){
 const s=await (await fetch('/setup/status')).json();
 let h=s.connected?'<b class="ok">Connected</b>':'<b class="bad">Not connected</b>';
 h+=' &mdash; state: '+STATES[s.state]; if(s.last_error)h+='<br><span class="bad">'+s.last_error+'</span>';
 if(s.camera){const c=s.camera;h+='<br>'+c.name+' '+c.size.join('x')+', '+c.pixel_um+' &micro;m, '+(c.color?'colour '+c.bayer:'mono')+
  ', unity gain '+c.unity_gain+', cooler: '+c.cooler;
  h+='<br><small>Controls: '+Object.values(c.controls).map(x=>x.name+' ['+x.min+'..'+x.max+']').join(', ')+'</small>';}
 h+='<br>gain '+s.gain+', offset '+s.offset+', bin '+s.binning;
 document.getElementById('st').innerHTML=h;
 document.getElementById('prog').textContent=(s.state==2||s.state==4)?('Progress '+s.percent+'%'):'';
 if(s.image_ready&&!lastReady){pv.src='/setup/preview.png?'+Date.now();imgbox.hidden=false}
 lastReady=s.image_ready;
 const dv=Object.entries(s.devices||{}).map(([k,v])=>devHtml(k,v)).join('');
 document.getElementById('devs').innerHTML=dv||'<small>(none enabled - tick them under "Other devices" and Save)</small>';
 const L=document.getElementById('log');L.textContent=s.log.join('\\n');L.scrollTop=L.scrollHeight;}
refresh();setInterval(refresh,1500);
</script>"""
