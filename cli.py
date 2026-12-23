#!/usr/bin/env python3
"""Command line access to an ASIAIR camera (no Alpaca involved).

  python cli.py --host 192.168.1.50 info
  python cli.py --host 192.168.1.50 capture --exp 5 --gain 111 --offset 10 --out light.fits
  python cli.py --host 192.168.1.50 stop
  python cli.py --host 192.168.1.50 call get_camera_state
  python cli.py --host 192.168.1.50 call set_control_value '["Gain", 100]'
  python cli.py discover                      # find Alpaca servers / the Air on the LAN

Add --key embedded_key.pem if your firmware needs the RSA handshake (7.18+).
Host/key default to env ASIAIR_HOST / ASIAIR_KEY.
"""
import argparse
import datetime as dt
import json
import logging
import os
import socket
import sys
import time

from asiair_alpaca.asiair import AirError, AsiairCamera, AirRPC
from asiair_alpaca.fits import frame_cards, write_fits


def cmd_info(cam: AsiairCamera, a) -> None:
    info = cam.connect()
    print(f"camera : {info.name}")
    print(f"sensor : {info.width} x {info.height}, {info.pixel_um} um, bayer={info.bayer}, "
          f"color={info.is_color}, cooler={info.has_cooler}, max bin={info.max_bin}, unity gain={info.unity_gain}")
    print("controls:")
    for name, c in info.controls.items():
        print(f"  {name:<18} min={c.get('min')} max={c.get('max')} ro={c.get('read_only')}")
    print("status :", json.dumps(cam.get_status(), indent=2, default=str))
    print("raw get_camera_info:", json.dumps(info.raw_info, indent=2))


def cmd_capture(cam: AsiairCamera, a) -> None:
    info = cam.connect()
    print(f"connected: {info.name}; exposing {a.exp}s gain={a.gain} offset={a.offset} bin={a.bin}")

    def prog(stage, frac):
        print(f"\r  {stage:<12}{frac*100:5.0f}%", end="", flush=True)

    frame = cam.expose(a.exp, a.gain, a.offset, a.bin, progress=prog)
    print()
    date_obs = dt.datetime.fromtimestamp(frame.start_time, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    cards = frame_cards(frame, info.name, info.bayer if info.is_color else "", info.pixel_um, date_obs,
                        "Dark" if a.dark else "Light")
    write_fits(a.out, frame.data, cards)
    d = frame.data
    print(f"saved {a.out}: {d.shape[1]}x{d.shape[0]}  min={d.min()} max={d.max()} mean={d.mean():.1f}")


def cmd_stop(cam: AsiairCamera, a) -> None:
    cam.connect()
    cam.stop()
    print("stop_exposure sent")


def cmd_call(cam: AsiairCamera, a) -> None:
    rpc = AirRPC(a.host, a.port, a.key or "")
    try:
        print(json.dumps(rpc.call(a.method, json.loads(a.params)), indent=2))
    finally:
        rpc.close()


def cmd_power_probe(cam: AsiairCamera, a) -> None:
    """Find the pi_output_set2 key of each power output by switching it on briefly and reading back.

    The Air silently ignores unknown keys, so a key only counts if the read-back shows the output changed.
    Each trial switches an output ON for ~1 s at its stored value, then OFF again. Needs --yes.
    """
    if not a.yes:
        print("power-probe briefly switches outputs ON (dew heaters at their stored PWM %, flat panel light).")
        print("Disconnect anything that must not be powered, then re-run with --yes.")
        return
    rpc = AirRPC(a.host, a.port, a.key or "")
    try:
        orig = rpc.call("pi_output_get2")
        found = {}
        for i, o in enumerate(orig):
            if a.output is not None and i != a.output:
                continue
            t = o["type"]
            n = [k for k, x in enumerate(orig) if x["type"] == t].index(i)
            cands = [t] if n == 0 else []
            cands += [f"{t}{n+1}", f"{t}_{n+1}", f"{t}{n}", f"{t}_{n}", f"{t}_{chr(97+n)}"]
            cands += [t] if n else []
            for key in dict.fromkeys(cands):
                before = rpc.call("pi_output_get2")
                rpc.call("pi_output_set2", {key: {"state": True, "value": o["value"]}})
                time.sleep(0.6)
                after = rpc.call("pi_output_get2")
                changed = [k for k in range(len(after)) if after[k]["state"] != before[k]["state"]]
                if changed:
                    rpc.call("pi_output_set2", {key: {"state": False, "value": o["value"]}})   # undo at once
                    time.sleep(0.4)
                    print(f"output {i} ({t}): key '{key}' changed output(s) {changed}")
                    if changed == [i]:
                        found[i] = key
                        break
                else:
                    print(f"output {i} ({t}): key '{key}' had no effect")
            else:
                print(f"output {i} ({t}): no working key found")
        final = rpc.call("pi_output_get2")
        print("outputs restored:", all(final[k]["state"] == orig[k]["state"] for k in range(len(orig))))
        keys = [found.get(i, "") for i in range(len(orig))]
        print("\nsuggested switch_keys:", ",".join(keys), " (paste into the setup page, 'Power output keys')")
    finally:
        rpc.close()


def cmd_discover(a) -> None:
    """Alpaca UDP discovery (port 32227) - reveals native Alpaca on the Air if present."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(1.0)
    s.sendto(b"alpacadiscovery1", ("255.255.255.255", 32227))
    found = 0
    try:
        while True:
            data, addr = s.recvfrom(1024)
            found += 1
            print(f"{addr[0]}: {data.decode(errors='replace')}")
    except socket.timeout:
        pass
    if not found:
        print("no Alpaca servers answered (this bridge also answers once it is running)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=os.environ.get("ASIAIR_HOST"))
    ap.add_argument("--port", type=int, default=4700)
    ap.add_argument("--image-port", type=int, default=4800)
    ap.add_argument("--key", default=os.environ.get("ASIAIR_KEY", ""))
    ap.add_argument("--camera", default="", help="substring of camera name to select")
    ap.add_argument("--page", default="preview", help="ASIAIR page: preview (full frame) or focus (crop)")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("info")
    sub.add_parser("stop")
    sub.add_parser("discover")
    c = sub.add_parser("capture")
    c.add_argument("--exp", type=float, required=True, help="exposure seconds")
    c.add_argument("--gain", type=int, default=111)
    c.add_argument("--offset", type=int, default=10)
    c.add_argument("--bin", type=int, default=1)
    c.add_argument("--dark", action="store_true", help="label the FITS IMAGETYP as Dark")
    c.add_argument("--out", required=True)
    pp = sub.add_parser("power-probe", help="find the write key of each power output (switches them briefly)")
    pp.add_argument("--yes", action="store_true", help="confirm that briefly powering the outputs is OK")
    pp.add_argument("--output", type=int, help="only this output index (0-3)")
    k = sub.add_parser("call")
    k.add_argument("method")
    k.add_argument("params", nargs="?", default="[]")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.cmd == "discover":
        cmd_discover(a)
        return 0
    if not a.host:
        ap.error("--host (or ASIAIR_HOST) is required")
    cam = AsiairCamera(a.host, a.key, a.camera, a.page, a.port, a.image_port)
    try:
        {"info": cmd_info, "capture": cmd_capture, "stop": cmd_stop, "call": cmd_call,
         "power-probe": cmd_power_probe}[a.cmd](cam, a)
    except AirError as e:
        print(f"ASIAIR error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        cam.stop()
        return 130
    finally:
        cam.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
