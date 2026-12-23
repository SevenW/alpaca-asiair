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

## Layout

    asiair_alpaca/asiair.py    protocol client: AirRPC (4700), fetch_current_image (4800), AsiairCamera
    asiair_alpaca/device.py    Alpaca camera state machine
    asiair_alpaca/server.py    Flask routes, setup UI, discovery
    asiair_alpaca/fits.py      FITS writer
    cli.py                     command-line tool
    tools/fake_asiair.py       simulator for ports 4700/4800 (no hardware)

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

Not implemented: pulse guiding, readout modes, saving to the Air's storage /
fetching its FITS over SMB (that would give real ASIAIR headers; possible follow-up).
