#!/usr/bin/env python3
"""End-to-end REST smoke test of the Alpaca bridge, for use with tools/fake_asiair.py.

    python tools/fake_asiair.py &
    python -m asiair_alpaca --config tools/sim_config.json &
    python tools/smoke_test.py [--base http://127.0.0.1:11111]

NEVER point this at a real mount/power rig: it slews, parks, moves the focuser and switches outputs.
"""
import argparse
import json
import sys
import time
import urllib.parse
import urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--base", default="http://127.0.0.1:11111")
BASE = ap.parse_args().base
fails = []


def call(method, dtype, name, **params):
    url = f"{BASE}/api/v1/{dtype}/0/{name}"
    data = urllib.parse.urlencode(params).encode()
    try:
        if method == "GET":
            r = urllib.request.urlopen(url + ("?" + data.decode() if params else ""), timeout=60)
        else:
            r = urllib.request.urlopen(urllib.request.Request(url, data=data, method="PUT"), timeout=120)
        return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"ErrorNumber": -e.code, "ErrorMessage": f"HTTP {e.code}"}


def get(dtype, name, **p): return call("GET", dtype, name, **p)
def put(dtype, name, **p): return call("PUT", dtype, name, **p)


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"   [{detail}]" if detail and not cond else ""))
    if not cond:
        fails.append(label)


def ok(r): return r.get("ErrorNumber") == 0
def val(r): return r.get("Value")


def wait(pred, timeout=30, step=0.5):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(step)
    return False


# ---------------------------------------------------------------- management
devs = json.loads(urllib.request.urlopen(BASE + "/management/v1/configureddevices").read())["Value"]
types = sorted(d["DeviceType"] for d in devs)
check("configured devices list", types == ["Camera", "Focuser", "Switch", "Telescope"], types)

# ---------------------------------------------------------------- telescope
print("\n== telescope")
check("telescope: property before connect -> NotConnected", get("telescope", "rightascension")["ErrorNumber"] == 0x407)
check("telescope: connect", ok(put("telescope", "connected", Connected="true")))
check("telescope: connected", val(get("telescope", "connected")) is True)
ra, dec, lst = val(get("telescope", "rightascension")), val(get("telescope", "declination")), val(get("telescope", "siderealtime"))
check("telescope: RA/Dec/LST readable", all(isinstance(v, float) for v in (ra, dec, lst)), (ra, dec, lst))
check("telescope: site latitude restored after attach (waits for the hold loop)",
      wait(lambda: abs((val(get("telescope", "sitelatitude")) or 0) - 51.7338) < 1e-3, 40), val(get("telescope", "sitelatitude")))
check("telescope: capabilities", val(get("telescope", "canslewasync")) is True and val(get("telescope", "canpulseguide")) is False)
check("telescope: tracking readable", val(get("telescope", "tracking")) in (True, False))
check("telescope: set tracking off/on", ok(put("telescope", "tracking", Tracking="false")) and val(get("telescope", "tracking")) is False
      and ok(put("telescope", "tracking", Tracking="true")) and val(get("telescope", "tracking")) is True)
check("telescope: target not set -> ValueNotSet", get("telescope", "targetrightascension")["ErrorNumber"] == 0x402)
check("telescope: slew to target without target -> error", put("telescope", "slewtotargetasync")["ErrorNumber"] == 0x402)

lst = val(get("telescope", "siderealtime"))
r = put("telescope", "slewtocoordinatesasync", RightAscension=f"{lst:.4f}", Declination="50")
check("telescope: slew accepted", ok(r), r)
check("telescope: slewing true", val(get("telescope", "slewing")) is True)
check("telescope: second slew while slewing -> InvalidOperation", put("telescope", "slewtocoordinatesasync", RightAscension="1", Declination="50")["ErrorNumber"] == 0x40B)
check("telescope: slewing ends", wait(lambda: val(get("telescope", "slewing")) is False, 15))
check("telescope: position updated", abs(val(get("telescope", "declination")) - 50) < 0.01, val(get("telescope", "declination")))
lst = val(get("telescope", "siderealtime"))
r = put("telescope", "slewtocoordinatesasync", RightAscension=f"{lst:.4f}", Declination="-60")
check("telescope: slew below minimum altitude refused", r["ErrorNumber"] == 0x401, r)
check("telescope: bad coordinates refused", put("telescope", "slewtocoordinatesasync", RightAscension="30", Declination="0")["ErrorNumber"] == 0x401)
check("telescope: set target + sync", ok(put("telescope", "targetrightascension", TargetRightAscension="10")) and
      ok(put("telescope", "targetdeclination", TargetDeclination="20")) and ok(put("telescope", "synctotarget")))
check("telescope: sync applied", abs(val(get("telescope", "rightascension")) - 10) < 0.01)
lst = val(get("telescope", "siderealtime"))
put("telescope", "slewtocoordinatesasync", RightAscension=f"{lst:.4f}", Declination="40")
time.sleep(0.5)
check("telescope: abort", ok(put("telescope", "abortslew")) and val(get("telescope", "slewing")) is False)
check("telescope: park", ok(put("telescope", "park")))
check("telescope: parked after home completes", wait(lambda: val(get("telescope", "atpark")) is True, 15))
check("telescope: slew while parked -> InvalidOperation", put("telescope", "slewtocoordinatesasync", RightAscension="1", Declination="50")["ErrorNumber"] == 0x40B)
check("telescope: unpark", ok(put("telescope", "unpark")) and val(get("telescope", "atpark")) is False)
check("telescope: unsupported moveaxis -> NotImplemented", put("telescope", "moveaxis", Axis="0", Rate="1")["ErrorNumber"] == 0x400)

# ---------------------------------------------------------------- focuser
print("\n== focuser")
check("focuser: connect (opens the EAF)", ok(put("focuser", "connected", Connected="true")))
check("focuser: position", val(get("focuser", "position")) == 50000, val(get("focuser", "position")))
check("focuser: maxstep", val(get("focuser", "maxstep")) == 100000)
check("focuser: move", ok(put("focuser", "move", Position="51000")))
check("focuser: moving then done", val(get("focuser", "ismoving")) is True and wait(lambda: val(get("focuser", "ismoving")) is False, 10))
check("focuser: position after move", val(get("focuser", "position")) == 51000)
check("focuser: out of range refused", put("focuser", "move", Position="200000")["ErrorNumber"] == 0x401)
check("focuser: halt", ok(put("focuser", "halt")))
check("focuser: temperature", abs(val(get("focuser", "temperature")) - 25.08) < 0.01)

# ---------------------------------------------------------------- switch
print("\n== switch")
check("switch: connect", ok(put("switch", "connected", Connected="true")))
check("switch: 4 outputs", val(get("switch", "maxswitch")) == 4)
names = [val(get("switch", "getswitchname", Id=i)) for i in range(4)]
check("switch: names", names == ["Dew heater 1", "Dew heater 2", "Dew heater 3", "Flat panel"], names)
check("switch: all off", all(val(get("switch", "getswitch", Id=i)) is False for i in range(4)))
check("switch: canwrite flags", [val(get("switch", "canwrite", Id=i)) for i in range(4)] == [True, True, False, True])
check("switch: bad id", get("switch", "getswitch", Id="9")["ErrorNumber"] == 0x401)
check("switch: set output 0 on (verified by read-back)", ok(put("switch", "setswitch", Id="0", State="true")) and val(get("switch", "getswitch", Id=0)) is True)
r = put("switch", "setswitch", Id="1", State="true")
check("switch: wrong key detected, not silently accepted", r["ErrorNumber"] == 0x500 and val(get("switch", "getswitch", Id=1)) is False, r)
check("switch: read-only output refused", put("switch", "setswitch", Id="2", State="true")["ErrorNumber"] == 0x400)
check("switch: flat panel value 50", ok(put("switch", "setswitchvalue", Id="3", Value="50")) and val(get("switch", "getswitchvalue", Id=3)) == 50.0)
check("switch: value out of range", put("switch", "setswitchvalue", Id="3", Value="150")["ErrorNumber"] == 0x401)
check("switch: all off again", ok(put("switch", "setswitch", Id="0", State="false")) and ok(put("switch", "setswitchvalue", Id="3", Value="0"))
      and all(val(get("switch", "getswitch", Id=i)) is False for i in range(4)))

# ---------------------------------------------------------------- camera still works
print("\n== camera (regression)")
check("camera: connect", ok(put("camera", "connected", Connected="true")))
check("camera: exposure", ok(put("camera", "startexposure", Duration="1", Light="true")))
check("camera: image ready", wait(lambda: val(get("camera", "imageready")) is True, 60, 1))

# ---------------------------------------------------------------- disconnect behaviour
print("\n== disconnect")
for d in ("telescope", "focuser", "switch"):
    check(f"{d}: disconnect", ok(put(d, "connected", Connected="false")) and val(get(d, "connected")) is False)

print(f"\n{'ALL PASSED' if not fails else str(len(fails)) + ' FAILED: ' + '; '.join(fails)}")
sys.exit(1 if fails else 0)
