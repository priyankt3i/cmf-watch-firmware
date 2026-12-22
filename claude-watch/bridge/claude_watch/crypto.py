"""The primitives of PROTOCOL.md: HChaCha20 and ChaCha20-Poly1305 with the protocol's nonces."""

from __future__ import annotations

import struct

from Crypto.Cipher import ChaCha20_Poly1305

TAG = 16
W, H = 0x57, 0x48  # nonce direction bytes: 'W' watch->Mac, 'H' Mac->watch
_M = 0xFFFFFFFF


def _rotl(v: int, c: int) -> int:
    return ((v << c) & _M) | (v >> (32 - c))


def _qr(s: list[int], a: int, b: int, c: int, d: int) -> None:
    s[a] = (s[a] + s[b]) & _M
    s[d] = _rotl(s[d] ^ s[a], 16)
    s[c] = (s[c] + s[d]) & _M
    s[b] = _rotl(s[b] ^ s[c], 12)
    s[a] = (s[a] + s[b]) & _M
    s[d] = _rotl(s[d] ^ s[a], 8)
    s[c] = (s[c] + s[d]) & _M
    s[b] = _rotl(s[b] ^ s[c], 7)


def hchacha20(key: bytes, inp: bytes) -> bytes:
    """draft-irtf-cfrg-xchacha section 2.2: 32-byte key, 16-byte input, 32-byte output."""
    if len(key) != 32 or len(inp) != 16:
        raise ValueError("hchacha20 takes a 32-byte key and a 16-byte input")
    s = [0x61707865, 0x3320646E, 0x79622D32, 0x6B206574, *struct.unpack("<8I", key), *struct.unpack("<4I", inp)]
    for _ in range(10):
        _qr(s, 0, 4, 8, 12)
        _qr(s, 1, 5, 9, 13)
        _qr(s, 2, 6, 10, 14)
        _qr(s, 3, 7, 11, 15)
        _qr(s, 0, 5, 10, 15)
        _qr(s, 1, 6, 11, 12)
        _qr(s, 2, 7, 8, 13)
        _qr(s, 3, 4, 9, 14)
    return struct.pack("<8I", *s[0:4], *s[12:16])


def nonce(direction: int, ctr: int) -> bytes:
    return bytes([direction]) + bytes(7) + struct.pack("<I", ctr)


def seal(key: bytes, nonce12: bytes, ad: bytes, plain: bytes) -> bytes:
    """ciphertext ‖ tag"""
    c = ChaCha20_Poly1305.new(key=key, nonce=nonce12)
    c.update(ad)
    ct, tag = c.encrypt_and_digest(plain)
    return ct + tag


def open_(key: bytes, nonce12: bytes, ad: bytes, data: bytes) -> bytes | None:
    """The plaintext, or None when `data` (ciphertext ‖ tag) does not check."""
    if len(data) < TAG:
        return None
    c = ChaCha20_Poly1305.new(key=key, nonce=nonce12)
    c.update(ad)
    try:
        return c.decrypt_and_verify(data[:-TAG], data[-TAG:])
    except ValueError:
        return None


def kid(key: bytes) -> bytes:
    return hchacha20(key, b"claude-watch-kid")[:4]
