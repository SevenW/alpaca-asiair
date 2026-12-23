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
ARGS = None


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
    print(f"fake ASIAIR on {ARGS.bind}:4700 / 4800, sensor {ARGS.width}x{ARGS.height}")
    Server((ARGS.bind, 4700), RPC).serve_forever()
