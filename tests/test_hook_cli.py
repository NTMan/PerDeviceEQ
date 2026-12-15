"""Install and apply against the loaded hook, without a PipeWire session."""
import faulthandler
from pathlib import Path
import runpy
import sys
from unittest.mock import Mock

import pytest

from perdeviceeq import config, integration, profiles, pw_backend


@pytest.fixture
def hook(monkeypatch):
    # The files are current. The running service may still have the old hook.
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(integration, "SYS_DESKTOP_FILE", __file__)
    monkeypatch.setattr(integration, "install_hook", lambda: False)
    monkeypatch.setattr(integration, "restart_wireplumber", Mock(return_value=True))
    monkeypatch.setattr(profiles.ProfileStore, "reload", lambda self: None)
    monkeypatch.setattr(profiles.ProfileStore, "wire_state",
                        lambda self: {"sink": "record"})
    server = Mock()
    server.missing_requirements.return_value = []
    server.wait_for_hook.return_value = (True, config.PROTOCOL)
    server.publish_state.return_value = (1, 1)
    monkeypatch.setattr(pw_backend, "_instance", server)
    return server


def _run(option, monkeypatch):
    path = Path(__file__).resolve().parents[1] / "per-device-eq.py"
    monkeypatch.setattr(sys, "argv", [str(path), option])
    monkeypatch.setattr(faulthandler, "register", Mock())
    return runpy.run_path(str(path))["main"]()


@pytest.mark.parametrize("option", ["--apply", "--install"])
def test_old_hook_receives_no_new_records(hook, option, monkeypatch, capsys):
    hook.wait_for_hook.return_value = (True, "4")
    assert _run(option, monkeypatch) != 0
    hook.publish_state.assert_not_called()
    err = capsys.readouterr().err
    assert "protocol 4" in err and config.PROTOCOL in err


@pytest.mark.parametrize("option", ["--apply", "--install"])
def test_missing_hook_receives_nothing(hook, option, monkeypatch):
    hook.wait_for_hook.return_value = (False, None)
    assert _run(option, monkeypatch) != 0
    hook.publish_state.assert_not_called()


@pytest.mark.parametrize("option", ["--apply", "--install"])
def test_current_hook_receives_the_store(hook, option, monkeypatch):
    assert _run(option, monkeypatch) == 0
    hook.publish_state.assert_called_once_with({"sink": "record"})
    integration.restart_wireplumber.assert_not_called()


def test_restart_failure_never_reports_success(hook, monkeypatch, capsys):
    monkeypatch.setattr(integration, "install_hook", lambda: True)
    integration.restart_wireplumber.return_value = False
    assert _run("--install", monkeypatch) != 0
    integration.restart_wireplumber.assert_called_once_with()
    hook.wait_for_hook.assert_not_called()
    hook.publish_state.assert_not_called()
    out, err = capsys.readouterr()
    assert "restarted" not in out
    assert "systemctl --user restart wireplumber" in err
    assert "--install" in err


def test_flatpak_exports_the_desktop_entry(hook, monkeypatch, capsys):
    monkeypatch.setenv("FLATPAK_ID", config.APP_ID)
    assert _run("--install", monkeypatch) == 0
    assert "Flatpak" in capsys.readouterr().out


def test_install_reports_a_partial_feed(hook, monkeypatch, capsys):
    monkeypatch.setattr(integration, "install_hook", lambda: True)
    hook.publish_state.return_value = (2, 3)
    assert _run("--install", monkeypatch) != 0
    integration.restart_wireplumber.assert_called_once_with()
    assert "sent 2 of 3" in capsys.readouterr().out
