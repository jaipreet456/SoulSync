"""The developer-token helper signs a valid ES256 JWT (checked with openssl) and the app can read its expiry."""

import base64
import importlib.util
import json
import os
import shutil
import subprocess

import pytest

from soulsync import applemusic as am

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
spec = importlib.util.spec_from_file_location("apple_music_token", os.path.join(ROOT, "scripts", "apple-music-token.py"))
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")


def unb64(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def raw_to_der(raw):
    def integer(value):
        value = value.lstrip(b"\0") or b"\0"
        if value[0] & 0x80:
            value = b"\0" + value
        return b"\x02" + bytes([len(value)]) + value
    body = integer(raw[:32]) + integer(raw[32:])
    return b"\x30" + bytes([len(body)]) + body


def test_token_is_a_verifiable_es256_jwt(tmp_path):
    key, public = tmp_path / "AuthKey_TESTKEY123.p8", tmp_path / "public.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-out", str(key)], check=True, capture_output=True)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(public)], check=True,
                   capture_output=True)
    token = helper.make_token("TEAMID1234", "TESTKEY123", str(key), 180, now=1_800_000_000)
    header, payload, signature = token.split(".")
    assert json.loads(unb64(header)) == {"alg": "ES256", "kid": "TESTKEY123", "typ": "JWT"}
    assert json.loads(unb64(payload)) == {"iss": "TEAMID1234", "iat": 1_800_000_000,
                                          "exp": 1_800_000_000 + 180 * 86400}
    raw = unb64(signature)
    assert len(raw) == 64
    (tmp_path / "sig.der").write_bytes(raw_to_der(raw))
    check = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(public), "-signature",
                            str(tmp_path / "sig.der")], input=f"{header}.{payload}".encode(), capture_output=True)
    assert check.returncode == 0 and b"Verified OK" in check.stdout

    info = am.token_info(token)
    assert info == {"valid_format": True, "expires": 1_800_000_000 + 180 * 86400}


def test_token_info_rejects_other_text():
    assert am.token_info("not a token")["valid_format"] is False
    assert am.token_info("a.b.c")["valid_format"] is False
    assert am.token_info("")["valid_format"] is False
