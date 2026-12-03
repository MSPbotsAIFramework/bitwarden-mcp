import base64
import hashlib

import pytest

from bitwarden_mcp import send_crypto as sc
from tests.conftest import b64url_seed, make_account


def _tool_run(bw_env, secret="Welcome#2026"):
    import asyncio

    from tests.conftest import send_client

    return asyncio.run(send_client().create_text_send(secret, "Credentials", 24, 1, True))


def test_link_seed_decrypts_text_and_user_key_decrypts_seed(bw):
    from tests.conftest import last_body

    result = _tool_run(bw, "Welcome#2026")
    body = last_body(bw.sends)
    seed = b64url_seed(result["link"])
    send_key = sc.make_send_key(seed)
    assert len(seed) == 16
    assert sc.decrypt_enc_string(body["text"]["text"], send_key) == b"Welcome#2026"
    assert sc.decrypt_enc_string(body["key"], bw.user_key) == seed


@pytest.mark.parametrize("kdf,iterations", [(0, 1000), (1, 2)])
def test_unlock_user_key_pbkdf2_and_argon2id(kdf, iterations):
    user_key, protected = make_account("pw-1", "A@B.com", kdf, iterations)
    master = sc.derive_master_key(
        "pw-1", "a@b.com", kdf, iterations, 16 if kdf else None, 2 if kdf else None
    )
    assert sc.unlock_user_key(protected, master) == user_key
    assert len(sc.stretch(master)) == 64
    wrong = sc.derive_master_key(
        "nope", "a@b.com", kdf, iterations, 16 if kdf else None, 2 if kdf else None
    )
    with pytest.raises(sc.UnlockError):
        sc.unlock_user_key(protected, wrong)


def test_known_vectors():
    # PBKDF2 vector (RFC-style, independently computed with hashlib) and HKDF expand sanity.
    assert (
        sc.derive_master_key("password", "ONE@x.com", 0, 1).hex()
        == hashlib.pbkdf2_hmac("sha256", b"password", b"one@x.com", 1, 32).hex()
    )
    iv = bytes(range(16))
    key = bytes(range(64))
    enc = sc.encrypt_enc_string(b"hello", key, iv)
    assert enc.startswith("2." + base64.b64encode(iv).decode() + "|")
    assert sc.decrypt_enc_string(enc, key) == b"hello"


@pytest.mark.parametrize(
    "api_url,base,sep",
    [
        (None, "https://send.bitwarden.com/#", ""),
        ("https://api.bitwarden.com", "https://send.bitwarden.com/#", ""),
        ("https://api.bitwarden.eu", "https://vault.bitwarden.eu/#/send", "/"),
        ("https://vault.example.com/api", "https://vault.example.com/#/send", "/"),
    ],
)
def test_send_link_base_per_region(api_url, base, sep):
    seed = bytes(range(16))
    frag = base64.urlsafe_b64encode(seed).decode().rstrip("=")
    assert sc.send_link(api_url, "abc123", seed) == f"{base}{sep}abc123/{frag}"


def test_argon2id_matches_official_bitwarden_sdk_vector():
    # bitwarden/sdk-internal crates/bitwarden-crypto/src/keys/kdf.rs test_master_key_derive_argon2
    key = sc.derive_master_key("67t9b5g67$%Dh89n", "test_key", 1, 4, 32, 2)
    assert list(key) == [
        207, 240, 225, 177, 162, 19, 163, 76, 98, 106, 179, 175, 224, 9, 17, 240,
        20, 147, 237, 47, 246, 150, 141, 184, 62, 225, 131, 242, 51, 53, 225, 242,
    ]  # fmt: skip


def test_legacy_type0_user_key_is_decrypted_with_the_master_key():
    from cryptography.hazmat.primitives import padding as pad
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    master = sc.derive_master_key("pw", "a@b.com", 0, 1000)
    user_key, iv = bytes(range(64)), bytes(16)
    padder = pad.PKCS7(128).padder()
    data = padder.update(user_key) + padder.finalize()
    enc = Cipher(algorithms.AES(master), modes.CBC(iv)).encryptor()
    ct = enc.update(data) + enc.finalize()
    legacy = f"0.{base64.b64encode(iv).decode()}|{base64.b64encode(ct).decode()}"
    assert sc.unlock_user_key(legacy, master) == user_key


def test_unlock_errors_name_the_failing_step():
    master = sc.derive_master_key("pw", "a@b.com", 0, 1000)
    wrong = sc.derive_master_key("nope", "a@b.com", 0, 1000)
    good = sc.encrypt_enc_string(bytes(64), sc.stretch(master))
    with pytest.raises(sc.UnlockError) as e:
        sc.unlock_user_key(good, wrong)
    assert e.value.reason == "mac_mismatch"
    longer = sc.encrypt_enc_string(bytes(90), sc.stretch(master))
    with pytest.raises(sc.UnlockError) as e:
        sc.unlock_user_key(longer, master)
    assert e.value.reason == "unsupported_key_length:90"
    with pytest.raises(sc.UnlockError) as e:
        sc.unlock_user_key("7.abcd", master)
    assert e.value.reason == "unsupported_key_type:7"
