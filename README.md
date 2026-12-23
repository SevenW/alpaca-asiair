# asiair-alpaca

ASCOM Alpaca server that exposes the camera attached to a ZWO ASIAIR (e.g. ASI183MC) by speaking the
ASIAIR's own protocol (TCP 4700 JSON-RPC, TCP 4800 image download). Runs on a PC or a Raspberry Pi.

**Status: tested on a real ASIAIR + ASI183MC Pro (2026-12-23)** - see "Verified on hardware". Still to
verify: N.I.N.A. / ASCOM Conformance Checker, light-frame freshness under sky (tests ran with the lens covered).

## Verified on hardware

* RSA handshake with `--key` works; `asiair.local` resolves; no native Alpaca is offered by this Air.
* Camera is the **ASI183MC Pro (cooled)**: 5496x3672, 2.4 um, Gain 0-270, Offset 0-80, cooler controls
  `CoolerOn` / `TargetTemp` (C) / `CoolPowerPerc`; `Temperature` is in 0.1 C. The Air reports the Bayer
  pattern as `RG` (normalised to RGGB) and `unity_gain` 0 (default 111 kept).
* 4800 `get_current_img` returns a ZIP with raw uint16 (w*h*2 bytes), full resolution on the `preview` page.
* CLI and Alpaca exposures of 0.01 s, 1 s, 2 s, 5 s and 20 s (beyond the idle timeout) work; abort mid-exposure
  followed by a new exposure works (no wedge); bin 2 and subframe work. Overhead per frame is about 9-10 s
  (mostly the ~40 MB download over Wi-Fi).
* Alpaca cooler properties (CoolerOn, CoolerPower, SetCCDTemperature, CCDTemperature) are read from the device.

## Install

    python -m venv .venv && .venv/Scripts/activate      # Linux/Pi: source .venv/bin/activate
    pip install -r requirements.txt

## 1. Talk to the ASIAIR directly (no Alpaca)

    python cli.py --host 192.168.1.50 info                       # camera properties + controls
    python cli.py --host 192.168.1.50 capture --exp 5 --gain 111 --offset 10 --out light.fits
    python cli.py --host 192.168.1.50 stop                       # stop_exposure
    python cli.py --host 192.168.1.50 call get_camera_state      # raw RPC
    python cli.py discover                                       # UDP Alpaca discovery

If your firmware is 7.18+ the Air ignores requests until an RSA handshake is done: add
`--key embedded_key.pem` (see `rig/extract_key.py` in github.com/cpius/air-control; the key is not
included here). Calls that time out print a hint about this.

`-v` turns on debug logging. If a frame payload is not raw uint16, it is saved to
`unexpected_payload.bin` and the error says what was received.

## 2. Alpaca server

    python -m asiair_alpaca --host 192.168.1.50          # http://<this machine>:11111

* Setup UI: `http://<this machine>:11111/setup/v1/camera/0/setup` - ASIAIR host/ports/key, capture page,
  default gain/offset, connect/disconnect, camera properties, test exposure with preview, FITS download,
  live log. Settings persist in `config.json`.
* Alpaca REST: `/api/v1/camera/0/...` (ICameraV3), `/management/...`, UDP discovery on 32227.
* Images are served as **ImageBytes** (binary, UInt16) when the client sends `Accept: application/imagebytes`
  (N.I.N.A. does); JSON `imagearray` is a slow fallback.
* Subframe and binning: the ASIAIR returns the full (binned) frame, the subframe is cropped here.

## Other devices: telescope, focuser, power switch

Three more Alpaca devices share the camera's connection to the Air. They move or switch real hardware, so
each is **off by default**: tick it under "Other devices" on the setup page and Save (or set `enable_telescope`,
`enable_focuser`, `enable_switch` in `config.json`).

| Device | Alpaca | Talks to | Notes |
|---|---|---|---|
| Telescope | ITelescopeV3 | port 4400 (no key) | goto/sync/park/abort/tracking, JNow coordinates. Not supported: pulse guiding, MoveAxis, AltAz slews. |
| Focuser | IFocuserV3 | port 4700 | EAF, absolute moves, halt, temperature, optional position limits. No backlash compensation. |
| Switch | ISwitchV2 | port 4700 | 3 dew heaters + flat panel (what the Air reports). 0-100 % PWM. |

Safety built in:
* **Slews below `min_altitude`** (default 5 deg, from the mount's own site and sidereal time) are refused.
* **Attaching the mount wipes the Air's site location**; the bridge restores it (config, else the value the Air
  held before attaching) and keeps checking for ~45 s. Disconnecting in Alpaca does NOT detach the mount or close
  the focuser on the Air.
* **Power outputs are read-only** unless "Allow power output changes" is ticked AND the output's write key is known.
  The Air silently ignores unknown keys, so every write is verified by reading the outputs back and fails loudly
  if nothing changed. `python cli.py --host <ip> --key <pem> power-probe --yes` finds the keys (it briefly
  switches each output ON - unplug anything that must not be powered first).
* `ASIAIR park` means "go home" (pole position). Unpark only clears the flag; there is no unpark on the Air.

Guide camera as a second Alpaca camera: **not implemented.** The Air lists only the main camera here, the Air's
guide stream is a 640x360 8-bit preview (TCP 4500), and guiding itself runs inside the Air. Revisit if you add a
second camera and want to guide with PHD2 outside the Air.

### Test without hardware

    python tools/fake_asiair.py                                   # simulator: camera, mount, EAF, outputs
    python -m asiair_alpaca --config tools/sim_config.json        # bridge with all devices enabled
    python tools/smoke_test.py                                    # 53 checks over REST (moves the SIMULATED rig)

### Verified on the real Air (2026-12-24)
* **Mount** (iOptron CEM26/GEM28/HEM27, configured in the Air as Ethernet/TCP 192.168.0.75:8899): attach via
  `set_connected {"mount":true}` (site location restored automatically; re-connecting an already attached mount
  does not touch it), RA/Dec/sidereal time, computed Alt/Az (this driver has no `scope_get_horiz_coord`),
  tracking on/off, goto (pole -> Dec +45 in ~21 s, lands within 0.0001 h), `Slewing` driven by the `ScopeGoto`
  event, abort (stops within ~1.5 s), sync (rejected by the Air at exactly Dec 90), park = go home (~22 s, `ScopeHome`
  event), refusing slews while parked and below `min_altitude`.
  Quirks: right after a goto the first position read shows the target for an instant; this driver reports no pier side
  (SideOfPier = -1) and no Alt/Az; `scope_get_info` has only RA/Dec/sidereal_time.
* **Focuser** (EAF, firmware 3.2.2): open via `open_focuser [0]`, position, `max_step` 59999 (read after opening;
  `get_focuser_info` says `{"state":"close"}` until the open completes), temperature, absolute moves land exactly,
  configurable `focuser_min` / `focuser_max` limits refuse out-of-range moves without moving. Halt mid-move was not
  observed (500-step moves finish in under a second).
* **Switch**: reads only (3 dew heaters + flat panel, PWM). **Writes are NOT working yet.**

### Power output writes: open problem (not needed for now)
`pi_output_set2` accepts a bare object whose values are all objects (otherwise "expected object param") and silently
ignores unknown keys, but ~185 key/field combinations (`flat_panel`, `dew_heater*`, `dc4`, index keys, many inner
field names; also the older `pi_output_set`, with `pi_output_get` returning four PWM floats) never changed any output.
The bridge therefore keeps the Switch read-only by default and verifies every write by read-back. To solve it,
capture the real app's request (see `rig/pcap_rpc.py` in air-control) or reuse the request format from another
ASIAIR client, then put the keys in `switch_keys`.

### NOT yet verified on hardware
* Mount: pier side, ASCOM `SideOfPier` semantics, long-slew keepalive behaviour (tested slews <= 25 s), slews that
  cross the meridian.
* Alpaca clients other than the REST smoke test (N.I.N.A., SkySafari) driving the new devices.

## Layout

    asiair_alpaca/asiair.py    protocol client: AirRPC (4700), fetch_current_image (4800), AsiairCamera
    asiair_alpaca/device.py    Alpaca camera state machine
    asiair_alpaca/server.py    Flask routes, setup UI, discovery
    asiair_alpaca/hub.py       shared 4700 / 4400 connections
    asiair_alpaca/mount.py     telescope controller (4400)
    asiair_alpaca/focuser.py   EAF focuser controller
    asiair_alpaca/power.py     power outputs (switch) controller
    asiair_alpaca/alpaca_extra.py  Alpaca member tables for telescope / focuser / switch
    asiair_alpaca/fits.py      FITS writer
    cli.py                     command-line tool
    tools/fake_asiair.py       simulator for ports 4700/4400/4800 (no hardware)
    tools/smoke_test.py        REST smoke test of all devices (use with the simulator only)

## Things to verify on hardware

1. **Native Alpaca**: air-control reports ASIAIR units serving Alpaca on TCP 32323. Run
   `python cli.py discover` first; if your Air already answers, you may not need this bridge.
2. **Handshake**: does your firmware need `--key`?
3. **Capture path**: uses the `preview` page (full frame, transient, nothing saved on the Air). That page
   runs plate-solve/annotate after each frame and air-control notes it can drop exposures; try
   `page = focus` (centre crop 1472x830) or `discard_frames = 1` if frames repeat or stall.
4. **Payload format** of `get_current_img` (assumed: ZIP containing raw uint16, w*h*2 bytes).
5. **Parameter shapes** I could not confirm from the repos: `get_control_value ["Gain", true]` (second
   argument), `get_camera_info` field names, `Offset` control name/range, `Temperature` units (assumed 0.1 C;
   air-control says the value can be garbage on some firmware).
6. **Frozen stream**: the preview stream free-runs, so a frame could pre-date the settings change. The bridge
   waits for a frame whose content differs from the previous one; raise `discard_frames` if needed.
7. **Light=False (dark)**: there is no shutter; the bridge just exposes (cover the scope).

Not implemented: pulse guiding (camera, mount), readout modes, saving to the Air's storage /
fetching its FITS over SMB (that would give real ASIAIR headers; possible follow-up).
