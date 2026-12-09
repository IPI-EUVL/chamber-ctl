"""Read-only Pfeiffer HPT200 pressure and diagnostic telegram decoding.

The parameter and error tables are in Pfeiffer's HPT200 operating instructions,
PG 0024 BEN/C, sections 6.5 and 6.6. Health is independent of pressure freshness:
in particular, Wrn001 reports automatic filament fallback, not a lost sample.
"""

import math
from dataclasses import dataclass


class HPTProtocolError(ValueError):
    """An HPT200 reply cannot provide the requested observation."""


class HPTFrameError(HPTProtocolError):
    """A corrupt or unrelated telegram does not establish a device fault."""


@dataclass(frozen=True)
class HPTHealth:
    code: str
    severity: str
    message: str


_HEALTH_CODES = {
    "000000": ("ok", "No gauge error"),
    "Wrn001": ("warning", "Filament 1 defective; automatic fallback to filament 2"),
    "Err001": ("error", "Gauge defective"),
    "Err002": ("error", "Gauge memory defective"),
    "Err003": ("error", "Filament 1 defective"),
    "Err004": ("error", "Filament 2 defective"),
    "Err005": ("error", "Both filaments defective"),
}


def parse_hpt_payload(response: bytes, address: int, parameter: int) -> str:
    """Validate one complete reply and retain its exact ASCII payload."""
    if not response.endswith(b"\r"):
        raise HPTFrameError("HPT200 reply is missing its terminator")
    body, checksum = response[:-4], response[-4:-1]
    if len(body) < 10 or not checksum.isdigit():
        raise HPTFrameError("Malformed HPT200 reply")
    if sum(body) % 256 != int(checksum):
        raise HPTFrameError("HPT200 checksum mismatch")
    if not body[:10].isdigit():
        raise HPTFrameError("Malformed HPT200 header")
    if body[:3] != f"{address:03d}".encode("ascii"):
        raise HPTFrameError("HPT200 address mismatch")
    if body[3:8] != f"10{parameter:03d}".encode("ascii"):
        raise HPTFrameError(f"Unexpected HPT200 action or parameter; expected {parameter:03d}")
    raw = body[10:]
    if int(body[8:10]) != len(raw):
        raise HPTFrameError("HPT200 payload length mismatch")
    if any(value < 32 or value > 126 for value in raw):
        raise HPTFrameError("Invalid HPT200 ASCII payload")
    payload = raw.decode("ascii")
    if payload in ("NO_DEF", "_RANGE", "_LOGIC"):
        raise HPTProtocolError(f"HPT200 parameter {parameter:03d} error: {payload}")
    return payload


def parse_hpt_pressure_payload(payload: str) -> float:
    """Decode P740's four-digit mantissa and offset exponent, in mbar."""
    if len(payload) != 6 or not payload.isascii() or not payload.isdigit():
        raise HPTProtocolError("Invalid HPT200 pressure payload")
    mantissa = int(payload[:4])
    if mantissa < 1000:
        raise HPTProtocolError("HPT200 pressure mantissa is outside the documented range")
    pressure = mantissa / 1000.0 * 10.0 ** (int(payload[4:]) - 20)
    if not math.isfinite(pressure) or pressure <= 0:
        raise HPTProtocolError("HPT200 pressure is not a positive finite value")
    return pressure


def parse_hpt_health(response: bytes, address: int) -> HPTHealth:
    """Decode P303 without treating a valid device warning as a transport error."""
    code = parse_hpt_payload(response, address, 303)
    if len(code) != 6 or not code.isalnum():
        raise HPTProtocolError(f"Invalid HPT200 health code: {code!r}")
    severity, message = _HEALTH_CODES.get(code, ("warning", f"Unrecognized gauge health code: {code}"))
    return HPTHealth(code, severity, message)
