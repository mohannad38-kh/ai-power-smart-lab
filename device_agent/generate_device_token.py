"""Generate a device-scoped Bearer token from the Render master secret."""

import argparse
import getpass
import os
import sys

from token_utils import DEVICE_ID_PATTERN, derive_device_token


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device-id", required=True)
    args = parser.parse_args()
    if not DEVICE_ID_PATTERN.fullmatch(args.device_id):
        parser.error("device id must be 1-80 safe ASCII characters.")

    master_token = os.getenv("DEVICE_AGENT_TOKEN", "").strip()
    if not master_token:
        master_token = getpass.getpass("Render DEVICE_AGENT_TOKEN (hidden input): ").strip()
    if len(master_token) < 32:
        print("DEVICE_AGENT_TOKEN must contain at least 32 characters.", file=sys.stderr)
        return 1
    try:
        print(derive_device_token(master_token, args.device_id))
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
