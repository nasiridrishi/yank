import ctypes
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

from yank.common.singleton import SingletonLock


def test_exited_process_is_not_running_while_a_handle_to_it_is_open():
    """Otherwise `yank start` right after `yank stop` reports the dead agent as running."""
    proc = subprocess.Popen([sys.executable, "-c", ""])
    proc.wait()
    # On Windows `proc` still holds the handle here, which is the case that matters.
    assert SingletonLock()._is_process_running(proc.pid) is False


def test_live_process_is_running():
    proc = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        assert SingletonLock()._is_process_running(proc.pid) is True
    finally:
        proc.communicate(b"\n")


@pytest.mark.parametrize("exit_code, running", [(259, True), (0, False), (1, False)])
def test_windows_checks_the_exit_code(exit_code, running):
    kernel32 = MagicMock()
    kernel32.OpenProcess.return_value = 4

    def get_exit_code(handle, pointer):
        pointer._obj.value = exit_code

    kernel32.GetExitCodeProcess.side_effect = get_exit_code
    lock = SingletonLock()
    with patch("yank.common.singleton.os.name", "nt"), \
         patch.object(ctypes, "windll", MagicMock(kernel32=kernel32), create=True):
        assert lock._is_process_running(1234) is running
