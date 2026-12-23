"""Alpaca member tables (property/method name -> handler) for Telescope, Focuser and Switch.

Each build_* returns (G, P): G = GET handlers, P = PUT handlers. Handlers take the lower-cased
request parameters dict and return the Alpaca Value (or None for PUT).
"""
from __future__ import annotations

import time

from . import __version__
from .device import (AlpacaError, INVALID_OPERATION, INVALID_VALUE, NOT_CONNECTED, NOT_IMPLEMENTED,
                     UNSPECIFIED, VALUE_NOT_SET)
from .focuser import FocuserDevice
from .mount import MountDevice
from .power import SwitchDevice


def _common(G: dict, P: dict, obj, name, description: str, iface: int, H) -> None:
    G["connected"] = lambda p: bool(obj.connected)
    G["name"] = lambda p: name
    G["description"] = lambda p: description
    G["driverinfo"] = lambda p: f"asiair-alpaca {__version__} (ASIAIR protocol bridge)"
    G["driverversion"] = lambda p: __version__
    G["interfaceversion"] = lambda p: iface
    G["supportedactions"] = lambda p: []
    P["connected"] = lambda p: obj.connect() if H.as_bool(p.get("connected", "")) else obj.disconnect()


# ------------------------------------------------------------------------------ telescope
def build_telescope(m: MountDevice, H):
    G, P = {}, {}
    _common(G, P, m, "ASIAIR mount", "Mount attached to a ZWO ASIAIR (ASCOM Alpaca telescope)", 3, H)

    def req(fn):
        def w(p):
            if not m.connected:
                raise AlpacaError(NOT_CONNECTED, "telescope is not connected")
            return fn(p)
        return w

    consts = {"alignmentmode": 2,                 # GermanPolar
              "equatorialsystem": 1,              # local topocentric (JNow), what the ASIAIR uses
              "athome": False, "canfindhome": False, "canpark": True, "canpulseguide": False,
              "cansetdeclinationrate": False, "cansetguiderates": False, "cansetpark": False,
              "cansetpierside": False, "cansetrightascensionrate": False, "cansettracking": True,
              "canslew": True, "canslewaltaz": False, "canslewaltazasync": False, "canslewasync": True,
              "cansync": True, "cansyncaltaz": False, "canunpark": True, "doesrefraction": False,
              "ispulseguiding": False, "declinationrate": 0.0, "rightascensionrate": 0.0,
              "slewsettletime": 0, "trackingrates": [0, 1, 2]}
    for k, v in consts.items():
        G[k] = req(lambda p, v=v: v)

    G["atpark"] = req(lambda p: m.at_park)
    G["slewing"] = req(lambda p: m.slewing)
    G["rightascension"] = req(lambda p: m.ra_dec()[0])
    G["declination"] = req(lambda p: m.ra_dec()[1])
    G["siderealtime"] = req(lambda p: m.ra_dec()[2])
    G["altitude"] = req(lambda p: m.alt_az()[0])
    G["azimuth"] = req(lambda p: m.alt_az()[1])
    G["sideofpier"] = req(lambda p: m.pier_side())
    G["tracking"] = req(lambda p: m.tracking())
    G["trackingrate"] = req(lambda p: m.tracking_rate())
    G["sitelatitude"] = req(lambda p: m.site()[0])
    G["sitelongitude"] = req(lambda p: m.site()[1])
    G["siteelevation"] = req(lambda p: m.cfg.site_elevation)
    G["utcdate"] = req(lambda p: m.utc_date())
    G["canmoveaxis"] = req(lambda p: False)
    G["axisrates"] = req(lambda p: [])
    for k in ("aperturearea", "aperturediameter", "focallength", "guideratedeclination",
              "guideraterightascension", "destinationsideofpier", "altitudelimit"):
        G[k] = H.notimpl

    def target(key, lo, hi, label):
        def g(p):
            v = m.target_ra if key == "ra" else m.target_dec
            if v is None:
                raise AlpacaError(VALUE_NOT_SET, f"{label} has not been set")
            return v
        def s(p):
            v = H.as_float(p, "targetrightascension" if key == "ra" else "targetdeclination")
            if not lo <= v <= hi:
                raise AlpacaError(INVALID_VALUE, f"{label} must be {lo}..{hi}")
            setattr(m, "target_ra" if key == "ra" else "target_dec", v)
        return req(g), req(s)
    G["targetrightascension"], P["targetrightascension"] = target("ra", 0, 24, "target RA")
    G["targetdeclination"], P["targetdeclination"] = target("dec", -90, 90, "target Dec")

    def put_tracking(p):
        m.set_tracking(H.as_bool(p.get("tracking", "")))
    P["tracking"] = req(put_tracking)
    P["trackingrate"] = req(lambda p: m.set_tracking_rate(H.as_int(p, "trackingrate")))

    def put_site(key):
        def f(p):
            v = H.as_float(p, key)
            lat, lon = m.site()
            if key == "sitelatitude":
                if not -90 <= v <= 90:
                    raise AlpacaError(INVALID_VALUE, "latitude must be -90..90")
                m.set_site(v, lon)
            else:
                if not -180 <= v <= 180:
                    raise AlpacaError(INVALID_VALUE, "longitude must be -180..180")
                m.set_site(lat, v)
        return req(f)
    P["sitelatitude"], P["sitelongitude"] = put_site("sitelatitude"), put_site("sitelongitude")
    P["siteelevation"] = req(lambda p: setattr(m.cfg, "site_elevation", H.as_float(p, "siteelevation")))
    P["slewsettletime"] = req(lambda p: None)
    for k in ("declinationrate", "rightascensionrate", "doesrefraction", "guideratedeclination",
              "guideraterightascension", "utcdate", "altitudelimit"):
        P[k] = H.notimpl

    def wait_slew(timeout=300.0):
        t0 = time.time()
        time.sleep(0.5)
        while m.slewing and time.time() - t0 < timeout:
            time.sleep(0.5)

    def coords(p):
        return H.as_float(p, "rightascension"), H.as_float(p, "declination")

    def tgt():
        if m.target_ra is None or m.target_dec is None:
            raise AlpacaError(VALUE_NOT_SET, "target coordinates have not been set")
        return m.target_ra, m.target_dec

    P["slewtocoordinatesasync"] = req(lambda p: m.slew(*coords(p)))
    P["slewtotargetasync"] = req(lambda p: m.slew(*tgt()))
    P["slewtocoordinates"] = req(lambda p: (m.slew(*coords(p)), wait_slew())[1])
    P["slewtotarget"] = req(lambda p: (m.slew(*tgt()), wait_slew())[1])
    P["synctocoordinates"] = req(lambda p: m.sync(*coords(p)))
    P["synctotarget"] = req(lambda p: m.sync(*tgt()))
    P["abortslew"] = req(lambda p: m.abort())
    P["park"] = req(lambda p: m.park())
    P["unpark"] = req(lambda p: m.unpark())
    for k in ("findhome", "moveaxis", "pulseguide", "setpark", "slewtoaltaz", "slewtoaltazasync", "synctoaltaz"):
        P[k] = H.notimpl
    return G, P


# ------------------------------------------------------------------------------ focuser
def build_focuser(f: FocuserDevice, H):
    G, P = {}, {}
    _common(G, P, f, "ASIAIR EAF focuser", "ZWO EAF focuser attached to a ZWO ASIAIR", 3, H)

    def req(fn):
        def w(p):
            f.require()
            return fn(p)
        return w

    G["absolute"] = req(lambda p: True)
    G["ismoving"] = req(lambda p: f.is_moving())
    G["maxincrement"] = req(lambda p: f.max_step)
    G["maxstep"] = req(lambda p: f.max_step)
    G["position"] = req(lambda p: f.position())
    G["tempcompavailable"] = req(lambda p: False)
    G["tempcomp"] = req(lambda p: False)
    G["stepsize"] = H.notimpl
    G["temperature"] = req(lambda p: f.temperature())

    def put_tempcomp(p):
        if H.as_bool(p.get("tempcomp", "")):
            raise AlpacaError(NOT_IMPLEMENTED, "temperature compensation is not available")
    P["tempcomp"] = req(put_tempcomp)
    P["move"] = req(lambda p: f.move(H.as_int(p, "position")))
    P["halt"] = req(lambda p: f.halt())
    return G, P


# ------------------------------------------------------------------------------ switch
def build_switch(s: SwitchDevice, H):
    G, P = {}, {}
    _common(G, P, s, "ASIAIR power outputs", "Dew heater and flat panel outputs of a ZWO ASIAIR", 2, H)

    def idx(p) -> int:
        return H.as_int(p, "id")

    def req(fn):
        def w(p):
            s.require()
            return fn(p)
        return w

    G["maxswitch"] = req(lambda p: s.count())
    G["canwrite"] = req(lambda p: s.can_write(idx(p)))
    G["getswitch"] = req(lambda p: s.state(idx(p)))
    G["getswitchname"] = req(lambda p: s.name(idx(p)))
    G["getswitchdescription"] = req(lambda p: s.description(idx(p)))
    G["getswitchvalue"] = req(lambda p: s.value(idx(p)))
    G["minswitchvalue"] = req(lambda p: (s.state(idx(p)), 0.0)[1])
    G["maxswitchvalue"] = req(lambda p: s.max_value(idx(p)))
    G["switchstep"] = req(lambda p: (s.state(idx(p)), 1.0)[1])
    P["setswitch"] = req(lambda p: s.set(idx(p), H.as_bool(p.get("state", ""))))
    P["setswitchvalue"] = req(lambda p: s.set_value(idx(p), H.as_float(p, "value")))
    P["setswitchname"] = H.notimpl
    return G, P
