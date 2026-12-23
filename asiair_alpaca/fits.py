"""Minimal FITS writer for 16-bit unsigned frames (BITPIX=16, BZERO=32768)."""
from __future__ import annotations

import io
from typing import Iterable, Tuple, Union

import numpy as np

Card = Tuple[str, Union[str, int, float, bool], str]


def _card(key: str, value, comment: str = "") -> str:
    if isinstance(value, bool):
        v = "T" if value else "F"
        s = f"{key:<8}= {v:>20}"
    elif isinstance(value, (int, float)):
        s = f"{key:<8}= {value:>20}"
    else:
        txt = str(value).replace("'", "''")
        s = f"{key:<8}= '{txt:<8}'"
    if comment:
        s += f" / {comment}"
    return s[:80].ljust(80)


def fits_bytes(data: np.ndarray, cards: Iterable[Card] = ()) -> bytes:
    """Serialise a 2-D uint16 array to a FITS file (top-down row order, flagged ROWORDER)."""
    if data.ndim != 2:
        raise ValueError("expected a 2-D array")
    h, w = data.shape
    head = [
        _card("SIMPLE", True, "conforms to FITS standard"),
        _card("BITPIX", 16),
        _card("NAXIS", 2),
        _card("NAXIS1", w),
        _card("NAXIS2", h),
        _card("BZERO", 32768, "unsigned 16-bit offset"),
        _card("BSCALE", 1),
    ]
    head += [_card(k, v, c) for k, v, c in cards]
    head.append("END".ljust(80))
    header = "".join(head).encode("ascii")
    header += b" " * ((-len(header)) % 2880)
    body = (data.astype(np.int32) - 32768).astype(">i2").tobytes()
    body += b"\0" * ((-len(body)) % 2880)
    return header + body


def write_fits(path: str, data: np.ndarray, cards: Iterable[Card] = ()) -> None:
    with open(path, "wb") as f:
        f.write(fits_bytes(data, cards))


def frame_cards(frame, camera_name: str = "", bayer: str = "RGGB", pixel_um: float = 2.4,
                date_obs: str = "", image_type: str = "Light") -> list:
    """Standard header cards for an AsiairCamera Frame."""
    cards: list = [
        ("EXPTIME", float(frame.exposure_s), "exposure time [s]"),
        ("GAIN", int(frame.gain), ""),
        ("OFFSET", int(frame.offset), ""),
        ("XBINNING", int(frame.binning), ""),
        ("YBINNING", int(frame.binning), ""),
        ("XPIXSZ", float(pixel_um * frame.binning), "pixel size [um]"),
        ("YPIXSZ", float(pixel_um * frame.binning), "pixel size [um]"),
        ("IMAGETYP", image_type, ""),
        ("ROWORDER", "TOP-DOWN", "first row is the top of the image"),
        ("INSTRUME", camera_name or "ZWO ASI", ""),
        ("SWCREATE", "asiair-alpaca", ""),
    ]
    if bayer:
        cards.append(("BAYERPAT", bayer, ""))
    if date_obs:
        cards.append(("DATE-OBS", date_obs, "UTC start of exposure"))
    if frame.temperature is not None:
        cards.append(("CCD-TEMP", float(frame.temperature), "sensor temperature [C], indicative"))
    return cards
