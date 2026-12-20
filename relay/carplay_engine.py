"""Standalone Linux Wireless CarPlay Receiver (AirPlay RTSP + MFiSAP + Bluetooth iAP2).

Pure Python 3 + `cryptography` (+ optional BlueZ D-Bus for Bluetooth RFCOMM iAP2),
ported directly from our verified `CarWithinSiQi` (TDSCarKitCore) protocol stack so
Radxa Zero 3W runs Wireless CarPlay completely self-contained with zero companion app:

1. Bluetooth Classic iAP2 (`BluetoothIAP2Server`):
   - Configures `hci0` as discoverable & pairable `SiQi-CarPlay` with headless auto-pair
     `NoInputNoOutput` agent (`Trusted = True`).
   - Registers iAP2 Accessory Server (`00000000-deca-fade-deca-deafdecacaff`, RFCOMM ch 23)
     and Client (`00000000-deca-fade-deca-deafdecacafe`) via BlueZ D-Bus ProfileManager1.
   - Executes iAP2 link SYN/ACK, MFi v3 ECDSA P-256 challenge authentication (`0xAA00`-`0xAA05`),
     Identification (`0x1D00`-`0x1D02`), and Wireless CarPlay session launch (`0x4300`/`0x4301`)
     handing the iPhone our 5GHz AP credentials (`SiQi-CarPlay`, `192.168.50.1:7000`, ch 36).
2. AirPlay RTSP + Encrypted Event/Video/Timing Server (`AirPlayCarPlayServer`):
   - `POST /pair-setup` (SRP-6a 3072-bit PIN `3939` + Ed25519 + ChaCha20-Poly1305)
   - `POST /pair-verify` (X25519 + Ed25519 + ChaCha20-Poly1305 ControlCipher)
   - `POST /auth-setup` (MFiSAP X25519 + AES-128-CTR + MFi ECDSA P-256 RFC4754)
   - `GET /info` (binary plist: 1280x560 @ 30fps, 100mm large icons, square corners, KOVE OEM icon,
     audio disabled by default so helmet Bluetooth headsets keep 100% of audio/calls/Siri)
   - `SETUP` (UDP NTP timing + encrypted TCP event channel + encrypted TCP H.264 stream 110)
   - `RECORD`, `POST /feedback`, `POST /command`, `TEARDOWN`
   - Real-time motorcycle handlebar HID control (knob wheel/select/back/home, media prev/next,
     Siri trigger, and `forceKeyFrame` recovery).
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import hmac
import json
import logging
import os
import plistlib
import re
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from xml.sax.saxutils import escape as xml_escape

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, utils, x25519
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    HAS_CRYPTOGRAPHY = True
except ImportError:  # pragma: no cover
    HAS_CRYPTOGRAPHY = False
    x509 = hashes = serialization = ec = ed25519 = utils = x25519 = None  # type: ignore[assignment]
    Cipher = algorithms = modes = ChaCha20Poly1305 = HKDF = None  # type: ignore[assignment]

from .cluster_ble_navi import is_cluster_ble_device, sanitize_cluster_ble_mac
from .config import CarPlayEngineConfig
from .gpio_controller import KeyEventAction
from .persist import atomic_write_text, sync_dir_to_overlay_lower, sync_file_to_overlay_lower
from .route_guidance import (
    DataStreamChaChaDecryptor,
    RouteGuidanceSnapshot,
    RouteGuidanceState,
    parse_ap_transport_packages,
)

logger = logging.getLogger("siqi.carplay")

IAP2_ACCESSORY_UUID = "00000000-deca-fade-deca-deafdecacaff"
IAP2_IPHONE_UUID = "00000000-deca-fade-deca-deafdecacafe"
HFP_HF_UUID = "0000111e-0000-1000-8000-00805f9b34fb"  # Bluetooth Hands-Free unit (Car Kit)
HFP_AG_UUID = "0000111f-0000-1000-8000-00805f9b34fb"  # Bluetooth Hands-Free Audio Gateway (Phone)
SPP_UUID = "00001101-0000-1000-8000-00805f9b34fb"     # Serial Port Profile (Android car-link probe)
GATT_CURRENT_TIME_CHAR_UUID = "00002a2b-0000-1000-8000-00805f9b34fb"
GATT_LOCAL_TIME_INFO_CHAR_UUID = "00002a0f-0000-1000-8000-00805f9b34fb"
STREAM_TYPE_DATA = 130
IAP_DATASTREAM_UUID = "E9459FD0-BCAD-4C45-820F-1E72447EF2F2"
NTP_EPOCH_OFFSET = 2_208_988_800.0
MIN_VALID_WALL_CLOCK_EPOCH = 1_700_000_000.0
MAX_VALID_WALL_CLOCK_EPOCH = 2_500_000_000.0
HFP_REWAKE_MAX_RETRIES = 2


def sanitize_bt_adapter(adapter: Optional[str]) -> str:
    """Validate a Linux BlueZ adapter name (e.g. 'hci0', 'hci1'), defaulting to 'hci0'."""
    raw = str(adapter or "").strip()
    if raw.startswith("/org/bluez/"):
        raw = raw.rsplit("/", 1)[-1]
    if re.fullmatch(r"hci\d+", raw):
        return raw
    return "hci0"


def parse_ble_current_time(raw: bytes | bytearray | list[int]) -> Optional[tuple[int, int, int, int, int, int]]:
    """Parse Bluetooth SIG Current Time (0x2A2B) into local (year, month, day, hour, minute, second)."""
    try:
        buf = bytes(int(b) & 0xFF for b in raw)
    except Exception:
        return None
    if len(buf) < 7:
        return None
    year, month, day, hour, minute, second = struct.unpack("<HBBBBB", buf[:7])
    if not (2024 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    return year, month, day, hour, minute, second


def parse_ble_local_time_info(raw: bytes | bytearray | list[int]) -> Optional[int]:
    """Parse Bluetooth SIG Local Time Information (0x2A0F) into total UTC offset in minutes."""
    try:
        buf = bytes(int(b) & 0xFF for b in raw)
    except Exception:
        return None
    if len(buf) < 1:
        return None
    tz_quarters = struct.unpack("<b", buf[:1])[0]
    if tz_quarters == -128 or not (-48 <= tz_quarters <= 56):
        return None
    offset_min = tz_quarters * 15
    if len(buf) >= 2:
        dst_quarters = buf[1]
        if dst_quarters in (0, 2, 4, 8):
            offset_min += dst_quarters * 15
    return max(-720, min(offset_min, 840))


class ProtocolError(ValueError):
    """Raised on malformed, untrusted, or out-of-order AirPlay/iAP2 wire data."""


# ---------------------------------------------------------------------------
# Helpers: HKDF, ChaCha20 nonces, MAC detection, Avahi advertisement
# ---------------------------------------------------------------------------


def hkdf_sha512(secret: bytes, salt: str, info: str, length: int = 32) -> bytes:
    return HKDF(
        algorithm=hashes.SHA512(),
        length=length,
        salt=salt.encode("utf-8"),
        info=info.encode("utf-8"),
    ).derive(secret)


def label_nonce(label: str) -> bytes:
    raw = label.encode("utf-8")
    if len(raw) != 8:
        raise ProtocolError("pairing nonce label must be 8 bytes")
    return b"\x00\x00\x00\x00" + raw


def counter_nonce(counter: int) -> bytes:
    if counter < 0 or counter >= (1 << 64):
        raise ProtocolError("chacha counter out of range")
    return b"\x00\x00\x00\x00" + struct.pack("<Q", counter)


def detect_hardware_device_id(explicit: Optional[str] = None, adapter: str = "hci0") -> str:
    """Resolve consistent uppercase AA:BB:CC:DD:EE:FF device ID matching configured BT adapter MAC."""
    if explicit:
        cleaned = explicit.strip().upper()
        if re.fullmatch(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}", cleaned):
            return cleaned

    bt_adapter = sanitize_bt_adapter(adapter)
    # 1. Preferred: real Bluetooth hardware address of configured adapter
    try:
        out = subprocess.check_output(
            ["hciconfig", bt_adapter],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
        )
        m = re.search(r"BD Address:\s*([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})", out)
        if m and m.group(1).upper() != "00:00:00:00:00:00":
            return m.group(1).upper()
    except Exception:
        pass

    # 2. Fallback: phone AP Wi-Fi interface MAC
    for iface in ("wlan_phone", "wlan0"):
        addr_path = Path(f"/sys/class/net/{iface}/address")
        try:
            mac = addr_path.read_text(encoding="utf-8").strip().upper()
            if re.fullmatch(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}", mac):
                return mac
        except OSError:
            pass

    return "58:55:CA:45:04:50"


# ---------------------------------------------------------------------------
# MFi Identity & Persistent AirPlay Ed25519 Credentials
# ---------------------------------------------------------------------------


class MFiIdentity:
    """Loads MFi v3 PKCS#7 certificate chain, leaf cert, and 97-byte X9.63 P-256 key."""

    def __init__(
        self,
        certificate_chain: bytes,
        leaf_certificate: bytes,
        private_key_x963: bytes,
    ) -> None:
        if not certificate_chain or len(certificate_chain) > 65536:
            raise ProtocolError("invalid MFi certificate chain length")
        if len(private_key_x963) != 97 or private_key_x963[0] != 0x04:
            raise ProtocolError("invalid X9.63 P-256 private key (expected 97 bytes starting with 0x04)")

        x = int.from_bytes(private_key_x963[1:33], "big")
        y = int.from_bytes(private_key_x963[33:65], "big")
        d = int.from_bytes(private_key_x963[65:97], "big")
        pub_numbers = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1())
        priv_numbers = ec.EllipticCurvePrivateNumbers(d, pub_numbers)
        self._private_key = priv_numbers.private_key()

        cert = x509.load_der_x509_certificate(leaf_certificate)
        self._public_key = cert.public_key()
        self.certificate_chain = certificate_chain
        self.leaf_certificate = leaf_certificate

        # Self-test signature verification against leaf certificate on load
        test_challenge = bytes([0x5A]) * 32
        sig = self.sign(test_challenge)
        self.verify(test_challenge, sig)

    @classmethod
    def from_directory(cls, directory: str | Path) -> "MFiIdentity":
        base = Path(directory)
        chain = (base / "certificate.p7b").read_bytes()
        leaf = (base / "leaf.cer").read_bytes()
        priv = (base / "private.x963").read_bytes()
        return cls(chain, leaf, priv)

    def sign(self, challenge: bytes) -> bytes:
        """Sign a 32-byte digest and return raw 64-byte RFC4754 (r || s) ECDSA P-256 signature."""
        if len(challenge) != 32:
            raise ProtocolError("MFi v3 challenge must be exactly 32 bytes")
        der_sig = self._private_key.sign(
            challenge,
            ec.ECDSA(utils.Prehashed(hashes.SHA256())),
        )
        r, s = utils.decode_dss_signature(der_sig)
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")

    def verify(self, challenge: bytes, signature: bytes) -> None:
        if len(challenge) != 32 or len(signature) != 64:
            raise ProtocolError("invalid ECDSA challenge or signature length")
        r = int.from_bytes(signature[:32], "big")
        s = int.from_bytes(signature[32:], "big")
        der_sig = utils.encode_dss_signature(r, s)
        try:
            self._public_key.verify(
                der_sig,
                challenge,
                ec.ECDSA(utils.Prehashed(hashes.SHA256())),
            )
        except Exception as exc:
            raise ProtocolError(f"MFi certificate does not match private key: {exc}") from exc


class AirPlayCredentialsStore:
    """Persists receiver Ed25519 signing identity and paired iPhone controller keys."""

    def __init__(self, path: Optional[str | Path] = None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.RLock()
        self.identifier: str = ""
        self.signing_key: ed25519.Ed25519PrivateKey
        self._controllers: dict[str, bytes] = {}
        self._load_or_create()

    @property
    def public_key_bytes(self) -> bytes:
        return self.signing_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

    def get_controller(self, controller_id: str) -> Optional[ed25519.Ed25519PublicKey]:
        with self._lock:
            raw = self._controllers.get(controller_id)
        if raw is None:
            return None
        try:
            return ed25519.Ed25519PublicKey.from_public_bytes(raw)
        except Exception:
            return None

    def save_controller(self, controller_id: str, public_key_bytes: bytes) -> None:
        if len(public_key_bytes) != 32:
            raise ProtocolError("controller Ed25519 public key must be 32 bytes")
        with self._lock:
            self._controllers[controller_id] = bytes(public_key_bytes)
            self._persist()

    def clear_controllers(self) -> None:
        with self._lock:
            self._controllers.clear()
            self._persist()

    def _load_or_create(self) -> None:
        if self._path and self._path.exists():
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                key_raw = bytes.fromhex(data["signing_key_hex"])
                ident = str(data["identifier"])
                if len(key_raw) == 32 and ident:
                    self.signing_key = ed25519.Ed25519PrivateKey.from_private_bytes(key_raw)
                    self.identifier = ident
                    raw_ctrls = data.get("controllers", {})
                    if isinstance(raw_ctrls, dict):
                        for cid, hex_key in raw_ctrls.items():
                            try:
                                kb = bytes.fromhex(str(hex_key))
                                if len(kb) == 32:
                                    self._controllers[str(cid)] = kb
                            except ValueError:
                                pass
                    return
            except Exception as exc:
                logger.warning("Failed to load AirPlay credentials (%s); regenerating", exc)

        self.signing_key = ed25519.Ed25519PrivateKey.generate()
        self.identifier = str(uuid.uuid4()).upper()
        self._controllers = {}
        self._persist()

    def _persist(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            priv_raw = self.signing_key.private_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PrivateFormat.Raw,
                encryption_algorithm=serialization.NoEncryption(),
            )
            payload = {
                "identifier": self.identifier,
                "signing_key_hex": priv_raw.hex(),
                "controllers": {cid: kb.hex() for cid, kb in self._controllers.items()},
            }
            atomic_write_text(self._path, json.dumps(payload, indent=2) + "\n", mode=0o600)
            sync_file_to_overlay_lower(self._path)
        except OSError as exc:
            logger.warning("Unable to persist AirPlay credentials to %s: %s", self._path, exc)


# ---------------------------------------------------------------------------
# TLV8, MFiSAP, SRP-6a Pair-Setup, Pair-Verify, ControlCipher
# ---------------------------------------------------------------------------


class TLV8:
    @staticmethod
    def encode(fields: list[tuple[int, bytes]]) -> bytes:
        out = bytearray()
        for tag, value in fields:
            if not value:
                out.extend((tag & 0xFF, 0))
                continue
            for offset in range(0, len(value), 255):
                chunk = value[offset : offset + 255]
                out.extend((tag & 0xFF, len(chunk)))
                out.extend(chunk)
        return bytes(out)

    @staticmethod
    def decode(data: bytes) -> dict[int, bytes]:
        if len(data) > 65536:
            raise ProtocolError("pairing TLV exceeds 65536 bytes")
        result: dict[int, bytearray] = {}
        offset = 0
        prev_tag: Optional[int] = None
        prev_len = 0
        n = len(data)
        while offset < n:
            if offset + 2 > n:
                raise ProtocolError("truncated TLV header")
            tag = data[offset]
            length = data[offset + 1]
            offset += 2
            if offset + length > n:
                raise ProtocolError("truncated TLV value")
            if tag in result and not (prev_tag == tag and prev_len == 255):
                raise ProtocolError(f"duplicate pairing TLV tag {tag}")
            result.setdefault(tag, bytearray()).extend(data[offset : offset + length])
            prev_tag = tag
            prev_len = length
            offset += length
        return {k: bytes(v) for k, v in result.items()}


class MFiSAP:
    """AirPlay `POST /auth-setup` responder (X25519 + AES-128-CTR + MFi ECDSA)."""

    @staticmethod
    def aes_ctr(key: bytes, iv: bytes, data: bytes) -> bytes:
        if len(key) != 16 or len(iv) != 16:
            raise ProtocolError("AES-128-CTR requires 16-byte key and IV")
        if not data:
            return b""
        enc = Cipher(algorithms.AES(key), modes.CTR(iv)).encryptor()
        return enc.update(data) + enc.finalize()

    @classmethod
    def respond(cls, request: bytes, identity: MFiIdentity) -> bytes:
        if len(request) != 33 or request[0] != 1:
            raise ProtocolError("invalid MFiSAP version or public key length")
        peer_pub_bytes = request[1:33]
        peer_pub = x25519.X25519PublicKey.from_public_bytes(peer_pub_bytes)
        ephemeral = x25519.X25519PrivateKey.generate()
        secret = ephemeral.exchange(peer_pub)
        if not any(secret):
            raise ProtocolError("MFiSAP zero shared secret")
        pub_bytes = ephemeral.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        aes_key = hashlib.sha1(b"AES-KEY" + secret).digest()[:16]
        aes_iv = hashlib.sha1(b"AES-IV" + secret).digest()[:16]
        digest = hashlib.sha256(pub_bytes + peer_pub_bytes).digest()
        signature = identity.sign(digest)
        encrypted = cls.aes_ctr(aes_key, aes_iv, signature)
        chain = identity.certificate_chain
        return (
            pub_bytes
            + struct.pack(">I", len(chain))
            + chain
            + struct.pack(">I", len(encrypted))
            + encrypted
        )


def _int_to_min_be(val: int) -> bytes:
    if val == 0:
        return b""
    return val.to_bytes((val.bit_length() + 7) // 8, "big")


class SRPServer:
    """RFC 5054 3072-bit SRP-6a responder with AirPlay `Pair-Setup:3939` PIN."""

    MODULUS = int(
        "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74"
        "020BBEA63B139B22514A08798E3404DDEF9519B3CD3A431B302B0A6DF25F1437"
        "4FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
        "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF05"
        "98DA48361C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB"
        "9ED529077096966D670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
        "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF695581718"
        "3995497CEA956AE515D2261898FA051015728E5A8AAAC42DAD33170D04507A33"
        "A85521ABDF1CBA64ECFB850458DBEF0A8AEA71575D060C7DB3970F85A6E1E4C7"
        "ABF5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6BF12FFA06D98A0864"
        "D87602733EC86A64521F2B18177B200CBBE117577A615D6C770988C0BAD946E2"
        "08E24FA074E5AB3143DB5BFCE0FD108E4B82D120A93AD2CAFFFFFFFFFFFFFFFF",
        16,
    )
    GENERATOR = 5

    @staticmethod
    def _h(*parts: bytes) -> bytes:
        h = hashlib.sha512()
        for part in parts:
            h.update(part)
        return h.digest()

    @staticmethod
    def pad(value: int) -> bytes:
        return value.to_bytes(384, "big")

    def __init__(
        self,
        salt: Optional[bytes] = None,
        private_bytes: Optional[bytes] = None,
        password: str = "3939",
    ) -> None:
        self.salt = salt if salt is not None else os.urandom(16)
        priv = private_bytes if private_bytes is not None else os.urandom(32)
        if len(self.salt) != 16 or len(priv) != 32:
            raise ProtocolError("invalid SRP entropy length")
        self._exponent = int.from_bytes(priv, "big")
        if self._exponent == 0:
            raise ProtocolError("zero SRP exponent")
        self._consumed = False

        x = int.from_bytes(
            self._h(self.salt, self._h(f"Pair-Setup:{password}".encode("utf-8"))),
            "big",
        )
        self._verifier = pow(self.GENERATOR, x, self.MODULUS)
        k = int.from_bytes(self._h(self.pad(self.MODULUS), self.pad(self.GENERATOR)), "big")
        pub_int = (k * self._verifier + pow(self.GENERATOR, self._exponent, self.MODULUS)) % self.MODULUS
        self.public_key = self.pad(pub_int)

    def verify(self, peer_public: bytes, proof: bytes) -> tuple[bytes, bytes]:
        if self._consumed:
            raise ProtocolError("SRP proof reused")
        self._consumed = True
        if len(peer_public) != 384 or len(proof) != 64:
            raise ProtocolError("invalid SRP peer public key or proof length")
        a = int.from_bytes(peer_public, "big")
        n = self.MODULUS
        if a <= 0 or a >= n:
            raise ProtocolError("invalid SRP peer public key range")
        u = int.from_bytes(self._h(peer_public, self.public_key), "big")
        if u == 0:
            raise ProtocolError("zero SRP scrambling parameter")
        shared = pow((a * pow(self._verifier, u, n)) % n, self._exponent, n)
        key = self._h(_int_to_min_be(shared))
        h_n = self._h(_int_to_min_be(n))
        h_g = self._h(_int_to_min_be(self.GENERATOR))
        xor = bytes(x ^ y for x, y in zip(h_n, h_g))
        expected = self._h(xor, self._h(b"Pair-Setup"), self.salt, peer_public, self.public_key, key)
        if not hmac.compare_digest(expected, proof):
            raise ProtocolError("SRP authentication proof mismatch")
        return key, self._h(peer_public, proof, key)


class PairSetup:
    """AirPlay `POST /pair-setup` state machine (M1->M2, M3->M4, M5->M6)."""

    def __init__(
        self,
        identifier: str,
        signing_key: ed25519.Ed25519PrivateKey,
        save_controller: Callable[[str, bytes], None],
    ) -> None:
        self._identifier = identifier.encode("utf-8")
        self._signing_key = signing_key
        self._save = save_controller
        self._srp: Optional[SRPServer] = None
        self._key: Optional[bytes] = None
        self._expected_state = 1
        self.complete = False

    def handle(self, body: bytes) -> bytes:
        try:
            fields = TLV8.decode(body)
            state_bytes = fields.get(6)
            if not state_bytes or len(state_bytes) != 1 or state_bytes[0] != self._expected_state or self.complete:
                raise ProtocolError("pair-setup state sequence error")

            if self._expected_state == 1:
                if fields.get(0) != b"\x00" or 19 in fields:
                    raise ProtocolError("unsupported pair-setup method or flags")
                self._srp = SRPServer()
                self._expected_state = 3
                return TLV8.encode([(6, b"\x02"), (3, self._srp.public_key), (2, self._srp.salt)])

            if self._expected_state == 3:
                peer = fields.get(3)
                proof = fields.get(4)
                if self._srp is None or peer is None or proof is None:
                    raise ProtocolError("missing SRP peer key or proof")
                key, server_proof = self._srp.verify(peer, proof)
                self._key = key
                self._srp = None
                self._expected_state = 5
                return TLV8.encode([(6, b"\x04"), (4, server_proof)])

            if self._expected_state == 5:
                encrypted = fields.get(5)
                if self._key is None or encrypted is None or len(encrypted) < 16:
                    raise ProtocolError("missing encrypted pair-setup identity")
                enc_key = hkdf_sha512(self._key, "Pair-Setup-Encrypt-Salt", "Pair-Setup-Encrypt-Info")
                aead = ChaCha20Poly1305(enc_key)
                plain = aead.decrypt(label_nonce("PS-Msg05"), encrypted, None)
                sub = TLV8.decode(plain)
                cid_bytes = sub.get(1)
                peer_pub = sub.get(3)
                sig = sub.get(10)
                if (
                    cid_bytes is None
                    or not (1 <= len(cid_bytes) <= 256)
                    or peer_pub is None
                    or len(peer_pub) != 32
                    or sig is None
                    or len(sig) != 64
                ):
                    raise ProtocolError("malformed pair-setup identity sub-TLV")
                cid_str = cid_bytes.decode("utf-8")
                ctrl_pub = ed25519.Ed25519PublicKey.from_public_bytes(peer_pub)
                ctrl_sign_key = hkdf_sha512(
                    self._key,
                    "Pair-Setup-Controller-Sign-Salt",
                    "Pair-Setup-Controller-Sign-Info",
                )
                try:
                    ctrl_pub.verify(sig, ctrl_sign_key + cid_bytes + peer_pub)
                except Exception as exc:
                    raise ProtocolError("pair-setup controller signature invalid") from exc

                acc_sign_key = hkdf_sha512(
                    self._key,
                    "Pair-Setup-Accessory-Sign-Salt",
                    "Pair-Setup-Accessory-Sign-Info",
                )
                local_pub = self._signing_key.public_key().public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
                local_sig = self._signing_key.sign(acc_sign_key + self._identifier + local_pub)
                resp_sub = TLV8.encode([(1, self._identifier), (3, local_pub), (10, local_sig)])
                sealed = aead.encrypt(label_nonce("PS-Msg06"), resp_sub, None)
                self._save(cid_str, peer_pub)
                self.complete = True
                self._key = None
                self._expected_state = 0
                return TLV8.encode([(6, b"\x06"), (5, sealed)])

            raise ProtocolError("unexpected pair-setup state")
        except Exception:
            self._srp = None
            self._key = None
            self._expected_state = 0
            raise


class PairVerify:
    """AirPlay `POST /pair-verify` state machine deriving Control + Media session keys."""

    def __init__(
        self,
        identifier: str,
        signing_key: ed25519.Ed25519PrivateKey,
        lookup_controller: Callable[[str], Optional[ed25519.Ed25519PublicKey]],
    ) -> None:
        self._identifier = identifier.encode("utf-8")
        self._signing_key = signing_key
        self._lookup = lookup_controller
        self._local_ephemeral: Optional[bytes] = None
        self._peer_ephemeral: Optional[bytes] = None
        self._secret: Optional[bytes] = None
        self._encryption_key: Optional[bytes] = None
        self.control_keys: Optional[tuple[bytes, bytes]] = None  # (read_key, write_key)
        self.controller_id: Optional[str] = None
        self.media_secret: Optional[bytes] = None

    def _reset(self) -> None:
        self._local_ephemeral = None
        self._peer_ephemeral = None
        self._secret = None
        self._encryption_key = None
        self.control_keys = None
        self.controller_id = None
        self.media_secret = None

    def handle(self, body: bytes) -> bytes:
        try:
            fields = TLV8.decode(body)
            state_bytes = fields.get(6)
            if not state_bytes or len(state_bytes) != 1:
                raise ProtocolError("missing pair-verify state")
            state = state_bytes[0]
            if state == 1:
                self._reset()
                peer_bytes = fields.get(3)
                if peer_bytes is None or len(peer_bytes) != 32:
                    raise ProtocolError("missing pair-verify peer X25519 key")
                peer_pub = x25519.X25519PublicKey.from_public_bytes(peer_bytes)
                ephemeral = x25519.X25519PrivateKey.generate()
                secret = ephemeral.exchange(peer_pub)
                enc_key = hkdf_sha512(secret, "Pair-Verify-Encrypt-Salt", "Pair-Verify-Encrypt-Info")
                local_pub = ephemeral.public_key().public_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PublicFormat.Raw,
                )
                sig = self._signing_key.sign(local_pub + self._identifier + peer_bytes)
                sub = TLV8.encode([(1, self._identifier), (10, sig)])
                sealed = ChaCha20Poly1305(enc_key).encrypt(label_nonce("PV-Msg02"), sub, None)
                self._secret = secret
                self._encryption_key = enc_key
                self._local_ephemeral = local_pub
                self._peer_ephemeral = peer_bytes
                return TLV8.encode([(6, b"\x02"), (3, local_pub), (5, sealed)])

            if state == 3:
                encrypted = fields.get(5)
                if (
                    encrypted is None
                    or len(encrypted) < 16
                    or self._encryption_key is None
                    or self._secret is None
                    or self._local_ephemeral is None
                    or self._peer_ephemeral is None
                    or self.control_keys is not None
                ):
                    raise ProtocolError("pair-verify M3 out of sequence")
                plain = ChaCha20Poly1305(self._encryption_key).decrypt(
                    label_nonce("PV-Msg03"),
                    encrypted,
                    None,
                )
                sub = TLV8.decode(plain)
                cid_bytes = sub.get(1)
                sig = sub.get(10)
                if cid_bytes is None or sig is None or len(sig) != 64:
                    raise ProtocolError("pair-verify M3 missing controller identity")
                cid_str = cid_bytes.decode("utf-8")
                trusted_key = self._lookup(cid_str)
                if trusted_key is None:
                    raise ProtocolError(f"untrusted controller {cid_str}")
                try:
                    trusted_key.verify(sig, self._peer_ephemeral + cid_bytes + self._local_ephemeral)
                except Exception as exc:
                    raise ProtocolError("pair-verify M3 signature invalid") from exc

                read_key = hkdf_sha512(self._secret, "Control-Salt", "Control-Write-Encryption-Key")
                write_key = hkdf_sha512(self._secret, "Control-Salt", "Control-Read-Encryption-Key")
                self.control_keys = (read_key, write_key)
                self.controller_id = cid_str
                self.media_secret = self._secret
                self._secret = None
                self._encryption_key = None
                return TLV8.encode([(6, b"\x04")])

            raise ProtocolError(f"unsupported pair-verify state {state}")
        except Exception:
            self._reset()
            raise


class ControlCipher:
    """AirPlay length-prefixed ChaCha20-Poly1305 encrypted TCP stream (Control & Events)."""

    def __init__(self, read_key: bytes, write_key: bytes) -> None:
        self._read_aead = ChaCha20Poly1305(read_key)
        self._write_aead = ChaCha20Poly1305(write_key)
        self._read_counter = 0
        self._write_counter = 0
        self._buf = bytearray()
        self._failed = False

    def encrypt(self, plaintext: bytes) -> bytes:
        if self._failed:
            raise ProtocolError("control cipher is closed")
        out = bytearray()
        total = max(len(plaintext), 1)
        for offset in range(0, total, 16384):
            chunk = plaintext[offset : offset + 16384]
            header = struct.pack("<H", len(chunk))
            sealed = self._write_aead.encrypt(counter_nonce(self._write_counter), chunk, header)
            out.extend(header)
            out.extend(sealed)
            self._write_counter += 1
        return bytes(out)

    def receive(self, data: bytes) -> bytes:
        if self._failed:
            raise ProtocolError("control cipher is closed")
        try:
            if len(self._buf) + len(data) > 4 * 1024 * 1024:
                raise ProtocolError("encrypted control buffer overflow")
            self._buf.extend(data)
            plain = bytearray()
            while len(self._buf) >= 2:
                count = struct.unpack_from("<H", self._buf, 0)[0]
                if count > 16384:
                    raise ProtocolError("encrypted control frame > 16384")
                if len(self._buf) < count + 18:
                    break
                header = bytes(self._buf[:2])
                body_and_tag = bytes(self._buf[2 : count + 18])
                plain.extend(self._read_aead.decrypt(counter_nonce(self._read_counter), body_and_tag, header))
                self._read_counter += 1
                del self._buf[: count + 18]
            return bytes(plain)
        except Exception as exc:
            self._failed = True
            self._buf.clear()
            raise ProtocolError(f"control decrypt error: {exc}") from exc


# ---------------------------------------------------------------------------
# RTSP Framing & Encrypted Video ScreenStream (AVCC / avcC -> Annex-B H.264)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RTSPRequest:
    method: str
    target: str
    version: str
    headers: dict[str, str]
    body: bytes


@dataclass(frozen=True)
class RTSPResponse:
    status: int = 200
    reason: str = "OK"
    body: bytes = b""
    content_type: str = "application/octet-stream"

    def encoded(self, request: RTSPRequest) -> bytes:
        lines = [
            f"{request.version} {self.status} {self.reason}",
            "Server: SiQiZero3W/1.0",
            f"Content-Length: {len(self.body)}",
            f"Content-Type: {self.content_type}",
        ]
        cseq = request.headers.get("cseq")
        if cseq is not None:
            lines.append(f"CSeq: {cseq}")
        if request.method == "OPTIONS":
            lines.append("Public: OPTIONS, GET, POST, SETUP, RECORD, TEARDOWN")
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")
        return head + self.body


class RTSPParser:
    MAX_BODY = 2 * 1024 * 1024

    def __init__(self, allow_responses: bool = False) -> None:
        self._buf = bytearray()
        self._allow_responses = allow_responses

    def take_buffered_data(self) -> bytes:
        data = bytes(self._buf)
        self._buf.clear()
        return data

    def append(self, data: bytes, max_requests: Optional[int] = None) -> list[RTSPRequest]:
        if len(self._buf) + len(data) > self.MAX_BODY + 32768:
            raise ProtocolError("RTSP buffer overflow")
        self._buf.extend(data)
        output: list[RTSPRequest] = []
        while True:
            idx = self._buf.find(b"\r\n\r\n")
            if idx < 0:
                if len(self._buf) > 16384:
                    raise ProtocolError("unterminated RTSP header > 16384")
                break
            if idx > 16384:
                raise ProtocolError("RTSP headers exceed 16384 bytes")
            header_text = bytes(self._buf[:idx]).decode("utf-8")
            lines = header_text.split("\r\n")
            parts = lines[0].split()
            is_response = (
                self._allow_responses
                and len(parts) >= 3
                and parts[0] in ("RTSP/1.0", "HTTP/1.1")
            )
            if not is_response and not (len(parts) == 3 and parts[2] in ("RTSP/1.0", "HTTP/1.1")):
                raise ProtocolError(f"invalid RTSP request line: {lines[0]!r}")
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" not in line:
                    raise ProtocolError(f"malformed RTSP header: {line!r}")
                name, val = line.split(":", 1)
                key = name.lower()
                if not key or key in headers:
                    raise ProtocolError(f"duplicate/empty RTSP header {key!r}")
                headers[key] = val.strip()
            if "transfer-encoding" in headers:
                raise ProtocolError("chunked transfer-encoding unsupported")
            length_str = headers.get("content-length", "0")
            if not length_str.isdigit():
                raise ProtocolError(f"invalid Content-Length {length_str!r}")
            length = int(length_str)
            if length > self.MAX_BODY:
                raise ProtocolError("Content-Length exceeds limit")
            total = idx + 4 + length
            if len(self._buf) < total:
                break
            body = bytes(self._buf[idx + 4 : total])
            del self._buf[:total]
            output.append(
                RTSPRequest(
                    method=parts[0],
                    target=parts[1],
                    version=parts[0] if is_response else parts[2],
                    headers=headers,
                    body=body,
                )
            )
            if max_requests is not None and len(output) >= max_requests:
                break
        return output


class ScreenStream:
    """Decrypts AirPlay screen stream 110 frames and converts avcC/AVCC -> Annex-B H.264."""

    def __init__(self, secret: bytes, connection_id: int) -> None:
        unsigned_cid = int(connection_id) & 0xFFFFFFFFFFFFFFFF
        key = hkdf_sha512(secret, f"DataStream-Salt{unsigned_cid}", "DataStream-Output-Encryption-Key")
        self._aead = ChaCha20Poly1305(key)
        self._buf = bytearray()
        self._counter = 0
        self._failed = False

    def append(self, data: bytes) -> list[bytes]:
        if self._failed:
            raise ProtocolError("screen stream closed")
        try:
            if len(self._buf) + len(data) > 8 * 1024 * 1024 + 128 + 65536:
                raise ProtocolError("video stream buffer limit exceeded")
            self._buf.extend(data)
            units: list[bytes] = []
            while len(self._buf) >= 128:
                length = struct.unpack_from("<I", self._buf, 0)[0]
                if length > 8 * 1024 * 1024:
                    raise ProtocolError(f"oversized video frame {length}")
                if len(self._buf) < 128 + length:
                    break
                header = bytes(self._buf[:128])
                body = bytes(self._buf[128 : 128 + length])
                del self._buf[: 128 + length]
                opcode = header[4]
                if opcode == 0:
                    if len(body) < 16:
                        raise ProtocolError("encrypted video frame < 16 bytes")
                    plain = self._aead.decrypt(counter_nonce(self._counter), body, header)
                    self._counter += 1
                    units.append(self.avcc_to_annexb(plain))
                elif opcode == 1:
                    if body:
                        units.append(self.parse_avcc_config(body))
                # Other opcodes (timing/extension) carry no picture NALUs.
            return units
        except Exception as exc:
            self._failed = True
            self._buf.clear()
            err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            raise ProtocolError(f"screen stream error: {err_msg}") from exc

    @staticmethod
    def avcc_to_annexb(data: bytes) -> bytes:
        if data.startswith(b"\x00\x00\x00\x01"):
            return data
        out = bytearray()
        offset = 0
        n = len(data)
        while offset < n:
            if offset + 4 > n:
                raise ProtocolError("truncated AVCC NALU length")
            nal_len = struct.unpack_from(">I", data, offset)[0]
            offset += 4
            if nal_len <= 0 or offset + nal_len > n:
                raise ProtocolError("invalid AVCC NALU length")
            out.extend(b"\x00\x00\x00\x01")
            out.extend(data[offset : offset + nal_len])
            offset += nal_len
        return bytes(out)

    @staticmethod
    def parse_avcc_config(body: bytes) -> bytes:
        marker = body.find(b"avcC")
        data = body[marker + 4 :] if marker >= 0 else body
        if len(data) < 7 or data[0] != 1 or (data[4] & 3) != 3:
            raise ProtocolError("unsupported avcC configuration record")
        offset = 6
        out = bytearray()

        def read_units(count: int) -> None:
            nonlocal offset
            if count <= 0:
                raise ProtocolError("missing H.264 parameter sets in avcC")
            for _ in range(count):
                if offset + 2 > len(data):
                    raise ProtocolError("truncated avcC parameter length")
                ulen = struct.unpack_from(">H", data, offset)[0]
                offset += 2
                if ulen <= 0 or offset + ulen > len(data):
                    raise ProtocolError("invalid avcC parameter length")
                out.extend(b"\x00\x00\x00\x01")
                out.extend(data[offset : offset + ulen])
                offset += ulen

        read_units(data[5] & 0x1F)
        if offset >= len(data):
            raise ProtocolError("missing PPS count in avcC")
        pps_count = data[offset]
        offset += 1
        read_units(pps_count)
        return bytes(out)


# ---------------------------------------------------------------------------
# CarPlay /info Plist & HID Descriptors / Reports
# ---------------------------------------------------------------------------


class CarPlayInfoBuilder:
    DISPLAY_ID = "b7e6c5a0-1111-4000-8000-000000000001"
    HID_TOUCH = "2a2a2a2a"
    HID_KNOB = "2a2a2a2b"
    HID_MEDIA = "2a2a2a2c"
    HID_TELEPHONY = "2a2a2a2d"

    TOUCH_CONTACTS = 2
    DISPLAY_FEATURE_KNOBS = 0x02
    DISPLAY_FEATURE_TOUCH = 0x08

    MEDIA_PLAY = 1
    MEDIA_PAUSE = 2
    MEDIA_PLAY_PAUSE = 3
    MEDIA_NEXT = 4
    MEDIA_PREVIOUS = 5

    TELEPHONY_HOOK_SWITCH = 1

    KNOB_DESCRIPTOR = bytes([
        0x05, 0x01, 0x09, 0x08, 0xA1, 0x01,
        0x05, 0x09, 0x09, 0x01, 0x15, 0x00, 0x25, 0x01, 0x75, 0x01, 0x95, 0x01, 0x81, 0x02,
        0x05, 0x0C, 0x0A, 0x23, 0x02, 0x0A, 0x24, 0x02, 0x95, 0x02, 0x81, 0x02,
        0x95, 0x05, 0x81, 0x01,
        0x05, 0x01, 0x09, 0x01, 0xA1, 0x00,
        0x09, 0x30, 0x09, 0x31, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x02, 0x81, 0x02, 0xC0,
        0x09, 0x38, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x06, 0xC0,
    ])

    MEDIA_DESCRIPTOR = bytes([
        0x05, 0x0C, 0x09, 0x01, 0xA1, 0x01, 0x15, 0x00, 0x25, 0x06, 0x05, 0x0C,
        0x0A, 0x00, 0x00, 0x0A, 0xB0, 0x00, 0x0A, 0xB1, 0x00, 0x0A, 0xCD, 0x00,
        0x0A, 0xB5, 0x00, 0x0A, 0xB6, 0x00, 0x0A, 0x9E, 0x02,
        0x75, 0x08, 0x95, 0x01, 0x81, 0x00, 0xC0,
    ])

    TELEPHONY_DESCRIPTOR = bytes([
        0x05, 0x0B, 0x09, 0x07, 0xA1, 0x01, 0x15, 0x00, 0x25, 0x11, 0x05, 0x0B,
        0x09, 0x00, 0x09, 0x20, 0x09, 0x21, 0x09, 0x26, 0x09, 0x2F,
        0x09, 0xB0, 0x09, 0xB1, 0x09, 0xB2, 0x09, 0xB3, 0x09, 0xB4, 0x09, 0xB5,
        0x09, 0xB6, 0x09, 0xB7, 0x09, 0xB8, 0x09, 0xB9, 0x09, 0xBA, 0x09, 0xBB,
        0x05, 0x07, 0x09, 0x2A,
        0x75, 0x08, 0x95, 0x01, 0x81, 0x00, 0xC0,
    ])

    @staticmethod
    def features(audio_enabled: bool) -> int:
        # Keep bit 26 (0x04000000, MFiSAP auth) set even when audio is disabled; clearing it causes
        # iOS 15/16 APEndpointDescriptionAirPlay to fail authentication with -71754 right after Pair-Verify.
        base = 0x615653AEE2
        return base if audio_enabled else (base & ~0x10000540A00)

    @staticmethod
    def sanitized_fps(fps: int) -> int:
        clamped = min(60, max(30, fps))
        return ((clamped - 30) + 2) // 5 * 5 + 30

    @classmethod
    def touch_descriptor(cls, width: int, height: int) -> bytes:
        finger = bytes([
            0x05, 0x0D, 0x09, 0x22, 0xA1, 0x02, 0x09, 0x38, 0x75, 0x08, 0x95, 0x01, 0x81, 0x02,
            0x15, 0x00, 0x25, 0x01, 0x09, 0x33, 0x75, 0x01, 0x95, 0x01, 0x81, 0x02, 0x95, 0x07, 0x81, 0x03,
            0x05, 0x01, 0x26, width & 0xFF, (width >> 8) & 0xFF,
            0x09, 0x30, 0x75, 0x10, 0x95, 0x01, 0x81, 0x02,
            0x26, height & 0xFF, (height >> 8) & 0xFF,
            0x09, 0x31, 0x81, 0x02, 0xC0,
        ])
        return bytes([0x05, 0x0D, 0x09, 0x04, 0xA1, 0x01]) + finger * cls.TOUCH_CONTACTS + bytes([0xC0])

    @staticmethod
    def knob_report(
        *,
        select: bool = False,
        home: bool = False,
        back: bool = False,
        x: int = 0,
        y: int = 0,
        wheel: int = 0,
    ) -> bytes:
        buttons = (1 if select else 0) | (2 if home else 0) | (4 if back else 0)
        return struct.pack("<Bbbb", buttons, x, y, wheel)

    @staticmethod
    def standard_square_png_size(png: bytes) -> Optional[int]:
        if len(png) < 24:
            return None
        if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
            return None
        w, h = struct.unpack(">II", png[16:24])
        if w == h and 1 <= w <= 192:
            return w
        return None

    @classmethod
    def build(
        cls,
        config: CarPlayEngineConfig,
        device_id: str,
        oem_icon_png: Optional[bytes] = None,
        night_mode: Optional[bool] = None,
    ) -> dict[str, Any]:
        width = config.width
        height = config.height
        width_phys = config.width_physical_mm
        height_phys = max(1, round(width_phys * height / width))

        view: dict[str, Any] = {
            "widthPixels": width,
            "heightPixels": height,
            "originXPixels": 0,
            "originYPixels": 0,
        }
        if not config.corner_masks or config.safe_area_top > 0 or config.safe_area_bottom > 0:
            top = max(0, config.safe_area_top)
            bottom = max(0, config.safe_area_bottom)
            safe_h = max(200, height - top - bottom)
            safe_y = min(top, max(0, height - safe_h))
            view["safeArea"] = {
                "widthPixels": width,
                "heightPixels": safe_h,
                "originXPixels": 0,
                "originYPixels": safe_y,
                "drawUIOutsideSafeArea": True,
            }
        display: dict[str, Any] = {
            "uuid": cls.DISPLAY_ID,
            "type": 110,
            "maxFPS": cls.sanitized_fps(config.fps),
            "widthPixels": width,
            "heightPixels": height,
            "widthPhysical": width_phys,
            "heightPhysical": height_phys,
            "features": cls.DISPLAY_FEATURE_TOUCH | cls.DISPLAY_FEATURE_KNOBS,
            "primaryInputDevice": 1,
            "uiAppearanceMode": 0,
            "uiAppearanceSetting": 0,
            "mapAppearanceMode": 0,
            "mapAppearanceSetting": 0,
            "viewAreas": [view],
            "initialViewArea": 0,
        }
        if config.corner_masks:
            display["cornerMasks"] = True

        resource = {
            "resourceID": 1,
            "transferType": 1,
            "transferPriority": 100,
            "takeConstraint": 100,
            "borrowConstraint": 100,
            "unborrowConstraint": 100,
        }
        resources = [resource]
        if config.audio_enabled:
            audio_res = dict(resource)
            audio_res["resourceID"] = 2
            resources.append(audio_res)

        modes_dict = {
            "resources": resources,
            "appStates": [
                {"appStateID": 2, "state": False},
                {"appStateID": 1, "speechMode": -1},
                {"appStateID": 3, "state": False},
            ],
        }

        def hid_dev(hid_uuid: str, name: str, descriptor: bytes) -> dict[str, Any]:
            return {
                "hidProductID": 1,
                "hidVendorID": 2,
                "hidCountryCode": 0,
                "uuid": hid_uuid,
                "name": name,
                "displayUUID": cls.DISPLAY_ID,
                "hidDescriptor": descriptor,
            }

        hid_devices = [
            hid_dev(cls.HID_TOUCH, "SiQi Touch", cls.touch_descriptor(width, height)),
            hid_dev(cls.HID_KNOB, "SiQi Handlebar Knob", cls.KNOB_DESCRIPTOR),
            hid_dev(cls.HID_MEDIA, "SiQi Media Keys", cls.MEDIA_DESCRIPTOR),
            hid_dev(cls.HID_TELEPHONY, "SiQi Telephony Keys", cls.TELEPHONY_DESCRIPTOR),
        ]

        info: dict[str, Any] = {
            "sourceVersion": "509.11",
            "features": cls.features(config.audio_enabled),
            "statusFlags": 4,
            "model": config.model_name,
            "manufacturer": config.manufacturer,
            "deviceID": device_id,
            "bluetoothIDs": [device_id],
            "name": config.accessory_name,
            "rightHandDrive": False,
            "keepAliveLowPower": False,
            "keepAliveSendStatsAsBody": False,
            "modes": modes_dict,
            "extendedFeatures": ["vocoderInfo", "enhancedRequestCarUI"],
            "displays": [display],
            "hidDevices": hid_devices,
        }

        if night_mode is not None:
            info["nightMode"] = bool(night_mode)

        if oem_icon_png:
            icon_size = cls.standard_square_png_size(oem_icon_png)
            if icon_size is not None:
                info["oemIconVisible"] = True
                info["oemIconLabel"] = config.oem_icon_label
                info["oemIcons"] = [
                    {
                        "imageData": oem_icon_png,
                        "widthPixels": icon_size,
                        "heightPixels": icon_size,
                        "prerendered": True,
                    }
                ]
        return info


# ---------------------------------------------------------------------------
# AirPlay Media Session (UDP NTP Timing + Event TCP + Screen 110 TCP)
# ---------------------------------------------------------------------------


class MediaTimingUDP:
    """AirPlay NTP timing responder on ephemeral UDP port."""

    def __init__(
        self,
        bind_host: str,
        peer_ip: str,
        peer_port: int,
        on_wall_clock_synced: Optional[Callable[..., None]] = None,
    ) -> None:
        self._peer = (peer_ip, peer_port)
        self._origin = time.time() + NTP_EPOCH_OFFSET
        self._mono = time.monotonic()
        self._offset = 0.0
        self._pending: Optional[bytes] = None
        self._on_wall_clock_synced = on_wall_clock_synced
        self._wall_clock_reported = False
        self._stop = threading.Event()

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind((bind_host, 0))
        self._sock.settimeout(0.25)
        self.port = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(target=self._run, name="CarPlayTimingUDP", daemon=True)
        self._thread.start()

    def _now(self) -> float:
        return self._origin + (time.monotonic() - self._mono) + self._offset

    def _maybe_report_wall_clock(self, ntp_ts: float) -> None:
        if self._wall_clock_reported or self._on_wall_clock_synced is None:
            return
        unix_epoch = ntp_ts - NTP_EPOCH_OFFSET
        if MIN_VALID_WALL_CLOCK_EPOCH <= unix_epoch <= MAX_VALID_WALL_CLOCK_EPOCH:
            self._wall_clock_reported = True
            try:
                self._on_wall_clock_synced(unix_epoch, "carplay_ntp")
            except Exception:
                pass

    @staticmethod
    def encode_ntp(ts: float) -> bytes:
        secs = int(ts)
        frac = int((ts - secs) * 4_294_967_296.0) & 0xFFFFFFFF
        return struct.pack(">II", secs & 0xFFFFFFFF, frac)

    @staticmethod
    def decode_ntp(raw: bytes) -> float:
        secs, frac = struct.unpack(">II", raw)
        return secs + frac / 4_294_967_296.0

    def _run(self) -> None:
        last_ping = 0.0
        while not self._stop.is_set():
            now_mono = time.monotonic()
            if self._peer[1] > 0 and (now_mono - last_ping) >= 1.0:
                last_ping = now_mono
                stamp = self.encode_ntp(self._now())
                self._pending = stamp
                try:
                    self._sock.sendto(bytes([0x80, 210, 0, 7]) + bytes(20) + stamp, self._peer)
                except OSError:
                    pass
            try:
                data, addr = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) != 32 or addr[0] != self._peer[0]:
                continue
            if data[1] == 210:
                self._maybe_report_wall_clock(self.decode_ntp(data[24:32]))
                now_enc = self.encode_ntp(self._now())
                resp = bytes([0x80, 211, 0, 7]) + bytes(4) + data[24:32] + now_enc + now_enc
                try:
                    self._sock.sendto(resp, addr)
                except OSError:
                    pass
            elif data[1] == 211 and self._pending is not None and data[8:16] == self._pending:
                t1 = self.decode_ntp(self._pending)
                t2 = self.decode_ntp(data[16:24])
                t3 = self.decode_ntp(data[24:32])
                self._maybe_report_wall_clock(t3)
                t4 = self._now()
                rtt = (t4 - t1) - (t3 - t2)
                if 0.0 <= rtt < 1.0:
                    self._offset += ((t2 - t1) + (t3 - t4)) / 2.0
                self._pending = None

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass


def _tune_tcp_keepalive(
    sock: socket.socket,
    *,
    keepidle_s: int = 4,
    keepintvl_s: int = 2,
    keepcnt: int = 3,
    user_timeout_ms: int = 10000,
) -> None:
    """Enable aggressive TCP dead-peer detection so abrupt Wi-Fi drops never leave zombie sessions."""
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        pass
    for opt_name, val in (
        ("TCP_KEEPIDLE", keepidle_s),
        ("TCP_KEEPINTVL", keepintvl_s),
        ("TCP_KEEPCNT", keepcnt),
        ("TCP_USER_TIMEOUT", user_timeout_ms),
    ):
        opt = getattr(socket, opt_name, None)
        if opt is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, opt, val)
            except OSError:
                pass


class CarPlayMediaSession:
    """Manages AirPlay timing, encrypted event channel (HID/Siri/IDR), and video stream 110."""

    def __init__(
        self,
        bind_host: str,
        secret: bytes,
        peer_ip: str,
        on_video_h264: Callable[[bytes], None],
        on_video_state: Optional[Callable[[bool], None]] = None,
        on_wall_clock_synced: Optional[Callable[..., None]] = None,
        on_event_closed: Optional[Callable[[], None]] = None,
        config: Optional[CarPlayEngineConfig] = None,
        identity: Optional[MFiIdentity] = None,
        device_id: str = "",
        on_route_guidance: Optional[Callable[[RouteGuidanceSnapshot], None]] = None,
        on_device_time_update: Optional[Callable[[float, Optional[int], str], None]] = None,
    ) -> None:
        self._bind_host = bind_host
        self._secret = secret
        self._peer_ip = peer_ip
        self._on_video_h264 = on_video_h264
        self._on_video_state = on_video_state
        self._on_wall_clock_synced = on_wall_clock_synced
        self._on_event_closed = on_event_closed
        self._config = config
        self._identity = identity
        self._device_id = device_id
        self._on_route_guidance = on_route_guidance
        self._on_device_time_update = on_device_time_update
        self._lock = threading.RLock()
        self._closed = False

        self._timing: Optional[MediaTimingUDP] = None
        self._event_srv: Optional[socket.socket] = None
        self._event_sock: Optional[socket.socket] = None
        self._event_cipher: Optional[ControlCipher] = None
        self._event_cseq = 0
        self._pending_night_mode: Optional[bool] = None

        self._video_srv: Optional[socket.socket] = None
        self._video_sock: Optional[socket.socket] = None
        self._screen: Optional[ScreenStream] = None
        self.video_packets = 0
        self.video_bytes = 0
        self.last_video_error = ""

        self._iap_tunnel_srv: Optional[socket.socket] = None
        self._iap_tunnel_sock: Optional[socket.socket] = None
        self._iap_tunnel_decryptor: Optional[DataStreamChaChaDecryptor] = None
        self._iap_tunnel_session: Optional["IAP2TunnelSession"] = None
        self._iap_tunnel_accepted = False
        self._iap_tunnel_error = ""

    @property
    def has_event_channel(self) -> bool:
        with self._lock:
            return self._event_sock is not None and self._event_cipher is not None

    @property
    def is_video_connected(self) -> bool:
        with self._lock:
            return self._video_sock is not None

    @property
    def has_video_stream(self) -> bool:
        with self._lock:
            return self._video_srv is not None or self._video_sock is not None

    def setup(self, body: bytes) -> bytes:
        values = plistlib.loads(body)
        if not isinstance(values, dict):
            raise ProtocolError("SETUP body is not a plist dictionary")
        response: dict[str, Any] = {}
        streams = values.get("streams")
        if isinstance(streams, list):
            replies: list[dict[str, Any]] = []
            for stream in streams:
                stype = int(stream.get("type", -1))
                if stype == STREAM_TYPE_DATA:
                    uuid_str = str(stream.get("clientTypeUUID") or "").strip().upper()
                    if (
                        uuid_str == IAP_DATASTREAM_UUID
                        and self._identity is not None
                        and self._config is not None
                        and HAS_CRYPTOGRAPHY
                        and "seed" in stream
                    ):
                        if self._event_srv is None:
                            raise ProtocolError("iAP DataStream SETUP received before initial SETUP")
                        seed_u64 = int(stream["seed"]) & 0xFFFFFFFFFFFFFFFF
                        read_key = hkdf_sha512(
                            self._secret,
                            f"DataStream-Salt{seed_u64}",
                            "DataStream-Output-Encryption-Key",
                            32,
                        )
                        self._close_iap_tunnel()
                        with self._lock:
                            self._iap_tunnel_decryptor = DataStreamChaChaDecryptor(read_key)
                            self._iap_tunnel_session = IAP2TunnelSession(
                                config=self._config,
                                identity=self._identity,
                                device_id=self._device_id,
                                send_bytes=self.send_iap_message,
                                on_route_guidance=self._on_route_guidance,
                                on_device_time_update=self._on_device_time_update,
                            )
                            self._iap_tunnel_accepted = True
                            self._iap_tunnel_error = ""
                            srv = self._make_tcp_listener()
                            self._iap_tunnel_srv = srv
                            dport = int(srv.getsockname()[1])
                        threading.Thread(
                            target=self._accept_iap_tunnel,
                            args=(srv,),
                            name="CarPlayIapTunnelAccept",
                            daemon=True,
                        ).start()
                        entry: dict[str, Any] = {
                            "type": STREAM_TYPE_DATA,
                            "streamID": 1,
                            "dataPort": dport,
                        }
                        if "streamConnectionID" in stream:
                            entry["streamConnectionID"] = int(stream["streamConnectionID"]) & 0xFFFFFFFFFFFFFFFF
                        replies.append(entry)
                        logger.info("CarPlay type-130 iAP2 tunnel listener ready on port %d", dport)
                    else:
                        logger.info("Ignoring CarPlay DataStream type=%d uuid=%s", stype, uuid_str or "none")
                    continue
                if stype != 110:
                    logger.warning("Ignoring unsupported CarPlay stream type %d (audio_enabled=%s)", stype, False)
                    continue
                if self._event_srv is None:
                    raise ProtocolError("screen stream SETUP received before initial SETUP")
                conn_id = int(stream["streamConnectionID"]) & 0xFFFFFFFFFFFFFFFF
                self._close_video()
                with self._lock:
                    self._screen = ScreenStream(self._secret, conn_id)
                    self.video_packets = 0
                    self.video_bytes = 0
                    srv = self._make_tcp_listener()
                    self._video_srv = srv
                    vport = int(srv.getsockname()[1])
                threading.Thread(
                    target=self._accept_video,
                    args=(srv,),
                    name="CarPlayVideoAccept",
                    daemon=True,
                ).start()
                replies.append({"type": 110, "dataPort": vport})
                logger.info("CarPlay video listener ready on port %d (connID=%d)", vport, conn_id)
            response["streams"] = replies
        else:
            if self._event_srv is not None:
                raise ProtocolError("duplicate initial CarPlay SETUP")
            timing_port = int(values.get("timingPort", 0))
            if not (0 <= timing_port <= 65535):
                raise ProtocolError("invalid timingPort in SETUP")
            self._timing = MediaTimingUDP(
                self._bind_host,
                self._peer_ip,
                timing_port,
                on_wall_clock_synced=self._on_wall_clock_synced,
            )
            srv = self._make_tcp_listener()
            self._event_srv = srv
            eport = int(srv.getsockname()[1])
            threading.Thread(
                target=self._accept_event,
                args=(srv,),
                name="CarPlayEventAccept",
                daemon=True,
            ).start()
            proposed = values.get("features")
            proposed_list = [str(f) for f in proposed] if isinstance(proposed, list) else None
            enabled_features: list[str] = ["viewAreas"]
            if proposed_list is None or "iAPChannel" in proposed_list:
                enabled_features.insert(0, "iAPChannel")
            if (
                self._config is not None
                and self._config.corner_masks
                and proposed_list is not None
                and "cornerMasks" in proposed_list
            ):
                enabled_features.append("cornerMasks")
            response = {
                "eventPort": eport,
                "timingPort": self._timing.port,
                "enabledFeatures": enabled_features,
            }
            logger.info(
                "CarPlay event/timing ready on %d/%d (keys=%s proposed=%s enabled=%s)",
                eport,
                self._timing.port,
                sorted(str(k) for k in values.keys()),
                proposed_list,
                enabled_features,
            )
        return plistlib.dumps(response, fmt=plistlib.FMT_BINARY)

    def teardown(self, body: bytes) -> bool:
        if not body:
            self.stop()
            return True
        try:
            values = plistlib.loads(body)
        except Exception:
            self.stop()
            return True
        streams = values.get("streams") if isinstance(values, dict) else None
        if not isinstance(streams, list):
            self.stop()
            return True
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            stype = int(stream.get("type", -1))
            if stype == 110:
                self._close_video()
            elif stype == STREAM_TYPE_DATA and stream.get("streamID") in (None, 1):
                self._close_iap_tunnel()
        return False

    def press_hid(self, hid_uuid: str, press_report: bytes, release_report: bytes) -> bool:
        if not self._send_command({"type": "hidSendReport", "uuid": hid_uuid, "hidReport": press_report}):
            return False
        self._send_command({"type": "hidSendReport", "uuid": hid_uuid, "hidReport": release_report})
        return True

    def request_siri(self) -> bool:
        if not self._send_command({"type": "requestSiri", "params": {"siriAction": 2}}):
            return False
        self._send_command({"type": "requestSiri", "params": {"siriAction": 3}})
        return True

    def request_keyframe(self) -> bool:
        return self._send_command({"type": "forceKeyFrame"})

    def request_ui(self) -> bool:
        """Ask iPhone to bring CarPlay UI to the main screen (and re-SETUP stream 110 if paused)."""
        sent = self._send_command({"type": "requestUI"})
        if sent:
            logger.info("Sent CarPlay requestUI command to iPhone")
        return sent

    def request_screen_ui(self) -> bool:
        """Release main screen ownership (Untake) and request CarPlay UI (needed on iOS 15/16)."""
        if not self.has_event_channel:
            return False
        untake = self._send_command(
            {
                "type": "changeModes",
                "params": {
                    "resources": [
                        {"resourceID": 1, "transferType": 2},
                    ]
                },
            }
        )
        ui = self._send_command({"type": "requestUI"})
        if untake or ui:
            logger.info("Sent iOS 15/16 screen Untake + requestUI to iPhone")
        return untake or ui

    def send_iap_message(self, data: bytes, timeout_s: float = 5.0) -> bool:
        """Send raw iAP2 link bytes to iPhone over the encrypted AirPlay event channel."""
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        payload = bytes(data)
        while not self._closed:
            if self.has_event_channel:
                return self._send_command({"type": "iAPSendMessage", "params": {"data": payload}})
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        return False

    def get_route_guidance_status(self) -> dict[str, Any]:
        with self._lock:
            sess = self._iap_tunnel_session
            connected = self._iap_tunnel_sock is not None
            accepted = self._iap_tunnel_accepted
            last_err = self._iap_tunnel_error
        base = sess.get_status() if sess is not None else {
            "linked": False,
            "identified": False,
            "authenticated": False,
            "subscribed": False,
            "count_5201": 0,
            "count_5202": 0,
            "count_5204": 0,
            "snapshot": RouteGuidanceSnapshot().to_dict(),
        }
        base["tunnel_accepted"] = accepted
        base["tunnel_connected"] = connected
        base["tunnel_error"] = last_err
        return base

    def set_night_mode(self, night: bool) -> None:
        with self._lock:
            self._pending_night_mode = night
        self._flush_night_mode()

    def _flush_night_mode(self) -> None:
        with self._lock:
            night = self._pending_night_mode
            if night is None or not self.has_event_channel:
                return
        if self._send_command({"type": "setNightMode", "params": {"nightMode": night}}):
            with self._lock:
                self._pending_night_mode = None

    def _send_command(self, command: dict[str, Any]) -> bool:
        notify_lost = False
        with self._lock:
            sock = self._event_sock
            cipher = self._event_cipher
            if sock is None or cipher is None:
                return False
            try:
                body = plistlib.dumps(command, fmt=plistlib.FMT_BINARY)
                self._event_cseq += 1
                header = (
                    f"POST /command RTSP/1.0\r\n"
                    f"Content-Type: application/x-apple-binary-plist\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"CSeq: {self._event_cseq}\r\n\r\n"
                ).encode("utf-8")
                wire = cipher.encrypt(header + body)
                sock.sendall(wire)
                return True
            except OSError as exc:
                logger.warning("CarPlay event command send failed: %s", exc)
                self._close_sock(sock)
                if self._event_sock is sock:
                    self._event_sock = None
                    self._event_cipher = None
                    notify_lost = not self._closed
        if notify_lost and self._on_event_closed is not None:
            try:
                self._on_event_closed()
            except Exception:
                pass
        return False

    def _make_tcp_listener(self) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((self._bind_host, 0))
        s.listen(2)
        return s

    def _accept_event(self, srv: socket.socket) -> None:
        try:
            while not self._closed:
                client, addr = srv.accept()
                if addr[0] != self._peer_ip:
                    self._close_sock(client)
                    continue
                try:
                    client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    client.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xE0)  # WMM AC_VO highest priority for HID
                except OSError:
                    pass
                _tune_tcp_keepalive(client)
                with self._lock:
                    if self._event_sock is not None:
                        self._close_sock(client)
                        continue
                    self._event_sock = client
                    self._event_cipher = ControlCipher(
                        read_key=hkdf_sha512(self._secret, "Events-Salt", "Events-Read-Encryption-Key"),
                        write_key=hkdf_sha512(self._secret, "Events-Salt", "Events-Write-Encryption-Key"),
                    )
                logger.info("CarPlay encrypted event channel connected from %s", addr[0])
                self._flush_night_mode()
                self._event_read_loop(client)
                break
        except OSError:
            pass

    def _event_read_loop(self, client: socket.socket) -> None:
        parser = RTSPParser(allow_responses=True)
        try:
            while not self._closed:
                data = client.recv(16384)
                if not data:
                    if state.cipher is not None and state.media is None:
                        logger.warning(
                            "AirPlay RTSP client %s closed right after Pair-Verify before SETUP "
                            "(on iOS 15/16 this indicates stale cached CarPlay pairing -> Forget Car in Settings > General > CarPlay)",
                            state.peer_ip,
                        )
                    break
                with self._lock:
                    cipher = self._event_cipher
                if cipher is None:
                    break
                plain = cipher.receive(data)
                for req in parser.append(plain):
                    if req.method.startswith("RTSP/") or req.method.startswith("HTTP/"):
                        if req.target != "200":
                            logger.warning("iPhone rejected event command: status=%s cseq=%s", req.target, req.headers.get("cseq"))
                        continue
                    reply = RTSPResponse().encoded(req)
                    with self._lock:
                        if self._event_cipher is not None and self._event_sock is client:
                            client.sendall(self._event_cipher.encrypt(reply))
        except Exception as exc:
            logger.debug("CarPlay event channel closed (%s)", exc)
        finally:
            self._close_sock(client)
            notify_lost = False
            with self._lock:
                if self._event_sock is client:
                    self._event_sock = None
                    self._event_cipher = None
                    notify_lost = not self._closed
            if notify_lost:
                logger.warning(
                    "CarPlay encrypted event channel lost for %s -> tearing down parent RTSP/video session",
                    self._peer_ip,
                )
                if self._on_event_closed is not None:
                    try:
                        self._on_event_closed()
                    except Exception:
                        pass

    def _accept_video(self, srv: socket.socket) -> None:
        try:
            while not self._closed:
                client, addr = srv.accept()
                if addr[0] != self._peer_ip:
                    self._close_sock(client)
                    continue
                try:
                    client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    client.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xA0)  # WMM AC_VI video priority
                except OSError:
                    pass
                _tune_tcp_keepalive(client)
                with self._lock:
                    if self._video_sock is not None:
                        self._close_sock(client)
                        continue
                    self._video_sock = client
                logger.info("CarPlay video stream 110 connected from %s", addr[0])
                if self._on_video_state:
                    self._on_video_state(True)
                threading.Thread(
                    target=self._recover_first_frame,
                    args=(client,),
                    name="CarPlayFirstIDR",
                    daemon=True,
                ).start()
                self._video_read_loop(client)
                break
        except OSError:
            pass

    def _recover_first_frame(self, client: socket.socket) -> None:
        # Proactively ask for an immediate IDR 0.25s after stream 110 opens so iOS 15/16
        # never stalls waiting on a missing initial reference picture.
        time.sleep(0.25)
        with self._lock:
            if self._closed or self._video_sock is not client:
                return
        self.request_keyframe()
        for delay in (1.75, 3.0):
            time.sleep(delay)
            with self._lock:
                if self._closed or self._video_sock is not client or self.video_packets > 0:
                    return
            self.request_keyframe()

    def _video_read_loop(self, client: socket.socket) -> None:
        try:
            while not self._closed:
                chunk = client.recv(65536)
                if not chunk:
                    break
                with self._lock:
                    screen = self._screen
                if screen is None:
                    break
                self.video_bytes += len(chunk)
                for unit in screen.append(chunk):
                    self.video_packets += 1
                    if self.video_packets <= 2:
                        logger.info("Decoded CarPlay H.264 AU #%d (%d bytes)", self.video_packets, len(unit))
                    self._on_video_h264(unit)
        except Exception as exc:
            self.last_video_error = str(exc)
            logger.info(
                "CarPlay video stream 110 ended (%s, packets=%d, bytes=%d)",
                exc,
                self.video_packets,
                self.video_bytes,
            )
        finally:
            if not self.last_video_error:
                logger.info(
                    "CarPlay video stream 110 closed (packets=%d, bytes=%d)",
                    self.video_packets,
                    self.video_bytes,
                )
            self._close_sock(client)
            with self._lock:
                was_active = self._video_sock is client
                if was_active:
                    self._video_sock = None
            if was_active and self._on_video_state:
                self._on_video_state(False)

    def _close_video(self) -> None:
        with self._lock:
            vsrv = self._video_srv
            vsock = self._video_sock
            self._video_srv = None
            self._video_sock = None
            self._screen = None
        self._close_sock(vsrv)
        self._close_sock(vsock)
        if vsock is not None and self._on_video_state:
            self._on_video_state(False)

    def _accept_iap_tunnel(self, srv: socket.socket) -> None:
        try:
            while not self._closed:
                client, addr = srv.accept()
                if addr[0] != self._peer_ip:
                    self._close_sock(client)
                    continue
                try:
                    client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                _tune_tcp_keepalive(client)
                with self._lock:
                    if self._iap_tunnel_sock is not None:
                        self._close_sock(client)
                        continue
                    self._iap_tunnel_sock = client
                    sess = self._iap_tunnel_session
                logger.info("CarPlay type-130 iAP2 tunnel connected from %s", addr[0])
                if sess is not None:
                    threading.Thread(
                        target=self._drive_iap_tunnel_handshake,
                        args=(client, sess),
                        name="CarPlayIapTunnelInit",
                        daemon=True,
                    ).start()
                self._iap_tunnel_read_loop(client)
                break
        except OSError:
            pass

    def _drive_iap_tunnel_handshake(self, client: socket.socket, sess: "IAP2TunnelSession") -> None:
        try:
            sess.start_handshake()
            for _ in range(5):
                time.sleep(0.5)
                with self._lock:
                    still_live = (not self._closed) and (self._iap_tunnel_sock is client)
                if not still_live or sess.linked or sess.closed:
                    return
                sess.send_syn()
        except Exception as exc:
            logger.warning("CarPlay type-130 iAP2 tunnel handshake warning (video unaffected): %s", exc)
            with self._lock:
                self._iap_tunnel_error = str(exc)

    def _iap_tunnel_read_loop(self, client: socket.socket) -> None:
        pkg_buf = bytearray()
        try:
            while not self._closed:
                chunk = client.recv(16384)
                if not chunk:
                    break
                with self._lock:
                    decryptor = self._iap_tunnel_decryptor
                    sess = self._iap_tunnel_session
                if decryptor is None or sess is None:
                    break
                plain = decryptor.receive(chunk)
                if plain:
                    pkg_buf.extend(plain)
                    for iap_bytes in parse_ap_transport_packages(pkg_buf):
                        sess.feed(iap_bytes)
        except Exception as exc:
            logger.warning("CarPlay type-130 iAP2 tunnel ended cleanly (video unaffected): %s", exc)
            with self._lock:
                self._iap_tunnel_error = str(exc)
        finally:
            self._close_sock(client)
            with self._lock:
                if self._iap_tunnel_sock is client:
                    self._iap_tunnel_sock = None
                sess = self._iap_tunnel_session
            if sess is not None:
                sess.close()

    def _close_iap_tunnel(self) -> None:
        with self._lock:
            tsrv = self._iap_tunnel_srv
            tsock = self._iap_tunnel_sock
            tsess = self._iap_tunnel_session
            self._iap_tunnel_srv = None
            self._iap_tunnel_sock = None
            self._iap_tunnel_decryptor = None
            self._iap_tunnel_session = None
        if tsess is not None:
            tsess.close()
        self._close_sock(tsrv)
        self._close_sock(tsock)

    def stop(self) -> None:
        self._closed = True
        self._close_iap_tunnel()
        self._close_video()
        with self._lock:
            timing = self._timing
            esrv = self._event_srv
            esock = self._event_sock
            self._timing = None
            self._event_srv = None
            self._event_sock = None
            self._event_cipher = None
        if timing is not None:
            timing.stop()
        self._close_sock(esrv)
        self._close_sock(esock)

    @staticmethod
    def _close_sock(sock: Optional[socket.socket]) -> None:
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# AirPlay RTSP Server (TCP :7000)
# ---------------------------------------------------------------------------


class AirPlayCarPlayServer:
    """Native AirPlay Wireless CarPlay RTSP server."""

    def __init__(
        self,
        config: CarPlayEngineConfig,
        identity: MFiIdentity,
        credentials: AirPlayCredentialsStore,
        device_id: str,
        oem_icon_png: Optional[bytes],
        on_video_h264: Callable[[bytes], None],
        on_control_connected: Optional[Callable[[str], None]] = None,
        on_video_state: Optional[Callable[[bool], None]] = None,
        on_car_ui_requested: Optional[Callable[[], None]] = None,
        on_disable_bluetooth: Optional[Callable[[], None]] = None,
        on_wall_clock_synced: Optional[Callable[..., None]] = None,
        on_route_guidance: Optional[Callable[[RouteGuidanceSnapshot], None]] = None,
        on_device_time_update: Optional[Callable[[float, Optional[int], str], None]] = None,
    ) -> None:
        self.config = config
        self.identity = identity
        self.credentials = credentials
        self.device_id = device_id
        self.oem_icon_png = oem_icon_png
        self._on_video_h264 = on_video_h264
        self._on_control_connected = on_control_connected
        self._on_video_state = on_video_state
        self._on_car_ui_requested = on_car_ui_requested
        self._on_disable_bluetooth = on_disable_bluetooth
        self._on_wall_clock_synced = on_wall_clock_synced
        self._on_route_guidance = on_route_guidance
        self._on_device_time_update = on_device_time_update

        self._lock = threading.RLock()
        self._running = False
        self._accept_enabled = True
        self._srv: Optional[socket.socket] = None
        self._sessions: dict[int, _RTSPClientState] = {}
        self._night_mode: Optional[bool] = None
        self._rtsp_heartbeat_timeout_s: float = 12.0

    def _abort_session(self, sid: int) -> None:
        """Immediately tear down a single RTSP + media session (e.g. when its event channel dies)."""
        with self._lock:
            st = self._sessions.pop(sid, None)
        if st is None:
            return
        try:
            st.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            st.sock.close()
        except OSError:
            pass
        if st.media is not None:
            st.media.stop()

    def set_accept_connections(self, enabled: bool) -> None:
        with self._lock:
            self._accept_enabled = bool(enabled)

    def disconnect_all_sessions(self) -> int:
        """Actively close all live AirPlay CarPlay RTSP + media sessions (for clean switch to CarLife)."""
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for st in sessions:
            if st.media is not None:
                st.media.stop()
            try:
                st.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                st.sock.close()
            except OSError:
                pass
        if sessions:
            logger.info("Actively disconnected %d AirPlay CarPlay session(s) for mode switch", len(sessions))
        return len(sessions)

    @property
    def port(self) -> int:
        if self._srv is not None:
            return int(self._srv.getsockname()[1])
        return self.config.rtsp_port

    def is_control_connected(self) -> bool:
        with self._lock:
            return len(self._sessions) > 0

    def is_video_connected(self) -> bool:
        with self._lock:
            return any(s.media is not None and s.media.is_video_connected for s in self._sessions.values())

    def has_event_channel(self) -> bool:
        with self._lock:
            return any(s.media is not None and s.media.has_event_channel for s in self._sessions.values())

    def request_carplay_ui(self) -> bool:
        media = self.active_media()
        return media.request_ui() if media is not None else False

    def active_media(self) -> Optional[CarPlayMediaSession]:
        with self._lock:
            for s in self._sessions.values():
                if s.media is not None:
                    return s.media
        return None

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((self.config.bind_host, self.config.rtsp_port))
            srv.listen(8)
            self._srv = srv
            threading.Thread(target=self._accept_loop, name="AirPlayRTSPAccept", daemon=True).start()
            logger.info("AirPlay CarPlay RTSP server listening on %s:%d", self.config.bind_host, self.port)

    def stop(self) -> None:
        with self._lock:
            self._running = False
            srv = self._srv
            self._srv = None
            sessions = list(self._sessions.values())
            self._sessions.clear()
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        for st in sessions:
            if st.media is not None:
                st.media.stop()
            try:
                st.sock.close()
            except OSError:
                pass

    def set_night_mode(self, night: bool) -> None:
        with self._lock:
            self._night_mode = night
            medias = [s.media for s in self._sessions.values() if s.media is not None]
        for media in medias:
            media.set_night_mode(night)

    def request_keyframe(self) -> bool:
        media = self.active_media()
        return media.request_keyframe() if media is not None else False

    def send_key_action(self, action: KeyEventAction) -> bool:
        media = self.active_media()
        if media is None or not media.has_event_channel:
            return False
        knob_up = CarPlayInfoBuilder.knob_report()
        if action == KeyEventAction.UP:
            return media.press_hid(
                CarPlayInfoBuilder.HID_KNOB,
                CarPlayInfoBuilder.knob_report(wheel=-1),
                knob_up,
            )
        if action == KeyEventAction.DOWN:
            return media.press_hid(
                CarPlayInfoBuilder.HID_KNOB,
                CarPlayInfoBuilder.knob_report(wheel=1),
                knob_up,
            )
        if action == KeyEventAction.LEFT:
            return media.press_hid(
                CarPlayInfoBuilder.HID_KNOB,
                CarPlayInfoBuilder.knob_report(x=-1),
                knob_up,
            )
        if action == KeyEventAction.RIGHT:
            return media.press_hid(
                CarPlayInfoBuilder.HID_KNOB,
                CarPlayInfoBuilder.knob_report(x=1),
                knob_up,
            )
        if action == KeyEventAction.OK_SHORT:
            return media.press_hid(
                CarPlayInfoBuilder.HID_KNOB,
                CarPlayInfoBuilder.knob_report(select=True),
                knob_up,
            )
        if action == KeyEventAction.BACK_SHORT:
            return media.press_hid(
                CarPlayInfoBuilder.HID_KNOB,
                CarPlayInfoBuilder.knob_report(back=True),
                knob_up,
            )
        if action == KeyEventAction.HOME:
            return media.press_hid(
                CarPlayInfoBuilder.HID_KNOB,
                CarPlayInfoBuilder.knob_report(home=True),
                knob_up,
            )
        if action == KeyEventAction.SIRI:
            return media.request_siri()
        if action == KeyEventAction.PREV_TRACK:
            return media.press_hid(
                CarPlayInfoBuilder.HID_MEDIA,
                bytes([CarPlayInfoBuilder.MEDIA_PREVIOUS]),
                b"\x00",
            )
        if action == KeyEventAction.NEXT_TRACK:
            return media.press_hid(
                CarPlayInfoBuilder.HID_MEDIA,
                bytes([CarPlayInfoBuilder.MEDIA_NEXT]),
                b"\x00",
            )
        return False

    def _accept_loop(self) -> None:
        srv = self._srv
        while self._running and srv is not None:
            try:
                client, addr = srv.accept()
            except OSError:
                break
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            _tune_tcp_keepalive(client)
            peer_ip = addr[0]
            stale_same_peer: list[_RTSPClientState] = []
            with self._lock:
                if not self._accept_enabled:
                    logger.info("Ignoring incoming AirPlay CarPlay RTSP from %s (CarLife mode locked)", peer_ip)
                    client.close()
                    continue
                for old_sid, old_st in list(self._sessions.items()):
                    if old_st.peer_ip == peer_ip:
                        stale_same_peer.append(old_st)
                        self._sessions.pop(old_sid, None)
                if len(self._sessions) >= 8:
                    client.close()
                    continue
                sid = id(client)
                state = _RTSPClientState(
                    sock=client,
                    peer_ip=peer_ip,
                    setup=PairSetup(
                        self.credentials.identifier,
                        self.credentials.signing_key,
                        self.credentials.save_controller,
                    ),
                    verify=PairVerify(
                        self.credentials.identifier,
                        self.credentials.signing_key,
                        self.credentials.get_controller,
                    ),
                )
                self._sessions[sid] = state
            for old_st in stale_same_peer:
                logger.info("Closing stale CarPlay RTSP session from same peer %s before accepting new one", peer_ip)
                if old_st.media is not None:
                    old_st.media.stop()
                try:
                    old_st.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    old_st.sock.close()
                except OSError:
                    pass
            logger.info("AirPlay CarPlay RTSP connection from %s:%d", peer_ip, addr[1])
            if self._on_control_connected:
                self._on_control_connected(peer_ip)
            threading.Thread(
                target=self._client_loop,
                args=(sid, state),
                name=f"AirPlayRTSP-{peer_ip}",
                daemon=True,
            ).start()

    def _client_loop(self, sid: int, state: "_RTSPClientState") -> None:
        try:
            state.sock.settimeout(self._rtsp_heartbeat_timeout_s if state.recording else 30.0)
            while self._running:
                try:
                    data = state.sock.recv(32768)
                except socket.timeout:
                    if state.recording:
                        logger.warning(
                            "AirPlay RTSP session %s heartbeat timeout (%.0fs without /feedback) -> closing dead CarPlay session",
                            state.peer_ip,
                            self._rtsp_heartbeat_timeout_s,
                        )
                        break
                    continue
                if not data:
                    if state.cipher is not None and state.media is None:
                        logger.warning(
                            "AirPlay RTSP client %s closed right after Pair-Verify before SETUP "
                            "(on iOS 15/16 this indicates stale cached CarPlay pairing -> Forget Car in Settings > General > CarPlay)",
                            state.peer_ip,
                        )
                    break
                buf_in = data
                while True:
                    plain = state.cipher.receive(buf_in) if state.cipher is not None else buf_in
                    reqs = state.parser.append(plain, max_requests=1)
                    if not reqs:
                        break
                    req = reqs[0]
                    resp = self._handle_request(req, state, sid)
                    encoded = resp.encoded(req)
                    wire = state.cipher.encrypt(encoded) if state.cipher is not None else encoded
                    state.sock.sendall(wire)
                    buf_in = b""
                    if state.cipher is None and state.verify.control_keys is not None:
                        rkey, wkey = state.verify.control_keys
                        state.cipher = ControlCipher(rkey, wkey)
                        buf_in = state.parser.take_buffered_data()
                        logger.info("AirPlay Pair-Verify passed (%s); encrypted RTSP active", state.verify.controller_id)
                        if not buf_in:
                            break
        except Exception as exc:
            logger.warning("AirPlay RTSP session %s closed: %s", state.peer_ip, exc)
        finally:
            with self._lock:
                self._sessions.pop(sid, None)
            if state.media is not None:
                state.media.stop()
                state.media = None
            try:
                state.sock.close()
            except OSError:
                pass
            logger.info("AirPlay RTSP client %s disconnected", state.peer_ip)

    def _handle_request(
        self,
        request: RTSPRequest,
        state: "_RTSPClientState",
        sid: int = 0,
    ) -> RTSPResponse:
        path = request.target.split("?", 1)[0]
        if not (request.method == "POST" and path == "/feedback"):
            logger.info("RTSP %s %s (%dB)", request.method, path, len(request.body))

        if request.method in ("OPTIONS", "SET_PARAMETER"):
            return RTSPResponse()

        if request.method == "POST" and path == "/pair-setup":
            if state.cipher is not None:
                raise ProtocolError("pair-setup received after encryption enabled")
            body = state.setup.handle(request.body)
            if state.setup.complete:
                logger.info("AirPlay Pair-Setup completed")
            return RTSPResponse(body=body, content_type="application/pairing+tlv8")

        if request.method == "POST" and path == "/pair-verify":
            if state.cipher is not None:
                raise ProtocolError("pair-verify received after encryption enabled")
            body = state.verify.handle(request.body)
            return RTSPResponse(body=body, content_type="application/pairing+tlv8")

        if request.method in ("GET", "POST") and path == "/info":
            info = CarPlayInfoBuilder.build(
                self.config,
                self.device_id,
                self.oem_icon_png,
                night_mode=self._night_mode,
            )
            return RTSPResponse(
                body=plistlib.dumps(info, fmt=plistlib.FMT_BINARY),
                content_type="application/x-apple-binary-plist",
            )

        if request.method == "POST" and path == "/auth-setup":
            body = MFiSAP.respond(request.body, self.identity)
            state.authenticated = True
            logger.info("AirPlay MFiSAP /auth-setup response sent")
            return RTSPResponse(body=body)

        if request.method == "SETUP":
            if state.cipher is None or not state.authenticated or state.verify.media_secret is None:
                raise ProtocolError("SETUP received before Pair-Verify + MFiSAP authentication")
            if state.media is None:
                state.media = CarPlayMediaSession(
                    bind_host=self.config.bind_host,
                    secret=state.verify.media_secret,
                    peer_ip=state.peer_ip,
                    on_video_h264=self._on_video_h264,
                    on_video_state=self._on_video_state,
                    on_wall_clock_synced=self._on_wall_clock_synced,
                    on_event_closed=(lambda s=sid: self._abort_session(s)) if sid else None,
                    config=self.config,
                    identity=self.identity,
                    device_id=self.device_id,
                    on_route_guidance=self._on_route_guidance,
                    on_device_time_update=self._on_device_time_update,
                )
                if self._night_mode is not None:
                    state.media.set_night_mode(self._night_mode)
            reply = state.media.setup(request.body)
            return RTSPResponse(body=reply, content_type="application/x-apple-binary-plist")

        if request.method == "RECORD":
            if state.media is None:
                raise ProtocolError("RECORD received before SETUP")
            state.recording = True
            try:
                state.sock.settimeout(self._rtsp_heartbeat_timeout_s)
            except OSError:
                pass
            logger.info("AirPlay CarPlay RECORD accepted; streaming active")
            media_ref = state.media

            def _ios15_screen_wake() -> None:
                for delay_s in (0.35, 1.45):
                    time.sleep(delay_s)
                    if media_ref._closed or state.media is not media_ref:
                        return
                    if media_ref.has_event_channel and not media_ref.has_video_stream:
                        media_ref.request_screen_ui()

            threading.Thread(target=_ios15_screen_wake, name="CarPlayIos15Wake", daemon=True).start()
            return RTSPResponse()

        if request.method == "POST" and path == "/feedback":
            return RTSPResponse()

        if request.method == "POST" and path == "/command":
            if state.cipher is None:
                raise ProtocolError("command received before encryption enabled")
            if request.body:
                try:
                    cmd = plistlib.loads(request.body)
                    if isinstance(cmd, dict):
                        ctype = cmd.get("type")
                        if ctype == "modesChanged":
                            logger.info("CarPlay RTSP /command type=modesChanged params=%s", cmd.get("params"))
                        else:
                            logger.info("CarPlay RTSP /command type=%s", ctype)
                        if ctype == "requestUI" and self._on_car_ui_requested is not None:
                            params = cmd.get("params") if isinstance(cmd.get("params"), dict) else {}
                            url = params.get("url")
                            if not isinstance(url, str) or not url.startswith("videoplayback"):
                                threading.Thread(
                                    target=self._on_car_ui_requested,
                                    name="CarPlayRequestUI",
                                    daemon=True,
                                ).start()
                        elif (
                            isinstance(ctype, str)
                            and ctype.lower() in ("disablebluetooth", "disable-bluetooth")
                            and self._on_disable_bluetooth is not None
                        ):
                            logger.info("CarPlay Wi-Fi handoff complete (%s) -> disconnecting bootstrap Bluetooth", ctype)
                            threading.Thread(
                                target=self._on_disable_bluetooth,
                                name="CarPlayDisableBT",
                                daemon=True,
                            ).start()
                except Exception:
                    pass
            return RTSPResponse()

        if request.method == "TEARDOWN":
            if state.media is not None and state.media.teardown(request.body):
                state.media = None
                logger.info("AirPlay CarPlay media session torn down")
            return RTSPResponse()

        return RTSPResponse(status=501, reason="Not Implemented")


@dataclass
class _RTSPClientState:
    sock: socket.socket
    peer_ip: str
    setup: PairSetup
    verify: PairVerify
    parser: RTSPParser = field(default_factory=RTSPParser)
    authenticated: bool = False
    recording: bool = False
    cipher: Optional[ControlCipher] = None
    media: Optional[CarPlayMediaSession] = None


# ---------------------------------------------------------------------------
# iAP2 Framing, Messages & Handshake State Machine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IAP2Packet:
    PRESENCE = bytes([0xFF, 0x55, 0x02, 0x00, 0xEE, 0x10])

    control: int
    sequence: int
    acknowledgement: int
    session: int
    payload: bytes = b""

    @staticmethod
    def checksum(data: bytes) -> int:
        return (-sum(data)) & 0xFF

    def encoded(self) -> bytes:
        count = 9 + (0 if not self.payload else len(self.payload) + 1)
        if count > 65535:
            raise ProtocolError("iAP2 packet exceeds 65535 bytes")
        hdr = struct.pack(
            ">BBHBBBB",
            0xFF,
            0x5A,
            count,
            self.control & 0xFF,
            self.sequence & 0xFF,
            self.acknowledgement & 0xFF,
            self.session & 0xFF,
        )
        out = bytearray(hdr)
        out.append(self.checksum(hdr))
        if self.payload:
            out.extend(self.payload)
            out.append(self.checksum(self.payload))
        return bytes(out)


class IAP2Parser:
    def __init__(self) -> None:
        self._buf = bytearray()

    def append(self, data: bytes) -> list[tuple[str, Optional[IAP2Packet]]]:
        if len(self._buf) + len(data) > 131072:
            raise ProtocolError("iAP2 input buffer limit exceeded")
        self._buf.extend(data)
        events: list[tuple[str, Optional[IAP2Packet]]] = []
        while len(self._buf) >= 2:
            if self._buf[:2] == b"\xff\x55":
                if len(self._buf) < 6:
                    break
                if bytes(self._buf[:6]) != IAP2Packet.PRESENCE:
                    raise ProtocolError("invalid iAP2 presence signature")
                del self._buf[:6]
                events.append(("presence", None))
                continue
            if self._buf[:2] != b"\xff\x5a":
                raise ProtocolError(f"invalid iAP2 sync bytes {bytes(self._buf[:2]).hex()}")
            if len(self._buf) < 9:
                break
            length = struct.unpack_from(">H", self._buf, 2)[0]
            if length < 9 or length == 10:
                raise ProtocolError(f"invalid iAP2 packet length {length}")
            if IAP2Packet.checksum(bytes(self._buf[:9])) != 0:
                raise ProtocolError("iAP2 header checksum mismatch")
            if len(self._buf) < length:
                break
            payload = bytes(self._buf[9 : length - 1]) if length > 9 else b""
            if length > 9 and IAP2Packet.checksum(payload) != self._buf[length - 1]:
                raise ProtocolError("iAP2 payload checksum mismatch")
            pkt = IAP2Packet(
                control=self._buf[4],
                sequence=self._buf[5],
                acknowledgement=self._buf[6],
                session=self._buf[7],
                payload=payload,
            )
            del self._buf[:length]
            events.append(("packet", pkt))
        return events


@dataclass(frozen=True)
class IAP2Parameter:
    id: int
    value: bytes

    def encoded(self) -> bytes:
        if len(self.value) > 65531:
            raise ProtocolError("iAP2 parameter exceeds limit")
        return struct.pack(">HH", len(self.value) + 4, self.id) + self.value

    @classmethod
    def parse(cls, data: bytes) -> list["IAP2Parameter"]:
        out: list[IAP2Parameter] = []
        offset = 0
        n = len(data)
        while offset < n:
            if offset + 4 > n:
                raise ProtocolError("truncated iAP2 parameter header")
            plen, pid = struct.unpack_from(">HH", data, offset)
            if plen < 4 or offset + plen > n:
                raise ProtocolError("invalid iAP2 parameter length")
            out.append(cls(pid, data[offset + 4 : offset + plen]))
            offset += plen
        return out


@dataclass(frozen=True)
class IAP2Message:
    id: int
    parameters: list[IAP2Parameter] = field(default_factory=list)

    def encoded(self) -> bytes:
        body = b"".join(p.encoded() for p in self.parameters)
        if len(body) > 65529:
            raise ProtocolError("iAP2 control message exceeds limit")
        return struct.pack(">BBHH", 0x40, 0x40, len(body) + 6, self.id) + body

    @classmethod
    def parse(cls, data: bytes) -> "IAP2Message":
        if len(data) < 6 or data[:2] != b"\x40\x40":
            raise ProtocolError("invalid iAP2 control message header")
        total, mid = struct.unpack_from(">HH", data, 2)
        if total != len(data):
            raise ProtocolError("iAP2 control message length mismatch")
        return cls(mid, IAP2Parameter.parse(data[6:]))


def parse_iap2_device_time_update(
    params: list["IAP2Parameter"],
) -> Optional[tuple[float, Optional[int]]]:
    """Parse Apple iAP2 DeviceTimeUpdate (0x4E0B) into (utc_epoch_s, tz_offset_min).

    Standard iAP2 DeviceTimeUpdate parameters:
      - param 0: TimeInSecondsSince1970 (uint64 BE seconds; also handles ms or uint32)
      - param 1: TimeZoneOffset (int16 BE minutes from UTC, e.g. +480 for UTC+8)
      - param 2: DaylightSavingsOffset (uint8 minutes, e.g. 0 or 60)
    """
    epoch_s: Optional[float] = None
    tz_min: Optional[int] = None
    dst_min: int = 0
    for p in params:
        val = p.value
        if p.id == 0:
            raw_t: Optional[int] = None
            if len(val) == 8:
                raw_t = struct.unpack(">Q", val)[0]
            elif len(val) == 4:
                raw_t = struct.unpack(">I", val)[0]
            if raw_t is not None:
                cand = float(raw_t) / 1000.0 if raw_t > 1_000_000_000_000 else float(raw_t)
                if MIN_VALID_WALL_CLOCK_EPOCH <= cand <= MAX_VALID_WALL_CLOCK_EPOCH:
                    epoch_s = cand
        elif p.id == 1:
            raw_tz: Optional[int] = None
            if len(val) == 2:
                raw_tz = struct.unpack(">h", val)[0]
            elif len(val) == 4:
                raw_tz = struct.unpack(">i", val)[0]
            if raw_tz is not None and -720 <= raw_tz <= 840:
                tz_min = int(raw_tz)
        elif p.id == 2 and len(val) == 1:
            dst_min = int(val[0])
    if epoch_s is None:
        return None
    if tz_min is not None and 0 < dst_min <= 120 and -720 <= (tz_min + dst_min) <= 840:
        tz_min += dst_min
    return epoch_s, tz_min


class AccessoryMessages:
    @staticmethod
    def _string(pid: int, value: str) -> IAP2Parameter:
        return IAP2Parameter(pid, value.encode("utf-8") + b"\x00")

    @staticmethod
    def _group(pid: int, params: list[IAP2Parameter]) -> IAP2Parameter:
        return IAP2Parameter(pid, b"".join(p.encoded() for p in params))

    @classmethod
    def identification(
        cls,
        name: str,
        device_id: str,
        *,
        include_time_update: bool = True,
    ) -> IAP2Message:
        parts = device_id.split(":")
        if len(parts) != 6:
            raise ProtocolError(f"invalid accessory device ID {device_id!r}")
        mac = bytes(int(p, 16) for p in parts)
        rx_msgs = bytes([0x43, 0x00, 0x4E, 0x0B]) if include_time_update else bytes([0x43, 0x00])
        fields = [
            cls._string(0, name),
            cls._string(1, "CP-Receiver-1"),
            cls._string(2, "Kove"),
            cls._string(3, "SN450RR01"),
            cls._string(4, "1.0.0"),
            cls._string(5, "1.0.0"),
            IAP2Parameter(6, bytes([0x43, 0x01])),
            IAP2Parameter(7, rx_msgs),
            IAP2Parameter(8, bytes([0x00])),
            IAP2Parameter(9, bytes([0x00, 0x00])),
            cls._string(12, "en"),
            cls._string(13, "en"),
            cls._group(16, [
                IAP2Parameter(0, bytes([0x00, 0x01])),
                cls._string(1, "USBHost"),
                IAP2Parameter(2, b""),
                IAP2Parameter(3, bytes([0x01])),
                IAP2Parameter(4, b""),
            ]),
            cls._group(17, [
                IAP2Parameter(0, bytes([0x00, 0x02])),
                cls._string(1, "Bluetooth"),
                IAP2Parameter(2, b""),
                IAP2Parameter(3, mac),
            ]),
            cls._group(24, [
                IAP2Parameter(0, bytes([0x00, 0x03])),
                cls._string(1, "WiFiCarPlay"),
                IAP2Parameter(2, b""),
                IAP2Parameter(4, b""),
            ]),
        ]
        return IAP2Message(0x1D01, fields)

    @classmethod
    def start_session(
        cls,
        *,
        address: str,
        port: int,
        device_id: str,
        ssid: Optional[str] = None,
        password: str = "",
        channel: int = 36,
    ) -> IAP2Message:
        fields = [cls._group(0, [cls._string(0, address)])]
        if ssid is not None:
            ssid_b = ssid.encode("utf-8")
            pwd_b = password.encode("utf-8")
            if not (1 <= len(ssid_b) <= 32) or "\x00" in ssid:
                raise ProtocolError("invalid Wi-Fi SSID")
            if pwd_b and (not (8 <= len(pwd_b) <= 63) or "\x00" in password):
                raise ProtocolError("invalid Wi-Fi password")
            if not (1 <= channel <= 196):
                raise ProtocolError("invalid Wi-Fi channel")
            fields.append(
                cls._group(1, [
                    cls._string(0, ssid),
                    cls._string(1, password),
                    IAP2Parameter(2, bytes([channel & 0xFF])),
                    cls._string(3, address),
                    IAP2Parameter(4, bytes([0 if not password else 2])),
                ])
            )
        fields.extend([
            IAP2Parameter(2, struct.pack(">I", port)),
            cls._string(3, device_id),
            cls._string(4, ""),
            cls._string(5, "509.11"),
        ])
        return IAP2Message(0x4301, fields)

    @classmethod
    def tunnel_identification(
        cls,
        name: str,
        device_id: str,
        wifi_ssid: str,
        *,
        omitted_sent: frozenset[int] = frozenset(),
        omitted_recv: frozenset[int] = frozenset(),
    ) -> IAP2Message:
        """Identification for AirPlay type-130 runtime iAP2 tunnel (declares RouteGuidance)."""
        parts = device_id.split(":")
        if len(parts) != 6:
            raise ProtocolError(f"invalid accessory device ID {device_id!r}")
        mac = bytes(int(p, 16) for p in parts)
        sent_ids = [
            mid for mid in (0xAA01, 0xAA03, 0x5200, 0x5203, 0x4301, 0x5703) if mid not in omitted_sent
        ]
        recv_ids = [
            mid
            for mid in (
                0xAA00,
                0xAA02,
                0xAA04,
                0xAA05,
                0x5201,
                0x5202,
                0x5204,
                0x4E0B,
                0x4300,
                0x4E0D,
                0x4E0E,
                0x5702,
            )
            if mid not in omitted_recv
        ]
        sent_bytes = b"".join(struct.pack(">H", mid) for mid in sent_ids)
        recv_bytes = b"".join(struct.pack(">H", mid) for mid in recv_ids)
        clean_ssid = (wifi_ssid or name or "SiQi-CarPlay").strip()
        fields = [
            cls._string(0, name),
            cls._string(1, "CP-Receiver-1"),
            cls._string(2, "Kove"),
            cls._string(3, "SN450RR01"),
            cls._string(4, "1.0.0"),
            cls._string(5, "1.0.0"),
            IAP2Parameter(6, sent_bytes),
            IAP2Parameter(7, recv_bytes),
            IAP2Parameter(8, bytes([0x00])),
            IAP2Parameter(9, bytes([0x00, 0x14])),
            cls._string(12, "en"),
            cls._string(13, "en"),
            cls._group(17, [
                IAP2Parameter(0, bytes([0x00, 0x00])),
                cls._string(1, "Bluetooth"),
                IAP2Parameter(2, b""),
                IAP2Parameter(3, mac),
                cls._string(4, "Bluetooth"),
                IAP2Parameter(5, b""),
            ]),
            cls._group(24, [
                IAP2Parameter(0, bytes([0x00, 0x01])),
                cls._string(1, clean_ssid),
                IAP2Parameter(2, b""),
                IAP2Parameter(3, bytes([0x00, 0x01])),
                IAP2Parameter(4, b""),
                IAP2Parameter(5, b""),
            ]),
            cls._group(30, [
                IAP2Parameter(0, bytes([0x00, 0x2A])),  # Component ID 42
                cls._string(1, "RouteGuidance"),
                IAP2Parameter(2, bytes([0x00, 0x40])),  # MaxCurrentRoadNameLength (64)
                IAP2Parameter(4, bytes([0x00, 0x40])),  # MaxAfterManeuverRoadNameLength (64)
                IAP2Parameter(6, bytes([0x00, 0x08])),  # MaxManeuverStorageCapacity (8)
                IAP2Parameter(7, bytes([0x00, 0x40])),  # MaxLaneGuidanceDescriptionLength (64)
                IAP2Parameter(8, bytes([0x00, 0x08])),  # MaxLaneGuidanceStorageCapacity (8)
            ]),
        ]
        return IAP2Message(0x1D01, fields)

    @staticmethod
    def start_route_guidance_updates(component_id: int = 42) -> IAP2Message:
        return IAP2Message(
            0x5200,
            [
                IAP2Parameter(0, struct.pack(">H", component_id)),
                IAP2Parameter(1, b""),
                IAP2Parameter(2, b""),
            ],
        )

    @staticmethod
    def stop_route_guidance_updates(component_id: int = 42) -> IAP2Message:
        return IAP2Message(
            0x5203,
            [IAP2Parameter(0, struct.pack(">H", component_id))],
        )


class IAP2Session:
    """Protocol state machine driving iAP2 link, MFi auth, identification, and CarPlay handoff."""

    SYN_PAYLOAD = bytes([1, 5, 8, 0, 7, 0xD0, 0, 0xFA, 3, 3, 1, 0, 1])

    def __init__(
        self,
        *,
        config: CarPlayEngineConfig,
        identity: MFiIdentity,
        device_id: str,
        send_bytes: Callable[[bytes], None],
        is_rtsp_connected: Callable[[], bool] = lambda: False,
        on_device_time_update: Optional[Callable[[float, Optional[int], str], None]] = None,
    ) -> None:
        self.config = config
        self.identity = identity
        self.device_id = device_id
        self._send_bytes = send_bytes
        self._is_rtsp_connected = is_rtsp_connected
        self._on_device_time_update = on_device_time_update

        self._parser = IAP2Parser()
        self._msg_buf = bytearray()
        self.linked = False
        self.authenticated = False
        self.identified = False
        self.session_requested = False
        self._last_start_session_at: float = 0.0
        self._last_wireless_avail: Optional[int] = None
        self._include_time_update = True
        self._id_retried_minimal = False
        self.sequence = 0x10
        self.acknowledgement = 0
        self._last_payload_seq: Optional[int] = None
        self.session_id = 1
        self._closed = False

    def start_handshake(self) -> None:
        """Send iAP2 detect presence + initial SYN packet."""
        self._send_bytes(IAP2Packet.PRESENCE)
        self.send_syn()

    def send_syn(self) -> None:
        if self._closed or self.linked:
            return
        syn = IAP2Packet(
            control=0x80,
            sequence=self.sequence,
            acknowledgement=0,
            session=0,
            payload=self.SYN_PAYLOAD,
        )
        self._send_bytes(syn.encoded())

    def send_start_session(self) -> None:
        msg = AccessoryMessages.start_session(
            address=self.config.advertise_ip,
            port=self.config.rtsp_port,
            device_id=self.device_id,
            ssid=self.config.wifi_ssid,
            password=self.config.wifi_password,
            channel=self.config.wifi_channel,
        )
        self._send_message(msg)
        self.session_requested = True
        self._last_start_session_at = time.monotonic()
        logger.info(
            "iAP2 0x4301 StartSession sent -> %s:%d (SSID=%s ch=%d)",
            self.config.advertise_ip,
            self.config.rtsp_port,
            self.config.wifi_ssid,
            self.config.wifi_channel,
        )

    def feed(self, data: bytes) -> None:
        if self._closed:
            return
        for kind, pkt in self._parser.append(data):
            if kind == "presence":
                logger.info("iAP2 received presence response from iPhone")
                if not self.linked:
                    self.send_syn()
                continue
            assert pkt is not None
            self.acknowledgement = pkt.sequence
            if pkt.control & 0x20:
                self._closed = True
                raise ProtocolError("iPhone sent iAP2 RST (0x20)")
            if pkt.control & 0x80:
                if len(pkt.payload) < 13:
                    raise ProtocolError("iAP2 SYN+ACK payload too short")
                self.session_id = pkt.payload[10]
                self.linked = True
                self._send_ack()
                logger.info("iAP2 link established (session=%d)", self.session_id)
                continue
            if not self.linked or pkt.session != self.session_id or not pkt.payload:
                continue
            self._send_ack()
            if self._last_payload_seq == pkt.sequence:
                continue
            self._last_payload_seq = pkt.sequence
            if len(self._msg_buf) + len(pkt.payload) > 65535:
                raise ProtocolError("iAP2 control message reassembly overflow")
            self._msg_buf.extend(pkt.payload)
            while len(self._msg_buf) >= 6:
                mlen = struct.unpack_from(">H", self._msg_buf, 2)[0]
                if mlen < 6:
                    raise ProtocolError("invalid iAP2 control message length")
                if len(self._msg_buf) < mlen:
                    break
                raw_msg = bytes(self._msg_buf[:mlen])
                del self._msg_buf[:mlen]
                msg = IAP2Message.parse(raw_msg)
                self._handle_message(msg)
                if self._closed:
                    return

    def _send_ack(self) -> None:
        ack = IAP2Packet(
            control=0x40,
            sequence=self.sequence,
            acknowledgement=self.acknowledgement,
            session=0,
        )
        self._send_bytes(ack.encoded())

    def _send_message(self, msg: IAP2Message) -> None:
        self.sequence = (self.sequence + 1) & 0xFF
        pkt = IAP2Packet(
            control=0x40,
            sequence=self.sequence,
            acknowledgement=self.acknowledgement,
            session=self.session_id,
            payload=msg.encoded(),
        )
        self._send_bytes(pkt.encoded())
        logger.debug("iAP2 TX message 0x%04X", msg.id)

    def _handle_message(self, msg: IAP2Message) -> None:
        logger.info("iAP2 RX message 0x%04X (%d params)", msg.id, len(msg.parameters))
        if msg.id == 0xAA00:
            self._send_message(
                IAP2Message(0xAA01, [IAP2Parameter(0, self.identity.certificate_chain)])
            )
            return
        if msg.id == 0xAA02:
            challenge = next((p.value for p in msg.parameters if p.id == 0), None)
            if challenge is None:
                raise ProtocolError("0xAA02 missing challenge parameter")
            sig = self.identity.sign(challenge)
            self._send_message(IAP2Message(0xAA03, [IAP2Parameter(0, sig)]))
            return
        if msg.id == 0xAA04:
            self._closed = True
            raise ProtocolError("iPhone rejected MFi authentication (0xAA04)")
        if msg.id == 0xAA05:
            self.authenticated = True
            logger.info("iAP2 MFi authentication succeeded (0xAA05)")
            return
        if msg.id == 0x1D00:
            id_msg = AccessoryMessages.identification(
                name=self.config.accessory_name,
                device_id=self.device_id,
                include_time_update=self._include_time_update,
            )
            self._send_message(id_msg)
            return
        if msg.id == 0x1D02:
            self.identified = True
            logger.info("iAP2 accessory identification accepted (0x1D02)")
            return
        if msg.id == 0x1D03:
            if self._include_time_update and not self._id_retried_minimal:
                logger.warning(
                    "iPhone rejected 0x1D01 with 0x4E0B (0x1D03) -> retrying minimal 0x1D01 (0x4300 only)"
                )
                self._include_time_update = False
                self._id_retried_minimal = True
                self._send_message(
                    AccessoryMessages.identification(
                        name=self.config.accessory_name,
                        device_id=self.device_id,
                        include_time_update=False,
                    )
                )
                return
            self._closed = True
            raise ProtocolError("iPhone rejected accessory identification (0x1D03)")
        if msg.id == 0x4E0B:
            raw_dump = [(p.id, p.value.hex()) for p in msg.parameters]
            parsed = parse_iap2_device_time_update(msg.parameters)
            if parsed is not None:
                epoch_s, tz_min = parsed
                logger.info(
                    "iAP2 DeviceTimeUpdate (0x4E0B) synced clock: epoch=%.0f tz_offset_min=%s raw=%s",
                    epoch_s,
                    tz_min,
                    raw_dump,
                )
                if self._on_device_time_update is not None:
                    try:
                        self._on_device_time_update(epoch_s, tz_min, "iap2_time")
                    except Exception as exc:
                        logger.debug("iAP2 DeviceTimeUpdate callback error: %s", exc)
            else:
                logger.info("iAP2 DeviceTimeUpdate (0x4E0B) unparsed payload: raw=%s", raw_dump)
            return
        if msg.id == 0x4300:
            if not (self.authenticated and self.identified):
                raise ProtocolError("received 0x4300 before auth/identification")
            t0: Optional[int] = None
            t1: Optional[int] = None
            group_desc: list[str] = []
            for grp in msg.parameters:
                try:
                    nested = IAP2Parameter.parse(grp.value)
                    ndesc = ",".join(f"p{p.id}={p.value.hex()}" for p in nested)
                    group_desc.append(f"g{grp.id}{{{ndesc}}}")
                    val0 = next((p.value[0] for p in nested if p.id == 0 and p.value), None)
                    if val0 is not None:
                        if grp.id == 0:
                            t0 = int(val0)
                        elif grp.id == 1:
                            t1 = int(val0)
                except Exception:
                    group_desc.append(f"g{grp.id}={grp.value.hex()}")
            logger.info(
                "iAP2 0x4300 CarPlay availability: t0=%s t1=%s raw=[%s]",
                t0,
                t1,
                " ".join(group_desc),
            )
            prev_t1 = self._last_wireless_avail
            self._last_wireless_avail = t1
            if self._is_rtsp_connected():
                return
            now = time.monotonic()
            # Debounce duplicate 0x4300 arriving 100ms apart unless wireless availability just flipped 0 -> 1
            flipped_avail = prev_t1 == 0 and t1 is not None and t1 != 0
            if self.session_requested and not flipped_avail and (now - self._last_start_session_at) < 0.8:
                return
            self.send_start_session()
            return


class IAP2TunnelSession:
    """iAP2 session over AirPlay type-130 DataStream tunnel for RouteGuidance (0x5200-0x5204)."""

    # Zero-ack configuration matching Apple/DiPlay runtime tunnel:
    # version=1, maxOutgoing=4, maxLength=65535, retxTimeout=0, ackTimeout=0, maxRetx=0, maxAcks=0,
    # session 10 (control, version 2)
    TUNNEL_SYN_PAYLOAD = bytes([1, 4, 0xFF, 0xFF, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 10, 0, 2])
    _AUTH_IDS = frozenset({0xAA00, 0xAA01, 0xAA02, 0xAA03, 0xAA04, 0xAA05})

    def __init__(
        self,
        *,
        config: CarPlayEngineConfig,
        identity: MFiIdentity,
        device_id: str,
        send_bytes: Callable[[bytes], Any],
        on_route_guidance: Optional[Callable[[RouteGuidanceSnapshot], None]] = None,
        on_device_time_update: Optional[Callable[[float, Optional[int], str], None]] = None,
        route_guidance: Optional[RouteGuidanceState] = None,
    ) -> None:
        self.config = config
        self.identity = identity
        self.device_id = device_id
        self._send_bytes = send_bytes
        self._on_route_guidance = on_route_guidance
        self._on_device_time_update = on_device_time_update
        self.route_guidance = route_guidance or RouteGuidanceState()

        self._lock = threading.Lock()
        self._parser = IAP2Parser()
        self._msg_buf = bytearray()
        self.linked = False
        self.authenticated = False
        self.identified = False
        self.subscribed = False
        self.sequence = 99
        self.acknowledgement = 0
        self._last_payload_seq: Optional[int] = None
        self._peer_syn_seq: Optional[int] = None
        self._peer_syn_payload: Optional[bytes] = None
        self._peer_max_acks = 0
        self.session_id = 10
        self.closed = False
        self._omitted_sent: frozenset[int] = frozenset()
        self._omitted_recv: frozenset[int] = frozenset()
        self._id_retried = False

    def start_handshake(self) -> None:
        """Initiate the iAP2 runtime tunnel link (presence marker + zero-ack SYN)."""
        with self._lock:
            if self.closed or self.linked:
                return
        self._send_bytes(IAP2Packet.PRESENCE)
        self.send_syn()

    def send_syn(self) -> None:
        with self._lock:
            if self.closed or self.linked:
                return
            seq = self.sequence
        syn = IAP2Packet(
            control=0x80,
            sequence=seq,
            acknowledgement=0,
            session=0,
            payload=self.TUNNEL_SYN_PAYLOAD,
        )
        self._send_bytes(syn.encoded())

    def close(self) -> None:
        was_active = False
        with self._lock:
            if self.closed:
                return
            self.closed = True
            was_active = self.route_guidance.clear()
        if was_active and self._on_route_guidance is not None:
            try:
                self._on_route_guidance(RouteGuidanceSnapshot(active=False))
            except Exception:
                pass

    def get_status(self) -> dict[str, Any]:
        diag = self.route_guidance.get_diagnostics()
        return {
            "linked": self.linked,
            "identified": self.identified,
            "authenticated": self.authenticated,
            "subscribed": self.subscribed,
            **diag,
        }

    def feed(self, data: bytes) -> None:
        with self._lock:
            if self.closed or not data:
                return
            events = self._parser.append(data)
        for kind, pkt in events:
            if kind == "presence":
                if not self.linked:
                    self.send_syn()
                continue
            assert pkt is not None
            if pkt.control & 0x10:
                logger.info("CarPlay iAP2 tunnel received peer RST (0x10)")
                self.close()
                return
            self.acknowledgement = pkt.sequence
            if pkt.control & 0x80:
                if len(pkt.payload) < 13:
                    logger.warning("CarPlay iAP2 tunnel SYN+ACK payload too short (%dB)", len(pkt.payload))
                    return
                if not self.linked:
                    self._peer_max_acks = int(pkt.payload[9])
                    self.session_id = int(pkt.payload[10])
                    self._peer_syn_seq = pkt.sequence
                    self._peer_syn_payload = bytes(pkt.payload)
                    self.linked = True
                    self._send_ack()
                    logger.info(
                        "CarPlay iAP2 tunnel link established (session=%d maxAcks=%d)",
                        self.session_id,
                        self._peer_max_acks,
                    )
                elif pkt.sequence == self._peer_syn_seq and pkt.payload == self._peer_syn_payload:
                    self._send_ack()
                continue
            if not self.linked or pkt.session != self.session_id or not pkt.payload:
                continue
            if self._peer_max_acks > 0:
                self._send_ack()
            if self._last_payload_seq == pkt.sequence:
                continue
            self._last_payload_seq = pkt.sequence
            if len(self._msg_buf) + len(pkt.payload) > 65535:
                logger.warning("CarPlay iAP2 tunnel control reassembly overflow -> closing tunnel")
                self.close()
                return
            self._msg_buf.extend(pkt.payload)
            while len(self._msg_buf) >= 6:
                mlen = struct.unpack_from(">H", self._msg_buf, 2)[0]
                if mlen < 6:
                    logger.warning("CarPlay iAP2 tunnel invalid message len=%d -> closing tunnel", mlen)
                    self.close()
                    return
                if len(self._msg_buf) < mlen:
                    break
                raw_msg = bytes(self._msg_buf[:mlen])
                del self._msg_buf[:mlen]
                msg = IAP2Message.parse(raw_msg)
                self._handle_message(msg)
                if self.closed:
                    return

    def _send_ack(self) -> None:
        with self._lock:
            seq = self.sequence
            ack_seq = self.acknowledgement
        ack = IAP2Packet(
            control=0x40,
            sequence=seq,
            acknowledgement=ack_seq,
            session=0,
        )
        self._send_bytes(ack.encoded())

    def _send_message(self, msg: IAP2Message) -> None:
        with self._lock:
            if self.closed:
                return
            self.sequence = (self.sequence + 1) & 0xFF
            seq = self.sequence
            ack_seq = self.acknowledgement
            sid = self.session_id
        pkt = IAP2Packet(
            control=0x40,
            sequence=seq,
            acknowledgement=ack_seq,
            session=sid,
            payload=msg.encoded(),
        )
        self._send_bytes(pkt.encoded())

    def _send_identification(self) -> None:
        msg = AccessoryMessages.tunnel_identification(
            self.config.accessory_name,
            self.device_id,
            self.config.wifi_ssid,
            omitted_sent=self._omitted_sent,
            omitted_recv=self._omitted_recv,
        )
        self._send_message(msg)

    def _maybe_subscribe(self) -> None:
        if self.identified and self.authenticated and not self.subscribed and not self.closed:
            self._send_message(AccessoryMessages.start_route_guidance_updates(component_id=42))
            self.subscribed = True
            logger.info("CarPlay iAP2 tunnel subscribed to RouteGuidance (0x5200)")

    @staticmethod
    def _parse_rejected_ids(params: list[IAP2Parameter], pid: int) -> set[int]:
        ids: set[int] = set()
        for p in params:
            if p.id != pid or len(p.value) % 2 != 0:
                continue
            for off in range(0, len(p.value), 2):
                ids.add(struct.unpack_from(">H", p.value, off)[0])
        return ids

    def _handle_message(self, msg: IAP2Message) -> None:
        if msg.id not in (0x5201, 0x5202, 0x5204):
            logger.info("CarPlay iAP2 tunnel RX message 0x%04X (%d params)", msg.id, len(msg.parameters))
        if msg.id == 0xAA00:
            self._send_message(IAP2Message(0xAA01, [IAP2Parameter(0, self.identity.certificate_chain)]))
            return
        if msg.id == 0xAA02:
            challenge = next((p.value for p in msg.parameters if p.id == 0), None)
            if challenge is None:
                logger.warning("CarPlay iAP2 tunnel 0xAA02 missing challenge")
                self.close()
                return
            sig = self.identity.sign(challenge)
            self._send_message(IAP2Message(0xAA03, [IAP2Parameter(0, sig)]))
            return
        if msg.id == 0xAA04:
            logger.warning("CarPlay iAP2 tunnel MFi auth failed (0xAA04)")
            self.close()
            return
        if msg.id == 0xAA05:
            self.authenticated = True
            self._maybe_subscribe()
            return
        if msg.id == 0x1D00:
            self._send_identification()
            return
        if msg.id == 0x1D02:
            self.identified = True
            self._maybe_subscribe()
            return
        if msg.id == 0x1D03:
            if not self._id_retried:
                bad_sent = self._parse_rejected_ids(msg.parameters, 6) - self._AUTH_IDS
                bad_recv = self._parse_rejected_ids(msg.parameters, 7) - self._AUTH_IDS
                if bad_sent or bad_recv:
                    self._id_retried = True
                    self._omitted_sent = frozenset(bad_sent)
                    self._omitted_recv = frozenset(bad_recv)
                    logger.warning(
                        "CarPlay iAP2 tunnel 0x1D03 rejected sent=%s recv=%s -> retrying",
                        [f"0x{x:04x}" for x in sorted(bad_sent)],
                        [f"0x{x:04x}" for x in sorted(bad_recv)],
                    )
                    self._send_identification()
                    return
            logger.warning("CarPlay iAP2 tunnel identification rejected (0x1D03)")
            self.close()
            return
        if msg.id == 0x4E0B:
            parsed = parse_iap2_device_time_update(msg.parameters)
            if parsed is not None and self._on_device_time_update is not None:
                epoch_s, tz_min = parsed
                try:
                    self._on_device_time_update(epoch_s, tz_min, "iap2_tunnel_time")
                except Exception:
                    pass
            return
        if msg.id in (0x5201, 0x5202, 0x5204):
            snap = self.route_guidance.accept_message(msg.id, msg.parameters)
            if snap is not None and self._on_route_guidance is not None:
                try:
                    self._on_route_guidance(snap)
                except Exception as exc:
                    logger.debug("on_route_guidance callback error: %s", exc)
            return


# ---------------------------------------------------------------------------
# Minimal Pure-Python Bluetooth HFP-HF (0x111E) SLC Responder (No SCO Audio)
# ---------------------------------------------------------------------------


class HFPHandsFreeSession:
    """Minimal Bluetooth HFP 1.5+ Hands-Free SLC AT responder so Android stays connected.

    Android (vivo Jovi InCar / Xiaomi CarWith / OPPO Car+ / Baidu CarLife+) refuses to keep
    Bluetooth connected — and disables the 'Next' button in car-link wizards — unless the
    head unit advertises HFP-HF (0x111E) and completes the 4-command AT SLC handshake:
      AT+BRSF=0 -> AT+CIND=? -> AT+CIND? -> AT+CMER=3,0,0,1.
    We intentionally advertise HF features=0 and NEVER open a Bluetooth SCO audio socket,
    so the rider's helmet intercom / phone media audio is never hijacked.
    """

    SLC_COMMANDS: tuple[bytes, ...] = (
        b"AT+BRSF=0\r",
        b"AT+CIND=?\r",
        b"AT+CIND?\r",
        b"AT+CMER=3,0,0,1\r",
    )

    def __init__(
        self,
        raw_fd: int,
        device_label: str,
        *,
        stop_evt: threading.Event,
        cancel_evt: threading.Event,
        cmd_timeout_s: float = 2.5,
        on_slc_established: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.raw_fd = raw_fd
        self.device_label = device_label
        self._stop_evt = stop_evt
        self._cancel_evt = cancel_evt
        self._cmd_timeout_s = cmd_timeout_s
        self._on_slc_established = on_slc_established
        self.slc_established = False
        self.ag_features: Optional[int] = None
        self._rx_buf = bytearray()

    def _write_all(self, data: bytes) -> None:
        view = memoryview(data)
        sent = 0
        while sent < len(data):
            n = os.write(self.raw_fd, view[sent:])
            if n <= 0:
                raise OSError("HFP RFCOMM write returned 0")
            sent += n

    def _read_lines(self, timeout_s: float) -> Optional[list[str]]:
        """Read available bytes within timeout_s; return None on EOF or stop/cancel."""
        if self._stop_evt.is_set() or self._cancel_evt.is_set():
            return None
        rlist, _, _ = select.select([self.raw_fd], [], [], timeout_s)
        if self._stop_evt.is_set() or self._cancel_evt.is_set():
            return None
        if not rlist:
            return []
        chunk = os.read(self.raw_fd, 2048)
        if not chunk:
            return None
        self._rx_buf.extend(chunk)
        lines: list[str] = []
        while True:
            cr = self._rx_buf.find(b"\r")
            lf = self._rx_buf.find(b"\n")
            if cr == -1 and lf == -1:
                break
            sep = min(idx for idx in (cr, lf) if idx != -1)
            raw_line = bytes(self._rx_buf[:sep]).strip()
            del self._rx_buf[: sep + 1]
            if raw_line:
                lines.append(raw_line.decode("ascii", errors="replace"))
        return lines

    def _send_and_wait_ok(self, cmd: bytes) -> bool:
        self._write_all(cmd)
        deadline = time.monotonic() + self._cmd_timeout_s
        while not self._stop_evt.is_set() and not self._cancel_evt.is_set():
            rem = deadline - time.monotonic()
            if rem <= 0:
                logger.debug("HFP-HF %s timeout waiting OK for %s", self.device_label, cmd.strip().decode("ascii", "ignore"))
                return False
            lines = self._read_lines(min(0.2, rem))
            if lines is None:
                return False
            for line in lines:
                upper = line.upper()
                if upper.startswith("+BRSF:"):
                    try:
                        self.ag_features = int(line.split(":", 1)[1].strip().split()[0])
                    except (ValueError, IndexError):
                        pass
                logger.debug("HFP-HF %s << %s", self.device_label, line)
                if upper == "OK":
                    return True
                if upper == "ERROR" or upper.startswith("+CME ERROR"):
                    logger.debug("HFP-HF %s command %s returned %s", self.device_label, cmd.strip(), line)
                    return False
        return False

    def run(self) -> bool:
        """Complete HFP SLC handshake and hold RFCOMM open until peer closes or cancelled."""
        try:
            # Brief settle so Android HeadsetStateMachine finishes transitioning into Connecting
            if self._stop_evt.wait(0.05) or self._cancel_evt.is_set():
                return False
            ok_steps = 0
            for cmd in self.SLC_COMMANDS:
                if self._stop_evt.is_set() or self._cancel_evt.is_set():
                    return False
                if self._send_and_wait_ok(cmd):
                    ok_steps += 1
                else:
                    # Continue remaining steps unless the link actually closed
                    if self._stop_evt.is_set() or self._cancel_evt.is_set():
                        return False
            self.slc_established = ok_steps >= 3
            logger.info(
                "BlueZ HFP-HF SLC %s for %s (ok=%d/%d, ag_features=%s; audio stays on helmet/phone)",
                "ESTABLISHED" if self.slc_established else "PARTIAL",
                self.device_label,
                ok_steps,
                len(self.SLC_COMMANDS),
                self.ag_features,
            )
            if self.slc_established and self._on_slc_established is not None:
                try:
                    self._on_slc_established(self.device_label)
                except Exception:
                    pass
            # Keep RFCOMM socket open and drain AG URCs (+CIEV, +VGS, RING) cleanly without opening SCO
            while not self._stop_evt.is_set() and not self._cancel_evt.is_set():
                lines = self._read_lines(0.25)
                if lines is None:
                    break
                for line in lines:
                    logger.debug("HFP-HF %s URC << %s", self.device_label, line)
            return self.slc_established
        except OSError as exc:
            logger.info("BlueZ HFP-HF session %s ended: %s", self.device_label, exc)
            return self.slc_established


# ---------------------------------------------------------------------------
# BlueZ D-Bus Bluetooth iAP2 + HFP-HF RFCOMM & Headless Auto-Pair Server
# ---------------------------------------------------------------------------


def classify_paired_device_type(uuids: set[str] | list[str] | tuple[str, ...]) -> str:
    """Classify a BlueZ paired phone as 'carplay' (iPhone with iAP2 UUID) or 'carlife' (Android)."""
    lowered = {str(u).lower() for u in uuids}
    return "carplay" if IAP2_IPHONE_UUID in lowered else "carlife"


def select_auto_reconnect_targets(
    devices: list[dict[str, Any]],
    *,
    preferred_mode: str,
    preferred_address: Optional[str] = None,
    fallback_active: bool = False,
    attempt: int = 1,
) -> tuple[str, list[dict[str, Any]]]:
    """Choose which paired phone(s) to dial next, supporting boot fallback across iOS & Android."""
    cp_devs: list[dict[str, Any]] = []
    cl_hfp_devs: list[dict[str, Any]] = []
    cl_other_devs: list[dict[str, Any]] = []
    for d in devices:
        uuids = {str(u).lower() for u in (d.get("uuids") or ())}
        if IAP2_IPHONE_UUID in uuids:
            cp_devs.append(d)
        elif not uuids:
            # Uncached UUIDs could be either OS -> include in preferred pool
            if preferred_mode == "carlife":
                cl_other_devs.append(d)
            else:
                cp_devs.append(d)
        elif HFP_AG_UUID in uuids:
            cl_hfp_devs.append(d)
        else:
            # Non-iAP2 paired Android device whose HFP-AG UUID wasn't cached yet
            cl_other_devs.append(d)
    cl_devs = cl_hfp_devs + cl_other_devs

    pref_addr = preferred_address.upper() if preferred_address else None

    def _prioritize(pool: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not pref_addr:
            return pool
        exact = [d for d in pool if str(d.get("address", "")).upper() == pref_addr]
        rest = [d for d in pool if str(d.get("address", "")).upper() != pref_addr]
        return exact + rest

    pref_mode = "carlife" if preferred_mode == "carlife" else "carplay"
    alt_mode = "carplay" if pref_mode == "carlife" else "carlife"
    pref_pool = _prioritize(cl_devs if pref_mode == "carlife" else cp_devs)
    alt_pool = _prioritize(cp_devs if pref_mode == "carlife" else cl_devs)

    if fallback_active and alt_pool:
        if not pref_pool or (attempt % 2 == 1):
            return alt_mode, alt_pool
    return pref_mode, pref_pool


class BluetoothIAP2Server:
    """BlueZ D-Bus ProfileManager1 (iAP2 + HFP-HF + SPP) + DisplayYesNo Agent1."""

    def __init__(
        self,
        *,
        config: CarPlayEngineConfig,
        identity: MFiIdentity,
        device_id: str,
        is_rtsp_connected: Callable[[], bool],
        is_carlife_connected: Optional[Callable[[], bool]] = None,
        on_device_id_resolved: Optional[Callable[[str], None]] = None,
        on_hfp_connected: Optional[Callable[[str], None]] = None,
        on_fallback_widened: Optional[Callable[[], None]] = None,
        on_wall_clock_synced: Optional[Callable[..., None]] = None,
        on_local_time_synced: Optional[
            Callable[[tuple[int, int, int, int, int, int], Optional[int], str], None]
        ] = None,
        on_bt_handoff_done: Optional[Callable[[], None]] = None,
        on_bt_reclaim: Optional[Callable[[], None]] = None,
        on_refresh_avahi: Optional[Callable[[], None]] = None,
        boot_fallback_delay_s: float = 12.0,
    ) -> None:
        self.config = config
        self.identity = identity
        self.device_id = device_id
        self._adapter_name = sanitize_bt_adapter(getattr(config, "bluetooth_adapter", "hci0"))
        self._adapter_path = f"/org/bluez/{self._adapter_name}"
        self._is_rtsp_connected = is_rtsp_connected
        self._is_carlife_connected = is_carlife_connected or (lambda: False)
        self._on_device_id_resolved = on_device_id_resolved
        self._on_hfp_connected = on_hfp_connected
        self._on_fallback_widened = on_fallback_widened
        self._on_wall_clock_synced = on_wall_clock_synced
        self._on_local_time_synced = on_local_time_synced
        self._on_bt_handoff_done = on_bt_handoff_done
        self._on_bt_reclaim = on_bt_reclaim
        self._on_refresh_avahi = on_refresh_avahi
        self._cluster_ble_mac = ""
        self._boot_fallback_delay_s = max(3.0, float(boot_fallback_delay_s))

        self._stop_evt = threading.Event()
        self._reconnect_evt = threading.Event()
        self._bt_switching_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._mainloop: Any = None
        self._bus: Any = None
        self._active_rfcomm_lock = threading.Lock()
        self._active_rfcomm_devices: set[str] = set()
        self._dialing_devices: set[str] = set()
        self._last_dial_end_s: dict[str, float] = {}
        self._handoff_recycle_counts: dict[str, int] = {}
        self._active_rfcomm_cancels: list[threading.Event] = []
        self._active_hfp_cancels: dict[str, threading.Event] = {}
        self._hfp_slc_since: dict[str, float] = {}
        self._active_spp_cancels: dict[str, threading.Event] = {}
        self._cts_read_lock = threading.Lock()
        self._cts_reading_devices: set[str] = set()
        self._bt_restart_lock = threading.Lock()
        self._last_bt_restart_s: Optional[float] = None
        self._consecutive_bt_restarts: int = 0
        self._bt_sync_lock = threading.Lock()
        self._bt_sync_timer: Optional[threading.Timer] = None
        self._auto_reconnect_enabled = True
        self._bt_reconnect_mode = "carplay"  # "carplay" (dial iAP2 iPhone) | "carlife" (dial HFP-AG Android)
        self._boot_fallback_enabled = False
        self._fallback_active = False
        self._mode_started_at = time.monotonic()
        self._preferred_device_address: Optional[str] = None
        self.ready = False
        self.last_error: str = ""
        self.init_attempts: int = 0

    @staticmethod
    def _disable_exit_on_disconnect(bus: Any) -> None:
        """Disable libdbus exit_on_disconnect so closing a private SystemBus NEVER calls _exit(1).

        Without this, closing Cycle #1's private bus after bluetooth.service restarts leaves a
        queued org.freedesktop.DBus.Local.Disconnected signal on GLib's default GMainContext; the
        moment Cycle #2 enters GLib.MainLoop().run(), libdbus calls _exit(1), killing
        siqi-relay.service and dropping PhotoMOS / TCP 15456 (kicking the cluster out of fullscreen).
        """
        if bus is not None and hasattr(bus, "set_exit_on_disconnect"):
            try:
                bus.set_exit_on_disconnect(False)
            except Exception:
                pass

    @classmethod
    @contextlib.contextmanager
    def _open_private_bus(cls) -> Iterator[Any]:
        """Open a thread-isolated private SystemBus so worker threads never touch GLib's D-Bus connection."""
        import dbus

        pbus = dbus.SystemBus(private=True)
        cls._disable_exit_on_disconnect(pbus)
        try:
            yield pbus
        finally:
            try:
                pbus.close()
            except Exception:
                pass

    @property
    def hfp_connected(self) -> bool:
        with self._active_rfcomm_lock:
            return bool(self._active_hfp_cancels)

    def start(self) -> None:
        if not self.config.bluetooth_enabled:
            logger.info("BluetoothIAP2Server disabled by configuration")
            return
        try:
            import dbus  # noqa: F401
            import dbus.mainloop.glib  # noqa: F401
            import dbus.service  # noqa: F401
            from gi.repository import GLib  # noqa: F401
        except ImportError as exc:
            logger.info("BlueZ D-Bus bindings unavailable (%s); Bluetooth iAP2 skipped", exc)
            return

        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_dbus_loop, name="BlueZ-iAP2", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._reconnect_evt.set()
        with self._bt_sync_lock:
            if self._bt_sync_timer is not None:
                self._bt_sync_timer.cancel()
                self._bt_sync_timer = None
        with self._active_rfcomm_lock:
            all_cancels = (
                list(self._active_rfcomm_cancels)
                + list(self._active_hfp_cancels.values())
                + list(self._active_spp_cancels.values())
            )
        for ev in all_cancels:
            ev.set()
        loop = self._mainloop
        if loop is not None:
            try:
                loop.quit()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        self.ready = False

    def _run_dbus_loop(self) -> None:
        import dbus
        import dbus.mainloop.glib
        import dbus.service
        from gi.repository import GLib

        if hasattr(dbus.mainloop.glib, "threads_init"):
            try:
                dbus.mainloop.glib.threads_init()
            except Exception:
                pass

        server_ref = self

        class AutoPairAgent(dbus.service.Object):
            def __init__(self, conn: Any, path: str, on_released: Callable[[str], None]) -> None:
                super().__init__(conn, path)
                self._on_released = on_released

            @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
            def Release(self) -> None:
                logger.info("BlueZ AutoPairAgent released")
                self._on_released("AutoPairAgent")

            @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
            def AuthorizeService(self, device: str, uuid_str: str) -> None:
                logger.info("BlueZ AuthorizeService %s uuid=%s -> ALLOW", device, uuid_str)
                threading.Thread(target=server_ref._trust_device, args=(str(device),), daemon=True).start()

            @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="s")
            def RequestPinCode(self, device: str) -> str:
                logger.info("BlueZ RequestPinCode %s -> 0000", device)
                threading.Thread(target=server_ref._trust_device, args=(str(device),), daemon=True).start()
                return "0000"

            @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="u")
            def RequestPasskey(self, device: str) -> int:
                logger.info("BlueZ RequestPasskey %s -> 000000", device)
                threading.Thread(target=server_ref._trust_device, args=(str(device),), daemon=True).start()
                return dbus.UInt32(0)

            @dbus.service.method("org.bluez.Agent1", in_signature="ouq", out_signature="")
            def DisplayPasskey(self, device: str, passkey: int, entered: int) -> None:
                logger.info("BlueZ DisplayPasskey %s passkey=%06d", device, int(passkey))

            @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
            def DisplayPinCode(self, device: str, pincode: str) -> None:
                logger.info("BlueZ DisplayPinCode %s pin=%s", device, pincode)

            @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="")
            def RequestConfirmation(self, device: str, passkey: int) -> None:
                logger.info("BlueZ RequestConfirmation %s passkey=%06d -> AUTO ACCEPT", device, int(passkey))
                threading.Thread(target=server_ref._trust_device, args=(str(device),), daemon=True).start()

            @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="")
            def RequestAuthorization(self, device: str) -> None:
                logger.info("BlueZ RequestAuthorization %s -> AUTO ACCEPT", device)
                threading.Thread(target=server_ref._trust_device, args=(str(device),), daemon=True).start()

            @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
            def Cancel(self) -> None:
                logger.info("BlueZ pairing request cancelled")

        class IAP2Profile(dbus.service.Object):
            def __init__(self, conn: Any, path: str, role_name: str, on_released: Callable[[str], None]) -> None:
                super().__init__(conn, path)
                self._role_name = role_name
                self._on_released = on_released

            @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
            def Release(self) -> None:
                logger.info("BlueZ iAP2 profile (%s) released", self._role_name)
                self._on_released(f"IAP2Profile-{self._role_name}")

            @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}", out_signature="")
            def NewConnection(self, device: str, fd: Any, properties: dict[str, Any]) -> None:
                raw_fd = fd.take()
                dev_path = str(device)
                logger.info("BlueZ iAP2 (%s) NewConnection from %s fd=%d", self._role_name, dev_path, raw_fd)
                threading.Thread(target=server_ref._trust_device, args=(dev_path,), daemon=True).start()
                threading.Thread(
                    target=server_ref._handle_rfcomm_fd,
                    args=(dev_path, raw_fd),
                    name=f"IAP2-RFCOMM-{self._role_name}",
                    daemon=True,
                ).start()

            @dbus.service.method("org.bluez.Profile1", in_signature="o", out_signature="")
            def RequestDisconnection(self, device: str) -> None:
                logger.info("BlueZ iAP2 (%s) RequestDisconnection %s", self._role_name, device)

        class HFPHandsFreeProfile(dbus.service.Object):
            @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
            def Release(self) -> None:
                logger.info("BlueZ HFP-HF profile released")

            @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}", out_signature="")
            def NewConnection(self, device: str, fd: Any, properties: dict[str, Any]) -> None:
                raw_fd = fd.take()
                dev_path = str(device)
                logger.info("BlueZ HFP-HF NewConnection from %s fd=%d", dev_path, raw_fd)
                threading.Thread(target=server_ref._trust_device, args=(dev_path,), daemon=True).start()
                threading.Thread(
                    target=server_ref._handle_hfp_fd,
                    args=(dev_path, raw_fd),
                    name="BT-HFP-HF",
                    daemon=True,
                ).start()

            @dbus.service.method("org.bluez.Profile1", in_signature="o", out_signature="")
            def RequestDisconnection(self, device: str) -> None:
                dev_path = str(device)
                logger.info("BlueZ HFP-HF RequestDisconnection %s", dev_path)
                server_ref._cancel_hfp_device(dev_path)

        class SPPKeepAliveProfile(dbus.service.Object):
            @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
            def Release(self) -> None:
                logger.info("BlueZ SPP profile released")

            @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}", out_signature="")
            def NewConnection(self, device: str, fd: Any, properties: dict[str, Any]) -> None:
                raw_fd = fd.take()
                dev_path = str(device)
                logger.info("BlueZ SPP NewConnection from %s fd=%d", dev_path, raw_fd)
                threading.Thread(target=server_ref._trust_device, args=(dev_path,), daemon=True).start()
                threading.Thread(
                    target=server_ref._handle_spp_fd,
                    args=(dev_path, raw_fd),
                    name="BT-SPP",
                    daemon=True,
                ).start()

            @dbus.service.method("org.bluez.Profile1", in_signature="o", out_signature="")
            def RequestDisconnection(self, device: str) -> None:
                dev_path = str(device)
                logger.info("BlueZ SPP RequestDisconnection %s", dev_path)
                server_ref._cancel_spp_device(dev_path)

        while not self._stop_evt.is_set():
            cycle_stop = threading.Event()
            reconnect_thread: Optional[threading.Thread] = None
            exported_objs: list[Any] = []
            bus: Any = None
            mainloop: Any = None
            self.init_attempts += 1

            def _request_cycle_restart(reason: str) -> None:
                if self._stop_evt.is_set():
                    return
                self.last_error = reason
                logger.warning("BlueZ D-Bus cycle restart requested (%s)", reason)
                if mainloop is not None:
                    try:
                        mainloop.quit()
                    except Exception:
                        pass

            try:
                dbus_loop = dbus.mainloop.glib.DBusGMainLoop()
                bus = dbus.SystemBus(private=True, mainloop=dbus_loop)
                self._disable_exit_on_disconnect(bus)
                self._bus = bus

                self._wait_and_configure_adapter(bus)
                if self._stop_evt.is_set():
                    break

                agent_path = "/siqi/bt/agent"
                self._agent = AutoPairAgent(bus, agent_path, _request_cycle_restart)
                exported_objs.append(self._agent)
                agent_mgr = dbus.Interface(
                    bus.get_object("org.bluez", "/org/bluez"),
                    "org.bluez.AgentManager1",
                )
                # DisplayYesNo enables standard Numeric Comparison SSP (auto-confirmed by RequestConfirmation)
                # so BOTH iPhone CarPlay AND Android CarLife/CarWith/Car+/Jovi pair without PIN-mismatch errors!
                agent_mgr.RegisterAgent(agent_path, "DisplayYesNo")
                agent_mgr.RequestDefaultAgent(agent_path)

                prof_mgr = dbus.Interface(
                    bus.get_object("org.bluez", "/org/bluez"),
                    "org.bluez.ProfileManager1",
                )
                srv_path = "/siqi/bt/iap2_server"
                self._iap2_srv_profile = IAP2Profile(bus, srv_path, "server", _request_cycle_restart)
                exported_objs.append(self._iap2_srv_profile)
                prof_mgr.RegisterProfile(
                    srv_path,
                    IAP2_ACCESSORY_UUID,
                    {
                        "Name": "iAP2",
                        "Role": "server",
                        "Channel": dbus.UInt16(23),
                        "RequireAuthentication": dbus.Boolean(False),
                        "RequireAuthorization": dbus.Boolean(False),
                        "AutoConnect": dbus.Boolean(True),
                    },
                )

                cli_path = "/siqi/bt/iap2_client"
                self._iap2_cli_profile = IAP2Profile(bus, cli_path, "client", _request_cycle_restart)
                exported_objs.append(self._iap2_cli_profile)
                prof_mgr.RegisterProfile(
                    cli_path,
                    IAP2_IPHONE_UUID,
                    {
                        "Name": "iAP2-Client",
                        "Role": "client",
                        "RequireAuthentication": dbus.Boolean(False),
                        "RequireAuthorization": dbus.Boolean(False),
                        "AutoConnect": dbus.Boolean(True),
                    },
                )

                # Register standard Bluetooth HFP Hands-Free (0x111E) car-kit profile so Android phones
                # (vivo Jovi InCar / Xiaomi CarWith / OPPO Car+ / Baidu CarLife+) stay connected after
                # pairing and unlock the "Next" step in car-link setup wizards!
                hfp_ok = False
                try:
                    hfp_path = "/siqi/bt/hfp_hf"
                    self._hfp_profile = HFPHandsFreeProfile(bus, hfp_path)
                    exported_objs.append(self._hfp_profile)
                    prof_mgr.RegisterProfile(
                        hfp_path,
                        HFP_HF_UUID,
                        {
                            "Name": "Hands-Free",
                            "Version": dbus.UInt16(0x0107),
                            "Features": dbus.UInt16(0x0000),
                            "Channel": dbus.UInt16(7),
                            "RequireAuthentication": dbus.Boolean(False),
                            "RequireAuthorization": dbus.Boolean(False),
                            "AutoConnect": dbus.Boolean(False),
                        },
                    )
                    hfp_ok = True
                except Exception as exc:
                    logger.warning("BlueZ HFP-HF profile registration skipped: %s", exc)

                # Register passive SPP (0x1101) server for Android car-link apps that probe SPP
                spp_ok = False
                try:
                    spp_path = "/siqi/bt/spp_server"
                    self._spp_profile = SPPKeepAliveProfile(bus, spp_path)
                    exported_objs.append(self._spp_profile)
                    prof_mgr.RegisterProfile(
                        spp_path,
                        SPP_UUID,
                        {
                            "Name": "Serial Port",
                            "Role": "server",
                            "Channel": dbus.UInt16(25),
                            "RequireAuthentication": dbus.Boolean(False),
                            "RequireAuthorization": dbus.Boolean(False),
                            "AutoConnect": dbus.Boolean(False),
                        },
                    )
                    spp_ok = True
                except Exception as exc:
                    logger.debug("BlueZ SPP profile registration skipped: %s", exc)

                def on_props_changed(
                    interface: str,
                    changed: dict[str, Any],
                    _invalidated: list[str],
                    path: Optional[str] = None,
                ) -> None:
                    if interface != "org.bluez.Device1" or not path:
                        return
                    # Persist /var/lib/bluetooth after Paired, Bonded, ServicesResolved, or UUIDs update
                    # (debounced 2.2s so bluetoothd finishes flushing [LinkKey], Trusted=true, and Services=UUIDs!)
                    # Never trust or persist an unpaired transient device on bare Connected=True.
                    persist_triggers = [
                        k for k in ("Paired", "Bonded", "ServicesResolved", "UUIDs") if changed.get(k)
                    ]
                    if persist_triggers:
                        if changed.get("Paired") or changed.get("Bonded"):
                            threading.Thread(
                                target=self._trust_device, args=(str(path),), daemon=True
                            ).start()
                        self._schedule_bt_persist("+".join(persist_triggers))
                    if changed.get("Connected") or changed.get("Paired") or changed.get("ServicesResolved"):
                        threading.Thread(
                            target=self._on_device_connected_fallback,
                            args=(str(path),),
                            name="BTProfileFallbackDial",
                            daemon=True,
                        ).start()
                    if changed.get("ServicesResolved"):
                        self._schedule_bt_cts_read(str(path))

                def on_name_owner_changed(name: str, old_owner: str, new_owner: str) -> None:
                    if str(name) == "org.bluez" and old_owner and old_owner != new_owner:
                        _request_cycle_restart(f"org.bluez restarted ({old_owner} -> {new_owner})")

                bus.add_signal_receiver(
                    on_props_changed,
                    dbus_interface="org.freedesktop.DBus.Properties",
                    signal_name="PropertiesChanged",
                    path_keyword="path",
                )
                bus.add_signal_receiver(
                    on_name_owner_changed,
                    dbus_interface="org.freedesktop.DBus",
                    signal_name="NameOwnerChanged",
                    arg0="org.bluez",
                )

                self.last_error = ""
                self.ready = True
                logger.info(
                    "BlueZ profiles ready (cycle #%d): alias=%s device_id=%s iAP2=ok hfp_hf=%s spp=%s",
                    self.init_attempts,
                    self.config.accessory_name,
                    self.device_id,
                    "ok" if hfp_ok else "skip",
                    "ok" if spp_ok else "skip",
                )
                try:
                    self._cleanup_unpaired_ghost_devices(bus)
                    self._sync_unpersisted_bt_keys_on_startup()
                except Exception as exc:
                    logger.warning("Startup BT housekeeping skipped: %s", exc)

                reconnect_thread = threading.Thread(
                    target=self._auto_reconnect_loop,
                    args=(cycle_stop,),
                    name="BTAutoReconnect",
                    daemon=True,
                )
                reconnect_thread.start()

                mainloop = GLib.MainLoop()
                self._mainloop = mainloop
                mainloop.run()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.error("BlueZ iAP2 D-Bus server error (cycle #%d): %s", self.init_attempts, self.last_error)
            finally:
                self.ready = False
                self._mainloop = None
                cycle_stop.set()
                self._reconnect_evt.set()
                if reconnect_thread is not None and reconnect_thread.is_alive():
                    reconnect_thread.join(timeout=2.0)
                for obj in exported_objs:
                    try:
                        obj.remove_from_connection()
                    except Exception:
                        pass
                if bus is not None:
                    try:
                        bus.close()
                    except Exception:
                        pass
                self._bus = None

            if not self._stop_evt.is_set():
                logger.info("BlueZ D-Bus server retrying in 2.0s...")
                self._stop_evt.wait(2.0)

    def _is_hci_healthy(self) -> bool:
        """Verify local HCI controller actually answers HCI commands (catches AIC8800D80 UART lockups)."""
        if sys.platform != "linux":
            return True
        try:
            res = subprocess.run(
                ["hciconfig", self._adapter_name, "-a"],
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
            )
        except FileNotFoundError:
            return True
        except subprocess.TimeoutExpired:
            logger.warning("Bluetooth health check timed out on %s (UART likely wedged)", self._adapter_name)
            return False
        except Exception:
            return True
        if res.returncode != 0:
            return False
        out = res.stdout or ""
        if "UP RUNNING" not in out or "BD Address:" not in out or "00:00:00:00:00:00" in out:
            return False
        return True

    def _wait_hci_mac_ready(self, timeout_s: float = 3.5) -> bool:
        """Wait for HCI UART adapter to expose a non-zero BD Address after siqi-bt-hci.service restart."""
        if sys.platform != "linux":
            return True
        deadline = time.monotonic() + max(0.5, timeout_s)
        while not self._stop_evt.is_set() and time.monotonic() < deadline:
            try:
                subprocess.run(
                    ["hciconfig", self._adapter_name, "up"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                    check=False,
                )
            except Exception:
                pass
            if self._is_hci_healthy():
                return True
            self._stop_evt.wait(0.25)
        return self._is_hci_healthy()

    def _recover_wedged_adapter(self) -> None:
        """Recover UART Bluetooth adapter if missing, hung (hciconfig -a fails), or stuck 00:00:00:00:00:00."""
        if sys.platform != "linux":
            return
        logger.warning(
            "BlueZ %s missing or %s UART unhealthy -> restarting siqi-bt-hci.service + bluetooth.service",
            self._adapter_path,
            self._adapter_name,
        )
        if self._adapter_name == "hci0":
            try:
                subprocess.run(
                    ["systemctl", "restart", "siqi-bt-hci.service"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15.0,
                    check=False,
                )
            except Exception as exc:
                logger.warning("siqi-bt-hci.service restart failed: %s", exc)
            if self._stop_evt.is_set():
                return
            self._wait_hci_mac_ready(timeout_s=3.5)
        else:
            try:
                subprocess.run(
                    ["hciconfig", self._adapter_name, "up"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                )
            except Exception:
                pass
        if self._stop_evt.is_set():
            return
        try:
            subprocess.run(
                ["systemctl", "restart", "bluetooth.service"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15.0,
                check=False,
            )
        except Exception as exc:
            logger.warning("bluetooth.service restart failed during adapter recovery: %s", exc)

    def _wait_and_configure_adapter(self, bus: Any) -> None:
        import dbus

        adapter_path = self._adapter_path
        props = None
        powered_ok = False
        last_exc: Optional[Exception] = None

        # Up to 5 recovery cycles (6s quick wait each) so a wedged UART Bluetooth adapter self-heals automatically!
        for cycle in range(5):
            if not self._is_hci_healthy():
                self._recover_wedged_adapter()
                if self._stop_evt.is_set():
                    return
                self._stop_evt.wait(0.8)
            deadline = time.monotonic() + (6.0 if cycle == 0 else 8.0)
            while not self._stop_evt.is_set():
                try:
                    props = dbus.Interface(
                        bus.get_object("org.bluez", adapter_path),
                        "org.freedesktop.DBus.Properties",
                    )
                    props.Set("org.bluez.Adapter1", "Powered", dbus.Boolean(True))
                    if self._is_hci_healthy():
                        powered_ok = True
                        break
                    last_exc = RuntimeError(f"Bluetooth controller {self._adapter_name} failed HCI health check")
                    break
                except Exception as exc:
                    last_exc = exc
                    if time.monotonic() >= deadline:
                        break
                    self._stop_evt.wait(0.25)
            if powered_ok or self._stop_evt.is_set():
                break
            self._recover_wedged_adapter()
            self._stop_evt.wait(1.0)

        if self._stop_evt.is_set():
            return
        if not powered_ok or props is None:
            if last_exc is not None:
                raise last_exc
            raise RuntimeError(f"BlueZ adapter {adapter_path} unavailable")
        try:
            addr = str(props.Get("org.bluez.Adapter1", "Address")).strip().upper()
            if re.fullmatch(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}", addr) and addr != "00:00:00:00:00:00":
                self.device_id = addr
                if self._on_device_id_resolved:
                    self._on_device_id_resolved(addr)
        except Exception:
            pass
        props.Set("org.bluez.Adapter1", "Alias", dbus.String(self.config.accessory_name))
        props.Set("org.bluez.Adapter1", "PairableTimeout", dbus.UInt32(0))
        props.Set("org.bluez.Adapter1", "Pairable", dbus.Boolean(True))
        props.Set("org.bluez.Adapter1", "DiscoverableTimeout", dbus.UInt32(0))
        props.Set("org.bluez.Adapter1", "Discoverable", dbus.Boolean(True))

        # Apply Car Audio CoD + SSP mode + piscan ONCE cleanly BEFORE RegisterProfile & _auto_reconnect_loop
        # start (avoid raw hcitool cmd collisions during paging, and keep full standard 5.12s Page Timeout
        # so sleeping iPhones in pocket have enough time to answer!).
        adapter_name = self._adapter_name
        for bt_cmd in (
            ["hciconfig", adapter_name, "sspmode", "1"],
            ["hciconfig", adapter_name, "class", "0x200408"],
            ["hciconfig", adapter_name, "piscan"],
        ):
            try:
                subprocess.run(
                    bt_cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                    check=False,
                )
            except Exception:
                pass

    def _cleanup_unpaired_ghost_devices(self, bus: Any) -> int:
        """Sweep stale unpaired (Paired=False, Connected=False) BlueZ device stubs left by failed reconnects."""
        import dbus

        swept = 0
        try:
            om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
            adapter = dbus.Interface(bus.get_object("org.bluez", self._adapter_path), "org.bluez.Adapter1")
            for path, ifaces in list(om.GetManagedObjects().items()):
                dev_props = ifaces.get("org.bluez.Device1")
                if not dev_props:
                    continue
                if not bool(dev_props.get("Paired")) and not bool(dev_props.get("Connected")):
                    try:
                        adapter.RemoveDevice(path)
                        swept += 1
                        logger.info(
                            "Swept stale unpaired BlueZ stub %s (%s)",
                            dev_props.get("Alias", path),
                            dev_props.get("Address", "?"),
                        )
                    except Exception:
                        pass
        except Exception:
            pass
        if swept:
            sync_dir_to_overlay_lower("/var/lib/bluetooth", prune=True)
        return swept

    def _sync_unpersisted_bt_keys_on_startup(self) -> None:
        """If RAM /var/lib/bluetooth has bonded keys missing from /data or /media/root-ro, persist immediately."""
        if sys.platform != "linux":
            return
        from .persist import detect_data_partition, detect_overlay_lower

        bt_root = Path("/var/lib/bluetooth")
        if not bt_root.is_dir():
            return
        persist_root = detect_data_partition() or detect_overlay_lower()
        if persist_root is None:
            return
        lower_bt = persist_root / "var" / "lib" / "bluetooth"
        try:
            for info_file in bt_root.glob("*/*/info"):
                rel = info_file.relative_to(bt_root)
                dst_info = lower_bt / rel
                try:
                    src_bytes = info_file.read_bytes()
                    if not dst_info.is_file() or dst_info.read_bytes() != src_bytes:
                        self._schedule_bt_persist("startup_unsynced_keys", delay_s=1.0)
                        return
                except OSError:
                    self._schedule_bt_persist("startup_unsynced_keys", delay_s=1.0)
                    return
        except OSError:
            pass

    def _schedule_bt_persist(self, reason: str, delay_s: float = 2.2) -> None:
        """Debounced OverlayFS-safe persistence of /var/lib/bluetooth so LinkKeys NEVER vanish on reboot."""
        if self._stop_evt.is_set():
            return

        def _do_sync() -> None:
            with self._bt_sync_lock:
                self._bt_sync_timer = None
            if self._stop_evt.is_set():
                return
            bt_root = Path("/var/lib/bluetooth")
            bonded: list[str] = []
            try:
                for info_file in bt_root.glob("*/*/info"):
                    try:
                        txt = info_file.read_text(encoding="utf-8", errors="ignore")
                        if "[LinkKey]" in txt or "[LongTermKey]" in txt:
                            bonded.append(info_file.parent.name)
                    except OSError:
                        pass
            except OSError:
                pass
            if not bonded:
                logger.debug("BlueZ pairing persist (%s) skipped: no bonded [LinkKey] on disk yet", reason)
                return
            ok = sync_dir_to_overlay_lower(bt_root)
            logger.info(
                "BlueZ pairing persist (%s): ok=%s bonded_devices=%s",
                reason,
                ok,
                bonded,
            )

        with self._bt_sync_lock:
            if self._bt_sync_timer is not None:
                self._bt_sync_timer.cancel()
            t = threading.Timer(delay_s, _do_sync)
            t.daemon = True
            t.name = "BtOverlaySync"
            self._bt_sync_timer = t
            t.start()

    @classmethod
    def _trust_device(cls, device_path: str, bus: Any = None) -> None:
        import dbus

        try:
            if bus is not None:
                props = dbus.Interface(
                    bus.get_object("org.bluez", device_path),
                    "org.freedesktop.DBus.Properties",
                )
                props.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True))
                return
            with cls._open_private_bus() as pbus:
                props = dbus.Interface(
                    pbus.get_object("org.bluez", device_path),
                    "org.freedesktop.DBus.Properties",
                )
                props.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True))
        except Exception:
            pass

    @classmethod
    def _get_device_state(cls, device_path: str, bus: Any = None) -> tuple[bool, bool, set[str], str]:
        """Return (paired, connected, uuids, alias) for a BlueZ Device1 path."""
        import dbus

        def _fetch(conn: Any) -> tuple[bool, bool, set[str], str]:
            props = dbus.Interface(
                conn.get_object("org.bluez", device_path),
                "org.freedesktop.DBus.Properties",
            )
            all_p = props.GetAll("org.bluez.Device1")
            paired = bool(all_p.get("Paired", False))
            connected = bool(all_p.get("Connected", False))
            uuids = {str(u).lower() for u in (all_p.get("UUIDs") or ())}
            alias = str(all_p.get("Alias") or all_p.get("Name") or all_p.get("Address") or device_path)
            return paired, connected, uuids, alias

        try:
            if bus is not None:
                return _fetch(bus)
            with cls._open_private_bus() as pbus:
                return _fetch(pbus)
        except Exception:
            return False, False, set(), device_path

    @staticmethod
    def _format_dbus_error(exc: Exception) -> str:
        name = ""
        msg = ""
        if hasattr(exc, "get_dbus_name"):
            try:
                name = str(exc.get_dbus_name() or "")
            except Exception:
                name = ""
        if hasattr(exc, "get_dbus_message"):
            try:
                msg = str(exc.get_dbus_message() or "")
            except Exception:
                msg = ""
        if name and msg and name not in msg:
            return f"{name}: {msg}"
        return name or msg or str(exc)

    @staticmethod
    def _is_in_progress_error(err_s: str) -> bool:
        low = err_s.lower()
        return (
            "inprogress" in low
            or "in progress" in low
            or "already in progress" in low
            or "noreply" in low
        )

    @staticmethod
    def _is_already_connected_error(err_s: str) -> bool:
        low = err_s.lower()
        return (
            "alreadyconnected" in low
            or "already-connected" in low
            or "already connected" in low
        )

    def _power_cycle_adapter(self, pbus: Any, *, force_hci_reset: bool = False) -> None:
        """Recover wedged BlueZ InProgress OR hung AIC8800D80 UART HCI WITHOUT toggling Adapter1.Powered.

        - If `hciconfig <adapter> -a` fails (AIC8800D80 UART lockup -> HCI `Authentication Failed (0x05)`),
          or if a pure bluetoothd restart already failed once, restart `siqi-bt-hci.service` FIRST
          (which tears down the dead hci0 instantly so bluetoothd stops waiting on dead HCI timeouts)
          and then restart `bluetooth.service`.
        - Otherwise restart `bluetooth.service` cleanly to flush BlueZ software state while preserving
          the healthy AIC8800D80 UART radio.
        """
        with self._bt_restart_lock:
            now_m = time.monotonic()
            if self._last_bt_restart_s is not None and (now_m - self._last_bt_restart_s) < 45.0:
                logger.info(
                    "Skipping bluetooth recovery restart (cooldown %.0fs remaining)",
                    45.0 - (now_m - self._last_bt_restart_s),
                )
                return
            self._last_bt_restart_s = now_m
        if sys.platform != "linux":
            return
        hci_ok = False if force_hci_reset else self._is_hci_healthy()
        need_uart_reset = (not hci_ok) or (self._consecutive_bt_restarts >= 1)
        if need_uart_reset:
            logger.warning(
                "Bluetooth %s unhealthy or repeated wedge (hci_ok=%s, consec=%d) -> restarting siqi-bt-hci.service + bluetooth.service",
                self._adapter_name,
                hci_ok,
                self._consecutive_bt_restarts,
            )
            self._consecutive_bt_restarts = 0
            if self._adapter_name == "hci0":
                try:
                    subprocess.run(
                        ["systemctl", "restart", "siqi-bt-hci.service"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=15.0,
                        check=False,
                    )
                except Exception as exc:
                    logger.warning("siqi-bt-hci.service restart failed: %s", exc)
                if self._stop_evt.is_set():
                    return
                self._wait_hci_mac_ready(timeout_s=3.5)
            try:
                subprocess.run(
                    ["systemctl", "restart", "bluetooth.service"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15.0,
                    check=False,
                )
            except Exception as exc:
                logger.warning("bluetooth.service restart failed: %s", exc)
            return

        self._consecutive_bt_restarts += 1
        logger.warning(
            "Restarting bluetooth.service to clear wedged BlueZ InProgress state (preserving %s radio)",
            self._adapter_name,
        )
        try:
            subprocess.run(
                ["systemctl", "restart", "bluetooth.service"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15.0,
                check=False,
            )
        except Exception as exc:
            logger.warning("bluetooth.service restart failed: %s", exc)

    def _on_device_connected_fallback(self, device_path: str) -> None:
        """Trust newly connected PAIRED BT device and wake the single-threaded _auto_reconnect_loop.

        Crucially:
        - NEVER touch or dial an UNPAIRED device (Paired=False).
        - NEVER call ConnectProfile() directly from this callback thread! All ConnectProfile()
          calls are strictly serialized inside _auto_reconnect_loop so two threads can NEVER
          overlap and trigger BlueZ 5.66 `Operation already in progress` / `Connection reset by peer`!
        """
        with self._active_rfcomm_lock:
            if (
                device_path in self._dialing_devices
                or device_path in self._active_rfcomm_devices
                or device_path in self._active_hfp_cancels
                or (time.monotonic() - self._last_dial_end_s.get(device_path, 0.0)) < 2.0
            ):
                return
        time.sleep(0.45)
        if self._stop_evt.is_set() or self._bt_switching_evt.is_set():
            return
        with self._active_rfcomm_lock:
            if (
                device_path in self._dialing_devices
                or device_path in self._active_rfcomm_devices
                or device_path in self._active_hfp_cancels
                or (time.monotonic() - self._last_dial_end_s.get(device_path, 0.0)) < 2.0
            ):
                return
        try:
            with self._open_private_bus() as pbus:
                paired, connected, uuids, alias = self._get_device_state(device_path, bus=pbus)
                addr = (
                    device_path.rsplit("/dev_", 1)[-1].replace("_", ":")
                    if "/dev_" in device_path
                    else ""
                )
                if is_cluster_ble_device(alias=alias, uuids=uuids, address=addr, saved_mac=self._cluster_ble_mac):
                    return
                if not connected:
                    return
                if not paired:
                    logger.info(
                        "Connected BT device %s (%s) is NOT paired in BlueZ yet -> skipping profile dial "
                        "(waiting for fresh pairing; if phone saved old KOVE, forget KOVE on phone and pair once)",
                        alias,
                        device_path,
                    )
                    return

                self._trust_device(device_path, bus=pbus)
                has_iap2 = IAP2_IPHONE_UUID in uuids
                has_hfp_ag = HFP_AG_UUID in uuids
                allow_android_hfp = (not self._auto_reconnect_enabled) or self._fallback_active

                if has_iap2:
                    if self._auto_reconnect_enabled and not self._is_rtsp_connected():
                        logger.info("Paired iPhone %s connected over BT -> waking serialized iAP2 dial", alias)
                        self._reconnect_evt.set()
                    return

                if has_hfp_ag or not self._auto_reconnect_enabled:
                    if allow_android_hfp:
                        logger.info("Paired Android %s connected over BT -> waking serialized HFP-AG dial", alias)
                        self._reconnect_evt.set()
                    else:
                        logger.info(
                            "Connected Android device %s in CarPlay mode -> skipping HFP-AG dial (preserves helmet call audio)",
                            alias,
                        )
                    return

                if not self._is_rtsp_connected():
                    self._reconnect_evt.set()
        except Exception:
            pass

    @staticmethod
    def _dial_profile_quiet(bus: Any, device_path: str, uuid_str: str, label: str) -> bool:
        import dbus

        try:
            dev = dbus.Interface(bus.get_object("org.bluez", device_path), "org.bluez.Device1")
            logger.info("Dialing %s (%s) on %s", label, uuid_str, device_path)
            dev.ConnectProfile(uuid_str, timeout=5.0)
            return True
        except Exception as exc:
            logger.debug("Optional ConnectProfile(%s) on %s skipped: %s", uuid_str, device_path, exc)
            return False

    def list_paired_devices(self) -> list[dict[str, Any]]:
        """List all BlueZ paired Bluetooth phones (address, alias, carplay/carlife type, connected)."""
        out: list[dict[str, Any]] = []
        try:
            import dbus

            with self._open_private_bus() as bus:
                om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
                for path, ifaces in list(om.GetManagedObjects().items()):
                    dev_props = ifaces.get("org.bluez.Device1")
                    if not dev_props or not bool(dev_props.get("Paired")):
                        continue
                    addr = str(dev_props.get("Address", "")).strip().upper()
                    alias = str(dev_props.get("Alias") or dev_props.get("Name") or addr or path)
                    uuids = {str(u).lower() for u in (dev_props.get("UUIDs") or ())}
                    if is_cluster_ble_device(alias=alias, uuids=uuids, address=addr, saved_mac=self._cluster_ble_mac):
                        continue
                    out.append(
                        {
                            "address": addr,
                            "alias": alias,
                            "type": classify_paired_device_type(uuids),
                            "connected": bool(dev_props.get("Connected")),
                            "trusted": bool(dev_props.get("Trusted")),
                        }
                    )
        except Exception as exc:
            logger.debug("BlueZ list_paired_devices skipped: %s", exc)
        out.sort(key=lambda d: (not d["connected"], d["alias"].lower()))
        return out

    def remove_paired_device(self, address: str) -> bool:
        """Remove a single paired Bluetooth device by MAC address without affecting other paired phones."""
        target_addr = address.strip().upper()
        if not target_addr:
            return False
        removed = False
        try:
            import dbus

            with self._open_private_bus() as bus:
                om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
                adapter = dbus.Interface(bus.get_object("org.bluez", self._adapter_path), "org.bluez.Adapter1")
                for path, ifaces in list(om.GetManagedObjects().items()):
                    dev_props = ifaces.get("org.bluez.Device1")
                    if not dev_props:
                        continue
                    if is_cluster_ble_device(
                        alias=str(dev_props.get("Alias") or dev_props.get("Name") or ""),
                        uuids={str(u).lower() for u in (dev_props.get("UUIDs") or ())},
                        address=str(dev_props.get("Address", "")),
                        saved_mac=self._cluster_ble_mac,
                    ):
                        continue
                    if str(dev_props.get("Address", "")).strip().upper() == target_addr:
                        self._cancel_hfp_device(str(path))
                        self._cancel_spp_device(str(path))
                        try:
                            dev = dbus.Interface(bus.get_object("org.bluez", path), "org.bluez.Device1")
                            dev.Disconnect()
                        except Exception:
                            pass
                        adapter.RemoveDevice(path)
                        removed = True
                        logger.info("Removed single BlueZ paired device %s (%s)", dev_props.get("Alias", path), target_addr)
                        break
        except Exception as exc:
            logger.warning("BlueZ remove_paired_device(%s) failed: %s", target_addr, exc)
        if removed:
            sync_dir_to_overlay_lower("/var/lib/bluetooth", prune=True)
        return removed

    def remove_all_paired_devices(self) -> int:
        """Remove all bonded Bluetooth devices from BlueZ so a forgotten iPhone can pair fresh."""
        removed = 0
        try:
            import dbus

            with self._open_private_bus() as bus:
                om = dbus.Interface(
                    bus.get_object("org.bluez", "/"),
                    "org.freedesktop.DBus.ObjectManager",
                )
                adapter = dbus.Interface(
                    bus.get_object("org.bluez", self._adapter_path),
                    "org.bluez.Adapter1",
                )
                for path, ifaces in list(om.GetManagedObjects().items()):
                    dev_props = ifaces.get("org.bluez.Device1")
                    if dev_props is not None:
                        if is_cluster_ble_device(
                            alias=str(dev_props.get("Alias") or dev_props.get("Name") or ""),
                            uuids={str(u).lower() for u in (dev_props.get("UUIDs") or ())},
                            address=str(dev_props.get("Address", "")),
                            saved_mac=self._cluster_ble_mac,
                        ):
                            continue
                        try:
                            adapter.RemoveDevice(path)
                            removed += 1
                            logger.info("Removed BlueZ device %s", path)
                        except Exception as exc:
                            logger.debug("Failed to remove BlueZ device %s: %s", path, exc)
        except Exception as exc:
            logger.warning("BlueZ remove_all_paired_devices failed: %s", exc)
        if removed:
            sync_dir_to_overlay_lower("/var/lib/bluetooth", prune=True)
        return removed

    def set_cluster_ble_mac(self, mac: str) -> None:
        self._cluster_ble_mac = sanitize_cluster_ble_mac(mac)

    def _reclaim_hci_from_cluster_ble(self) -> None:
        cb = self._on_bt_reclaim
        if cb is None:
            return
        try:
            cb()
        except Exception as exc:
            logger.debug("Cluster BLE BT reclaim callback skipped: %s", exc)

    def _notify_bt_handoff_done(self) -> None:
        cb = self._on_bt_handoff_done
        if cb is None:
            return
        try:
            cb()
        except Exception as exc:
            logger.debug("Cluster BLE handoff callback skipped: %s", exc)

    def set_switching(self, active: bool) -> None:
        """Pause auto-reconnect dialing while tearing down the previous phone's Bluetooth ACL."""
        if active:
            self._bt_switching_evt.set()
        else:
            self._bt_switching_evt.clear()

    def trigger_reconnect_now(self) -> None:
        """Wake the Bluetooth auto-reconnect loop immediately (e.g. rider selected CarPlay card)."""
        self._reconnect_evt.set()

    def set_auto_reconnect_enabled(self, enabled: bool) -> None:
        """Enable iPhone iAP2 auto-reconnect (True) or switch auto-reconnect target to Android HFP (False)."""
        self.set_bt_reconnect_mode("carplay" if enabled else "carlife", allow_fallback=False)

    def set_bt_reconnect_mode(
        self,
        mode: str,
        *,
        allow_fallback: bool = False,
        preferred_address: Optional[str] = None,
        wake: bool = True,
    ) -> None:
        """Select Bluetooth auto-reconnect target: 'carplay' (iPhone iAP2) or 'carlife' (Android HFP-AG)."""
        clean = "carlife" if mode == "carlife" else "carplay"
        prev = self._bt_reconnect_mode
        self._bt_reconnect_mode = clean
        self._auto_reconnect_enabled = clean == "carplay"
        self._boot_fallback_enabled = bool(allow_fallback)
        self._fallback_active = False
        self._mode_started_at = time.monotonic()
        self._preferred_device_address = preferred_address.strip().upper() if preferred_address else None
        if prev != clean or preferred_address:
            logger.info(
                "Bluetooth auto-reconnect mode -> %s (fallback=%s, target=%s)",
                "CARPLAY (iPhone iAP2)" if clean == "carplay" else "CARLIFE (Android HFP-AG)",
                self._boot_fallback_enabled,
                self._preferred_device_address or "any",
            )
        self._ensure_discoverable_pairable()
        if wake:
            self._reconnect_evt.set()

    def _ensure_discoverable_pairable(self) -> None:
        try:
            import dbus

            with self._open_private_bus() as bus:
                props = dbus.Interface(
                    bus.get_object("org.bluez", self._adapter_path),
                    "org.freedesktop.DBus.Properties",
                )
                props.Set("org.bluez.Adapter1", "Pairable", dbus.Boolean(True))
                props.Set("org.bluez.Adapter1", "Discoverable", dbus.Boolean(True))
        except Exception:
            pass

    def _schedule_bt_cts_read(self, device_path: str) -> None:
        """Passively read iPhone BLE GATT Current Time Service (0x2A2B/0x2A0F) if already resolved."""
        if self._on_local_time_synced is None or self._stop_evt.is_set():
            return
        with self._cts_read_lock:
            if device_path in self._cts_reading_devices:
                return
            self._cts_reading_devices.add(device_path)

        def _worker() -> None:
            try:
                self._try_read_bt_current_time(device_path)
            finally:
                with self._cts_read_lock:
                    self._cts_reading_devices.discard(device_path)

        threading.Thread(target=_worker, name="BtCurrentTimeRead", daemon=True).start()

    def _try_read_bt_current_time(self, device_path: str) -> bool:
        """Read GATT Current Time (0x2A2B) + optional Local Time Info (0x2A0F) from connected phone."""
        if self._on_local_time_synced is None:
            return False
        import dbus

        prefix = device_path.rstrip("/") + "/"
        for attempt in range(2):
            if self._stop_evt.wait(0.55 if attempt == 0 else 1.2):
                return False
            try:
                with self._open_private_bus() as pbus:
                    om = dbus.Interface(pbus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
                    objects = om.GetManagedObjects()
                    dev_if = (objects.get(device_path) or {}).get("org.bluez.Device1")
                    if not dev_if or not bool(dev_if.get("Paired")) or not bool(dev_if.get("Connected")):
                        return False
                    cts_path: Optional[str] = None
                    lti_path: Optional[str] = None
                    for obj_path, ifaces in objects.items():
                        s_path = str(obj_path)
                        if not s_path.startswith(prefix):
                            continue
                        char_props = ifaces.get("org.bluez.GattCharacteristic1")
                        if not char_props:
                            continue
                        cuuid = str(char_props.get("UUID", "")).lower()
                        if cuuid == GATT_CURRENT_TIME_CHAR_UUID:
                            cts_path = s_path
                        elif cuuid == GATT_LOCAL_TIME_INFO_CHAR_UUID:
                            lti_path = s_path
                    if not cts_path:
                        continue
                    cts_char = dbus.Interface(
                        pbus.get_object("org.bluez", cts_path),
                        "org.bluez.GattCharacteristic1",
                    )
                    raw_ct = cts_char.ReadValue({}, timeout=2.0)
                    dt_tuple = parse_ble_current_time(raw_ct)
                    if dt_tuple is None:
                        continue
                    tz_min: Optional[int] = None
                    if lti_path:
                        try:
                            lti_char = dbus.Interface(
                                pbus.get_object("org.bluez", lti_path),
                                "org.bluez.GattCharacteristic1",
                            )
                            tz_min = parse_ble_local_time_info(lti_char.ReadValue({}, timeout=1.5))
                        except Exception:
                            tz_min = None
                    logger.info(
                        "Read Bluetooth GATT Current Time from %s: %04d-%02d-%02d %02d:%02d:%02d (tz_offset_min=%s)",
                        device_path,
                        *dt_tuple,
                        tz_min,
                    )
                    try:
                        self._on_local_time_synced(dt_tuple, tz_min, "bt_cts")
                    except Exception:
                        pass
                    return True
            except Exception as exc:
                logger.debug("Optional GATT CTS read on %s attempt %d skipped: %s", device_path, attempt + 1, exc)
        return False

    def _disconnect_and_wait_closed(self, pbus: Any, path: str, timeout_s: float = 3.0) -> bool:
        """Call Device1.Disconnect and wait until BlueZ confirms Connected==False before re-dialing."""
        import dbus

        try:
            props0 = dbus.Interface(
                pbus.get_object("org.bluez", path),
                "org.freedesktop.DBus.Properties",
            )
            if not bool(props0.Get("org.bluez.Device1", "Connected", timeout=1.0)):
                self._stop_evt.wait(0.15)
                return True
        except Exception:
            pass

        already_closed = False
        try:
            dev = dbus.Interface(pbus.get_object("org.bluez", path), "org.bluez.Device1")
            dev.Disconnect(timeout=min(2.5, max(1.2, timeout_s)))
        except Exception as exc:
            err_s = self._format_dbus_error(exc).lower()
            logger.debug("BlueZ Disconnect(%s) returned: %s", path, exc)
            if any(
                tok in err_s
                for tok in ("notconnected", "disconnected", "doesnotexist", "no matching connection")
            ):
                already_closed = True

        if already_closed:
            self._stop_evt.wait(0.15)
            return True

        deadline = time.monotonic() + max(0.5, timeout_s)
        closed = False
        while time.monotonic() < deadline and not self._stop_evt.is_set():
            try:
                props = dbus.Interface(
                    pbus.get_object("org.bluez", path),
                    "org.freedesktop.DBus.Properties",
                )
                if not bool(props.Get("org.bluez.Device1", "Connected", timeout=1.0)):
                    closed = True
                    break
            except Exception:
                closed = True
                break
            self._stop_evt.wait(0.12)
        # Brief settle so BlueZ releases internal HCI/L2CAP/SDP state cleanly
        self._stop_evt.wait(0.20)
        return closed

    def disconnect_devices_by_role(self, role: str) -> int:
        """Actively disconnect Bluetooth RFCOMM + ACL for one phone role ('carlife' Android or 'carplay' iPhone).

        Keeps devices Paired & Trusted so future switching/boot reconnect works automatically while
        immediately freeing the Bluetooth radio for the target phone.
        """
        want_android = role == "carlife"
        with self._active_rfcomm_lock:
            cancels: list[threading.Event] = []
            if want_android:
                cancels.extend(self._active_hfp_cancels.values())
                cancels.extend(self._active_spp_cancels.values())
            else:
                cancels.extend(self._active_rfcomm_cancels)
        for ev in cancels:
            ev.set()
        if cancels:
            time.sleep(0.20)

        disconnected = 0
        try:
            import dbus

            with self._open_private_bus() as bus:
                om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
                for path, ifaces in list(om.GetManagedObjects().items()):
                    dev_props = ifaces.get("org.bluez.Device1")
                    if not dev_props or not bool(dev_props.get("Connected")):
                        continue
                    addr = str(dev_props.get("Address", "")).strip().upper()
                    alias = str(dev_props.get("Alias") or dev_props.get("Name") or addr or "")
                    uuids = {str(u).lower() for u in (dev_props.get("UUIDs") or ())}
                    if is_cluster_ble_device(alias=alias, uuids=uuids, address=addr, saved_mac=self._cluster_ble_mac):
                        continue
                    is_iphone = IAP2_IPHONE_UUID in uuids
                    if want_android and is_iphone:
                        continue
                    if not want_android and uuids and not is_iphone:
                        continue
                    self._cancel_hfp_device(str(path))
                    self._cancel_spp_device(str(path))
                    try:
                        self._disconnect_and_wait_closed(bus, str(path), timeout_s=3.0)
                        disconnected += 1
                        logger.info(
                            "Disconnected %s Bluetooth ACL (%s) for clean dual-phone switch",
                            "Android" if want_android else "iPhone",
                            dev_props.get("Alias", path),
                        )
                    except Exception as exc:
                        logger.debug("BlueZ role disconnect (%s) skipped: %s", path, exc)
        except Exception as exc:
            logger.debug("BlueZ disconnect_devices_by_role(%s) skipped: %s", role, exc)
        return disconnected

    def disconnect_bluetooth_handoff(self) -> int:
        """Disconnect Bluetooth RFCOMM + ACL once Wireless CarPlay Wi-Fi is active (per Apple CarPlay spec).

        Keeps the phone paired & trusted so next ride auto-reconnects seamlessly, while freeing
        2.4GHz combo-chip airtime and the rider's iPhone Bluetooth for helmet intercoms.
        When auto-reconnect is paused (Android CarLife mode), preserves non-iAP2 Android HFP links!
        """
        with self._active_rfcomm_lock:
            cancels = list(self._active_rfcomm_cancels)
            if self._auto_reconnect_enabled:
                cancels.extend(self._active_hfp_cancels.values())
                cancels.extend(self._active_spp_cancels.values())
        for ev in cancels:
            ev.set()
        if cancels:
            # Give RFCOMM worker threads a moment to close their fds cleanly before ACL disconnect
            time.sleep(0.25)

        disconnected = 0
        try:
            import dbus

            with self._open_private_bus() as bus:
                om = dbus.Interface(
                    bus.get_object("org.bluez", "/"),
                    "org.freedesktop.DBus.ObjectManager",
                )
                for path, ifaces in list(om.GetManagedObjects().items()):
                    dev_props = ifaces.get("org.bluez.Device1")
                    if not dev_props or not bool(dev_props.get("Connected")):
                        continue
                    addr = str(dev_props.get("Address", "")).strip().upper()
                    alias = str(dev_props.get("Alias") or dev_props.get("Name") or addr or "")
                    uuids = {str(u).lower() for u in (dev_props.get("UUIDs") or ())}
                    if is_cluster_ble_device(alias=alias, uuids=uuids, address=addr, saved_mac=self._cluster_ble_mac):
                        continue
                    # In CarLife mode, never drop an Android phone's HFP link if a background iPhone triggers handoff
                    if not self._auto_reconnect_enabled and uuids and IAP2_IPHONE_UUID not in uuids:
                        continue
                    self._cancel_hfp_device(str(path))
                    self._cancel_spp_device(str(path))
                    try:
                        dev = dbus.Interface(bus.get_object("org.bluez", path), "org.bluez.Device1")
                        dev.Disconnect()
                        disconnected += 1
                        logger.info(
                            "Disconnected Bluetooth bootstrap link for %s (Wireless CarPlay active over 5GHz Wi-Fi)",
                            dev_props.get("Alias", path),
                        )
                    except Exception as exc:
                        logger.debug("BlueZ Device1.Disconnect(%s) skipped: %s", path, exc)
        except Exception as exc:
            logger.debug("BlueZ disconnect_bluetooth_handoff skipped: %s", exc)
        self._notify_bt_handoff_done()
        return disconnected

    def _auto_reconnect_loop(self, cycle_stop: threading.Event) -> None:
        """Actively search & reconnect paired phones matching the selected mode (CarPlay iPhone OR CarLife Android)."""
        import dbus

        fail_counts: dict[str, int] = {}
        stuck_acl_since: dict[str, float] = {}
        in_progress_since: dict[str, float] = {}
        hfp_bootstrapped_at: dict[str, float] = {}
        hfp_skip_next: set[str] = set()
        prev_connected: dict[str, bool] = {}
        already_conn_counts: dict[str, int] = {}
        last_hfp_rewake: dict[str, float] = {}
        hfp_rewake_counts: dict[str, int] = {}
        carlife_connected_in_cycle = False
        attempt = 0
        logged_inventory = False
        reclaimed_cluster_ble = False
        pbus: Any = None
        try:
            while not self._stop_evt.is_set() and not cycle_stop.is_set():
                if self._reconnect_evt.is_set():
                    self._reconnect_evt.clear()
                    fail_counts.clear()
                    stuck_acl_since.clear()
                    in_progress_since.clear()
                    hfp_bootstrapped_at.clear()
                    hfp_skip_next.clear()
                    prev_connected.clear()
                    already_conn_counts.clear()
                    last_hfp_rewake.clear()
                    hfp_rewake_counts.clear()
                    carlife_connected_in_cycle = False
                    attempt = 0

                if self._bt_switching_evt.is_set():
                    # Wait for old phone ACL teardown to finish cleanly before paging target phone on hci0
                    self._stop_evt.wait(0.15)
                    continue

                if pbus is None:
                    try:
                        pbus = dbus.SystemBus(private=True)
                        self._disable_exit_on_disconnect(pbus)
                    except Exception as exc:
                        logger.debug("BTAutoReconnect failed to open private bus: %s", exc)
                        self._reconnect_evt.wait(2.0)
                        continue

                if not logged_inventory:
                    logged_inventory = True
                    try:
                        om0 = dbus.Interface(pbus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
                        devs = []
                        for _p, _if in om0.GetManagedObjects().items():
                            dp = _if.get("org.bluez.Device1")
                            if dp and bool(dp.get("Paired")):
                                dp_addr = str(dp.get("Address", "")).strip().upper()
                                dp_alias = str(dp.get("Alias") or dp.get("Name") or dp_addr)
                                dp_uuids = {str(u).lower() for u in (dp.get("UUIDs") or ())}
                                if is_cluster_ble_device(
                                    alias=dp_alias,
                                    uuids=dp_uuids,
                                    address=dp_addr,
                                    saved_mac=self._cluster_ble_mac,
                                ):
                                    continue
                                devs.append(
                                    f"{dp_alias}({dp.get('Address', '?')},trusted={bool(dp.get('Trusted'))},uuids={len(dp.get('UUIDs') or ())})"
                                )
                        logger.info("BlueZ paired devices on boot (mode=%s): %s", self._bt_reconnect_mode, devs or "NONE")
                    except Exception:
                        pass

                # Fast 1.5s retry right after boot or manual switch (first 12 attempts), then steady 4.5s cadence
                wait_s = 1.5 if attempt < 12 else 4.5
                any_phone_live = self._is_rtsp_connected() or self._is_carlife_connected()
                with self._active_rfcomm_lock:
                    iap2_busy = bool(self._active_rfcomm_devices)

                if not any_phone_live:
                    if not reclaimed_cluster_ble:
                        self._reclaim_hci_from_cluster_ble()
                        reclaimed_cluster_ble = True
                    try:
                        om = dbus.Interface(pbus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
                        objects = om.GetManagedObjects()
                        paired_devs: list[dict[str, Any]] = []
                        for path, ifaces in objects.items():
                            dev_props = ifaces.get("org.bluez.Device1")
                            if not dev_props or not bool(dev_props.get("Paired")):
                                continue
                            addr = str(dev_props.get("Address", "")).strip().upper()
                            alias = str(dev_props.get("Alias", path))
                            uuids = {str(u).lower() for u in (dev_props.get("UUIDs") or ())}
                            if is_cluster_ble_device(
                                alias=alias,
                                uuids=uuids,
                                address=addr,
                                saved_mac=self._cluster_ble_mac,
                            ):
                                continue
                            if not bool(dev_props.get("Trusted")):
                                self._trust_device(str(path), bus=pbus)
                            paired_devs.append(
                                {
                                    "path": str(path),
                                    "address": addr,
                                    "alias": alias,
                                    "connected": bool(dev_props.get("Connected")),
                                    "uuids": uuids,
                                }
                            )

                        # Optional boot fallback (disabled in strict manual mode)
                        if (
                            self._boot_fallback_enabled
                            and not self._fallback_active
                            and not self.hfp_connected
                            and not iap2_busy
                            and (time.monotonic() - self._mode_started_at) >= self._boot_fallback_delay_s
                        ):
                            alt_mode = "carplay" if self._bt_reconnect_mode == "carlife" else "carlife"
                            _, alt_candidates = select_auto_reconnect_targets(
                                paired_devs,
                                preferred_mode=alt_mode,
                                fallback_active=False,
                            )
                            if alt_candidates:
                                self._fallback_active = True
                                logger.info(
                                    "Preferred %s phone not found after %.0fs -> auto-fallback widening to all paired phones (%s)",
                                    self._bt_reconnect_mode,
                                    self._boot_fallback_delay_s,
                                    [d["alias"] for d in alt_candidates],
                                )
                                if self._on_fallback_widened is not None:
                                    try:
                                        self._on_fallback_widened()
                                    except Exception:
                                        pass

                        attempt += 1
                        dial_mode, targets = select_auto_reconnect_targets(
                            paired_devs,
                            preferred_mode=self._bt_reconnect_mode,
                            preferred_address=self._preferred_device_address,
                            fallback_active=self._fallback_active,
                            attempt=attempt,
                        )

                        if dial_mode == "carplay" and not iap2_busy:
                            for d in targets:
                                if (
                                    self._stop_evt.is_set()
                                    or cycle_stop.is_set()
                                    or self._bt_switching_evt.is_set()
                                    or self._is_rtsp_connected()
                                ):
                                    break
                                path = d["path"]
                                now_m = time.monotonic()
                                was_connected = prev_connected.get(path, False)
                                prev_connected[path] = bool(d["connected"])
                                if d["connected"]:
                                    already_conn_counts.pop(path, None)
                                    if not was_connected:
                                        in_progress_since.pop(path, None)
                                    first_stuck = stuck_acl_since.setdefault(path, now_m)
                                    stuck_s = now_m - first_stuck
                                    stuck_limit = 18.0 if (path in in_progress_since or path in hfp_bootstrapped_at) else 10.0
                                    if stuck_s >= stuck_limit:
                                        logger.warning(
                                            "iPhone BT ACL %s stuck connected %.1fs without iAP2 -> disconnecting and waiting for clean close",
                                            d["alias"],
                                            stuck_s,
                                        )
                                        self._cancel_hfp_device(path)
                                        self._disconnect_and_wait_closed(pbus, path, timeout_s=3.0)
                                        stuck_acl_since.pop(path, None)
                                        in_progress_since.pop(path, None)
                                        hfp_bootstrapped_at.pop(path, None)
                                        hfp_skip_next.discard(path)
                                        already_conn_counts.pop(path, None)
                                        wait_s = 0.4
                                        break
                                else:
                                    stuck_acl_since.pop(path, None)
                                    hfp_bootstrapped_at.pop(path, None)

                                fails = fail_counts.get(path, 0)
                                if fails >= 8:
                                    wait_s = 6.0

                                # OEM Wireless CarPlay head-unit sequence:
                                # 1. When iPhone ACL is disconnected and HFP-AG is supported, dial standard HFP-AG
                                #    FIRST (wakes sleeping iPhone reliably in ~1.2s without BlueZ's buggy cold-ACL
                                #    iAP2-Client SDP browse; iOS normally opens inbound iAP2 server ch 23 within <1s!).
                                # 2. If iPhone ACL is already up (or didn't open inbound iAP2 within 2.4s after HFP),
                                #    dial outbound iAP2-Client over the live, authenticated ACL!
                                use_hfp_bootstrap = (
                                    (not d["connected"])
                                    and (HFP_AG_UUID in d["uuids"])
                                    and (path not in hfp_bootstrapped_at)
                                    and (path not in hfp_skip_next)
                                )
                                if use_hfp_bootstrap:
                                    logger.info(
                                        "Auto-reconnecting paired iPhone %s via OEM HFP-AG bootstrap (bt_connected=False%s)",
                                        d["alias"],
                                        ", fallback" if self._fallback_active and self._bt_reconnect_mode != "carplay" else "",
                                    )
                                    dial_t0 = time.monotonic()
                                    with self._active_rfcomm_lock:
                                        self._dialing_devices.add(path)
                                    try:
                                        dev = dbus.Interface(pbus.get_object("org.bluez", path), "org.bluez.Device1")
                                        dev.ConnectProfile(HFP_AG_UUID, timeout=10.0)
                                        hfp_bootstrapped_at[path] = time.monotonic()
                                        in_progress_since.pop(path, None)
                                        already_conn_counts.pop(path, None)
                                        hfp_skip_next.discard(path)
                                        fail_counts[path] = 0
                                        # Wait briefly (0.30s) for iPhone to initiate inbound iAP2 (server) ch 23;
                                        # if not yet open, immediately proceed to outbound iAP2-Client over the live ACL.
                                        iap2_opened = False
                                        for _ in range(2):
                                            with self._active_rfcomm_lock:
                                                iap2_opened = bool(self._active_rfcomm_devices)
                                            if iap2_opened or self._is_rtsp_connected():
                                                iap2_opened = True
                                                break
                                            if self._stop_evt.wait(0.15):
                                                break
                                        if iap2_opened:
                                            logger.info(
                                                "iPhone %s inbound iAP2 (server) opened cleanly after HFP bootstrap",
                                                d["alias"],
                                            )
                                            stuck_acl_since.pop(path, None)
                                            hfp_bootstrapped_at.pop(path, None)
                                        else:
                                            logger.info(
                                                "iPhone %s HFP bootstrap active -> proceeding to outbound iAP2-Client over live ACL",
                                                d["alias"],
                                            )
                                            wait_s = 0.05
                                    except Exception as exc:
                                        err_s = self._format_dbus_error(exc)
                                        dial_dt = time.monotonic() - dial_t0
                                        fail_counts[path] = fails + 1
                                        logger.info(
                                            "Auto-reconnect iPhone HFP-AG to %s did not complete (%.1fs): %s",
                                            d["alias"],
                                            dial_dt,
                                            err_s,
                                        )
                                        if self._is_already_connected_error(err_s):
                                            ac = already_conn_counts.get(path, 0) + 1
                                            already_conn_counts[path] = ac
                                            hfp_skip_next.add(path)
                                            in_progress_since.pop(path, None)
                                            if ac >= 2:
                                                logger.warning(
                                                    "iPhone %s ghost kernel ACL (br-connection-already-connected while bt_connected=False) -> resetting link",
                                                    d["alias"],
                                                )
                                                self._disconnect_and_wait_closed(pbus, path, timeout_s=3.0)
                                                already_conn_counts.pop(path, None)
                                                wait_s = 0.8
                                            else:
                                                wait_s = 0.4
                                        elif self._is_in_progress_error(err_s):
                                            hfp_skip_next.add(path)
                                            first_ip = in_progress_since.setdefault(path, dial_t0)
                                            ip_s = time.monotonic() - first_ip
                                            fail_counts[path] = 0
                                            ip_limit = 20.0 if d["connected"] else 32.0
                                            hci_dead = (not d["connected"]) and (not self._is_hci_healthy())
                                            if hci_dead or ip_s >= ip_limit:
                                                if d["connected"] and not hci_dead:
                                                    self._disconnect_and_wait_closed(pbus, path, timeout_s=3.0)
                                                else:
                                                    self._power_cycle_adapter(pbus, force_hci_reset=hci_dead)
                                                in_progress_since.pop(path, None)
                                                stuck_acl_since.pop(path, None)
                                                wait_s = 1.0
                                            else:
                                                wait_s = max(wait_s, 4.0)
                                        else:
                                            in_progress_since.pop(path, None)
                                            already_conn_counts.pop(path, None)
                                            hfp_skip_next.add(path)
                                            if "NotAvailable" in err_s or "DoesNotExist" in err_s:
                                                wait_s = 0.25
                                    finally:
                                        with self._active_rfcomm_lock:
                                            self._dialing_devices.discard(path)
                                            self._last_dial_end_s[path] = time.monotonic()
                                    break

                                hfp_skip_next.discard(path)
                                logger.info(
                                    "Auto-reconnecting paired iAP2 device %s (bt_connected=%s%s)",
                                    d["alias"],
                                    d["connected"],
                                    ", fallback" if self._fallback_active and self._bt_reconnect_mode != "carplay" else "",
                                )
                                dial_t0 = time.monotonic()
                                with self._active_rfcomm_lock:
                                    self._dialing_devices.add(path)
                                try:
                                    dev = dbus.Interface(pbus.get_object("org.bluez", path), "org.bluez.Device1")
                                    # Wait > BlueZ's ~25s SDP/Page timeout so we get the real reply instead of
                                    # abandoning an active ConnectProfile and colliding with it!
                                    dev.ConnectProfile(IAP2_IPHONE_UUID, timeout=28.0)
                                    # Verify iAP2 RFCOMM or RTSP actually opened (BlueZ 5.66 can silently return
                                    # None when btd_service_connect hits `Operation already in progress`!).
                                    iap2_opened = False
                                    for _ in range(3):
                                        with self._active_rfcomm_lock:
                                            iap2_opened = path in self._active_rfcomm_devices or bool(
                                                self._active_rfcomm_devices
                                            )
                                        if iap2_opened or self._is_rtsp_connected():
                                            iap2_opened = True
                                            break
                                        if self._stop_evt.wait(0.15):
                                            break
                                    if iap2_opened:
                                        fail_counts[path] = 0
                                        stuck_acl_since.pop(path, None)
                                        in_progress_since.pop(path, None)
                                    else:
                                        dial_dt = time.monotonic() - dial_t0
                                        first_ip = in_progress_since.setdefault(path, dial_t0)
                                        ip_s = time.monotonic() - first_ip
                                        logger.info(
                                            "Auto-reconnect iAP2 %s returned in %.2fs without RFCOMM (BlueZ InProgress %.1fs) -> backing off",
                                            d["alias"],
                                            dial_dt,
                                            ip_s,
                                        )
                                        if ip_s >= (20.0 if d["connected"] else 32.0):
                                            if d["connected"]:
                                                self._disconnect_and_wait_closed(pbus, path, timeout_s=3.0)
                                            else:
                                                self._power_cycle_adapter(pbus)
                                            in_progress_since.pop(path, None)
                                            stuck_acl_since.pop(path, None)
                                            wait_s = 1.0
                                        else:
                                            wait_s = max(wait_s, 4.0)
                                except Exception as exc:
                                    err_s = self._format_dbus_error(exc)
                                    dial_dt = time.monotonic() - dial_t0
                                    fail_counts[path] = fails + 1
                                    logger.info(
                                        "Auto-reconnect iAP2 to %s did not complete (%.1fs): %s",
                                        d["alias"],
                                        dial_dt,
                                        err_s,
                                    )
                                    if self._is_in_progress_error(err_s):
                                        first_ip = in_progress_since.setdefault(path, dial_t0)
                                        ip_s = time.monotonic() - first_ip
                                        fail_counts[path] = 0
                                        ip_limit = 20.0 if d["connected"] else 32.0
                                        hci_dead = (not d["connected"]) and (not self._is_hci_healthy())
                                        if hci_dead or ip_s >= ip_limit:
                                            logger.warning(
                                                "iPhone iAP2 ConnectProfile %s wedged InProgress %.1fs (bt_connected=%s, hci_dead=%s) -> recovering",
                                                d["alias"],
                                                ip_s,
                                                d["connected"],
                                                hci_dead,
                                            )
                                            if d["connected"] and not hci_dead:
                                                self._disconnect_and_wait_closed(pbus, path, timeout_s=3.0)
                                            else:
                                                self._power_cycle_adapter(pbus, force_hci_reset=hci_dead)
                                            in_progress_since.pop(path, None)
                                            stuck_acl_since.pop(path, None)
                                            wait_s = 1.0
                                        else:
                                            # Back off cleanly so bluetoothd's active SDP/RFCOMM search finishes without colliding
                                            wait_s = max(wait_s, 4.0)
                                    else:
                                        in_progress_since.pop(path, None)
                                        if (
                                            "NotAvailable" in err_s
                                            or "DoesNotExist" in err_s
                                            or ("Connection refused" in err_s and (fails % 2 == 1))
                                        ):
                                            try:
                                                dev = dbus.Interface(pbus.get_object("org.bluez", path), "org.bluez.Device1")
                                                dev.Connect(timeout=12.0)
                                                fail_counts[path] = 0
                                            except Exception:
                                                pass
                                        elif "Connection refused" in err_s:
                                            fail_counts[path] = 0
                                finally:
                                    with self._active_rfcomm_lock:
                                        self._dialing_devices.discard(path)
                                        self._last_dial_end_s[path] = time.monotonic()
                        elif dial_mode == "carlife" and not self.hfp_connected:
                            for d in targets:
                                if (
                                    self._stop_evt.is_set()
                                    or cycle_stop.is_set()
                                    or self._bt_switching_evt.is_set()
                                    or self._is_carlife_connected()
                                    or self.hfp_connected
                                ):
                                    break
                                path = d["path"]
                                now_m = time.monotonic()
                                if d["connected"]:
                                    first_stuck = stuck_acl_since.setdefault(path, now_m)
                                    stuck_s = now_m - first_stuck
                                    if stuck_s >= 8.0:
                                        logger.warning(
                                            "Android BT ACL %s stuck connected %.1fs without HFP -> disconnecting and waiting for clean close",
                                            d["alias"],
                                            stuck_s,
                                        )
                                        self._disconnect_and_wait_closed(pbus, path, timeout_s=3.0)
                                        stuck_acl_since.pop(path, None)
                                        in_progress_since.pop(path, None)
                                        wait_s = 0.35
                                        break
                                else:
                                    stuck_acl_since.pop(path, None)

                                fails = fail_counts.get(path, 0)
                                if fails >= 8:
                                    wait_s = 6.0
                                logger.info(
                                    "Auto-reconnecting paired Android HFP-AG %s (bt_connected=%s%s)",
                                    d["alias"],
                                    d["connected"],
                                    ", fallback" if self._fallback_active and self._bt_reconnect_mode != "carlife" else "",
                                )
                                dial_t0 = time.monotonic()
                                with self._active_rfcomm_lock:
                                    self._dialing_devices.add(path)
                                try:
                                    dev = dbus.Interface(pbus.get_object("org.bluez", path), "org.bluez.Device1")
                                    dev.ConnectProfile(HFP_AG_UUID, timeout=10.0)
                                    hfp_opened = False
                                    for _ in range(3):
                                        if self.hfp_connected or self._is_carlife_connected():
                                            hfp_opened = True
                                            break
                                        if self._stop_evt.wait(0.15):
                                            break
                                    if hfp_opened:
                                        fail_counts[path] = 0
                                        stuck_acl_since.pop(path, None)
                                        in_progress_since.pop(path, None)
                                    else:
                                        first_ip = in_progress_since.setdefault(path, dial_t0)
                                        ip_s = time.monotonic() - first_ip
                                        logger.info(
                                            "Auto-reconnect HFP-AG %s returned without RFCOMM (BlueZ InProgress %.1fs) -> backing off",
                                            d["alias"],
                                            ip_s,
                                        )
                                        if ip_s >= (15.0 if d["connected"] else 22.0):
                                            if d["connected"]:
                                                self._disconnect_and_wait_closed(pbus, path, timeout_s=3.0)
                                            else:
                                                self._power_cycle_adapter(pbus)
                                            in_progress_since.pop(path, None)
                                            stuck_acl_since.pop(path, None)
                                            wait_s = 1.0
                                        else:
                                            wait_s = max(wait_s, 4.0)
                                except Exception as exc:
                                    err_s = self._format_dbus_error(exc)
                                    fail_counts[path] = fails + 1
                                    logger.info("Auto-reconnect HFP-AG to %s did not complete: %s", d["alias"], err_s)
                                    if self._is_in_progress_error(err_s):
                                        first_ip = in_progress_since.setdefault(path, dial_t0)
                                        ip_s = time.monotonic() - first_ip
                                        fail_counts[path] = 0
                                        ip_limit = 15.0 if d["connected"] else 22.0
                                        hci_dead = (not d["connected"]) and (not self._is_hci_healthy())
                                        if hci_dead or ip_s >= ip_limit:
                                            logger.warning(
                                                "Android HFP-AG ConnectProfile %s wedged InProgress %.1fs (bt_connected=%s, hci_dead=%s) -> recovering",
                                                d["alias"],
                                                ip_s,
                                                d["connected"],
                                                hci_dead,
                                            )
                                            if d["connected"] and not hci_dead:
                                                self._disconnect_and_wait_closed(pbus, path, timeout_s=3.0)
                                            else:
                                                self._power_cycle_adapter(pbus, force_hci_reset=hci_dead)
                                            in_progress_since.pop(path, None)
                                            stuck_acl_since.pop(path, None)
                                            wait_s = 1.0
                                        else:
                                            wait_s = max(wait_s, 4.0)
                                    else:
                                        in_progress_since.pop(path, None)
                                        if "NotAvailable" in err_s or "DoesNotExist" in err_s:
                                            try:
                                                dev = dbus.Interface(pbus.get_object("org.bluez", path), "org.bluez.Device1")
                                                dev.Connect(timeout=8.0)
                                                fail_counts[path] = 0
                                            except Exception:
                                                pass
                                        elif "AlreadyConnected" in err_s:
                                            fail_counts[path] = 0
                                finally:
                                    with self._active_rfcomm_lock:
                                        self._dialing_devices.discard(path)
                                        self._last_dial_end_s[path] = time.monotonic()
                        elif dial_mode == "carlife" and self.hfp_connected and not self._is_carlife_connected():
                            # If Android HFP SLC stayed connected >= 14s without joining KOVE Wi-Fi / CarLife,
                            # cycle HFP up to HFP_REWAKE_MAX_RETRIES (2) times per boot/switch (25s cooldown).
                            # Never re-wake if CarLife already connected in this cycle and the rider exited it!
                            if not carlife_connected_in_cycle:
                                now_m = time.monotonic()
                                stale_hfp_path: Optional[str] = None
                                stale_age_s = 0.0
                                with self._active_rfcomm_lock:
                                    for hp, started_at in self._hfp_slc_since.items():
                                        if hfp_rewake_counts.get(hp, 0) >= HFP_REWAKE_MAX_RETRIES:
                                            continue
                                        age = now_m - started_at
                                        if age >= 14.0 and (now_m - last_hfp_rewake.get(hp, 0.0)) >= 25.0:
                                            if age > stale_age_s:
                                                stale_age_s = age
                                                stale_hfp_path = hp
                                if stale_hfp_path is not None:
                                    last_hfp_rewake[stale_hfp_path] = now_m
                                    retry_num = hfp_rewake_counts.get(stale_hfp_path, 0) + 1
                                    hfp_rewake_counts[stale_hfp_path] = retry_num
                                    logger.warning(
                                        "Android HFP %s connected %.1fs without CarLife Wi-Fi -> cycling HFP once to wake Android CarLife/Jovi (retry %d/%d)",
                                        stale_hfp_path,
                                        stale_age_s,
                                        retry_num,
                                        HFP_REWAKE_MAX_RETRIES,
                                    )
                                    self._cancel_hfp_device(stale_hfp_path)
                                    self._stop_evt.wait(0.20)
                                    self._disconnect_and_wait_closed(pbus, stale_hfp_path, timeout_s=3.0)
                                    wait_s = 0.6
                    except Exception as exc:
                        logger.debug("BTAutoReconnect cycle error (reopening private bus): %s", exc)
                        try:
                            pbus.close()
                        except Exception:
                            pass
                        pbus = None
                else:
                    reclaimed_cluster_ble = False
                    self._consecutive_bt_restarts = 0
                    with self._active_rfcomm_lock:
                        self._handoff_recycle_counts.clear()
                    if self._is_carlife_connected():
                        carlife_connected_in_cycle = True
                    stuck_acl_since.clear()
                    in_progress_since.clear()
                    hfp_bootstrapped_at.clear()
                    last_hfp_rewake.clear()
                self._reconnect_evt.wait(wait_s)
        finally:
            if pbus is not None:
                try:
                    pbus.close()
                except Exception:
                    pass

    def _recover_stalled_iap2_session(self, device_path: str) -> None:
        """Recover from a stalled iAP2 RFCOMM handshake (checks AIC8800D80 UART health first)."""
        if self._stop_evt.is_set():
            return
        if not self._is_hci_healthy():
            logger.warning(
                "iAP2 stall recovery detected unhealthy %s -> triggering full UART HCI + BlueZ reset",
                self._adapter_name,
            )
            self._power_cycle_adapter(None, force_hci_reset=True)
        else:
            try:
                with self._open_private_bus() as pbus:
                    self._disconnect_and_wait_closed(pbus, device_path, timeout_s=3.0)
            except Exception as exc:
                logger.debug("Stalled iAP2 ACL disconnect skipped: %s", exc)
        self._reconnect_evt.set()

    def _handle_rfcomm_fd(self, device_path: str, raw_fd: int) -> None:
        cancel_evt = threading.Event()
        with self._active_rfcomm_lock:
            self._active_rfcomm_devices.add(device_path)
            self._active_rfcomm_cancels.append(cancel_evt)
        # In CarPlay mode, release any bootstrap HFP RFCOMM on the same iPhone ACL so AIC8800D80
        # UART only services one RFCOMM channel during the ~1KB 0xAA01 MFi certificate burst!
        if self._bt_reconnect_mode == "carplay":
            self._cancel_hfp_device(device_path)
        write_lock = threading.Lock()

        def send_all(data: bytes) -> None:
            with write_lock:
                view = memoryview(data)
                total = len(data)
                sent = 0
                # Pace large RFCOMM bursts (>256B, e.g. ~1KB 0xAA01 MFi cert chain) into 256B slices
                # to prevent AIC8800D80 UART HCI ACL credit exhaustion / lockup.
                chunk_limit = 256 if total > 256 else total
                while sent < total:
                    end = min(total, sent + chunk_limit)
                    n = os.write(raw_fd, view[sent:end])
                    if n <= 0:
                        raise OSError("RFCOMM write returned 0")
                    sent += n
                    if sent < total and total > 256:
                        time.sleep(0.005)

        def _on_iap2_time(epoch_s: float, tz_min: Optional[int], source: str) -> None:
            cb = self._on_wall_clock_synced
            if cb is None:
                return
            try:
                cb(epoch_s, source, tz_min)
            except TypeError:
                cb(epoch_s, source)

        session = IAP2Session(
            config=self.config,
            identity=self.identity,
            device_id=self.device_id,
            send_bytes=send_all,
            is_rtsp_connected=self._is_rtsp_connected,
            on_device_time_update=_on_iap2_time,
        )
        self._schedule_bt_persist("iap2_connected", delay_s=2.0)
        self._schedule_bt_cts_read(device_path)
        stalled = False
        handoff_recycle = False
        recycle_num = 0
        try:
            send_all(IAP2Packet.PRESENCE)
            time.sleep(0.05)
            session.send_syn()
            started_at = time.monotonic()
            last_rx_at = started_at
            syn_retries = 0
            last_syn = started_at
            first_start_sent_at = 0.0
            last_start_retry = 0.0
            start_retries = 0

            while not self._stop_evt.is_set() and not cancel_evt.is_set():
                rlist, _, _ = select.select([raw_fd], [], [], 0.15)
                if cancel_evt.is_set():
                    break
                now = time.monotonic()
                if rlist:
                    chunk = os.read(raw_fd, 4096)
                    if not chunk:
                        break
                    last_rx_at = now
                    session.feed(chunk)
                    if session.session_requested and last_start_retry == 0.0:
                        first_start_sent_at = now
                        last_start_retry = now
                        self._consecutive_bt_restarts = 0
                else:
                    if not session.linked and syn_retries < 3 and (now - last_syn) >= 1.0:
                        syn_retries += 1
                        last_syn = now
                        session.send_syn()
                    elif (
                        not session.session_requested
                        and not self._is_rtsp_connected()
                        and (now - started_at) >= 8.0
                        and (now - last_rx_at) >= 6.0
                    ):
                        logger.warning(
                            "Bluetooth iAP2 handshake %s stalled %.1fs (linked=%s auth=%s id=%s) -> closing stalled RFCOMM",
                            device_path,
                            now - started_at,
                            session.linked,
                            session.authenticated,
                            session.identified,
                        )
                        stalled = True
                        break
                    elif (
                        session.session_requested
                        and not self._is_rtsp_connected()
                        and first_start_sent_at > 0.0
                        and (now - first_start_sent_at) >= 5.5
                    ):
                        with self._active_rfcomm_lock:
                            recycled = self._handoff_recycle_counts.get(device_path, 0)
                            if recycled < 2:
                                recycle_num = recycled + 1
                                self._handoff_recycle_counts[device_path] = recycle_num
                                handoff_recycle = True
                        if handoff_recycle:
                            logger.info(
                                "iAP2 0x4301 sent %.1fs ago without RTSP (iOS 15/16 Wi-Fi handoff) -> "
                                "refreshing Avahi mDNS & cycling fresh iAP2 RFCOMM (%d/2)",
                                now - first_start_sent_at,
                                recycle_num,
                            )
                            break
                        if start_retries < 8 and (now - last_start_retry) >= 2.5:
                            start_retries += 1
                            last_start_retry = now
                            session.send_start_session()
                    elif (
                        session.session_requested
                        and not self._is_rtsp_connected()
                        and start_retries < 8
                        and (now - last_start_retry) >= 2.5
                    ):
                        start_retries += 1
                        last_start_retry = now
                        session.send_start_session()
        except Exception as exc:
            logger.info("Bluetooth iAP2 session %s ended: %s", device_path, exc)
        finally:
            try:
                os.close(raw_fd)
            except OSError:
                pass
            with self._active_rfcomm_lock:
                self._active_rfcomm_devices.discard(device_path)
                try:
                    self._active_rfcomm_cancels.remove(cancel_evt)
                except ValueError:
                    pass
            if handoff_recycle and not self._stop_evt.is_set() and not cancel_evt.is_set():
                def _finish_handoff_recycle() -> None:
                    if self._is_rtsp_connected() or self._stop_evt.is_set():
                        return
                    if self._on_refresh_avahi is not None:
                        try:
                            self._on_refresh_avahi()
                        except Exception as exc:
                            logger.debug("Avahi refresh during iOS 15 handoff recycle skipped: %s", exc)
                    if self._stop_evt.wait(0.6) or self._is_rtsp_connected():
                        return
                    self._reconnect_evt.set()

                threading.Thread(
                    target=_finish_handoff_recycle,
                    name="IAP2HandoffRecycle",
                    daemon=True,
                ).start()
            elif stalled and not self._stop_evt.is_set() and not cancel_evt.is_set():
                threading.Thread(
                    target=self._recover_stalled_iap2_session,
                    args=(device_path,),
                    name="IAP2StallRecover",
                    daemon=True,
                ).start()

    def _cancel_hfp_device(self, device_path: str) -> None:
        with self._active_rfcomm_lock:
            ev = self._active_hfp_cancels.get(device_path)
        if ev is not None:
            ev.set()

    def _cancel_spp_device(self, device_path: str) -> None:
        with self._active_rfcomm_lock:
            ev = self._active_spp_cancels.get(device_path)
        if ev is not None:
            ev.set()

    def _handle_hfp_fd(self, device_path: str, raw_fd: int) -> None:
        cancel_evt = threading.Event()
        with self._active_rfcomm_lock:
            prev = self._active_hfp_cancels.get(device_path)
            self._active_hfp_cancels[device_path] = cancel_evt
        if prev is not None:
            prev.set()
        def _on_slc_ok(dev_label: str) -> None:
            self._consecutive_bt_restarts = 0
            with self._active_rfcomm_lock:
                self._hfp_slc_since[device_path] = time.monotonic()
            # Guarantee LinkKey + HFP-AG UUIDs are persisted to TF card once HFP SLC succeeds!
            self._schedule_bt_persist("hfp_slc_established", delay_s=1.5)
            self._schedule_bt_cts_read(device_path)
            if self._bt_reconnect_mode == "carlife" and self._on_hfp_connected is not None:
                self._on_hfp_connected(dev_label)

        session = HFPHandsFreeSession(
            raw_fd=raw_fd,
            device_label=device_path,
            stop_evt=self._stop_evt,
            cancel_evt=cancel_evt,
            on_slc_established=_on_slc_ok,
        )
        try:
            session.run()
        finally:
            try:
                os.close(raw_fd)
            except OSError:
                pass
            with self._active_rfcomm_lock:
                if self._active_hfp_cancels.get(device_path) is cancel_evt:
                    del self._active_hfp_cancels[device_path]
                    self._hfp_slc_since.pop(device_path, None)

    def _handle_spp_fd(self, device_path: str, raw_fd: int) -> None:
        cancel_evt = threading.Event()
        with self._active_rfcomm_lock:
            prev = self._active_spp_cancels.get(device_path)
            self._active_spp_cancels[device_path] = cancel_evt
        if prev is not None:
            prev.set()
        try:
            while not self._stop_evt.is_set() and not cancel_evt.is_set():
                rlist, _, _ = select.select([raw_fd], [], [], 0.25)
                if cancel_evt.is_set() or self._stop_evt.is_set():
                    break
                if rlist:
                    chunk = os.read(raw_fd, 2048)
                    if not chunk:
                        break
                    logger.debug("BlueZ SPP %s << %dB", device_path, len(chunk))
        except OSError as exc:
            logger.info("BlueZ SPP session %s ended: %s", device_path, exc)
        finally:
            try:
                os.close(raw_fd)
            except OSError:
                pass
            with self._active_rfcomm_lock:
                if self._active_spp_cancels.get(device_path) is cancel_evt:
                    del self._active_spp_cancels[device_path]


# ---------------------------------------------------------------------------
# Top-Level Standalone Wireless CarPlay Engine
# ---------------------------------------------------------------------------


class WirelessCarPlayEngine:
    """Self-contained Wireless CarPlay engine (Avahi + AirPlay RTSP + Bluetooth iAP2)."""

    def __init__(
        self,
        config: Optional[CarPlayEngineConfig] = None,
        on_video_h264: Optional[Callable[[bytes], None]] = None,
        on_session_changed: Optional[Callable[[bool], None]] = None,
        on_car_ui_requested: Optional[Callable[[], None]] = None,
        on_control_connected: Optional[Callable[[str], None]] = None,
        on_device_id_resolved: Optional[Callable[[str], None]] = None,
        is_carlife_connected: Optional[Callable[[], bool]] = None,
        on_hfp_connected: Optional[Callable[[str], None]] = None,
        on_fallback_widened: Optional[Callable[[], None]] = None,
        on_wall_clock_synced: Optional[Callable[..., None]] = None,
        on_local_time_synced: Optional[
            Callable[[tuple[int, int, int, int, int, int], Optional[int], str], None]
        ] = None,
        on_route_guidance: Optional[Callable[[RouteGuidanceSnapshot], None]] = None,
        on_bt_handoff_done: Optional[Callable[[], None]] = None,
        on_bt_reclaim: Optional[Callable[[], None]] = None,
    ) -> None:
        self.config = config or CarPlayEngineConfig()
        self._on_video_h264 = on_video_h264
        self._on_session_changed = on_session_changed
        self._on_car_ui_requested = on_car_ui_requested
        self._on_control_connected = on_control_connected
        self._on_device_id_resolved_ext = on_device_id_resolved
        self._is_carlife_connected = is_carlife_connected or (lambda: False)
        self._on_hfp_connected = on_hfp_connected
        self._on_fallback_widened = on_fallback_widened
        self._on_wall_clock_synced = on_wall_clock_synced
        self._on_local_time_synced = on_local_time_synced
        self._on_route_guidance = on_route_guidance
        self._on_bt_handoff_done = on_bt_handoff_done
        self._on_bt_reclaim = on_bt_reclaim
        self._cluster_ble_mac = ""
        self._desired_night_mode: Optional[bool] = None
        self._auto_reconnect_enabled = True
        self._bt_reconnect_mode = "carplay"
        self._bt_allow_fallback = False
        self._bt_preferred_address: Optional[str] = None
        self._accept_rtsp = True
        self._bt_switch_gen = 0

        self.device_id = detect_hardware_device_id(
            self.config.device_id,
            adapter=self.config.bluetooth_adapter,
        )
        self.identity: Optional[MFiIdentity] = None
        self.credentials: Optional[AirPlayCredentialsStore] = None
        self.rtsp_server: Optional[AirPlayCarPlayServer] = None
        self.bt_server: Optional[BluetoothIAP2Server] = None
        self._oem_icon_png: Optional[bytes] = None
        self._running = False
        self._available = False
        self._load_assets()

    def _load_assets(self) -> None:
        if not self.config.enabled:
            logger.info("WirelessCarPlayEngine disabled by config")
            return
        if not HAS_CRYPTOGRAPHY:
            logger.warning("python3-cryptography not installed; built-in Wireless CarPlay inactive")
            return
        mfi_path = Path(self.config.mfi_dir)
        if not (mfi_path / "private.x963").exists():
            logger.warning(
                "MFi identity directory %s not found; built-in Wireless CarPlay inactive",
                mfi_path,
            )
            return
        try:
            self.identity = MFiIdentity.from_directory(mfi_path)
            self.credentials = AirPlayCredentialsStore(self.config.credentials_file)
            icon_path = Path(self.config.oem_icon_path)
            if icon_path.exists():
                raw_icon = icon_path.read_bytes()
                if CarPlayInfoBuilder.standard_square_png_size(raw_icon) is not None:
                    self._oem_icon_png = raw_icon
            self._available = True
            logger.info(
                "WirelessCarPlayEngine initialized (device_id=%s, pi=%s, oem_icon=%s)",
                self.device_id,
                self.credentials.identifier,
                bool(self._oem_icon_png),
            )
        except Exception as exc:
            logger.error("Failed to initialize MFi/AirPlay identity: %s", exc)
            self._available = False

    @property
    def bt_reconnect_mode(self) -> str:
        return self._bt_reconnect_mode

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def rtsp_port(self) -> int:
        if self.rtsp_server is not None:
            return self.rtsp_server.port
        return self.config.rtsp_port

    def is_control_connected(self) -> bool:
        return self.rtsp_server.is_control_connected() if self.rtsp_server else False

    def is_video_connected(self) -> bool:
        return self.rtsp_server.is_video_connected() if self.rtsp_server else False

    def has_active_session(self) -> bool:
        """True if CarPlay video stream 110 is live OR RTSP control+event channel is ready to wake UI."""
        if self.is_video_connected():
            return True
        return bool(
            self.rtsp_server is not None
            and self.rtsp_server.is_control_connected()
            and self.rtsp_server.has_event_channel()
        )

    def request_carplay_ui(self) -> bool:
        if self.rtsp_server is None:
            return False
        return self.rtsp_server.request_carplay_ui()

    def get_status(self) -> dict[str, Any]:
        media = self.rtsp_server.active_media() if self.rtsp_server else None
        return {
            "available": self._available,
            "running": self._running,
            "device_id": self.device_id,
            "rtsp_port": self.rtsp_port,
            "control_connected": self.is_control_connected(),
            "video_connected": self.is_video_connected(),
            "event_connected": bool(media and media.has_event_channel),
            "video_packets": media.video_packets if media else 0,
            "video_bytes": media.video_bytes if media else 0,
            "last_video_error": media.last_video_error if media else "",
            "bluetooth_ready": bool(self.bt_server and self.bt_server.ready),
            "bluetooth_error": self.bt_server.last_error if self.bt_server else "",
            "bt_reconnect_mode": self._bt_reconnect_mode,
            "hfp_connected": bool(self.bt_server and self.bt_server.hfp_connected),
            "route_guidance": (
                media.get_route_guidance_status()
                if media is not None
                else {
                    "tunnel_accepted": False,
                    "tunnel_connected": False,
                    "tunnel_error": "",
                    "linked": False,
                    "identified": False,
                    "authenticated": False,
                    "subscribed": False,
                    "count_5201": 0,
                    "count_5202": 0,
                    "count_5204": 0,
                    "snapshot": RouteGuidanceSnapshot().to_dict(),
                }
            ),
        }

    def start(self) -> None:
        if not self._available or self._running:
            return
        assert self.identity is not None and self.credentials is not None
        self._running = True

        self.rtsp_server = AirPlayCarPlayServer(
            config=self.config,
            identity=self.identity,
            credentials=self.credentials,
            device_id=self.device_id,
            oem_icon_png=self._oem_icon_png,
            on_video_h264=self._handle_video_unit,
            on_control_connected=self._handle_control_connected,
            on_video_state=self._handle_video_state,
            on_car_ui_requested=self._handle_car_ui_requested,
            on_disable_bluetooth=self._handle_disable_bluetooth,
            on_wall_clock_synced=self._on_wall_clock_synced,
            on_route_guidance=self._on_route_guidance,
            on_device_time_update=self._on_tunnel_device_time_update,
        )
        if self._desired_night_mode is not None:
            self.rtsp_server.set_night_mode(self._desired_night_mode)
        self.rtsp_server.set_accept_connections(self._accept_rtsp)
        self.rtsp_server.start()
        self._ensure_avahi_daemon_conf()
        self._write_avahi_service()

        self.bt_server = BluetoothIAP2Server(
            config=self.config,
            identity=self.identity,
            device_id=self.device_id,
            is_rtsp_connected=self.is_control_connected,
            is_carlife_connected=self._is_carlife_connected,
            on_device_id_resolved=self._on_bt_device_id_resolved,
            on_hfp_connected=self._on_hfp_connected,
            on_fallback_widened=self._on_fallback_widened,
            on_wall_clock_synced=self._on_wall_clock_synced,
            on_local_time_synced=self._on_local_time_synced,
            on_bt_handoff_done=self._on_bt_handoff_done,
            on_bt_reclaim=self._on_bt_reclaim,
            on_refresh_avahi=self._write_avahi_service,
        )
        self.bt_server.set_cluster_ble_mac(self._cluster_ble_mac)
        self.bt_server.set_bt_reconnect_mode(
            self._bt_reconnect_mode,
            allow_fallback=self._bt_allow_fallback,
            preferred_address=self._bt_preferred_address,
        )
        self.bt_server.start()

    def _on_tunnel_device_time_update(
        self,
        epoch_s: float,
        tz_min: Optional[int],
        source: str,
    ) -> None:
        cb = self._on_wall_clock_synced
        if cb is None:
            return
        try:
            cb(epoch_s, source, tz_min)
        except TypeError:
            cb(epoch_s, source)

    def _on_bt_device_id_resolved(self, bt_mac: str) -> None:
        if bt_mac and bt_mac != self.device_id:
            logger.info("Updated CarPlay device_id to %s BT MAC %s", self.config.bluetooth_adapter, bt_mac)
            self.device_id = bt_mac
            if self.rtsp_server is not None:
                self.rtsp_server.device_id = bt_mac
            self._write_avahi_service()
        if bt_mac and self._on_device_id_resolved_ext is not None:
            self._on_device_id_resolved_ext(bt_mac)

    def stop(self) -> None:
        self._running = False
        if self.bt_server is not None:
            self.bt_server.stop()
            self.bt_server = None
        if self.rtsp_server is not None:
            self.rtsp_server.stop()
            self.rtsp_server = None

    def send_key_action(self, action: KeyEventAction) -> bool:
        if self.rtsp_server is None:
            return False
        return self.rtsp_server.send_key_action(action)

    def request_keyframe(self) -> bool:
        if self.rtsp_server is None:
            return False
        return self.rtsp_server.request_keyframe()

    def request_keyframe_burst(self) -> None:
        """Ask iPhone for an immediate IDR and follow up after 0.35s so cluster snaps cleanly without stale frames."""
        media = self.rtsp_server.active_media() if self.rtsp_server else None
        if media is None:
            return
        media.request_keyframe()

        def _retry() -> None:
            time.sleep(0.35)
            cur = self.rtsp_server.active_media() if self.rtsp_server else None
            if cur is media and cur.is_video_connected:
                cur.request_keyframe()

        threading.Thread(target=_retry, name="CarPlayIDRBurst", daemon=True).start()

    def trigger_reconnect_now(self) -> None:
        if self.bt_server is not None:
            self.bt_server.trigger_reconnect_now()

    def set_auto_reconnect_enabled(self, enabled: bool) -> None:
        self.set_bt_reconnect_mode("carplay" if enabled else "carlife")

    def set_accept_connections(self, enabled: bool) -> None:
        self._accept_rtsp = bool(enabled)
        if self.rtsp_server is not None:
            self.rtsp_server.set_accept_connections(self._accept_rtsp)

    def disconnect_active_sessions(self) -> int:
        if self.rtsp_server is None:
            return 0
        return self.rtsp_server.disconnect_all_sessions()

    def list_paired_devices(self) -> list[dict[str, Any]]:
        if self.bt_server is None:
            return []
        return self.bt_server.list_paired_devices()

    def remove_paired_device(self, address: str) -> bool:
        if self.bt_server is None:
            return False
        removed = self.bt_server.remove_paired_device(address)
        if removed and self.credentials is not None:
            try:
                remaining_cp = [
                    d for d in self.bt_server.list_paired_devices()
                    if classify_paired_device_type(d.get("uuids") or ()) == "carplay"
                ]
                if not remaining_cp:
                    self.credentials.clear_controllers()
                    logger.info("No paired CarPlay iPhones remain -> cleared cached AirPlay controller keys")
            except Exception:
                pass
        return removed

    def set_cluster_ble_mac(self, mac: str) -> None:
        self._cluster_ble_mac = sanitize_cluster_ble_mac(mac)
        if self.bt_server is not None:
            self.bt_server.set_cluster_ble_mac(self._cluster_ble_mac)

    def persist_bluetooth_storage(self, reason: str = "external") -> None:
        """Schedule debounced OverlayFS-safe persistence of `/var/lib/bluetooth` (LinkKey & LongTermKey)."""
        if self.bt_server is not None:
            self.bt_server._schedule_bt_persist(reason, delay_s=1.8)

    def is_bt_free_for_ble_scan(self) -> bool:
        """True whenever hci0 is not busy with phone BT switching, dialing, or iAP2 RFCOMM."""
        bt = self.bt_server
        if bt is None:
            return True
        if bt._bt_switching_evt.is_set():
            return False
        with bt._active_rfcomm_lock:
            if bt._dialing_devices or bt._active_rfcomm_devices:
                return False
        return True

    def is_bt_idle_for_cluster_ble(self) -> bool:
        """True only when Wireless CarPlay is live and hci0 is free of phone RFCOMM/dial activity."""
        if not (self.is_video_connected() or self.is_control_connected()):
            return False
        return self.is_bt_free_for_ble_scan()

    def disconnect_for_switch(self, target_mode: str, *, preferred_address: Optional[str] = None) -> None:
        """Cleanly tear down the old phone link and immediately start paging the target phone.

        Serialized asynchronously so handlebar UI updates in <5ms AND _auto_reconnect_loop NEVER
        pages the new phone until the previous phone's Bluetooth ACL is fully torn down on hci0!
        """
        clean = "carlife" if target_mode == "carlife" else "carplay"
        old_role = "carplay" if clean == "carlife" else "carlife"
        self.set_accept_connections(clean == "carplay")
        self.set_bt_reconnect_mode(clean, allow_fallback=False, preferred_address=preferred_address, wake=False)
        if clean == "carlife":
            self.disconnect_active_sessions()

        bt = self.bt_server
        if bt is None:
            return
        self._bt_switch_gen += 1
        gen = self._bt_switch_gen
        bt.set_switching(True)

        def _bt_switch_worker() -> None:
            try:
                if self._on_bt_reclaim is not None:
                    try:
                        self._on_bt_reclaim()
                    except Exception:
                        pass
                dropped = bt.disconnect_devices_by_role(old_role)
                if dropped > 0:
                    time.sleep(0.25)
            finally:
                if gen == self._bt_switch_gen:
                    bt.set_switching(False)
                    bt.trigger_reconnect_now()

        threading.Thread(target=_bt_switch_worker, name=f"BtSwitch-{clean}", daemon=True).start()

    def set_bt_reconnect_mode(
        self,
        mode: str,
        *,
        allow_fallback: bool = False,
        preferred_address: Optional[str] = None,
        wake: bool = True,
    ) -> None:
        clean = "carlife" if mode == "carlife" else "carplay"
        self._bt_reconnect_mode = clean
        self._auto_reconnect_enabled = clean == "carplay"
        self._bt_allow_fallback = bool(allow_fallback)
        self._bt_preferred_address = preferred_address.strip().upper() if preferred_address else None
        if self.bt_server is not None:
            self.bt_server.set_bt_reconnect_mode(
                clean,
                allow_fallback=self._bt_allow_fallback,
                preferred_address=self._bt_preferred_address,
                wake=wake,
            )

    def set_night_mode(self, night: bool) -> None:
        self._desired_night_mode = bool(night)
        if self.rtsp_server is not None:
            self.rtsp_server.set_night_mode(self._desired_night_mode)

    def update_display_config(
        self,
        *,
        width: int,
        height: int,
        safe_area_top: int = 0,
        safe_area_bottom: int = 0,
        corner_masks: bool = True,
    ) -> None:
        """Update CarPlay /info geometry (takes effect on next CarPlay session handshake)."""
        from dataclasses import replace

        self.config = replace(
            self.config,
            width=width,
            height=height,
            safe_area_top=safe_area_top,
            safe_area_bottom=safe_area_bottom,
            corner_masks=corner_masks,
        )
        if self.rtsp_server is not None:
            self.rtsp_server.config = self.config

    def clear_paired_controllers(self) -> None:
        if self.credentials is not None:
            self.credentials.clear_controllers()
        if self.bt_server is not None:
            self.bt_server.remove_all_paired_devices()

    def _handle_video_unit(self, annexb: bytes) -> None:
        if self._on_video_h264:
            self._on_video_h264(annexb)

    def _handle_control_connected(self, peer_ip: str) -> None:
        if self._on_control_connected:
            self._on_control_connected(peer_ip)

    def _handle_video_state(self, active: bool) -> None:
        if active and self.bt_server is not None:
            # Safety fallback: if Wireless CarPlay video is live after 1.5s, ensure BT bootstrap link is released
            def _post_video_bt_release() -> None:
                time.sleep(1.5)
                if self._running and self.is_video_connected() and self.bt_server is not None:
                    self.bt_server.disconnect_bluetooth_handoff()

            threading.Thread(target=_post_video_bt_release, name="CarPlayPostVidBT", daemon=True).start()
        if self._on_session_changed:
            self._on_session_changed(active)

    def _handle_disable_bluetooth(self) -> None:
        """Obey iPhone's AirPlay `disableBluetooth` command after Wireless CarPlay handoff completes."""
        time.sleep(0.3)
        if self._running and self.is_control_connected() and self.bt_server is not None:
            self.bt_server.disconnect_bluetooth_handoff()

    def _handle_car_ui_requested(self) -> None:
        logger.info("CarPlay OEM KOVE icon tapped (requestUI) -> returning to Motou Box Launcher UI")
        if self._on_car_ui_requested:
            self._on_car_ui_requested()

    @staticmethod
    def patch_avahi_daemon_conf_text(text: str, *, allow_interface: Optional[str] = "wlan_phone") -> str:
        """Return updated avahi-daemon.conf content enforcing IPv4-only on phone AP interface.

        Publishing IPv6 link-local AAAA records (use-ipv6=yes) or leaking _airplay._tcp onto
        wlan_bike causes iOS 15/16 Wireless CarPlay to attempt IPv6 TCP :7000 (rejected by our
        IPv4-only RTSP/media sockets) or resolve stale addresses across home/cluster Wi-Fi.
        """
        lines = text.splitlines()
        out: list[str] = []
        section = ""
        saw_server = False
        saw_publish = False
        has_ipv4 = False
        has_ipv6 = False
        has_allow = False
        has_pub_aaaa = False

        def _flush_server_missing() -> None:
            nonlocal has_ipv4, has_ipv6, has_allow
            if not has_ipv4:
                out.append("use-ipv4=yes")
                has_ipv4 = True
            if not has_ipv6:
                out.append("use-ipv6=no")
                has_ipv6 = True
            if allow_interface and not has_allow:
                out.append(f"allow-interfaces={allow_interface}")
                has_allow = True

        def _flush_publish_missing() -> None:
            nonlocal has_pub_aaaa
            if not has_pub_aaaa:
                out.append("publish-aaaa-on-ipv4=no")
                has_pub_aaaa = True

        for line in lines:
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                if section == "[server]":
                    _flush_server_missing()
                elif section == "[publish]":
                    _flush_publish_missing()
                section = stripped.lower()
                if section == "[server]":
                    saw_server = True
                elif section == "[publish]":
                    saw_publish = True
                out.append(line)
                continue
            low = stripped.lower()
            if section == "[server]":
                if re.match(r"^#?\s*use-ipv4\s*=", low):
                    if not has_ipv4:
                        out.append("use-ipv4=yes")
                        has_ipv4 = True
                    continue
                if re.match(r"^#?\s*use-ipv6\s*=", low):
                    if not has_ipv6:
                        out.append("use-ipv6=no")
                        has_ipv6 = True
                    continue
                if allow_interface and re.match(r"^#?\s*allow-interfaces\s*=", low):
                    if not has_allow:
                        out.append(f"allow-interfaces={allow_interface}")
                        has_allow = True
                    continue
            elif section == "[publish]":
                if re.match(r"^#?\s*publish-aaaa-on-ipv4\s*=", low):
                    if not has_pub_aaaa:
                        out.append("publish-aaaa-on-ipv4=no")
                        has_pub_aaaa = True
                    continue
            out.append(line)

        if section == "[server]":
            _flush_server_missing()
        elif section == "[publish]":
            _flush_publish_missing()
        if not saw_server:
            out.append("[server]")
            _flush_server_missing()
        if not saw_publish:
            out.append("[publish]")
            _flush_publish_missing()

        return "\n".join(out) + "\n"

    def _ensure_avahi_daemon_conf(self) -> None:
        if sys.platform != "linux":
            return
        if not self.config.avahi_service_file or not str(self.config.avahi_service_file).startswith("/etc/avahi/"):
            return
        conf_path = Path("/etc/avahi/avahi-daemon.conf")
        if not conf_path.exists():
            return
        allow_iface = "wlan_phone" if Path("/sys/class/net/wlan_phone").exists() else None
        try:
            old_text = conf_path.read_text(encoding="utf-8")
            new_text = self.patch_avahi_daemon_conf_text(old_text, allow_interface=allow_iface)
            if new_text == old_text:
                return
            atomic_write_text(conf_path, new_text, mode=0o644)
            sync_file_to_overlay_lower(conf_path)
            logger.info(
                "Updated /etc/avahi/avahi-daemon.conf (use-ipv6=no, allow-interfaces=%s) -> restarting avahi-daemon",
                allow_iface or "all",
            )
            subprocess.run(
                ["systemctl", "restart", "avahi-daemon"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=6.0,
                check=False,
            )
        except Exception as exc:
            logger.warning("Unable to update /etc/avahi/avahi-daemon.conf: %s", exc)

    def _write_avahi_service(self) -> None:
        if not self.config.avahi_service_file or self.credentials is None:
            return
        feats = CarPlayInfoBuilder.features(self.config.audio_enabled)
        feats_str = f"0x{feats & 0xFFFFFFFF:x},0x{(feats >> 32) & 0xFFFFFFFF:x}"
        pk_hex = self.credentials.public_key_bytes.hex()
        xml = f"""<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="no">{xml_escape(self.config.accessory_name)}</name>
  <service>
    <type>_airplay._tcp</type>
    <port>{self.rtsp_port}</port>
    <txt-record>deviceid={xml_escape(self.device_id)}</txt-record>
    <txt-record>features={feats_str}</txt-record>
    <txt-record>flags=0x4</txt-record>
    <txt-record>model=TDSCarKit1,1</txt-record>
    <txt-record>srcvers=509.11</txt-record>
    <txt-record>protovers=1.1</txt-record>
    <txt-record>pi={xml_escape(self.credentials.identifier)}</txt-record>
    <txt-record>pk={pk_hex}</txt-record>
  </service>
</service-group>
"""
        path = Path(self.config.avahi_service_file)
        try:
            atomic_write_text(path, xml)
            logger.info("Updated Avahi _airplay._tcp service at %s (port=%d)", path, self.rtsp_port)
        except OSError as exc:
            logger.debug("Skipped writing Avahi service %s: %s", path, exc)
