"""ASCOM ITelescopeV3 on top of the ASIAIR mount channel (TCP 4400, no key).

Protocol notes (cpius/air-control docs, NOT yet verified on this Air - no mount was attached):
* RA in hours, Dec/Alt/Az in degrees, coordinates are JNow (apparent of date) = ASCOM "topocentric".
* scope_goto returns on acceptance; completion arrives as Event ScopeGoto (state complete|fail),
  park as Event ScopeHome. move_status in scope_get_info is NOT reliable mid-slew -> events drive Slewing.
* Attaching the mount (set_connected mount=true) zeroes the site location asynchronously: we restore it
  and keep re-checking for a while.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
import threading
import time
from typing import Optional

from .asiair import AirError
from .config import Config
from .device import AlpacaError, INVALID_OPERATION, INVALID_VALUE, NOT_CONNECTED, NOT_IMPLEMENTED, UNSPECIFIED
from .hub import AirHub

log = logging.getLogger("mount")

SLEW_TIMEOUT = 300.0
TRACK_MODES = {0: "Sidereal", 1: "Lunar", 2: "Solar"}       # ASCOM DriveRates -> ASIAIR track mode names


class MountDevice:
    def __init__(self, cfg: Config, hub: AirHub):
        self.cfg, self.hub = cfg, hub
        self.connected = False
        self.slewing = False
        self.at_park = False
        self.target_ra: Optional[float] = None
        self.target_dec: Optional[float] = None
        self.last_error = ""
        self._lock = threading.RLock()
        self._cache: tuple = (0.0, None)

    # ------------------------------------------------------------ plumbing
    def _rpc(self):
        try:
            return self.hub.mount_rpc()
        except AirError as e:
            self.connected = False
            raise AlpacaError(NOT_CONNECTED, f"cannot reach the mount channel: {e}")

    def _call(self, method: str, params=None, timeout: float = 15.0):
        if not self.connected:
            raise AlpacaError(NOT_CONNECTED, "telescope is not connected")
        try:
            return self._rpc().call(method, params if params is not None else [], timeout=timeout)
        except AirError as e:
            if e.code == 315:                                  # "mount is not connected"
                self.connected = False
                raise AlpacaError(NOT_CONNECTED, "the ASIAIR reports the mount is not attached")
            raise AlpacaError(UNSPECIFIED, f"{method}: {e}")

    def attached(self) -> bool:
        r = self._rpc().call("get_connected", [], timeout=10)
        return isinstance(r, dict) and "mount" in r

    # ------------------------------------------------------------ connect
    def _site(self) -> Optional[tuple]:
        """(lat, lon) to restore after attaching: config, else the Air's own device state."""
        if self.cfg.site_latitude is not None and self.cfg.site_longitude is not None:
            return float(self.cfg.site_latitude), float(self.cfg.site_longitude)
        try:
            ds = self.hub.rpc().call("get_device_state", [], timeout=10) or {}
            lon, lat = ds.get("location_lon_lat", [0, 0])[:2]      # note: lon first
            if abs(lat) > 0.01 or abs(lon) > 0.01:
                return float(lat), float(lon)
        except AirError as e:
            log.warning("could not read the site from the Air: %s", e)
        return None

    def connect(self) -> None:
        with self._lock:
            if self.connected:
                return
            if not self.cfg.asiair_host:
                raise AlpacaError(INVALID_OPERATION, "ASIAIR host is not configured")
            try:
                rpc = self._rpc()
                if not self.attached():
                    site = self._site()                        # read BEFORE attaching: the attach wipes it
                    log.info("mount not attached - attaching (site to restore: %s)", site)
                    rpc.call("set_connected", [{"mount": True}], timeout=20)
                    t0 = time.time()
                    while time.time() - t0 < 25 and not self.attached():
                        time.sleep(0.5)
                    if not self.attached():
                        raise AlpacaError(NOT_CONNECTED, "the mount did not attach - is it powered and cabled to the Air?")
                    if site:
                        threading.Thread(target=self._hold_site, args=(site,), daemon=True, name="site-hold").start()
                    else:
                        log.warning("no site location known: Alt/Az and horizon checks will be wrong until it is set")
            except AirError as e:
                raise AlpacaError(NOT_CONNECTED, f"cannot attach the mount: {e}")
            self.connected = True
            self.slewing = False

    def disconnect(self) -> None:
        """Release the bridge's claim only. The mount stays attached to the Air (the app may use it)."""
        self.connected = False

    def _hold_site(self, site: tuple, hold_s: float = 8.0, deadline_s: float = 45.0) -> None:
        """Write the site and keep it there: the Air zeroes it asynchronously after the attach."""
        end, good_since = time.time() + deadline_s, None
        while time.time() < end:
            time.sleep(2.0)
            try:
                lat, lon = self._rpc().call("scope_get_location", [], timeout=10)[:2]
                if abs(lat - site[0]) < 1e-3 and abs(lon - site[1]) < 1e-3:
                    good_since = good_since or time.time()
                    if time.time() - good_since >= hold_s:
                        log.info("site location %.4f, %.4f is stable", *site)
                        return
                else:
                    good_since = None
                    log.info("site read back as [%s, %s]: rewriting", lat, lon)
                    self._rpc().call("scope_set_location", [site[0], site[1]], timeout=10)
            except AirError:
                good_since = None
        log.error("site location would not stay set")

    # ------------------------------------------------------------ reads
    def info(self) -> dict:
        r = self._call("scope_get_info")
        return r if isinstance(r, dict) else {}

    def ra_dec(self) -> tuple:
        """(ra_hours, dec_deg, sidereal_hours), cached for 0.4 s because clients poll hard."""
        t, v = self._cache
        if v is not None and time.time() - t < 0.4:
            return v
        r = self._call("scope_get_ra_dec")
        v = (float(r[0]), float(r[1]), float(r[2]) if len(r) > 2 else self.local_sidereal())
        self._cache = (time.time(), v)
        return v

    def alt_az(self) -> tuple:
        """(alt, az) in degrees. Asks the Air; some drivers (iOptron) do not support it -> compute from RA/Dec."""
        try:
            r = self._call("scope_get_horiz_coord")
            return float(r[0]), float(r[1])
        except AlpacaError as e:
            if e.number != UNSPECIFIED:
                raise
        ra, dec, lst = self.ra_dec()
        return self.radec_to_altaz(ra, dec, lst)

    def radec_to_altaz(self, ra_h: float, dec_d: float, lst_h: float) -> tuple:
        lat = math.radians(self._lat())
        ha = math.radians((lst_h - ra_h) * 15.0)
        dec = math.radians(dec_d)
        alt = math.asin(math.sin(dec) * math.sin(lat) + math.cos(dec) * math.cos(lat) * math.cos(ha))
        az = math.atan2(-math.cos(dec) * math.sin(ha), math.sin(dec) * math.cos(lat) - math.cos(dec) * math.sin(lat) * math.cos(ha))
        return math.degrees(alt), math.degrees(az) % 360.0

    def _lat(self) -> float:
        """Site latitude, cached for a minute (it only changes when someone sets it)."""
        t, v = getattr(self, "_lat_cache", (0.0, None))
        if v is None or time.time() - t > 60:
            v = self.site()[0]
            self._lat_cache = (time.time(), v)
        return v

    def tracking(self) -> bool:
        return bool(self._call("scope_get_track_state"))

    def site(self) -> tuple:
        """(lat, lon) as the mount holds it."""
        r = self._call("scope_get_location")
        return float(r[0]), float(r[1])

    def pier_side(self) -> int:
        """ASCOM: 0 east, 1 west, -1 unknown. Mapping of the Air's 'pier_side' is unverified."""
        return {"east": 0, "west": 1}.get(str(self.info().get("pier_side", "")).lower(), -1)

    def local_sidereal(self) -> float:
        try:
            return self.ra_dec()[2]
        except AlpacaError:
            return 0.0

    def tracking_rate(self) -> int:
        r = self._call("scope_get_track_mode")
        idx = r.get("index", 0) if isinstance(r, dict) else 0
        names = r.get("list", list(TRACK_MODES.values())) if isinstance(r, dict) else list(TRACK_MODES.values())
        name = names[idx] if 0 <= idx < len(names) else "Sidereal"
        return {v: k for k, v in TRACK_MODES.items()}.get(name, 0)

    # ------------------------------------------------------------ writes (move hardware)
    def set_tracking(self, on: bool) -> None:
        self._call("scope_set_track_state", [bool(on)])

    def set_tracking_rate(self, rate: int) -> None:
        if rate not in TRACK_MODES:
            raise AlpacaError(INVALID_VALUE, "tracking rate must be 0 (sidereal), 1 (lunar) or 2 (solar)")
        self._call("scope_set_track_mode", [TRACK_MODES[rate]])

    def set_site(self, lat: float, lon: float) -> None:
        self._call("scope_set_location", [float(lat), float(lon)])

    def target_altitude(self, ra_h: float, dec_d: float) -> Optional[float]:
        """Altitude of a JNow target right now (deg), from the mount's own site and sidereal time."""
        try:
            return self.radec_to_altaz(ra_h, dec_d, self.ra_dec()[2])[0]
        except AlpacaError:
            return None

    def _check_target(self, ra_h: float, dec_d: float) -> None:
        if not 0 <= ra_h < 24 or not -90 <= dec_d <= 90:
            raise AlpacaError(INVALID_VALUE, "coordinates out of range (RA 0..24 h, Dec -90..90)")

    def slew(self, ra_h: float, dec_d: float) -> None:
        self._check_target(ra_h, dec_d)
        if self.at_park:
            raise AlpacaError(INVALID_OPERATION, "the telescope is parked")
        if self.slewing:
            raise AlpacaError(INVALID_OPERATION, "a slew is already in progress")
        alt = self.target_altitude(ra_h, dec_d)
        if alt is not None and alt < self.cfg.min_altitude:
            raise AlpacaError(INVALID_VALUE, f"target altitude {alt:.1f} deg is below the minimum {self.cfg.min_altitude} deg")
        self._start_motion("scope_goto", [float(ra_h), float(dec_d)], "ScopeGoto")

    def park(self) -> None:
        """ASIAIR 'park' = go home (pole position)."""
        if self.slewing:
            raise AlpacaError(INVALID_OPERATION, "a slew is already in progress")
        self._start_motion("scope_park", [], "ScopeHome", parking=True)

    def _start_motion(self, method: str, params: list, event: str, parking: bool = False) -> None:
        rpc = self._rpc()
        seq = rpc.event_seq()                                   # ignore stale completion events
        self._call(method, params)
        self.at_park = False
        self.slewing = True
        self._cache = (0.0, None)
        threading.Thread(target=self._watch, args=(rpc, seq, event, parking), daemon=True, name="slew-watch").start()

    def _watch(self, rpc, seq: int, event: str, parking: bool) -> None:
        ev = rpc.wait_event(lambda m: m.get("Event") == event and m.get("state") in ("complete", "fail"),
                            timeout=SLEW_TIMEOUT, after_seq=seq)
        with self._lock:
            if ev is None:
                log.warning("%s: no completion event after %.0fs", event, SLEW_TIMEOUT)
            elif ev.get("state") == "fail":
                self.last_error = f"{event} failed: {ev.get('error', '?')} (code {ev.get('code')})"
                log.error(self.last_error)
            elif parking:
                self.at_park = True
            self.slewing = False
            self._cache = (0.0, None)

    def abort(self) -> None:
        self._call("scope_abort_slew")
        self.slewing = False

    def sync(self, ra_h: float, dec_d: float) -> None:
        self._check_target(ra_h, dec_d)
        if self.at_park:
            raise AlpacaError(INVALID_OPERATION, "the telescope is parked")
        self._call("scope_sync", [float(ra_h), float(dec_d)])
        self._cache = (0.0, None)

    def unpark(self) -> None:
        self.at_park = False

    def utc_date(self) -> str:
        return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z"
