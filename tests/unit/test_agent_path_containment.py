"""
A paired peer names the files it sends, so every path in agent.py that writes
received data has to keep those names inside the receive directory.

No socket is bound: frames are fed in directly or through a fake socket.
"""
import time
from unittest.mock import MagicMock, patch

import pytest

from yank import config
from yank.agent import SyncAgent
from yank.common.protocol import (
    ChunkInfo,
    FileInfo,
    MessageBuilder,
    MessageParser,
    MessageType,
    TransferMetadata,
    calculate_checksum_bytes,
)

DATA = b"payload"
TRANSFER_ID = "transfer-1"


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path / "temp")
    with patch("yank.agent.get_pairing_manager") as pairing, \
         patch("yank.agent.get_transfer_manager") as transfers:
        pairing.return_value.get_encryption_key.return_value = None
        manager = transfers.return_value
        manager.chunk_timeout = 1
        manager.get_checkpoint.return_value = None
        manager.start_transfer.return_value.is_set.return_value = False
        agent = SyncAgent(require_pairing=False)
    agent.set_peer("192.0.2.1", 1)
    return agent


@pytest.fixture(params=[
    {"relative_path": "../../escaped.txt"},
    {"relative_path": "..\\..\\escaped.txt"},
    {"relative_path": "folder/../../../escaped.txt"},
    {"relative_path": "ABSOLUTE"},
    {"name": "../../escaped.txt"},
], ids=["posix", "windows", "nested", "absolute", "name"])
def hostile(request, tmp_path):
    fields = {"name": "ok.txt", "size": len(DATA), "checksum": calculate_checksum_bytes(DATA)}
    fields.update(request.param)
    if fields.get("relative_path") == "ABSOLUTE":
        fields["relative_path"] = str(tmp_path / "escaped.txt")
    return TransferMetadata(
        files=[FileInfo(**fields)],
        total_size=len(DATA),
        timestamp=time.time(),
        source_os="macos",
        transfer_id=TRANSFER_ID,
        expires_at=time.time() + 60,
    )


def chunk_frame() -> bytes:
    info = ChunkInfo(
        transfer_id=TRANSFER_ID,
        file_index=0,
        chunk_index=0,
        offset=0,
        size=len(DATA),
        checksum=calculate_checksum_bytes(DATA),
        is_last=True,
    )
    return MessageBuilder.build_file_chunk(info, DATA)


def assert_only_written_inside(dest, root):
    written = [p for p in root.rglob("*") if p.is_file()]
    assert [p.read_bytes() for p in written] == [DATA]
    assert dest.resolve() in written[0].resolve().parents


def test_requested_download_stays_in_the_receive_directory(agent, hostile, tmp_path):
    dest = tmp_path / "a" / "b" / "recv"
    agent._registry.register_pending(TRANSFER_ID, hostile)
    sock = MagicMock()
    sock.recv.side_effect = [chunk_frame()]

    with patch("yank.agent.socket.socket", return_value=sock):
        assert agent.request_transfer(TRANSFER_ID, dest)

    assert_only_written_inside(dest, tmp_path)


def test_pushed_chunk_stays_in_the_receive_directory(agent, hostile, tmp_path):
    dest = tmp_path / "a" / "b" / "recv"
    agent._registry.register_pending(TRANSFER_ID, hostile)
    agent._registry.start_transfer(TRANSFER_ID, dest)
    parser = MessageParser()
    parser.feed(chunk_frame())
    msg_type, payload = parser.parse_one()
    assert msg_type == MessageType.FILE_CHUNK

    agent._handle_message(MagicMock(), msg_type, payload)

    assert_only_written_inside(dest, tmp_path)
