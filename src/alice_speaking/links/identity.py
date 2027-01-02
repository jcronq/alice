"""Who we are on the line, and the invitation code.

A side is its certificate: self-signed, Ed25519, and trusted by nobody but the partners who have that very one. Names and
addresses prove nothing. An invitation holds 128 random bits, from which both sides make the same throwaway certificate:
whoever has the code can knock, and nobody else gets through the TLS handshake.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import datetime
import hashlib
import ipaddress
import os
import re
import ssl
import tempfile
from dataclasses import dataclass
from typing import Iterable

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.x509.oid import NameOID

PORT = 7878
PREFIX = "alice1-"
MAX_CERT = 2048
_HALF = 16


class CodeError(ValueError):
    """The text is for the owner."""


@dataclass(frozen=True)
class Identity:
    pem: bytes          # key and certificate, for the ssl module
    cert: bytes         # the certificate, DER

    @classmethod
    def from_seed(cls, seed: bytes) -> "Identity":
        """The same seed gives the same certificate, byte for byte."""
        key = Ed25519PrivateKey.from_private_bytes(seed)
        public = key.public_key().public_bytes_raw()
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "alice " + public.hex()[:32])])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(int.from_bytes(hashlib.sha256(public).digest()[:_HALF], "big") | 1)
                # Wide enough for a computer whose clock is wrong. Who is trusted is a list, not a date.
                .not_valid_before(datetime.datetime(2020, 1, 1)).not_valid_after(datetime.datetime(2120, 1, 1))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .sign(key, None))
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        return cls(pem + cert.public_bytes(serialization.Encoding.PEM), cert.public_bytes(serialization.Encoding.DER))


def mark(cert: bytes) -> bytes:
    return hashlib.sha256(cert).digest()[:_HALF]


def checked_cert(raw: bytes) -> bytes:
    """A certificate a partner hands over. ``ValueError`` if it isn't one of ours in kind."""
    if len(raw) > MAX_CERT:
        raise ValueError("certificate too long")
    cert = x509.load_der_x509_certificate(raw)
    if not isinstance(cert.public_key(), Ed25519PublicKey) or cert.subject != cert.issuer:
        raise ValueError("not a certificate like ours")
    return cert.public_bytes(serialization.Encoding.DER)


def context(me: Identity, *, server: bool, trust: Iterable[bytes] = (), any_server: bool = False) -> ssl.SSLContext:
    """TLS 1.3 with a certificate on both sides, and only ``trust`` counts.

    ``any_server``: for the first call with a code, which has a hash of the certificate and not the certificate. The
    caller compares it before anything is sent."""
    c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    c.minimum_version = ssl.TLSVersion.TLSv1_3
    if server:
        c.num_tickets = 0                       # no way back in without showing the certificate again
    else:
        c.check_hostname = False                # the certificate says who it is, the address doesn't
    with tempfile.NamedTemporaryFile() as f:    # mode 600; the ssl module takes files only
        f.write(me.pem)
        f.flush()
        c.load_cert_chain(f.name)
    if any_server:
        c.verify_mode = ssl.CERT_NONE
        return c
    c.verify_mode = ssl.CERT_REQUIRED
    c.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    for cert in trust:
        c.load_verify_locations(cadata=cert)
    return c


# -- the address -----------------------------------------------------------------


def split_address(text: str, port: int = PORT) -> tuple[str, int]:
    """``home.example.org``, ``203.0.113.5:7878``, ``[2001:db8::1]:7878``. ``port``: if it says none. ``CodeError`` if it is none."""
    text = (text or "").strip()
    m = re.fullmatch(r"\[([0-9A-Fa-f:.]+)\](?::(\d{1,5}))?|([^\s:/\[\]@]+)(?::(\d{1,5}))?", text)
    host = (m.group(1) or m.group(3)) if m else ""
    port = int((m.group(2) or m.group(4)) or port) if m else 0
    ok = bool(host) and len(host) <= 253 and 0 < port < 65536
    if ok and m.group(1):
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            ok = False
    elif ok:
        ok = re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?", host) is not None
    if not ok:
        raise CodeError("That isn't an address. It looks like home.example.org or 203.0.113.5, with :port behind it if it is another one than usual.")
    return host, port


def join_address(host: str, port: int) -> str:
    return (f"[{host}]" if ":" in host else host) + f":{port}"


# -- the invitation code ------------------------------------------------------------


@dataclass(frozen=True)
class Code:
    address: str        # where the inviter listens
    mark: bytes         # of the inviter's certificate
    secret: bytes

    def guest(self) -> Identity:
        """The throwaway certificate both sides make from the code."""
        return Identity.from_seed(hashlib.sha256(b"alice link invitation 1\0" + self.secret).digest())

    def text(self) -> str:
        host, port = split_address(self.address)
        body = self.mark + self.secret + port.to_bytes(2, "big") + host.encode("ascii")
        body += hashlib.sha256(body).digest()[:2]
        return PREFIX + base64.urlsafe_b64encode(body).decode().rstrip("=")

    @classmethod
    def new(cls, address: str, me: Identity) -> "Code":
        return cls(join_address(*split_address(address)), mark(me.cert), os.urandom(_HALF))

    @classmethod
    def read(cls, text: str) -> "Code":
        """Also out of a whole message: with words around it, and broken into lines on the way."""
        bad = CodeError("That isn't a whole invitation code. Copy all of it, from alice1- to the end.")
        for start in re.finditer(re.escape(PREFIX), (text or "")[:5000]):
            raw = ""
            for part in text[start.end():].split():
                raw += re.match(r"[A-Za-z0-9_-]*", part)[0]
                if len(raw) > 500:
                    break
                with contextlib.suppress(CodeError):
                    return cls._read(raw, bad)
        raise bad

    @classmethod
    def _read(cls, raw: str, bad: CodeError) -> "Code":
        try:
            body = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True)
        except (binascii.Error, ValueError):
            raise bad from None
        body, check = body[:-2], body[-2:]
        if len(body) < 2 * _HALF + 3 or hashlib.sha256(body).digest()[:2] != check:
            raise bad
        port = int.from_bytes(body[2 * _HALF:2 * _HALF + 2], "big")
        try:
            address = join_address(*split_address(join_address(body[2 * _HALF + 2:].decode("ascii"), port)))
        except (UnicodeDecodeError, CodeError):
            raise bad from None
        return cls(address, body[:_HALF], body[_HALF:2 * _HALF])


def compare_number(a: bytes, b: bytes) -> str:
    """The same on both sides if both have the same two certificates. Slow on purpose: whoever sits in between would have
    to find a certificate of their own that gives this very number, within the life of the code."""
    first, second = sorted((a, b))
    got = hashlib.scrypt(hashlib.sha256(first).digest() + hashlib.sha256(second).digest(),
                         salt=b"alice link compare 1", n=2 ** 14, r=8, p=1, dklen=16)
    n = f"{int.from_bytes(got, 'big') % 10 ** 12:012d}"
    return f"{n[:4]} {n[4:8]} {n[8:]}"
