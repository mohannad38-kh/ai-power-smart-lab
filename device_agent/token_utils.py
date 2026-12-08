"""Helpers for deriving per-device HTTPS API credentials."""

import hashlib
import hmac
import re

DEVICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")


def derive_device_token(master_token: str, device_id: str) -> str:
    if len(master_token) < 32:
        raise ValueError("The device token master secret must contain at least 32 characters.")
    if not DEVICE_ID_PATTERN.fullmatch(device_id):
        raise ValueError("Device id must be 1-80 safe ASCII characters.")
    return hmac.new(
        master_token.encode("utf-8"),
        device_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
