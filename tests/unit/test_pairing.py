"""
Tests for PIN pairing (yank.common.pairing).

The server/client tests use real sockets on 127.0.0.1 and point the pairing
store at a temporary directory, so nothing touches the user's real pairing.
"""
import json
import select
import socket
import struct
import threading
import time

import pytest

from yank.common import pairing
from yank.common.crypto import KEY_SIZE
from yank.common.pairing import (
    _ELEMENT_SIZE,
    _G,
    _M,
    _N,
    _P,
    _Q,
    PAIR_FAILURE,
    PAIR_HELLO,
    PAIR_REQUEST,
    PROTOCOL_VERSION,
    PairingClient,
    PairingManager,
    PairingServer,
    _decode_element,
    _encode_element,
    _encode_identity,
    _parse_hello,
    _parse_legacy_request,
    _Spake2,
)


def build_legacy_request(pin=b"123456", device_id=b"abcdef0123456789", name=b"PEER",
                         key=b"k" * KEY_SIZE):
    return (bytes([PAIR_REQUEST, len(pin)]) + pin + device_id
            + bytes([len(name)]) + name + key)


def build_hello_body(version=PROTOCOL_VERSION, device_id="abcdef0123456789",
                     name="PEER", element=None):
    if element is None:
        element = _Spake2("123456", is_client=True).element
    return (bytes([version]) + _encode_identity(device_id, name)
            + _encode_element(element))


class TestGroupParameters:
    def test_generator_and_blinding_elements_are_in_the_prime_order_subgroup(self):
        assert _P == 2 * _Q + 1
        for element in (_G, _M, _N):
            assert pow(element, _Q, _P) == 1
            assert element not in (1, _P - 1)
        assert _M != _N

    def test_decode_element_rejects_values_outside_the_subgroup(self):
        non_residue = next(e for e in range(2, 100) if pow(e, _Q, _P) != 1)
        for bad in (0, 1, _P - 1, non_residue):
            assert _decode_element(bad.to_bytes(_ELEMENT_SIZE, "big")) is None
        assert _decode_element(b"\x01" * (_ELEMENT_SIZE - 1)) is None
        assert _decode_element((_P + 4).to_bytes(_ELEMENT_SIZE + 1, "big")) is None
        assert _decode_element(_encode_element(_M)) == _M


class TestSpake2:
    def _exchange(self, client_pin, server_pin):
        client = _Spake2(client_pin, is_client=True)
        server = _Spake2(server_pin, is_client=False)
        client_keys = client.derive_keys(b"c", b"s", client.element, server.element,
                                         client.shared_secret(server.element))
        server_keys = server.derive_keys(b"c", b"s", client.element, server.element,
                                         server.shared_secret(client.element))
        return client_keys, server_keys

    def test_same_pin_gives_the_same_keys_on_both_sides(self):
        client_keys, server_keys = self._exchange("482913", "482913")
        assert client_keys == server_keys
        assert len(client_keys[0]) == KEY_SIZE

    def test_different_pins_give_different_keys_and_macs(self):
        client_keys, server_keys = self._exchange("482913", "482914")
        for ours, theirs in zip(client_keys, server_keys):
            assert ours != theirs


class TestParseMessages:
    def test_well_formed_hello(self):
        element = _Spake2("123456", is_client=True).element
        hello = _parse_hello(build_hello_body(element=element))
        assert hello is not None
        assert (hello.version, hello.device_id, hello.device_name, hello.element) == (
            PROTOCOL_VERSION, "abcdef0123456789", "PEER", element,
        )

    @pytest.mark.parametrize("body", [
        b"",
        bytes([PROTOCOL_VERSION]),
        build_hello_body()[:-1],
        build_hello_body()[:40],
        build_hello_body() + b"x",
        build_hello_body(element=1),
        build_hello_body(element=_P - 1),
    ])
    def test_malformed_hellos_are_rejected(self, body):
        assert _parse_hello(body) is None

    def test_invalid_utf8_name_is_rejected(self):
        body = (bytes([PROTOCOL_VERSION, 1]) + b"a" + bytes([2]) + b"\xff\xfe"
                + _encode_element(_M))
        assert _parse_hello(body) is None

    def test_other_protocol_version_is_reported_as_such(self):
        hello = _parse_hello(bytes([PROTOCOL_VERSION + 1]) + b"anything")
        assert hello is not None and hello.version == PROTOCOL_VERSION + 1

    def test_legacy_request_is_recognised(self):
        assert _parse_legacy_request(build_legacy_request())

    @pytest.mark.parametrize("data", [
        b"",
        b"\x01",
        b"GET / HTTP/1.1\r\nHost: x\r\n\r\n",
        build_legacy_request()[:-1],
        build_legacy_request()[:10],
        bytes([0x02]) + build_legacy_request()[1:],
    ])
    def test_non_legacy_bytes_are_not_mistaken_for_a_legacy_request(self, data):
        assert not _parse_legacy_request(data)


@pytest.fixture
def isolated_pairing_store(tmp_path, monkeypatch):
    monkeypatch.setattr(pairing, "get_config_dir", lambda: tmp_path)
    monkeypatch.setattr(pairing, "_pairing_manager", None)
    return tmp_path


@pytest.fixture
def stored_pairings(isolated_pairing_store, monkeypatch):
    """Record every pairing either side stores, since both share one store here."""
    calls = []
    original = PairingManager.set_pairing

    def recording_set_pairing(self, device_id, device_name, shared_key):
        calls.append(shared_key)
        original(self, device_id, device_name, shared_key)

    monkeypatch.setattr(PairingManager, "set_pairing", recording_set_pairing)
    return calls


@pytest.fixture(autouse=True)
def local_ips(monkeypatch):
    """Resolving the machine's own hostname can block for 30 seconds on macOS,
    which would outlast the clients' timeouts."""
    monkeypatch.setattr(PairingServer, "_get_local_ips", lambda self: ["192.0.2.10"])


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_listener(port, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.02)
    raise AssertionError("pairing server never started listening")


def run_server(port, timeout=10):
    server = PairingServer(port=port)
    result = {}

    def target():
        result["value"] = server.start_pairing(timeout=timeout)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    wait_for_listener(port)
    return server, thread, result


class RecordingProxy:
    """Forward one TCP connection to the pairing server and record both directions,
    as a passive eavesdropper on the LAN would."""

    def __init__(self, upstream_port):
        self.upstream_port = upstream_port
        self.to_server = bytearray()
        self.to_client = bytearray()
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        downstream, _ = self._listener.accept()
        upstream = socket.create_connection(("127.0.0.1", self.upstream_port))
        peers = {downstream: (upstream, self.to_server), upstream: (downstream, self.to_client)}
        open_sockets = [downstream, upstream]
        try:
            while open_sockets:
                readable, _, _ = select.select(open_sockets, [], [], 10)
                if not readable:
                    break
                for sock in readable:
                    data = sock.recv(65536)
                    target, record = peers[sock]
                    if not data:
                        open_sockets.remove(sock)
                        try:
                            target.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        continue
                    record += data
                    target.sendall(data)
        finally:
            downstream.close()
            upstream.close()
            self._listener.close()

    def join(self):
        self._thread.join(timeout=10)


class TestPairingHandshake:
    def test_successful_pairing_stores_the_same_key_on_both_sides(
            self, stored_pairings, isolated_pairing_store, capsys):
        port = free_port()
        server, thread, result = run_server(port)

        ok, msg = PairingClient("127.0.0.1", port=port).pair_with_pin(server.pin)
        thread.join(timeout=10)

        assert ok, msg
        assert result["value"][0] is True, result["value"]
        assert len(stored_pairings) == 2
        assert stored_pairings[0] == stored_pairings[1]
        assert len(stored_pairings[0]) == KEY_SIZE

        stored = json.loads((isolated_pairing_store / "pairing.json").read_text())
        assert bytes.fromhex(stored["paired_device"]["shared_key"]) == stored_pairings[0]

    def test_wrong_pin_fails_on_both_sides(self, stored_pairings, capsys):
        port = free_port()
        server, thread, result = run_server(port)

        wrong = "000000" if server.pin != "000000" else "111111"
        ok, msg = PairingClient("127.0.0.1", port=port).pair_with_pin(wrong)
        thread.join(timeout=10)

        assert ok is False
        assert "Invalid PIN" in msg
        assert result["value"] == (False, "Invalid PIN entered")
        assert stored_pairings == []
        assert not PairingManager().is_paired()

    def test_recorded_transcript_reveals_neither_key_nor_pin(self, stored_pairings, capsys):
        port = free_port()
        server, thread, result = run_server(port)
        proxy = RecordingProxy(port)

        ok, msg = PairingClient("127.0.0.1", port=proxy.port).pair_with_pin(server.pin)
        thread.join(timeout=10)
        proxy.join()

        assert ok, msg
        key = stored_pairings[0]
        to_server, to_client = bytes(proxy.to_server), bytes(proxy.to_client)
        transcript = to_server + to_client
        assert to_server and to_client

        for secret in (key, key.hex().encode(), server.pin.encode()):
            assert secret not in transcript

        # The version 1 key was the XOR of a 32-byte field from each
        # direction. No pair of 32-byte windows reproduces this key.
        key_int = int.from_bytes(key, "big")
        client_windows = {to_server[i:i + KEY_SIZE] for i in range(len(to_server) - KEY_SIZE + 1)}
        server_windows = {int.from_bytes(to_client[i:i + KEY_SIZE], "big")
                          for i in range(len(to_client) - KEY_SIZE + 1)}
        for window in client_windows:
            assert int.from_bytes(window, "big") ^ key_int not in server_windows

    def test_eavesdropper_who_later_learns_the_pin_still_cannot_derive_the_key(
            self, stored_pairings, capsys):
        port = free_port()
        server, thread, result = run_server(port)
        proxy = RecordingProxy(port)

        ok, msg = PairingClient("127.0.0.1", port=proxy.port).pair_with_pin(server.pin)
        thread.join(timeout=10)
        proxy.join()
        assert ok, msg
        key = stored_pairings[0]

        # Rebuild everything a passive observer has: both identities, both
        # public elements, and now the PIN too. Without either side's secret
        # exponent the shared secret is a Diffie-Hellman problem, so try the
        # values an observer could compute and confirm none yields the key.
        to_server, to_client = bytes(proxy.to_server), bytes(proxy.to_client)
        hello = _parse_hello(to_server[3:3 + struct.unpack("!H", to_server[1:3])[0]])
        reply_body = to_client[3:3 + struct.unpack("!H", to_client[1:3])[0]]
        reply = pairing._parse_identity_and_element(reply_body)
        assert hello is not None and reply is not None
        t, s = hello.element, reply[2]
        w = pairing._pin_scalar(server.pin)
        x_pub = t * pow(pow(_M, w, _P), -1, _P) % _P
        y_pub = s * pow(pow(_N, w, _P), -1, _P) % _P
        for guess in (x_pub, y_pub, x_pub * y_pub % _P, t, s, t * s % _P):
            derived, _, _ = pairing._derive_keys(w, hello.identity, reply[3], t, s, guess)
            assert derived != key

    def test_two_pairings_with_the_same_pin_produce_different_keys(
            self, stored_pairings, monkeypatch, capsys):
        monkeypatch.setattr(pairing, "generate_pin", lambda: "246810")
        for _ in range(2):
            port = free_port()
            server, thread, result = run_server(port)
            ok, msg = PairingClient("127.0.0.1", port=port).pair_with_pin("246810")
            thread.join(timeout=10)
            assert ok, msg
        assert len(stored_pairings) == 4
        assert stored_pairings[0] != stored_pairings[2]


class TestProtocolVersionMismatch:
    def test_legacy_request_is_rejected_with_an_update_message(self, stored_pairings, capsys):
        port = free_port()
        server, thread, result = run_server(port)

        # This is what a version 1 client sends, then it reads one reply.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as old_client:
            old_client.sendall(build_legacy_request(pin=server.pin.encode()))
            reply = old_client.recv(1024)
        thread.join(timeout=10)

        assert reply[0] == PAIR_FAILURE
        assert b"update yank on both devices" in reply[1:]
        ok, msg = result["value"]
        assert ok is False
        assert "update yank on both devices" in msg
        assert stored_pairings == []

    def test_other_protocol_version_gets_an_update_message_and_pairing_continues(
            self, stored_pairings, capsys):
        port = free_port()
        server, thread, result = run_server(port)

        body = bytes([PROTOCOL_VERSION + 1]) + b"future fields"
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.sendall(struct.pack("!BH", PAIR_HELLO, len(body)) + body)
            reply = client.recv(1024)

        assert reply[0] == PAIR_FAILURE
        assert b"update yank on both devices" in reply[3:]

        ok, msg = PairingClient("127.0.0.1", port=port).pair_with_pin(server.pin)
        thread.join(timeout=10)
        assert ok, msg
        assert result["value"][0] is True

    def test_client_explains_a_server_that_hangs_up_without_answering(
            self, stored_pairings):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def old_server():
            # A version 1 server reads the request, fails to parse it and
            # closes the connection without sending anything back.
            conn, _ = listener.accept()
            conn.recv(1024)
            conn.close()
            listener.close()

        thread = threading.Thread(target=old_server, daemon=True)
        thread.start()
        ok, msg = PairingClient("127.0.0.1", port=port).pair_with_pin("123456")
        thread.join(timeout=10)

        assert ok is False
        assert "update yank on both devices" in msg
        assert stored_pairings == []


class TestPairingServerRobustness:
    """A stray connection (port scanner, health check) must not end pairing
    mode before the real peer can join."""

    def test_stray_connections_do_not_end_pairing(self, isolated_pairing_store, capsys):
        port = free_port()
        # run_server's wait_for_listener itself opens and closes a bare connection.
        server, thread, result = run_server(port)

        with socket.create_connection(("127.0.0.1", port)) as stray:
            stray.sendall(b"GET / HTTP/1.1\r\n\r\n")
        with socket.create_connection(("127.0.0.1", port)) as stray:
            stray.sendall(struct.pack("!BH", PAIR_HELLO, 3) + b"abc")

        ok, msg = PairingClient("127.0.0.1", port=port).pair_with_pin(server.pin)
        thread.join(timeout=10)

        assert ok, msg
        assert result["value"][0] is True
        assert PairingManager().is_paired()

    def test_join_hint_uses_the_yank_command(self, isolated_pairing_store, capsys):
        port = free_port()
        server = PairingServer(port=port)
        result = server.start_pairing(timeout=1)

        out = capsys.readouterr().out
        assert "yank join " in out
        assert "run.sh" not in out
        assert result == (False, "Pairing timed out - no device connected")
