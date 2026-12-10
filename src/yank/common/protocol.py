"""
Protocol for clipboard file transfer

Message Format (unencrypted):
┌──────────────┬──────────────┬─────────────────┬──────────────┐
│ Header (4B)  │ Type (1B)    │ Metadata (JSON) │ File Data    │
│ Total Length │ MSG_TYPE     │ Variable Length │ Binary       │
└──────────────┴──────────────┴─────────────────┴──────────────┘

Message Format (encrypted):
┌──────────────┬──────────────┬──────────────────────────────────┐
│ Header (4B)  │ Flags (1B)   │ Encrypted Payload                │
│ Total Length │ ENCRYPTED    │ (nonce + ciphertext + tag)       │
└──────────────┴──────────────┴──────────────────────────────────┘
"""
import json
import re
import struct
import hashlib
import logging
from dataclasses import dataclass, asdict
from typing import List, Optional
from pathlib import Path
import io

logger = logging.getLogger(__name__)

# Security limits
MAX_MESSAGE_SIZE = 10 * 1024 * 1024 + 1024  # 10MB + overhead for message content
MAX_BUFFER_SIZE = 20 * 1024 * 1024  # 20MB max buffer to prevent memory exhaustion


class MessageType:
    """Message types for the protocol"""
    PING = 0x01
    PONG = 0x02
    FILE_TRANSFER = 0x10      # Legacy: full file transfer (keep for small files)
    FILE_ACK = 0x11
    TEXT_TRANSFER = 0x12      # Text clipboard transfer
    TEXT_ACK = 0x13           # Text transfer acknowledgment

    # Lazy transfer messages (on-demand file transfer)
    FILE_ANNOUNCE = 0x14      # Announce files available (metadata only)
    FILE_REQUEST = 0x15       # Request file data
    FILE_CHUNK = 0x16         # Chunk of file data
    FILE_CHUNK_ACK = 0x17     # Acknowledge chunk received
    TRANSFER_COMPLETE = 0x18  # Transfer completed successfully
    TRANSFER_CANCEL = 0x19    # Cancel ongoing transfer
    TRANSFER_ERROR = 0x1A     # Error during transfer

    CLIPBOARD_CLEAR = 0x20
    AUTH_CHALLENGE = 0x30     # Server sends challenge
    AUTH_RESPONSE = 0x31      # Client responds to challenge
    AUTH_SUCCESS = 0x32       # Authentication successful
    AUTH_FAILURE = 0x33       # Authentication failed
    ERROR = 0xFF


class MessageFlags:
    """Flags for message header"""
    NONE = 0x00
    ENCRYPTED = 0x01  # Payload is encrypted


@dataclass
class FileInfo:
    """Metadata for a single file"""
    name: str
    size: int
    checksum: str  # MD5 for quick verification
    is_directory: bool = False
    relative_path: str = ""  # For preserving folder structure
    file_index: int = 0  # Index in the transfer (for multi-file)

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict):
        # Handle missing file_index for backward compatibility
        if 'file_index' not in data:
            data['file_index'] = 0
        return cls(**data)


@dataclass
class ChunkInfo:
    """Metadata for a file chunk"""
    transfer_id: str
    file_index: int  # Which file in the transfer
    chunk_index: int  # Which chunk of the file
    offset: int  # Byte offset in file
    size: int  # Size of this chunk
    checksum: str  # MD5 of this chunk
    is_last: bool = False  # Last chunk of the file

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict):
        return cls(**data)


@dataclass
class TransferProgress:
    """Progress information for a transfer"""
    transfer_id: str
    bytes_sent: int
    bytes_total: int
    files_completed: int
    files_total: int
    current_file: str
    speed_bps: float = 0.0  # Bytes per second
    eta_seconds: float = 0.0

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict):
        return cls(**data)


@dataclass
class TransferMetadata:
    """Metadata for a clipboard transfer"""
    files: List[FileInfo]
    total_size: int
    timestamp: float
    source_os: str  # 'windows' or 'macos'
    transfer_id: str = ""  # UUID for lazy transfer tracking
    expires_at: float = 0.0  # Expiry timestamp (0 = no expiry)
    chunk_size: int = 1048576  # 1MB default chunk size

    def to_dict(self):
        return {
            'files': [f.to_dict() for f in self.files],
            'total_size': self.total_size,
            'timestamp': self.timestamp,
            'source_os': self.source_os,
            'transfer_id': self.transfer_id,
            'expires_at': self.expires_at,
            'chunk_size': self.chunk_size
        }

    @classmethod
    def from_dict(cls, data: dict):
        return cls(
            files=[FileInfo.from_dict(f) for f in data['files']],
            total_size=data['total_size'],
            timestamp=data['timestamp'],
            source_os=data['source_os'],
            transfer_id=data.get('transfer_id', ''),
            expires_at=data.get('expires_at', 0.0),
            chunk_size=data.get('chunk_size', 1048576)
        )


def calculate_checksum(filepath: Path) -> str:
    """Calculate MD5 checksum of a file"""
    hasher = hashlib.md5()
    with open(filepath, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def calculate_checksum_bytes(data: bytes) -> str:
    """Calculate MD5 checksum of bytes"""
    return hashlib.md5(data).hexdigest()


class MessageBuilder:
    """Build protocol messages"""

    @staticmethod
    def _encrypt_message(message: bytes, key: bytes) -> bytes:
        """Encrypt a message and wrap with encrypted header"""
        from yank.common.crypto import encrypt

        # Original message is: [4 bytes len][1 byte type][payload]
        # We encrypt everything after the length header

        original_len = struct.unpack('>I', message[:4])[0]
        content = message[4:]  # type + payload

        # Encrypt content
        encrypted = encrypt(content, key)

        # Build new message with encrypted flag
        # Format: [4 bytes len][1 byte ENCRYPTED flag][encrypted data]
        new_content = bytes([MessageFlags.ENCRYPTED]) + encrypted
        return struct.pack('>I', len(new_content)) + new_content

    @staticmethod
    def build_ping(key: bytes = None) -> bytes:
        """Build a ping message"""
        message = struct.pack('>IB', 1, MessageType.PING)
        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message

    @staticmethod
    def build_pong(key: bytes = None) -> bytes:
        """Build a pong message"""
        message = struct.pack('>IB', 1, MessageType.PONG)
        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message
    
    @staticmethod
    def build_file_transfer(metadata: TransferMetadata, file_data: bytes, key: bytes = None) -> bytes:
        """
        Build a file transfer message

        Format:
        - 4 bytes: total message length (excluding this header)
        - 1 byte: message type
        - 4 bytes: metadata JSON length
        - N bytes: metadata JSON
        - M bytes: file data
        """
        metadata_json = json.dumps(metadata.to_dict()).encode('utf-8')
        metadata_len = len(metadata_json)

        # Message content (excluding the 4-byte length header)
        content = struct.pack('>BI', MessageType.FILE_TRANSFER, metadata_len)
        content += metadata_json
        content += file_data

        # Prepend total length
        message = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message

    @staticmethod
    def build_ack(success: bool, message: str = "", key: bytes = None) -> bytes:
        """Build an acknowledgment message"""
        ack_data = json.dumps({'success': success, 'message': message}).encode('utf-8')
        content = struct.pack('>B', MessageType.FILE_ACK) + ack_data
        msg = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(msg, key)
        return msg

    @staticmethod
    def build_error(error_message: str, key: bytes = None) -> bytes:
        """Build an error message"""
        error_data = error_message.encode('utf-8')
        content = struct.pack('>B', MessageType.ERROR) + error_data
        msg = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(msg, key)
        return msg

    @staticmethod
    def build_auth_challenge(challenge: bytes) -> bytes:
        """Build an authentication challenge message"""
        content = struct.pack('>B', MessageType.AUTH_CHALLENGE) + challenge
        return struct.pack('>I', len(content)) + content

    @staticmethod
    def build_auth_response(response: bytes) -> bytes:
        """Build an authentication response message"""
        content = struct.pack('>B', MessageType.AUTH_RESPONSE) + response
        return struct.pack('>I', len(content)) + content

    @staticmethod
    def build_auth_success() -> bytes:
        """Build an authentication success message"""
        return struct.pack('>IB', 1, MessageType.AUTH_SUCCESS)

    @staticmethod
    def build_auth_failure(reason: str = "") -> bytes:
        """Build an authentication failure message"""
        reason_data = reason.encode('utf-8')
        content = struct.pack('>B', MessageType.AUTH_FAILURE) + reason_data
        return struct.pack('>I', len(content)) + content

    @staticmethod
    def build_text_transfer(text: str, key: bytes = None) -> bytes:
        """
        Build a text transfer message

        Format:
        - 4 bytes: total message length
        - 1 byte: message type (TEXT_TRANSFER)
        - 4 bytes: text length
        - N bytes: text data (UTF-8)
        """
        text_data = text.encode('utf-8')
        content = struct.pack('>BI', MessageType.TEXT_TRANSFER, len(text_data))
        content += text_data

        message = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message

    @staticmethod
    def build_text_ack(success: bool, message: str = "", key: bytes = None) -> bytes:
        """Build a text acknowledgment message"""
        ack_data = json.dumps({'success': success, 'message': message}).encode('utf-8')
        content = struct.pack('>B', MessageType.TEXT_ACK) + ack_data
        msg = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(msg, key)
        return msg

    # ========== Lazy Transfer Messages ==========

    @staticmethod
    def build_file_announce(metadata: TransferMetadata, key: bytes = None) -> bytes:
        """
        Build a file announcement message (metadata only, no file data)

        Format:
        - 4 bytes: total message length
        - 1 byte: message type (FILE_ANNOUNCE)
        - N bytes: metadata JSON
        """
        metadata_json = json.dumps(metadata.to_dict()).encode('utf-8')
        content = struct.pack('>B', MessageType.FILE_ANNOUNCE) + metadata_json
        message = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message

    @staticmethod
    def build_file_request(transfer_id: str, file_index: int, offset: int = 0, key: bytes = None) -> bytes:
        """
        Build a file request message

        Format:
        - 4 bytes: total message length
        - 1 byte: message type (FILE_REQUEST)
        - N bytes: request JSON (transfer_id, file_index, offset)
        """
        request_data = json.dumps({
            'transfer_id': transfer_id,
            'file_index': file_index,
            'offset': offset  # For resume support
        }).encode('utf-8')
        content = struct.pack('>B', MessageType.FILE_REQUEST) + request_data
        message = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message

    @staticmethod
    def build_file_chunk(chunk_info: 'ChunkInfo', data: bytes, key: bytes = None) -> bytes:
        """
        Build a file chunk message

        Format:
        - 4 bytes: total message length
        - 1 byte: message type (FILE_CHUNK)
        - 4 bytes: chunk info JSON length
        - N bytes: chunk info JSON
        - M bytes: chunk data
        """
        chunk_json = json.dumps(chunk_info.to_dict()).encode('utf-8')
        content = struct.pack('>BI', MessageType.FILE_CHUNK, len(chunk_json))
        content += chunk_json
        content += data
        message = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message

    @staticmethod
    def build_file_chunk_ack(transfer_id: str, file_index: int, chunk_index: int, key: bytes = None) -> bytes:
        """Build a chunk acknowledgment message"""
        ack_data = json.dumps({
            'transfer_id': transfer_id,
            'file_index': file_index,
            'chunk_index': chunk_index
        }).encode('utf-8')
        content = struct.pack('>B', MessageType.FILE_CHUNK_ACK) + ack_data
        message = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message

    @staticmethod
    def build_transfer_complete(transfer_id: str, key: bytes = None) -> bytes:
        """Build a transfer complete message"""
        data = json.dumps({'transfer_id': transfer_id}).encode('utf-8')
        content = struct.pack('>B', MessageType.TRANSFER_COMPLETE) + data
        message = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message

    @staticmethod
    def build_transfer_cancel(transfer_id: str, reason: str = "", key: bytes = None) -> bytes:
        """Build a transfer cancel message"""
        data = json.dumps({
            'transfer_id': transfer_id,
            'reason': reason
        }).encode('utf-8')
        content = struct.pack('>B', MessageType.TRANSFER_CANCEL) + data
        message = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message

    @staticmethod
    def build_transfer_error(transfer_id: str, error: str, key: bytes = None) -> bytes:
        """Build a transfer error message"""
        data = json.dumps({
            'transfer_id': transfer_id,
            'error': error
        }).encode('utf-8')
        content = struct.pack('>B', MessageType.TRANSFER_ERROR) + data
        message = struct.pack('>I', len(content)) + content

        if key:
            return MessageBuilder._encrypt_message(message, key)
        return message


def _safe_json_parse(data: bytes, expected_keys: list = None) -> tuple:
    """
    Safely parse JSON data with error handling.

    Args:
        data: Bytes to parse as JSON
        expected_keys: Optional list of keys that must be present

    Returns:
        (success: bool, result: dict or error_message: str)
    """
    try:
        result = json.loads(data.decode('utf-8'))
        if expected_keys:
            missing = [k for k in expected_keys if k not in result]
            if missing:
                return (False, f"Missing keys: {missing}")
        return (True, result)
    except UnicodeDecodeError as e:
        return (False, f"Invalid UTF-8 encoding: {e}")
    except json.JSONDecodeError as e:
        return (False, f"Invalid JSON: {e}")


class MessageParser:
    """Parse protocol messages"""

    def __init__(self, key: bytes = None):
        self.buffer = bytearray()
        self.key = key  # Encryption key for decryption

    def set_key(self, key: bytes):
        """Set the encryption key for decryption"""
        self.key = key

    def feed(self, data: bytes) -> bool:
        """
        Feed data into the parser buffer.

        Returns:
            True if data was accepted, False if buffer overflow would occur
        """
        if len(self.buffer) + len(data) > MAX_BUFFER_SIZE:
            logger.error(f"Buffer overflow prevented: {len(self.buffer)} + {len(data)} > {MAX_BUFFER_SIZE}")
            self.buffer.clear()
            return False
        self.buffer.extend(data)
        return True

    def parse_one(self) -> Optional[tuple]:
        """
        Try to parse one complete message from buffer

        Returns: (message_type, payload) or None if incomplete
        """
        # Need at least 5 bytes (4 length + 1 type/flag)
        if len(self.buffer) < 5:
            return None

        # Read message length
        msg_len = struct.unpack('>I', self.buffer[:4])[0]

        # Validate message length to prevent DoS
        if msg_len > MAX_MESSAGE_SIZE:
            logger.error(f"Message too large: {msg_len} bytes (max: {MAX_MESSAGE_SIZE})")
            self.buffer.clear()
            return (MessageType.ERROR, b"Message exceeds maximum size")

        # Check if we have the full message
        total_needed = 4 + msg_len
        if len(self.buffer) < total_needed:
            return None

        # Check if encrypted
        first_byte = self.buffer[4]

        if first_byte == MessageFlags.ENCRYPTED:
            # Check for encryption key BEFORE consuming buffer
            if not self.key:
                logger.warning("Received encrypted message but no key set")
                # Still consume the message to avoid buffer buildup
                del self.buffer[:total_needed]
                return (MessageType.ERROR, b"No encryption key")

            # Encrypted message
            encrypted_data = bytes(self.buffer[5:total_needed])

            # Remove from buffer
            del self.buffer[:total_needed]

            try:
                from yank.common.crypto import decrypt
                decrypted = decrypt(encrypted_data, self.key)

                # Decrypted data is: [1 byte type][payload]
                msg_type = decrypted[0]
                payload = decrypted[1:]

                return (msg_type, payload)

            except Exception as e:
                logger.error(f"Decryption failed: {e}")
                return (MessageType.ERROR, f"Decryption failed: {e}".encode())

        else:
            # Unencrypted message
            msg_type = first_byte
            payload = bytes(self.buffer[5:total_needed])

            # Remove from buffer
            del self.buffer[:total_needed]

            return (msg_type, payload)
    
    @staticmethod
    def parse_file_transfer(payload: bytes) -> tuple:
        """
        Parse a file transfer payload

        Returns: (TransferMetadata, file_data)
        Raises: ValueError if parsing fails
        """
        # First 4 bytes are metadata length
        metadata_len = struct.unpack('>I', payload[:4])[0]

        # Extract metadata JSON
        success, result = _safe_json_parse(payload[4:4+metadata_len])
        if not success:
            raise ValueError(f"Failed to parse file transfer metadata: {result}")
        metadata = TransferMetadata.from_dict(result)

        # Rest is file data
        file_data = payload[4+metadata_len:]

        return (metadata, file_data)

    @staticmethod
    def parse_ack(payload: bytes) -> dict:
        """Parse an acknowledgment payload"""
        success, result = _safe_json_parse(payload, expected_keys=['success'])
        if not success:
            raise ValueError(f"Failed to parse ack: {result}")
        return result

    @staticmethod
    def parse_error(payload: bytes) -> str:
        """Parse an error payload"""
        try:
            return payload.decode('utf-8')
        except UnicodeDecodeError:
            return payload.decode('utf-8', errors='replace')

    @staticmethod
    def parse_text_transfer(payload: bytes) -> str:
        """
        Parse a text transfer payload

        Returns: The text string
        Raises: ValueError if parsing fails
        """
        # First 4 bytes are text length
        text_len = struct.unpack('>I', payload[:4])[0]
        text_data = payload[4:4 + text_len]
        try:
            return text_data.decode('utf-8')
        except UnicodeDecodeError as e:
            raise ValueError(f"Failed to decode text: {e}")

    @staticmethod
    def parse_text_ack(payload: bytes) -> dict:
        """Parse a text acknowledgment payload"""
        success, result = _safe_json_parse(payload, expected_keys=['success'])
        if not success:
            raise ValueError(f"Failed to parse text ack: {result}")
        return result

    # ========== Lazy Transfer Parsers ==========

    @staticmethod
    def parse_file_announce(payload: bytes) -> TransferMetadata:
        """Parse a file announcement payload"""
        success, result = _safe_json_parse(payload)
        if not success:
            raise ValueError(f"Failed to parse file announce: {result}")
        return TransferMetadata.from_dict(result)

    @staticmethod
    def parse_file_request(payload: bytes) -> dict:
        """Parse a file request payload"""
        success, result = _safe_json_parse(payload, expected_keys=['transfer_id', 'file_index'])
        if not success:
            raise ValueError(f"Failed to parse file request: {result}")
        return result

    @staticmethod
    def parse_file_chunk(payload: bytes) -> tuple:
        """
        Parse a file chunk payload

        Returns: (ChunkInfo, chunk_data)
        Raises: ValueError if parsing fails
        """
        # First 4 bytes are chunk info JSON length
        chunk_info_len = struct.unpack('>I', payload[:4])[0]

        # Extract chunk info JSON
        success, result = _safe_json_parse(payload[4:4 + chunk_info_len])
        if not success:
            raise ValueError(f"Failed to parse chunk info: {result}")
        chunk_info = ChunkInfo.from_dict(result)

        # Rest is chunk data
        chunk_data = payload[4 + chunk_info_len:]

        return (chunk_info, chunk_data)

    @staticmethod
    def parse_file_chunk_ack(payload: bytes) -> dict:
        """Parse a chunk acknowledgment payload"""
        success, result = _safe_json_parse(payload, expected_keys=['transfer_id', 'file_index', 'chunk_index'])
        if not success:
            raise ValueError(f"Failed to parse chunk ack: {result}")
        return result

    @staticmethod
    def parse_transfer_complete(payload: bytes) -> dict:
        """Parse a transfer complete payload"""
        success, result = _safe_json_parse(payload, expected_keys=['transfer_id'])
        if not success:
            raise ValueError(f"Failed to parse transfer complete: {result}")
        return result

    @staticmethod
    def parse_transfer_cancel(payload: bytes) -> dict:
        """Parse a transfer cancel payload"""
        success, result = _safe_json_parse(payload, expected_keys=['transfer_id'])
        if not success:
            raise ValueError(f"Failed to parse transfer cancel: {result}")
        return result

    @staticmethod
    def parse_transfer_error(payload: bytes) -> dict:
        """Parse a transfer error payload"""
        success, result = _safe_json_parse(payload, expected_keys=['transfer_id'])
        if not success:
            raise ValueError(f"Failed to parse transfer error: {result}")
        return result


def pack_files(file_paths: List[Path], base_path: Optional[Path] = None) -> tuple:
    """
    Pack multiple files into a single binary blob with metadata
    
    Returns: (TransferMetadata, packed_bytes)
    """
    import time
    import platform
    
    files_info = []
    data_stream = io.BytesIO()
    total_size = 0
    
    for filepath in file_paths:
        filepath = Path(filepath)
        
        if filepath.is_dir():
            # For directories, we'll pack all contents
            for subpath in filepath.rglob('*'):
                if subpath.is_file():
                    rel_path = subpath.relative_to(filepath.parent)
                    file_size = subpath.stat().st_size
                    checksum = calculate_checksum(subpath)

                    files_info.append(FileInfo(
                        name=subpath.name,
                        size=file_size,
                        checksum=checksum,
                        is_directory=False,
                        relative_path=rel_path.as_posix()
                    ))
                    
                    with open(subpath, 'rb') as f:
                        data_stream.write(f.read())
                    total_size += file_size
        else:
            # Single file
            file_size = filepath.stat().st_size
            checksum = calculate_checksum(filepath)
            
            rel_path = filepath.name
            if base_path:
                rel_path = filepath.relative_to(base_path).as_posix()
            
            files_info.append(FileInfo(
                name=filepath.name,
                size=file_size,
                checksum=checksum,
                is_directory=False,
                relative_path=rel_path
            ))
            
            with open(filepath, 'rb') as f:
                data_stream.write(f.read())
            total_size += file_size
    
    metadata = TransferMetadata(
        files=files_info,
        total_size=total_size,
        timestamp=time.time(),
        source_os='windows' if platform.system() == 'Windows' else 'macos'
    )
    
    return (metadata, data_stream.getvalue())


def received_file_path(dest_dir: Path, file_info: FileInfo) -> Path:
    """Where a file received from the peer is written, always inside dest_dir.

    relative_path is peer-supplied. Senders use '/' on the wire, but older
    Windows senders wrote '\\', so both separate components. Components that
    could escape dest_dir ('..', drive letters, empty parts) are dropped.
    """
    raw = file_info.relative_path or file_info.name
    parts = [p for p in re.split(r'[\\/]+', raw)
             if p not in ('', '.', '..') and ':' not in p]
    if not parts:
        fallback = re.split(r'[\\/]+', file_info.name)[-1]
        parts = [fallback if fallback not in ('', '.', '..') and ':' not in fallback else 'file']

    dest_dir = Path(dest_dir)
    dest_path = dest_dir.joinpath(*parts)
    resolved_root = dest_dir.resolve()
    if resolved_root not in dest_path.resolve().parents:
        raise ValueError(f"Refusing to write outside {dest_dir}: {raw!r}")
    return dest_path


def top_level_entries(dest_dir: Path, paths: List[Path]) -> List[Path]:
    """The items to put on the clipboard for files received into dest_dir.

    A copied folder arrives as many files under dest_dir/<folder>; pasting
    should give back the folder, not every file inside it.
    """
    dest_dir = Path(dest_dir)
    entries: List[Path] = []
    for path in paths:
        try:
            first = Path(path).relative_to(dest_dir).parts[0]
        except (ValueError, IndexError):
            entry = Path(path)
        else:
            entry = dest_dir / first
        if entry not in entries:
            entries.append(entry)
    return entries


def unpack_files(metadata: TransferMetadata, data: bytes, dest_dir: Path) -> List[Path]:
    """
    Unpack files from binary blob to destination directory
    
    Returns: List of extracted file paths
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    
    extracted_paths = []
    offset = 0
    
    for file_info in metadata.files:
        dest_path = received_file_path(dest_dir, file_info)
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        # Handle name collisions
        if dest_path.exists():
            stem = dest_path.stem
            suffix = dest_path.suffix
            counter = 1
            while dest_path.exists():
                dest_path = dest_path.parent / f"{stem}_{counter}{suffix}"
                counter += 1
        
        # Extract file data
        file_data = data[offset:offset + file_info.size]
        offset += file_info.size
        
        # Verify checksum
        actual_checksum = calculate_checksum_bytes(file_data)
        if actual_checksum != file_info.checksum:
            raise ValueError(f"Checksum mismatch for {file_info.name}")
        
        # Write file
        with open(dest_path, 'wb') as f:
            f.write(file_data)
        
        extracted_paths.append(dest_path)
    
    return extracted_paths
