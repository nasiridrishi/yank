"""
Device Pairing Module for clipboard-sync

Handles PIN-based pairing between devices:
1. Device A generates a 6-digit PIN, shows it, and waits for a connection
2. Device B connects and runs SPAKE2 with Device A, both using the PIN
3. Each side proves it derived the same key; only then is the pairing stored
4. Future connections use the shared key for encryption

The PIN never crosses the wire, and someone who records the pairing traffic
learns neither the PIN nor the key. An active attacker gets one PIN guess per
pairing session, because the server ends the session after a failed guess.

SPAKE2 (RFC 9382) needs group arithmetic that the `cryptography` package does
not expose for its elliptic curves, so it runs here in the RFC 3526 3072-bit
MODP group with Python's built-in modular exponentiation.

Pairing messages (protocol version 2, all on port 9877) are framed as
type (1 byte) | body length (2 bytes, big-endian) | body:

    client -> server  PAIR_HELLO    version | id | name | SPAKE2 element T
    server -> client  PAIR_REPLY    id | name | SPAKE2 element S
    client -> server  PAIR_CONFIRM  client key-confirmation MAC
    server -> client  PAIR_CONFIRM  server key-confirmation MAC
                      or PAIR_FAILURE with a UTF-8 reason
"""
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import struct
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, Optional, Tuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from yank.common.crypto import KEY_SIZE, generate_pin

logger = logging.getLogger(__name__)

# Protocol version 1 sends the PIN and both key halves in plaintext. Its request
# type is recognised only so that a version 1 peer can be told to update.
PAIR_REQUEST = 0x01
PAIR_FAILURE = 0x05
PAIR_HELLO = 0x11
PAIR_REPLY = 0x12
PAIR_CONFIRM = 0x13

PROTOCOL_VERSION = 2

UPDATE_BOTH_DEVICES = (
    "Incompatible pairing protocol - update yank on both devices and pair again"
)

# Config file location
def get_config_dir() -> Path:
    """Get the config directory for storing pairing info"""
    if os.name == 'nt':  # Windows
        config_dir = Path(os.environ.get('APPDATA', Path.home())) / 'clipboard-sync'
    else:  # macOS/Linux
        config_dir = Path.home() / '.clipboard-sync'

    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir


def get_pairing_file() -> Path:
    """Get the path to the pairing config file"""
    return get_config_dir() / 'pairing.json'


@dataclass
class PairedDevice:
    """Information about a paired device"""
    device_id: str          # Unique device identifier
    device_name: str        # Human-readable name
    shared_key: str         # Hex-encoded shared encryption key
    paired_at: str          # ISO timestamp
    last_seen: str = ""     # Last successful connection

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> 'PairedDevice':
        return cls(**data)


class PairingManager:
    """Manages device pairing and key storage"""

    def __init__(self):
        self._paired_device: Optional[PairedDevice] = None
        self._encryption_key: Optional[bytes] = None
        self._load_pairing()

    def _load_pairing(self):
        """Load pairing info from disk"""
        pairing_file = get_pairing_file()

        if pairing_file.exists():
            try:
                with open(pairing_file, 'r') as f:
                    data = json.load(f)

                if data.get('paired_device'):
                    self._paired_device = PairedDevice.from_dict(data['paired_device'])
                    self._encryption_key = bytes.fromhex(self._paired_device.shared_key)
                    logger.info(f"Loaded pairing with device: {self._paired_device.device_name}")
            except Exception as e:
                logger.error(f"Failed to load pairing: {e}")

    def _save_pairing(self):
        """Save pairing info to disk"""
        pairing_file = get_pairing_file()

        data = {
            'paired_device': self._paired_device.to_dict() if self._paired_device else None
        }

        try:
            with open(pairing_file, 'w') as f:
                json.dump(data, f, indent=2)

            # Set restrictive permissions on Unix
            if os.name != 'nt':
                os.chmod(pairing_file, 0o600)

        except Exception as e:
            logger.error(f"Failed to save pairing: {e}")

    def is_paired(self) -> bool:
        """Check if we have a paired device"""
        return self._paired_device is not None

    def get_encryption_key(self) -> Optional[bytes]:
        """Get the encryption key for the paired device"""
        return self._encryption_key

    def get_paired_device(self) -> Optional[PairedDevice]:
        """Get info about the paired device"""
        return self._paired_device

    def set_pairing(self, device_id: str, device_name: str, shared_key: bytes):
        """Store a new pairing"""
        self._paired_device = PairedDevice(
            device_id=device_id,
            device_name=device_name,
            shared_key=shared_key.hex(),
            paired_at=datetime.now().isoformat(),
            last_seen=datetime.now().isoformat()
        )
        self._encryption_key = shared_key
        self._save_pairing()
        logger.info(f"Paired with device: {device_name}")

    def update_last_seen(self):
        """Update the last seen timestamp"""
        if self._paired_device:
            self._paired_device.last_seen = datetime.now().isoformat()
            self._save_pairing()

    def clear_pairing(self):
        """Remove the current pairing"""
        self._paired_device = None
        self._encryption_key = None
        self._save_pairing()
        logger.info("Pairing cleared")

    def verify_device(self, device_id: str) -> bool:
        """Verify if a device ID matches our paired device"""
        if not self._paired_device:
            return False
        return self._paired_device.device_id == device_id


def get_device_id() -> str:
    """Generate a unique device ID based on machine characteristics"""
    import platform

    # Combine hostname and platform info for a semi-stable ID
    info = f"{platform.node()}-{platform.system()}-{platform.machine()}"
    return hashlib.sha256(info.encode()).hexdigest()[:16]


def get_device_name() -> str:
    """Get a human-readable device name"""
    import platform
    return f"{platform.node()} ({platform.system()})"


# RFC 3526 group 15: a 3072-bit safe prime P = 2Q + 1. G = 2 generates the
# subgroup of quadratic residues, which has prime order Q.
_P = int(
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
_Q = (_P - 1) // 2
_G = 2
_ELEMENT_SIZE = (_P.bit_length() + 7) // 8
_MAC_SIZE = 32
_PROTOCOL_LABEL = b"yank-pairing-v2-spake2-modp3072"


def _hash_to_group(label: bytes) -> int:
    """Map a label to a subgroup element whose discrete log nobody knows.

    Squaring a hash-derived integer lands in the order-Q subgroup without
    anyone having picked an exponent, which is what SPAKE2 requires of M and N.
    """
    digest = hashlib.shake_256(_PROTOCOL_LABEL + b"|" + label).digest(_ELEMENT_SIZE + 32)
    return pow(int.from_bytes(digest, "big") % _P, 2, _P)


_M = _hash_to_group(b"M")
_N = _hash_to_group(b"N")


def _pin_scalar(pin: str) -> int:
    digest = hashlib.sha512(_PROTOCOL_LABEL + b"|PIN|" + pin.encode("utf-8")).digest()
    return int.from_bytes(digest, "big") % _Q


def _encode_element(element: int) -> bytes:
    return element.to_bytes(_ELEMENT_SIZE, "big")


def _decode_element(data: bytes) -> Optional[int]:
    """Decode a peer's group element, or None if it is not in the subgroup.

    Rejecting 1, P-1 and non-residues stops a peer from forcing the shared
    secret into a small subgroup.
    """
    if len(data) != _ELEMENT_SIZE:
        return None
    element = int.from_bytes(data, "big")
    if not 1 < element < _P - 1:
        return None
    if pow(element, _Q, _P) != 1:
        return None
    return element


class _Spake2:
    """One side of a SPAKE2 exchange (RFC 9382) in the MODP group above."""

    def __init__(self, pin: str, is_client: bool):
        self._w = _pin_scalar(pin)
        self._is_client = is_client
        self._x = secrets.randbelow(_Q - 1) + 1
        blind = _M if is_client else _N
        self.element = pow(_G, self._x, _P) * pow(blind, self._w, _P) % _P

    def shared_secret(self, peer_element: int) -> int:
        peer_blind = _N if self._is_client else _M
        unblind = pow(pow(peer_blind, self._w, _P), -1, _P)
        secret = pow(peer_element * unblind % _P, self._x, _P)
        if secret == 1:
            raise ValueError("degenerate SPAKE2 shared secret")
        return secret

    def derive_keys(self, client_identity: bytes, server_identity: bytes,
                    client_element: int, server_element: int,
                    secret: int) -> Tuple[bytes, bytes, bytes]:
        """Return (shared_key, client_mac, server_mac) for this transcript."""
        return _derive_keys(self._w, client_identity, server_identity,
                            client_element, server_element, secret)


def _length_prefixed(*parts: bytes) -> bytes:
    return b"".join(struct.pack("<Q", len(part)) + part for part in parts)


def _derive_keys(w: int, client_identity: bytes, server_identity: bytes,
                 client_element: int, server_element: int,
                 secret: int) -> Tuple[bytes, bytes, bytes]:
    transcript = _length_prefixed(
        _PROTOCOL_LABEL,
        client_identity,
        server_identity,
        _encode_element(client_element),
        _encode_element(server_element),
        _encode_element(secret),
        w.to_bytes(_ELEMENT_SIZE, "big"),
    )
    okm = HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_SIZE + 2 * _MAC_SIZE,
        salt=None,
        info=_PROTOCOL_LABEL + b"|keys",
    ).derive(transcript)
    shared_key = okm[:KEY_SIZE]
    client_confirm_key = okm[KEY_SIZE:KEY_SIZE + _MAC_SIZE]
    server_confirm_key = okm[KEY_SIZE + _MAC_SIZE:]
    transcript_hash = hashlib.sha256(transcript).digest()
    client_mac = hmac.new(client_confirm_key, b"client" + transcript_hash, hashlib.sha256).digest()
    server_mac = hmac.new(server_confirm_key, b"server" + transcript_hash, hashlib.sha256).digest()
    return shared_key, client_mac, server_mac


class _ConnectionClosed(ConnectionError):
    pass


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise _ConnectionClosed("connection closed by the other device")
        buf += chunk
    return bytes(buf)


def _send_frame(sock: socket.socket, msg_type: int, body: bytes = b"") -> None:
    sock.sendall(struct.pack("!BH", msg_type, len(body)) + body)


def _recv_frame(sock: socket.socket) -> Tuple[int, bytes]:
    msg_type, length = struct.unpack("!BH", _recv_exact(sock, 3))
    return msg_type, _recv_exact(sock, length)


def _send_failure(sock: socket.socket, reason: str) -> None:
    try:
        _send_frame(sock, PAIR_FAILURE, reason.encode("utf-8"))
    except OSError:
        pass


def _encode_identity(device_id: str, device_name: str) -> bytes:
    id_bytes = device_id.encode("utf-8")[:255]
    name_bytes = device_name.encode("utf-8")[:255]
    return bytes([len(id_bytes)]) + id_bytes + bytes([len(name_bytes)]) + name_bytes


def _parse_identity_and_element(body: bytes) -> Optional[Tuple[str, str, int, bytes]]:
    """Decode id | name | element into (device_id, device_name, element, identity bytes)."""
    try:
        pos = 0
        id_len = body[pos]
        pos += 1
        device_id = body[pos:pos + id_len].decode("utf-8")
        pos += id_len
        name_len = body[pos]
        pos += 1
        device_name = body[pos:pos + name_len].decode("utf-8")
        pos += name_len
    except (IndexError, UnicodeDecodeError):
        return None
    if len(device_id.encode("utf-8")) != id_len or len(device_name.encode("utf-8")) != name_len:
        return None
    element = _decode_element(body[pos:])
    if element is None:
        return None
    return device_id, device_name, element, body[:pos]


class _Hello(NamedTuple):
    version: int
    device_id: str
    device_name: str
    element: int
    identity: bytes


def _parse_hello(body: bytes) -> Optional[_Hello]:
    """Decode a PAIR_HELLO body. Returns None unless it is complete and well-formed.

    A hello from a different protocol version is returned with only its
    version filled in, so the server can tell that peer to update.
    """
    if not body:
        return None
    version = body[0]
    if version != PROTOCOL_VERSION:
        return _Hello(version, "", "", 0, b"")
    parsed = _parse_identity_and_element(body[1:])
    if parsed is None:
        return None
    return _Hello(version, *parsed)


def _parse_legacy_request(data: bytes) -> bool:
    """Whether data is a complete protocol version 1 PAIR_REQUEST.

    Layout: type | pin_len | pin | device_id (16) | name_len | name | key_part.
    """
    try:
        if len(data) < 2 or data[0] != PAIR_REQUEST:
            return False
        pin_len = data[1]
        pos = 2 + pin_len + 16
        name_len = data[pos]
        pos += 1 + name_len
    except IndexError:
        return False
    return len(data) == pos + KEY_SIZE


_LEGACY = object()


def _read_hello(sock: socket.socket):
    """Read the first message of a pairing connection.

    Returns a _Hello, _LEGACY for a version 1 request, or None for anything
    else. Raises OSError if the connection fails or stalls.
    """
    first = sock.recv(1)
    if not first:
        return None
    if first[0] == PAIR_REQUEST:
        # Version 1 clients send the whole request in one write.
        return _LEGACY if _parse_legacy_request(first + sock.recv(1024)) else None
    if first[0] != PAIR_HELLO:
        return None
    (length,) = struct.unpack("!H", _recv_exact(sock, 2))
    return _parse_hello(_recv_exact(sock, length))


class PairingServer:
    """Server side of pairing - generates PIN and waits for connection"""

    def __init__(self, port: int = 9877):
        self.port = port
        self.pin: Optional[str] = None
        self._server_socket: Optional[socket.socket] = None
        self._running = False

    def start_pairing(self, timeout: int = 120) -> Tuple[bool, str]:
        """
        Start the pairing process as server (PIN displayer)

        Args:
            timeout: Seconds to wait for client connection

        Returns:
            (success, message) tuple
        """
        self.pin = generate_pin()

        try:
            self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._server_socket.bind(('0.0.0.0', self.port))
            self._server_socket.listen(5)
            self._server_socket.settimeout(timeout)

            # Get local IP addresses
            local_ips = self._get_local_ips()

            print(f"\n{'='*50}")
            print("  PAIRING MODE")
            print(f"{'='*50}")
            print(f"\n  PIN: {self.pin}")
            print("\n  On the other device, run:")
            print("")
            for ip in local_ips:
                print(f"    yank join {ip} {self.pin}")
            print("")
            print(f"  Waiting for connection... (timeout: {timeout}s)")
            print(f"{'='*50}\n")

            self._running = True
            deadline = time.monotonic() + timeout

            # Anything on the LAN can open a connection to this port (a port
            # scanner, a stray health check), so a connection that does not
            # carry a well-formed hello is dropped and pairing keeps waiting.
            # Once a peer has sent a well-formed hello, that peer's outcome
            # ends the session, which keeps each PIN to a single guess.
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout()
                self._server_socket.settimeout(remaining)

                client_socket, addr = self._server_socket.accept()
                logger.info(f"Pairing connection from {addr}")

                try:
                    client_socket.settimeout(min(30, remaining))
                    try:
                        hello = _read_hello(client_socket)
                    except OSError as e:
                        logger.warning(f"Ignoring pairing connection from {addr}: {e}")
                        continue

                    if hello is _LEGACY:
                        # A version 1 request carries the PIN in plaintext, so
                        # this PIN may already be known to an eavesdropper.
                        client_socket.sendall(bytes([PAIR_FAILURE]) + UPDATE_BOTH_DEVICES.encode("utf-8"))
                        return False, ("The other device runs an older yank that pairs insecurely - "
                                       "update yank on both devices and pair again")
                    if hello is None:
                        logger.warning(f"Ignoring malformed pairing request from {addr}")
                        continue
                    if hello.version != PROTOCOL_VERSION:
                        # Such a hello consumed no PIN guess, and a stray that
                        # merely starts with PAIR_HELLO lands here too.
                        logger.warning(f"Rejected pairing protocol version {hello.version} from {addr}")
                        print(f"  {addr[0]} uses a different pairing protocol - "
                              f"update yank on both devices.")
                        _send_failure(client_socket, UPDATE_BOTH_DEVICES)
                        continue

                    return self._complete_pairing(client_socket, hello)

                finally:
                    client_socket.close()

        except socket.timeout:
            return False, "Pairing timed out - no device connected"
        except Exception as e:
            logger.error(f"Pairing error: {e}")
            return False, f"Pairing failed: {e}"
        finally:
            self._running = False
            if self._server_socket:
                self._server_socket.close()

    def _complete_pairing(self, sock: socket.socket, hello: _Hello) -> Tuple[bool, str]:
        spake = _Spake2(self.pin, is_client=False)
        our_identity = _encode_identity(get_device_id(), get_device_name())
        _send_frame(sock, PAIR_REPLY, our_identity + _encode_element(spake.element))

        shared_key, client_mac, server_mac = spake.derive_keys(
            hello.identity, our_identity, hello.element, spake.element,
            spake.shared_secret(hello.element),
        )

        try:
            msg_type, body = _recv_frame(sock)
        except OSError as e:
            return False, f"Pairing failed: no confirmation from the other device ({e})"

        if msg_type != PAIR_CONFIRM or not hmac.compare_digest(body, client_mac):
            _send_failure(sock, "Invalid PIN")
            return False, "Invalid PIN entered"

        _send_frame(sock, PAIR_CONFIRM, server_mac)

        manager = get_pairing_manager()
        manager.set_pairing(hello.device_id, hello.device_name, shared_key)

        return True, f"Successfully paired with {hello.device_name}"

    def _get_local_ips(self) -> list:
        """Get list of local IP addresses for display"""
        ips = []
        try:
            # Get all network interfaces
            hostname = socket.gethostname()
            # Try to get all IPs associated with hostname
            try:
                for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
                    ip = info[4][0]
                    if not ip.startswith('127.'):
                        ips.append(ip)
            except socket.gaierror:
                pass

            # Also try connecting to external address to find primary IP
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.connect(('8.8.8.8', 80))
                primary_ip = s.getsockname()[0]
                s.close()
                if primary_ip not in ips:
                    ips.insert(0, primary_ip)
            except:
                pass

            # Remove duplicates while preserving order
            seen = set()
            unique_ips = []
            for ip in ips:
                if ip not in seen:
                    seen.add(ip)
                    unique_ips.append(ip)
            ips = unique_ips

        except Exception as e:
            logger.debug(f"Error getting local IPs: {e}")

        # Fallback if no IPs found
        if not ips:
            ips = ['<your-ip>']

        return ips

    def stop(self):
        """Stop the pairing server"""
        self._running = False
        if self._server_socket:
            try:
                self._server_socket.close()
            except:
                pass


class PairingClient:
    """Client side of pairing - enters PIN and connects to server"""

    def __init__(self, host: str, port: int = 9877):
        self.host = host
        self.port = port

    def pair_with_pin(self, pin: str) -> Tuple[bool, str]:
        """
        Connect to pairing server and complete pairing with PIN

        Args:
            pin: 6-digit PIN displayed on server

        Returns:
            (success, message) tuple
        """
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(30)
            sock.connect((self.host, self.port))

            try:
                return self._run_handshake(sock, pin)
            finally:
                sock.close()

        except ConnectionRefusedError:
            return False, f"Could not connect to {self.host}:{self.port} - is pairing mode active?"
        except socket.timeout:
            return False, "Connection timed out"
        except Exception as e:
            logger.error(f"Pairing error: {e}")
            return False, f"Pairing failed: {e}"

    def _run_handshake(self, sock: socket.socket, pin: str) -> Tuple[bool, str]:
        spake = _Spake2(pin, is_client=True)
        our_identity = _encode_identity(get_device_id(), get_device_name())
        _send_frame(sock, PAIR_HELLO,
                    bytes([PROTOCOL_VERSION]) + our_identity + _encode_element(spake.element))

        try:
            msg_type, body = _recv_frame(sock)
        except _ConnectionClosed:
            # A version 1 server drops a hello it cannot parse without replying.
            return False, ("The other device closed the connection without answering. "
                           "If it runs an older yank, update yank on both devices and pair again.")

        if msg_type == PAIR_FAILURE:
            return False, f"Pairing rejected: {body.decode('utf-8', 'replace')}"
        if msg_type != PAIR_REPLY:
            return False, "Unexpected response"

        reply = _parse_identity_and_element(body)
        if reply is None:
            return False, "Malformed response from the other device"
        their_device_id, their_device_name, server_element, their_identity = reply

        shared_key, client_mac, server_mac = spake.derive_keys(
            our_identity, their_identity, spake.element, server_element,
            spake.shared_secret(server_element),
        )
        _send_frame(sock, PAIR_CONFIRM, client_mac)

        msg_type, body = _recv_frame(sock)
        if msg_type == PAIR_FAILURE:
            return False, f"Pairing rejected: {body.decode('utf-8', 'replace')}"
        if msg_type != PAIR_CONFIRM or not hmac.compare_digest(body, server_mac):
            return False, "Pairing failed: the other device could not prove it knows the PIN"

        manager = get_pairing_manager()
        manager.set_pairing(their_device_id, their_device_name, shared_key)

        return True, f"Successfully paired with {their_device_name}"


# Global pairing manager instance
_pairing_manager: Optional[PairingManager] = None


def get_pairing_manager() -> PairingManager:
    """Get the global pairing manager instance"""
    global _pairing_manager
    if _pairing_manager is None:
        _pairing_manager = PairingManager()
    return _pairing_manager


def is_paired() -> bool:
    """Check if device is paired"""
    return get_pairing_manager().is_paired()


def get_encryption_key() -> Optional[bytes]:
    """Get encryption key if paired"""
    return get_pairing_manager().get_encryption_key()


def require_pairing() -> bool:
    """Check if pairing is required (returns True if NOT paired)"""
    return not is_paired()
