#!/usr/bin/env python3
"""Create an Apple Music developer token from your MusicKit private key and store it for SoulSync.

    scripts/apple-music-token.py --team-id TEAMID --key-id KEYID --key ~/AuthKey_KEYID.p8 [--days 180]

The token (an ES256-signed JWT) goes straight into your keyring, where the
SoulSync app reads it; it is not printed unless you pass --print.  Your .p8
private key is only read, by `openssl`, to sign the token: it is never
copied, stored or sent anywhere.  Apple accepts tokens valid for at most
about six months, so run this again when Settings says the token expires.

See docs/APPLE_MUSIC.md for how to get the Team ID, Key ID and .p8 file.
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import time

MAX_DAYS = 180


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def der_to_raw(signature, size=32):
    """OpenSSL's DER ECDSA signature (SEQUENCE of r, s) → the raw r‖s form JWT needs."""
    if signature[0] != 0x30:
        raise ValueError("not a DER signature")
    position = 2 if signature[1] < 0x80 else 2 + (signature[1] & 0x7F)
    numbers = []
    for _ in range(2):
        if signature[position] != 0x02:
            raise ValueError("not a DER integer")
        length = signature[position + 1]
        value = signature[position + 2:position + 2 + length]
        numbers.append(value.lstrip(b"\0").rjust(size, b"\0"))
        position += 2 + length
    if any(len(number) != size for number in numbers):
        raise ValueError("unexpected signature size")
    return numbers[0] + numbers[1]


def make_token(team_id, key_id, key_path, days, now=None):
    now = int(now or time.time())
    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    payload = {"iss": team_id, "iat": now, "exp": now + int(days * 86400)}
    signing_input = (b64url(json.dumps(header, separators=(",", ":")).encode()) + "."
                     + b64url(json.dumps(payload, separators=(",", ":")).encode()))
    result = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key_path], input=signing_input.encode(),
                            capture_output=True, check=False)
    if result.returncode != 0:
        raise SystemExit("openssl could not sign with that key: " + result.stderr.decode(errors="replace").strip())
    return signing_input + "." + b64url(der_to_raw(result.stdout))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--team-id", required=True, help="your Apple Developer Team ID (10 characters)")
    parser.add_argument("--key-id", required=True, help="the Key ID of your MusicKit key (10 characters)")
    parser.add_argument("--key", required=True, help="path to the AuthKey_<KEYID>.p8 file Apple gave you")
    parser.add_argument("--days", type=int, default=MAX_DAYS, help=f"validity in days (1-{MAX_DAYS})")
    parser.add_argument("--print", action="store_true", help="print the token instead of storing it")
    args = parser.parse_args()
    if not 1 <= args.days <= MAX_DAYS:
        raise SystemExit(f"--days must be between 1 and {MAX_DAYS}")
    if not os.path.isfile(args.key):
        raise SystemExit(f"Key file not found: {args.key}")
    token = make_token(args.team_id.strip(), args.key_id.strip(), args.key, args.days)
    if args.print:
        print(token)
        return
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "client"))
    from soulsync import secretstore  # noqa: E402
    secretstore.store("apple-developer-token", token, "SoulSync Apple Music developer token")
    expires = time.strftime("%Y-%m-%d", time.localtime(time.time() + args.days * 86400))
    print(f"Apple Music developer token stored in your keyring (valid until {expires}). "
          "Restart SoulSync or reopen Settings to see it.")


if __name__ == "__main__":
    main()
