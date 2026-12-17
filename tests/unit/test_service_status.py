"""
Tests for service status detection across platforms.

Covers:
- macOS: Homebrew-managed plist detection
- Linux: Package-provided systemd unit detection
- Self-healing: auto-install when paired but service missing
"""
import plistlib
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock, PropertyMock

import pytest

from yank.common.service_manager import ServiceInfo, ServiceStatus


# MacOSServiceManager.__init__ calls os.getuid(), which does not exist on
# Windows, so every class that constructs one is darwin-only. A module-level
# mark would be wrong here: the Linux and cmd_status classes below are
# platform-agnostic (they only touch mocks and tmp_path) and must keep running
# everywhere.
requires_macos = pytest.mark.skipif(
    sys.platform != "darwin",
    reason="macOS LaunchAgent manager (MacOSServiceManager.__init__ needs os.getuid)",
)


# ── macOS: Homebrew plist detection ──────────────────────────────────────


@requires_macos
class TestMacOSHomebrewDetection:
    """MacOSServiceManager.get_status() should detect Homebrew-managed plist."""

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        with patch("yank.platform.macos.service.Path.home", return_value=tmp_path):
            from yank.platform.macos.service import MacOSServiceManager
            self.mgr = MacOSServiceManager()
            self.launch_agents = tmp_path / "Library" / "LaunchAgents"
            self.launch_agents.mkdir(parents=True)

    def test_no_plist_returns_not_installed(self):
        info = self.mgr.get_status()
        assert info.status == ServiceStatus.NOT_INSTALLED

    def test_yank_plist_exists_but_not_loaded(self):
        self.mgr._plist_path.parent.mkdir(parents=True, exist_ok=True)
        self.mgr._plist_path.write_bytes(b"<plist/>")

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.return_value = MagicMock(returncode=113, stdout="", stderr="")
            info = self.mgr.get_status()

        assert info.status == ServiceStatus.STOPPED
        assert info.enabled is True

    def test_homebrew_plist_exists_and_running(self):
        """If only the Homebrew plist exists and is loaded, report RUNNING."""
        # No yank plist, only homebrew plist
        self.mgr._homebrew_plist_path.parent.mkdir(parents=True, exist_ok=True)
        self.mgr._homebrew_plist_path.write_bytes(b"<plist/>")

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.return_value = MagicMock(
                returncode=0,
                stdout="pid = 12345\n",
            )
            info = self.mgr.get_status()

        assert info.status == ServiceStatus.RUNNING
        assert info.pid == 12345
        # launchctl was called with homebrew label
        mock_lctl.assert_called_once()
        call_args = mock_lctl.call_args[0]
        assert "homebrew.mxcl.yank" in call_args[1]

    def test_homebrew_plist_exists_but_stopped(self):
        self.mgr._homebrew_plist_path.parent.mkdir(parents=True, exist_ok=True)
        self.mgr._homebrew_plist_path.write_bytes(b"<plist/>")

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.return_value = MagicMock(returncode=113, stdout="", stderr="")
            info = self.mgr.get_status()

        assert info.status == ServiceStatus.STOPPED

    def test_yank_plist_takes_priority_over_homebrew(self):
        """If both plists exist, the yank plist is checked (not homebrew)."""
        self.mgr._plist_path.parent.mkdir(parents=True, exist_ok=True)
        self.mgr._plist_path.write_bytes(b"<plist/>")
        self.mgr._homebrew_plist_path.write_bytes(b"<plist/>")

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.return_value = MagicMock(
                returncode=0,
                stdout="pid = 99\n",
            )
            info = self.mgr.get_status()

        assert info.status == ServiceStatus.RUNNING
        assert info.pid == 99
        # Should query yank label, not homebrew
        call_args = mock_lctl.call_args[0]
        assert "com.yank.agent" in call_args[1]

    def test_homebrew_running_wins_when_own_plist_is_not_loaded(self):
        """Both plists present but only the Homebrew agent is loaded."""
        self.mgr._plist_path.parent.mkdir(parents=True, exist_ok=True)
        self.mgr._plist_path.write_bytes(b"<plist/>")
        self.mgr._homebrew_plist_path.write_bytes(b"<plist/>")

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                MagicMock(returncode=113, stdout="", stderr=""),   # com.yank.agent
                MagicMock(returncode=0, stdout="pid = 4242\n"),    # homebrew.mxcl.yank
            ]
            info = self.mgr.get_status()

        assert info.status == ServiceStatus.RUNNING
        assert info.pid == 4242

    def test_status_survives_launchctl_timeout(self):
        self.mgr._plist_path.parent.mkdir(parents=True, exist_ok=True)
        self.mgr._plist_path.write_bytes(b"<plist/>")

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = subprocess.TimeoutExpired(cmd="launchctl", timeout=10)
            info = self.mgr.get_status()

        assert info.status == ServiceStatus.STOPPED


# ── macOS: stop / uninstall / start act on the right label ───────────────


@requires_macos
class _MacOSServiceTestBase:
    """Shared fixture: a MacOSServiceManager rooted in tmp_path.

    subprocess.run is patched out for every test in these classes so a real
    launchctl invocation can never escape and mutate the host's launchd state.

    The darwin-only mark is inherited by subclasses, so a new subclass cannot
    accidentally start erroring on the Windows CI leg; it is also repeated on
    each subclass so the constraint is greppable.
    """

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        with patch("yank.platform.macos.service.Path.home", return_value=tmp_path):
            from yank.platform.macos.service import MacOSServiceManager
            self.mgr = MacOSServiceManager()
        self.launch_agents = tmp_path / "Library" / "LaunchAgents"
        self.launch_agents.mkdir(parents=True)

        def _no_real_launchctl(*args, **kwargs):
            raise AssertionError(f"real subprocess call escaped: {args!r}")

        with patch("yank.platform.macos.service.subprocess.run") as mock_run:
            mock_run.side_effect = _no_real_launchctl
            self.run_mock = mock_run
            yield

    @staticmethod
    def _completed(returncode=0, stdout="", stderr=""):
        return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)

    def _install_own_plist(self):
        ok, msg = self.mgr.install()
        assert ok, msg

    def _install_stale_own_plist(self):
        with open(self.mgr._plist_path, "wb") as f:
            plistlib.dump({"ProgramArguments": ["/old/yank", "start", "--foreground"]}, f)

    def _install_homebrew_plist(self):
        self.mgr._homebrew_plist_path.write_bytes(b"<plist/>")


@requires_macos
class TestMacOSStop(_MacOSServiceTestBase):
    """stop() must boot out the label that is actually loaded (issue #11)."""

    def test_stops_homebrew_label_when_only_homebrew_plist_exists(self):
        self._install_homebrew_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                self._completed(stdout="pid = 777\n"),  # print homebrew.mxcl.yank
                self._completed(),                      # bootout
                self._completed(returncode=113),        # print: unloaded
            ]
            ok, msg = self.mgr.stop()

        assert ok is True
        bootout_args = mock_lctl.call_args_list[1][0]
        assert bootout_args[0] == "bootout"
        assert bootout_args[1].endswith("/homebrew.mxcl.yank")
        assert "brew services stop yank" in msg

    def test_stops_own_label_when_own_plist_is_loaded(self):
        self._install_own_plist()
        self._install_homebrew_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                self._completed(stdout="pid = 12\n"),  # print com.yank.agent
                self._completed(),                     # bootout
                self._completed(returncode=113),       # print: unloaded
            ]
            ok, msg = self.mgr.stop()

        assert (ok, msg) == (True, "Stopped")
        bootout_args = mock_lctl.call_args_list[1][0]
        assert bootout_args[1].endswith("/com.yank.agent")

    def test_reports_failure_when_bootout_fails(self):
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                self._completed(stdout="pid = 12\n"),
                self._completed(returncode=1, stderr="Boot-out failed: 5: Input/output error\n"),
            ]
            ok, msg = self.mgr.stop()

        assert ok is False
        assert "Input/output error" in msg
        assert "com.yank.agent" in msg

    def test_reports_failure_when_bootout_fails_without_stderr(self):
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                self._completed(stdout="pid = 12\n"),
                self._completed(returncode=36, stderr=""),
            ]
            ok, msg = self.mgr.stop()

        assert ok is False
        assert "exit code 36" in msg

    def test_bootout_esrch_is_treated_as_already_stopped(self):
        """The agent can exit between the status probe and the bootout."""
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                self._completed(stdout="pid = 12\n"),
                self._completed(returncode=3, stderr="Boot-out failed: 3: No such process\n"),
            ]
            ok, msg = self.mgr.stop()

        assert (ok, msg) == (True, "Not running")

    def test_reports_failure_when_bootout_times_out(self):
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                self._completed(stdout="pid = 12\n"),
                subprocess.TimeoutExpired(cmd="launchctl", timeout=10),
            ]
            ok, msg = self.mgr.stop()

        assert ok is False
        assert "timed out" in msg

    def test_not_running_does_not_bootout(self):
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.return_value = self._completed(returncode=113)
            ok, msg = self.mgr.stop()

        assert (ok, msg) == (True, "Not running")
        assert all(call[0][0] == "print" for call in mock_lctl.call_args_list)

    def test_waits_for_launchd_to_drop_the_job(self):
        """bootout returns before the job is gone; stop() must not return until it is."""
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl, \
             patch("yank.platform.macos.service.time.sleep") as mock_sleep:
            mock_lctl.side_effect = [
                self._completed(stdout="pid = 12\n"),  # print: running
                self._completed(),                     # bootout
                self._completed(stdout="pid = 12\n"),  # print: still tearing down
                self._completed(stdout="state = not running\n"),  # print: loaded, no pid
                self._completed(returncode=113),       # print: gone
            ]
            ok, msg = self.mgr.stop()

        assert (ok, msg) == (True, "Stopped")
        assert mock_sleep.call_count == 2

    def test_reports_failure_when_job_never_unloads(self):
        self._install_own_plist()

        clock = iter(range(0, 1000, 5))
        with patch.object(self.mgr, "_launchctl") as mock_lctl, \
             patch("yank.platform.macos.service.time.sleep"), \
             patch("yank.platform.macos.service.time.monotonic", side_effect=lambda: next(clock)):
            mock_lctl.side_effect = (
                [self._completed(stdout="pid = 12\n"), self._completed()]
                + [self._completed(stdout="pid = 12\n")] * 10
            )
            ok, msg = self.mgr.stop()

        assert ok is False
        assert "still loaded" in msg

    def test_nothing_installed_is_not_running(self):
        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            ok, msg = self.mgr.stop()

        assert (ok, msg) == (True, "Not running")
        mock_lctl.assert_not_called()


@requires_macos
class TestMacOSUninstall(_MacOSServiceTestBase):
    """uninstall() must not silently claim success for a brew-managed agent."""

    def test_homebrew_only_is_reported_not_deleted(self):
        self._install_homebrew_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            ok, msg = self.mgr.uninstall()

        assert ok is False
        assert "brew services stop yank" in msg
        # Homebrew's plist is left for brew to manage
        assert self.mgr._homebrew_plist_path.exists()
        mock_lctl.assert_not_called()

    def test_own_plist_removed_and_homebrew_reported(self):
        self._install_own_plist()
        self._install_homebrew_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.return_value = self._completed()
            ok, msg = self.mgr.uninstall()

        assert ok is True
        assert not self.mgr._plist_path.exists()
        assert self.mgr._homebrew_plist_path.exists()
        assert "brew services stop yank" in msg
        bootout_args = mock_lctl.call_args_list[-1][0]
        assert bootout_args[0] == "bootout"
        assert bootout_args[1].endswith("/com.yank.agent")

    def test_own_plist_only(self):
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.return_value = self._completed()
            ok, msg = self.mgr.uninstall()

        assert (ok, msg) == (True, "Uninstalled")
        assert not self.mgr._plist_path.exists()

    def test_nothing_installed(self):
        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            ok, msg = self.mgr.uninstall()

        assert (ok, msg) == (True, "Not installed")
        mock_lctl.assert_not_called()

    def test_bootout_timeout_does_not_block_plist_removal(self):
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = subprocess.TimeoutExpired(cmd="launchctl", timeout=10)
            ok, msg = self.mgr.uninstall()

        assert ok is True
        assert not self.mgr._plist_path.exists()


@requires_macos
class TestMacOSStart(_MacOSServiceTestBase):
    """start() error handling and Homebrew awareness (issues #11, #15)."""

    def test_bootstrap_timeout_returns_error_not_traceback(self):
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                self._completed(returncode=113),  # print: not loaded
                subprocess.TimeoutExpired(cmd="launchctl", timeout=10),  # bootstrap
            ]
            ok, msg = self.mgr.start()

        assert ok is False
        assert "bootstrap timed out" in msg

    def test_kickstart_timeout_returns_error(self):
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                self._completed(returncode=113),  # print: not loaded
                self._completed(returncode=5),    # bootstrap fails
                subprocess.TimeoutExpired(cmd="launchctl", timeout=30),  # kickstart
            ]
            ok, msg = self.mgr.start()

        assert ok is False
        assert "kickstart timed out" in msg

    def test_already_running_under_homebrew_does_not_install(self):
        self._install_homebrew_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl, \
             patch.object(self.mgr, "install") as mock_install:
            mock_lctl.return_value = self._completed(stdout="pid = 31337\n")
            ok, msg = self.mgr.start()

        assert ok is True
        assert "31337" in msg
        mock_install.assert_not_called()
        assert not self.mgr._plist_path.exists()

    def test_stopped_homebrew_agent_is_bootstrapped_not_duplicated(self):
        """Never install a second RunAtLoad agent alongside Homebrew's."""
        self._install_homebrew_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl, \
             patch.object(self.mgr, "install") as mock_install:
            mock_lctl.side_effect = [
                self._completed(returncode=113),  # print: not loaded
                self._completed(),                # bootstrap
            ]
            ok, msg = self.mgr.start()

        assert (ok, msg) == (True, "Started")
        mock_install.assert_not_called()
        bootstrap_args = mock_lctl.call_args_list[-1][0]
        assert bootstrap_args[0] == "bootstrap"
        assert bootstrap_args[2] == str(self.mgr._homebrew_plist_path)

    def test_installs_own_plist_when_nothing_is_installed(self):
        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.return_value = self._completed()
            ok, msg = self.mgr.start()

        assert (ok, msg) == (True, "Started")
        assert self.mgr._plist_path.exists()
        bootstrap_args = mock_lctl.call_args_list[-1][0]
        assert bootstrap_args[0] == "bootstrap"
        assert bootstrap_args[2] == str(self.mgr._plist_path)

    def test_bootstrap_failure_is_reported(self):
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                self._completed(returncode=113),                      # print
                self._completed(returncode=5, stderr="Bootstrap failed\n"),
                self._completed(returncode=5, stderr="Bad request\n"),  # kickstart
            ]
            ok, msg = self.mgr.start()

        assert ok is False
        assert "Bad request" in msg

    def test_stopped_with_stale_plist_is_repointed(self):
        """A stopped agent whose plist names an old binary must not be started as-is."""
        self._install_stale_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl:
            mock_lctl.side_effect = [
                self._completed(returncode=113),  # print: not loaded
                self._completed(returncode=3),    # bootout: not loaded
                self._completed(),                # bootstrap
            ]
            ok, msg = self.mgr.start()

        assert (ok, msg) == (True, "Started")
        with open(self.mgr._plist_path, "rb") as f:
            assert plistlib.load(f)["ProgramArguments"] == self.mgr.get_service_args()
        verbs = [call[0][0] for call in mock_lctl.call_args_list]
        assert verbs == ["print", "bootout", "bootstrap"]

    def test_stopped_with_current_plist_is_not_reinstalled(self):
        self._install_own_plist()

        with patch.object(self.mgr, "_launchctl") as mock_lctl, \
             patch.object(self.mgr, "install") as mock_install:
            mock_lctl.side_effect = [
                self._completed(returncode=113),  # print: not loaded
                self._completed(),                # bootstrap
            ]
            ok, msg = self.mgr.start()

        assert (ok, msg) == (True, "Started")
        mock_install.assert_not_called()
        verbs = [call[0][0] for call in mock_lctl.call_args_list]
        assert verbs == ["print", "bootstrap"]


@requires_macos
class TestMacOSLaunchctlWrapper(_MacOSServiceTestBase):
    """_launchctl must honour its `check` argument (issue #15)."""

    def test_check_is_passed_through_to_subprocess(self):
        self.run_mock.side_effect = None
        self.run_mock.return_value = self._completed()

        self.mgr._launchctl("print", "gui/501/com.yank.agent", check=False)
        assert self.run_mock.call_args.kwargs["check"] is False

        self.mgr._launchctl("print", "gui/501/com.yank.agent")
        assert self.run_mock.call_args.kwargs["check"] is True

    def test_check_true_raises_on_failure(self):
        def fake_run(cmd, **kwargs):
            # Mimic subprocess.run's own contract for check=True
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, cmd)
            return self._completed(returncode=1)

        self.run_mock.side_effect = fake_run

        with pytest.raises(subprocess.CalledProcessError):
            self.mgr._launchctl("bootout", "gui/501/com.yank.agent")

        # check=False keeps the old behaviour: inspect returncode yourself
        assert self.mgr._launchctl(
            "bootout", "gui/501/com.yank.agent", check=False
        ).returncode == 1

    def test_timeout_is_passed_through(self):
        self.run_mock.side_effect = None
        self.run_mock.return_value = self._completed()

        self.mgr._launchctl("kickstart", "-k", "gui/501/com.yank.agent", timeout=30)
        assert self.run_mock.call_args.kwargs["timeout"] == 30


# ── Linux: package-provided unit detection ───────────────────────────────


# Deliberately NOT marked darwin/linux-only: LinuxServiceManager.__init__ only
# reads XDG_CONFIG_HOME and Path.home(), the module imports nothing POSIX-only,
# and every test here drives mocked _systemctl/install against tmp_path. It
# already runs green on macOS, so it is portable to the Windows leg too.
class TestLinuxPackageUnitDetection:
    """LinuxServiceManager.get_status() should detect /usr/lib/systemd/user unit."""

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        with patch.dict("os.environ", {"XDG_CONFIG_HOME": str(tmp_path / ".config")}):
            from yank.platform.linux.service import LinuxServiceManager
            self.mgr = LinuxServiceManager()
            # Override system unit path to tmp for testing
            self.mgr._system_unit_path = tmp_path / "usr" / "lib" / "systemd" / "user" / "yank.service"
            self.mgr._unit_path = tmp_path / ".config" / "systemd" / "user" / "yank.service"

    def test_no_unit_returns_not_installed(self):
        info = self.mgr.get_status()
        assert info.status == ServiceStatus.NOT_INSTALLED

    def test_user_unit_exists(self):
        self.mgr._unit_path.parent.mkdir(parents=True, exist_ok=True)
        self.mgr._unit_path.write_text("[Unit]\n")

        with patch.object(self.mgr, "_systemctl") as mock_sctl:
            mock_sctl.return_value = MagicMock(
                returncode=0,
                stdout="ActiveState=active\nMainPID=555\nUnitFileState=enabled\n",
            )
            info = self.mgr.get_status()

        assert info.status == ServiceStatus.RUNNING
        assert info.pid == 555

    def test_system_unit_only(self):
        """Package-provided unit at /usr/lib/systemd/user/ is sufficient."""
        self.mgr._system_unit_path.parent.mkdir(parents=True, exist_ok=True)
        self.mgr._system_unit_path.write_text("[Unit]\n")

        with patch.object(self.mgr, "_systemctl") as mock_sctl:
            mock_sctl.return_value = MagicMock(
                returncode=0,
                stdout="ActiveState=inactive\nMainPID=0\nUnitFileState=enabled\n",
            )
            info = self.mgr.get_status()

        assert info.status == ServiceStatus.STOPPED
        assert info.enabled is True

    def test_start_skips_install_when_system_unit_exists(self):
        """start() should not call install() if system unit exists."""
        self.mgr._system_unit_path.parent.mkdir(parents=True, exist_ok=True)
        self.mgr._system_unit_path.write_text("[Unit]\n")

        with patch.object(self.mgr, "_systemctl") as mock_sctl, \
             patch.object(self.mgr, "install") as mock_install:
            mock_sctl.return_value = MagicMock(
                returncode=0,
                stdout="ActiveState=inactive\nMainPID=0\nUnitFileState=enabled\n",
            )
            self.mgr.start()

        mock_install.assert_not_called()

    def test_start_installs_when_no_unit_exists(self):
        """start() should call install() when neither unit exists."""
        with patch.object(self.mgr, "_systemctl") as mock_sctl, \
             patch.object(self.mgr, "install", return_value=(True, "ok")) as mock_install:
            mock_sctl.return_value = MagicMock(
                returncode=0,
                stdout="ActiveState=inactive\nMainPID=0\nUnitFileState=disabled\n",
            )
            self.mgr.start()

        mock_install.assert_called_once()


# ── Self-healing: cmd_status auto-installs ───────────────────────────────


class TestCmdStartDelegation:
    """cmd_start() must let the service manager repoint a stale running agent."""

    def _run(self, mock_svc):
        mock_pairing = MagicMock()
        mock_pairing.is_paired.return_value = True
        args = MagicMock(foreground=False, no_security=False)
        with patch("yank.main.get_pairing_manager", return_value=mock_pairing), \
             patch("yank.main.get_service_manager", return_value=mock_svc), \
             patch("builtins.print") as mock_print:
            from yank.main import cmd_start
            cmd_start(args)
        return " ".join(str(c) for c in mock_print.call_args_list)

    def test_running_current_agent_is_left_alone(self):
        mock_svc = MagicMock()
        mock_svc.get_status.return_value = ServiceInfo(status=ServiceStatus.RUNNING, pid=42)
        mock_svc._needs_reinstall.return_value = False

        printed = self._run(mock_svc)

        mock_svc.start.assert_not_called()
        assert "already running (PID 42)" in printed

    def test_running_stale_agent_is_handed_to_the_service_manager(self):
        mock_svc = MagicMock()
        mock_svc.get_status.return_value = ServiceInfo(status=ServiceStatus.RUNNING, pid=42)
        mock_svc._needs_reinstall.return_value = True
        mock_svc.start.return_value = (True, "Started")

        printed = self._run(mock_svc)

        mock_svc.start.assert_called_once()
        assert "[OK] Started" in printed


class TestCmdStatusSelfHealing:
    """cmd_status() should auto-install service when paired but not installed."""

    def test_auto_installs_when_paired_but_not_installed(self):
        mock_svc = MagicMock()
        mock_svc.get_status.side_effect = [
            ServiceInfo(status=ServiceStatus.NOT_INSTALLED),
            ServiceInfo(status=ServiceStatus.STOPPED, enabled=True),
        ]
        mock_svc.install.return_value = (True, "Installed")

        mock_pairing = MagicMock()
        mock_pairing.is_paired.return_value = True
        mock_pairing.get_paired_device.return_value = MagicMock(device_name="TestPC")

        args = MagicMock()

        with patch("yank.main.get_pairing_manager", return_value=mock_pairing), \
             patch("yank.main.get_service_manager", return_value=mock_svc), \
             patch("builtins.print") as mock_print:
            from yank.main import cmd_status
            cmd_status(args)

        mock_svc.install.assert_called_once()
        # Should print the auto-install message
        printed = " ".join(str(c) for c in mock_print.call_args_list)
        assert "auto-installed" in printed

    def test_no_auto_install_when_not_paired(self):
        mock_svc = MagicMock()
        mock_svc.get_status.return_value = ServiceInfo(status=ServiceStatus.NOT_INSTALLED)

        mock_pairing = MagicMock()
        mock_pairing.is_paired.return_value = False

        args = MagicMock()

        with patch("yank.main.get_pairing_manager", return_value=mock_pairing), \
             patch("yank.main.get_service_manager", return_value=mock_svc), \
             patch("builtins.print"):
            from yank.main import cmd_status
            cmd_status(args)

        mock_svc.install.assert_not_called()

    def test_no_auto_install_when_already_installed(self):
        mock_svc = MagicMock()
        mock_svc.get_status.return_value = ServiceInfo(
            status=ServiceStatus.STOPPED, enabled=True
        )

        mock_pairing = MagicMock()
        mock_pairing.is_paired.return_value = True
        mock_pairing.get_paired_device.return_value = MagicMock(device_name="TestPC")

        args = MagicMock()

        with patch("yank.main.get_pairing_manager", return_value=mock_pairing), \
             patch("yank.main.get_service_manager", return_value=mock_svc), \
             patch("builtins.print"):
            from yank.main import cmd_status
            cmd_status(args)

        mock_svc.install.assert_not_called()


class TestStartAfterPairing:
    """An agent that is already running still holds the previous pairing."""

    def _run(self, status, leftover_pid=None):
        from yank.main import _auto_install_and_start_service

        calls = MagicMock()
        calls.svc.get_status.return_value = ServiceInfo(status=status, pid=42)
        calls.svc.stop.return_value = (True, "Stopped")
        calls.svc.start.return_value = (True, "Started")
        calls.svc.install_and_start.return_value = (True, "Started")
        with patch("yank.main.get_service_manager", return_value=calls.svc), \
             patch("yank.main.get_existing_instance_pid", return_value=leftover_pid), \
             patch("yank.main.get_pairing_manager", return_value=calls.pairing):
            _auto_install_and_start_service()
        return [c[0] for c in calls.mock_calls if c[0] != "svc.get_status"]

    def test_running_agent_is_restarted_with_the_new_pairing(self):
        # The old agent may have rewritten pairing.json up to the moment it stopped.
        assert self._run(ServiceStatus.RUNNING) == [
            "svc.stop", "pairing.update_last_seen", "svc.start"
        ]

    @pytest.mark.parametrize("status", [ServiceStatus.RUNNING, ServiceStatus.NOT_INSTALLED])
    def test_agent_that_survives_is_reported_as_an_error(self, status, capsys):
        """E.g. the stop failed, or it runs in a terminal with --foreground."""
        with pytest.raises(SystemExit) as exit_info:
            self._run(status, leftover_pid=42)

        assert exit_info.value.code == 1
        assert "previously paired device" in capsys.readouterr().out

    def test_stopped_agent_is_installed_and_started(self):
        assert self._run(ServiceStatus.NOT_INSTALLED) == ["svc.install_and_start"]


    def test_new_pairing_survives_the_old_agent_overwriting_the_file(self, tmp_path, monkeypatch):
        from yank.common import pairing
        from yank.main import _auto_install_and_start_service

        pairing_file = tmp_path / "pairing.json"
        monkeypatch.setattr(pairing, "get_pairing_file", lambda: pairing_file)
        monkeypatch.setattr(pairing, "_pairing_manager", None)
        pairing.PairingManager().set_pairing("old-id", "old", b"o" * 32)
        old_agent = pairing.PairingManager()
        # What PairingServer and PairingClient do on success.
        pairing.get_pairing_manager().set_pairing("new-id", "new", b"n" * 32)

        svc = MagicMock()
        svc.get_status.return_value = ServiceInfo(status=ServiceStatus.RUNNING, pid=42)
        svc.stop.side_effect = old_agent.update_last_seen
        svc.start.return_value = (True, "Started")
        with patch("yank.main.get_service_manager", return_value=svc), \
             patch("yank.main.get_existing_instance_pid", return_value=None):
            _auto_install_and_start_service()

        assert pairing.PairingManager().get_paired_device().device_name == "new"

class TestUnpairConfirmation:
    def _unpair(self, yes, monkeypatch):
        from yank.main import cmd_unpair

        pairing, svc = MagicMock(), MagicMock()
        svc.stop_and_uninstall.return_value = (True, "ok")
        monkeypatch.setattr("yank.main.get_pairing_manager", lambda: pairing)
        monkeypatch.setattr("yank.main.get_service_manager", lambda: svc)
        monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not prompt"))
        cmd_unpair(MagicMock(yes=yes))
        return pairing.clear_pairing.called

    def test_yes_skips_the_prompt(self, monkeypatch):
        assert self._unpair(True, monkeypatch)

    def test_windows_exe_asks_for_the_flag_instead_of_prompting(self, monkeypatch, capsys):
        monkeypatch.setattr("yank.main.PLATFORM", "Windows")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        assert not self._unpair(False, monkeypatch)
        assert "yank unpair --yes" in capsys.readouterr().out
