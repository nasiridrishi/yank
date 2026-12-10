"""Peer discovery must only follow the device we are paired with."""
import socket
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from yank.common.discovery import PeerDiscovery
from yank.common.pairing import PairedDevice

SERVICE = "_clipboard-sync._tcp.local."


def _info(ip, device_id=None):
    props = {b"version": b"1.0"}
    if device_id is not None:
        props[b"device_id"] = device_id.encode()
    return SimpleNamespace(addresses=[socket.inet_aton(ip)], port=9876, properties=props)


@pytest.fixture
def found():
    calls = []
    discovery = PeerDiscovery(on_peer_found=lambda ip, port: calls.append(ip))
    with patch.object(discovery, "_get_local_ip", return_value="10.0.0.1"):
        yield discovery, calls


def _paired_with(device_id):
    device = PairedDevice(device_id=device_id, device_name="peer", shared_key="00", paired_at="")
    manager = SimpleNamespace(get_paired_device=lambda: device)
    return patch("yank.common.discovery.get_pairing_manager", return_value=manager)


def test_other_yank_machine_does_not_replace_paired_peer(found):
    discovery, calls = found
    with _paired_with("aaaaaaaaaaaaaaaa"):
        discovery._handle_service_found(f"clipboard-sync-mac.{SERVICE}", _info("10.0.0.2", "aaaaaaaaaaaaaaaa"))
        discovery._handle_service_found(f"clipboard-sync-other.{SERVICE}", _info("10.0.0.3", "bbbbbbbbbbbbbbbb"))

    assert calls == ["10.0.0.2"]
    assert list(discovery.discovered_peers.values()) == [("10.0.0.2", 9876)]


def test_peer_without_device_id_is_still_accepted(found):
    discovery, calls = found
    with _paired_with("aaaaaaaaaaaaaaaa"):
        discovery._handle_service_found(f"clipboard-sync-old.{SERVICE}", _info("10.0.0.4"))

    assert calls == ["10.0.0.4"]


def test_any_peer_is_accepted_while_unpaired(found):
    discovery, calls = found
    manager = SimpleNamespace(get_paired_device=lambda: None)
    with patch("yank.common.discovery.get_pairing_manager", return_value=manager):
        discovery._handle_service_found(f"clipboard-sync-x.{SERVICE}", _info("10.0.0.5", "cccccccccccccccc"))

    assert calls == ["10.0.0.5"]


def test_advertisement_carries_our_device_id():
    discovery = PeerDiscovery()
    with patch("yank.common.discovery.Zeroconf") as zc, \
         patch("yank.common.discovery.ServiceBrowser"), \
         patch.object(discovery, "_get_local_ip", return_value="10.0.0.1"), \
         patch("yank.common.discovery.get_device_id", return_value="dddddddddddddddd"):
        discovery.start()

    info = zc.return_value.register_service.call_args[0][0]
    assert info.properties[b"device_id"] == b"dddddddddddddddd"


@pytest.mark.parametrize("hostname", ["h" * 80 + ".local", "\u00e9" * 60, "short.local"])
def test_any_hostname_can_be_advertised(hostname):
    """zeroconf refuses instance names over 63 bytes, which kept discovery from starting."""
    discovery = PeerDiscovery()
    with patch("yank.common.discovery.Zeroconf") as zc, \
         patch("yank.common.discovery.ServiceBrowser"), \
         patch("yank.common.discovery.socket.gethostname", return_value=hostname), \
         patch.object(discovery, "_get_local_ip", return_value="10.0.0.1"):
        discovery.start()

    name = zc.return_value.register_service.call_args[0][0].name
    assert len(name[:-len("." + SERVICE)].encode()) <= 63
