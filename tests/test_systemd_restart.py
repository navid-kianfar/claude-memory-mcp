"""Setup must leave the daemon on the build it just installed, on Linux too."""

import subprocess

import pytest

import memory_mcp.setup as setup_mod
from memory_mcp import __version__


@pytest.fixture
def systemd(monkeypatch):
    """A fake systemctl, so no test can restart the machine's real daemon."""
    state = {"exec": str(setup_mod.runtime_dir() / "bin" / "memory-mcp"), "rc": 0, "calls": []}

    def fake_run(args, **kwargs):
        assert args[:2] == ["systemctl", "--user"]
        state["calls"].append(args[2])
        if args[2] == "show":
            return subprocess.CompletedProcess(args, 0, state["exec"], "")
        return subprocess.CompletedProcess(args, state["rc"], "", "boom" if state["rc"] else "")

    monkeypatch.setattr(setup_mod.sys, "platform", "linux")
    monkeypatch.setattr(setup_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(setup_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(setup_mod, "DAEMON_START_TIMEOUT", 0.0)
    monkeypatch.setattr(setup_mod, "_daemon_version", lambda: __version__)
    return state


def test_restarts_the_unit_and_confirms_the_version(systemd):
    setup_mod.setup_launchd()
    assert systemd["calls"] == ["show", "restart"]


@pytest.mark.parametrize("exec_start", ["", "/opt/other/bin/memory-mcp serve"])
def test_no_unit_or_another_installs_unit_is_left_alone(systemd, exec_start, capsys):
    systemd["exec"] = exec_start
    setup_mod.setup_launchd()
    assert systemd["calls"] == ["show"]
    assert "manually" in capsys.readouterr().out


def test_an_old_daemon_still_answering_is_an_error_and_retried(systemd, monkeypatch):
    recorded = []
    monkeypatch.setattr(setup_mod, "_record_install_tree", recorded.append)
    monkeypatch.setattr(setup_mod, "_daemon_version", lambda: "0.0.1")
    with pytest.raises(setup_mod.DaemonRestartError, match="0.0.1"):
        setup_mod.setup_launchd()
    assert recorded == [""]  # the next update rebuilds instead of skipping


def test_a_failed_restart_is_an_error(systemd):
    systemd["rc"] = 1
    with pytest.raises(setup_mod.DaemonRestartError, match="boom"):
        setup_mod.setup_launchd()


def test_update_finishes_its_other_steps_then_exits_nonzero(monkeypatch):
    done = []

    def fail():
        raise setup_mod.DaemonRestartError("old build")

    monkeypatch.setattr(setup_mod, "install_is_current", lambda: False)
    monkeypatch.setattr(setup_mod, "setup_runtime", lambda: None)
    monkeypatch.setattr(setup_mod, "setup_launchd", fail)
    monkeypatch.setattr(setup_mod, "setup_merge_driver", lambda: done.append("merge"))
    monkeypatch.setattr(setup_mod, "run_harness_steps", lambda: done.append("harness"))
    with pytest.raises(SystemExit, match="old build"):
        setup_mod.run_update()
    assert done == ["merge", "harness"]
