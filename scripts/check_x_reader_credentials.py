"""Environment shape only: no files, reader imports, network or database access."""

import json
import os
import re


def credential_flags(environ):
    """Return only two booleans per field, never credential values or derivatives."""
    result = {}
    for name in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0"):
        value = environ.get(name, "")
        present = isinstance(value, str) and bool(value)
        result[name] = {"present": present,
                        "valid_format": present and bool(re.fullmatch(r"[A-Za-z0-9_-]{8,512}", value))}
    return result


def main(environ=None):
    result = credential_flags(os.environ if environ is None else environ)
    print(json.dumps(result, sort_keys=True))
    return 0 if all(field["valid_format"] for field in result.values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
