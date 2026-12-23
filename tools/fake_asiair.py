#!/usr/bin/env python3
"""Tiny ASIAIR simulator (ports 4700 + 4800) for testing the bridge without hardware.

It mimics the protocol *as understood from the reference repos*, so passing against it proves
the bridge's own logic only - not that the real device behaves the same.

    python tools/fake_asiair.py [--bind 127.0.0.1] [--width 1374 --height 918]
"""
import argparse
import io
import json
import socketserver
import struct
import threading
import time
import zipfile

import numpy as np

S = {"exp_us": 1_000_000, "gain": 100, "offset": 10, "bin": 1, "page": "preview",
     "running": False, "t0": 0.0, "frames": 0, "open": False}
M = {"attached": False, "t0": 0.0, "w1": False, "w2": False, "loc": [51.7338, 5.27887], "ra": 6.0, "dec": 30.0,
     "track": True, "pier": "east", "log": []}
F = {"open": False, "pos": 50000, "move_until": 0.0}
OUT = [{"type": "dew_heater", "state": False, "value": 30.0, "is_pwm": True} for _ in range(3)] + \
      [{"type": "flat_panel", "state": False, "value": 100.0, "is_pwm": True}]
ARGS = None


def lst() -> float:
    return (time.time() / 3600.0 * 1.0027379 + 5.27887 / 15.0) % 24


def mount_loc():
    """The real Air zeroes the site location after attaching, asynchronously, and can do it again later."""
    t = time.time() - M["t0"]
    if M["attached"]:
        if t > 1.5 and not M["w1"]:
            M["loc"], M["w1"] = [0.0, 0.0], True
        if t > 6.0 and not M["w2"]:
            M["loc"], M["w2"] = [0.0, 0.0], True
    return M["loc"]


def frame_for(n: int, w: int, h: int) -> bytes:
    rng = np.random.default_rng(n)
    img = rng.normal(1000 + S["gain"], 30, (h, w))
    for _ in range(40):                                   # fake stars
        y, x = rng.integers(10, h - 10), rng.integers(10, w - 10)
        img[y - 3:y + 4, x - 3:x + 4] += rng.integers(5000, 30000)
    return np.clip(img, 0, 65535).astype("<u2").tobytes()


def update_running():
    """Free-running preview: a new frame completes every exposure."""
    if S["running"]:
        n = int((time.time() - S["t0"]) / max(S["exp_us"] / 1e6, 0.05))
        S["frames"] = n


class RPC(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            try:
                req = json.loads(line)
            except ValueError:
                continue
            m, p, rid = req.get("method"), req.get("params") or [], req.get("id")
            res, err = 0, None
            if m == "test_connection":
                res = "server connected!"
            elif m == "get_connected_cameras":
                res = [{"name": "ZWO ASI183MC", "id": 0, "path": "", "dslr": False,
                        "chip_size": [ARGS.width * 4 // 1, ARGS.height * 4 // 1]}]
            elif m == "get_camera_state":
                res = {"state": "idle", "name": "ZWO ASI183MC", "path": ""} if S["open"] else None
                if not S["open"]:
                    err = ("device not connected", 318)
            elif m == "open_camera":
                S["open"] = True
            elif m == "get_camera_info":
                res = {"chip_size": [ARGS.width, ARGS.height], "bins": [1, 2, 3, 4], "pixel_size_um": 2.4,
                       "unity_gain": 111, "has_cooler": False, "is_color": True, "is_usb3_host": True,
                       "debayer_pattern": "RGGB"}
            elif m == "get_controls":
                res = [{"name": "Gain", "min": 0, "max": 500, "read_only": False},
                       {"name": "Exposure", "min": 32, "max": 2000000000, "read_only": False},
                       {"name": "Offset", "min": 0, "max": 80, "read_only": False},
                       {"name": "Temperature", "min": -500, "max": 1000, "read_only": True}]
            elif m == "get_control_value":
                key = {"Gain": "gain", "Offset": "offset", "Exposure": "exp_us"}.get(p[0])
                res = {"name": p[0], "type": "number", "value": S[key] if key else 215}
            elif m == "set_control_value":
                key = {"Gain": "gain", "Offset": "offset", "Exposure": "exp_us"}.get(p[0])
                if key:
                    S[key] = int(p[1])
            elif m == "set_page":
                S["page"] = p[0]
            elif m == "set_camera_bin":
                S["bin"] = int(p[0])
            elif m == "start_exposure":
                S.update(running=True, t0=time.time(), frames=0)
                threading.Thread(target=self.complete, args=(self.wfile, S["exp_us"] / 1e6), daemon=True).start()
            elif m == "stop_exposure":
                S["running"] = False
            elif m == "get_device_state":
                res = {"device": {"name": "ASI AIR imager"}, "location_lon_lat": [5.27887, 51.7338],
                       "focuser": {"state": "idle" if F["open"] else "close"}}
            elif m == "get_connected_focuser":
                res = [{"name": "EAF", "id": 0}]
            elif m == "get_focuser_state":
                res = {"state": ("moving" if time.time() < F["move_until"] else "idle") if F["open"] else "close"}
            elif m == "get_focuser_info":
                res = {"max_step": 100000, "state": "idle", "temperature": 25.08, "position": F["pos"]} if F["open"] else {"state": "close"}
            elif m == "open_focuser":
                F["open"] = True
            elif m == "get_focuser_position":
                if not F["open"]:
                    err = ("device not connected", 318)
                else:
                    res = F["pos"]
            elif m == "move_focuser":
                F["pos"] = int(p[0]); F["move_until"] = time.time() + 1.5
            elif m == "stop_focuser":
                F["move_until"] = 0.0
            elif m == "pi_output_get2":
                res = OUT
            elif m == "pi_output_set2":
                params = req.get("params")
                if not isinstance(params, dict) or not all(isinstance(v, dict) for v in params.values()):
                    err = ("expected object param", 0)
                else:                                    # like the real Air: unknown keys are silently ignored
                    for key, val in params.items():
                        tgt = {"flat_panel": 3, "dew_heater": 0}.get(key)
                        if tgt is not None:
                            OUT[tgt].update({k: v for k, v in val.items() if k in ("state", "value")})
            # ---- mount channel (4400)
            elif m == "get_connected":
                res = {"mount": True} if M["attached"] else {}
            elif m == "set_connected" and p and p[0].get("mount"):
                M.update(attached=True, t0=time.time(), w1=False, w2=False, loc=[0.0, 0.0])
                M["loc"] = [0.0, 0.0]
            elif m.startswith("scope_") and not M["attached"]:
                err = ("mount is not connected", 315)
            elif m == "scope_get_location":
                res = mount_loc()
            elif m == "scope_set_location":
                M["loc"] = [float(p[0]), float(p[1])]
            elif m == "scope_get_ra_dec":
                res = [M["ra"], M["dec"], lst()]
            elif m == "scope_get_horiz_coord":
                res = [45.0, 180.0]
            elif m == "scope_get_info":
                res = {"RA": M["ra"], "Dec": M["dec"], "Alt": 45.0, "Az": 180.0, "pier_side": M["pier"],
                       "is_enable_track": M["track"], "move_status": "none", "Lat": mount_loc()[0]}
            elif m == "scope_get_track_state":
                res = M["track"]
            elif m == "scope_set_track_state":
                M["track"] = bool(p[0])
            elif m == "scope_get_track_mode":
                res = {"list": ["Sidereal", "Solar", "Lunar"], "index": 0}
            elif m == "scope_set_track_mode":
                pass
            elif m == "scope_sync":
                M["ra"], M["dec"] = float(p[0]), float(p[1])
            elif m == "scope_goto":
                M["log"].append(("goto", p))
                threading.Thread(target=self.slew, args=(self.wfile, "ScopeGoto", float(p[0]), float(p[1])), daemon=True).start()
            elif m == "scope_park":
                threading.Thread(target=self.slew, args=(self.wfile, "ScopeHome", M["ra"], 90.0), daemon=True).start()
            elif m == "scope_abort_slew":
                M["abort"] = True
            else:
                err = ("method not found", 103)
            out = {"jsonrpc": "2.0", "method": m, "id": rid}
            if err:
                out.update(error=err[0], code=err[1])
            else:
                out.update(result=res, code=0)
            self.send(out)

    def send(self, msg):
        try:
            self.wfile.write((json.dumps(msg) + "\r\n").encode())
            self.wfile.flush()
        except OSError:
            pass

    def slew(self, wfile, event, ra, dec):
        M["abort"] = False
        for state, wait in (("working", 0.0), ("complete", 3.0)):
            end = time.time() + wait
            while time.time() < end:
                time.sleep(0.1)
                if M.get("abort"):
                    return
            if state == "complete":
                M["ra"], M["dec"] = ra, dec
            try:
                wfile.write((json.dumps({"Event": event, "state": state, "RA": ra, "Dec": dec}) + "\r\n").encode())
                wfile.flush()
            except OSError:
                return

    def complete(self, wfile, seconds):
        time.sleep(seconds)
        if S["running"]:
            try:
                wfile.write((json.dumps({"Event": "Exposure", "state": "complete", "page": S["page"]}) + "\r\n").encode())
                wfile.flush()
            except OSError:
                pass


class IMG(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            req = json.loads(line)
            if req["method"] == "test_connection":
                self.reply(1, 0, 0, b"ok")
            elif req["method"] == "get_current_img":
                update_running()
                if S["frames"] == 0:
                    self.reply(0, 0, 0, b"there is no image now")
                    continue
                w, h = ARGS.width // S["bin"], ARGS.height // S["bin"]
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as z:
                    z.writestr("image.raw", frame_for(S["frames"] * 1000 + S["gain"], w, h))
                time.sleep(0.2)
                self.reply(0, w, h, buf.getvalue())

    def reply(self, cid, w, h, payload):
        hdr = bytearray(80)
        struct.pack_into(">H", hdr, 0, 963)
        struct.pack_into(">i", hdr, 6, len(payload))
        hdr[12] = 0
        hdr[15] = cid
        struct.pack_into(">HH", hdr, 16, w, h)
        self.wfile.write(bytes(hdr) + payload)
        self.wfile.flush()


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--width", type=int, default=1374)
    ap.add_argument("--height", type=int, default=918)
    ARGS = ap.parse_args()
    threading.Thread(target=Server((ARGS.bind, 4800), IMG).serve_forever, daemon=True).start()
    threading.Thread(target=Server((ARGS.bind, 4400), RPC).serve_forever, daemon=True).start()
    print(f"fake ASIAIR on {ARGS.bind}:4700 / 4400 / 4800, sensor {ARGS.width}x{ARGS.height}")
    Server((ARGS.bind, 4700), RPC).serve_forever()
