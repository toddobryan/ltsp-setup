"""Tests for steps/lab_clients.py: the lab computers' power and status."""

from __future__ import annotations

import dataclasses
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from ltsp_setup.config import Settings
from ltsp_setup.runner import Runner, StepFailed, magic_packet
from ltsp_setup.stages import Context
from ltsp_setup.steps import lab_clients
from ltsp_setup.steps.lab_clients import ClientState, LabClient

HOSTS = """\
# Lab computers: fixed name and address by MAC.
dhcp-ignore-clid
dhcp-host=b0:0c:d1:5d:d8:e6,ltsp01,192.168.67.101
dhcp-host=9C:7B:EF:B1:34:B0,ltsp02,192.168.67.102
dhcp-host=b0:0c:d1:5d:e5:0c,ltsp10,192.168.67.110,12h
dhcp-host=set:printer,id:*,c4:65:16:9e:82:a7,192.168.67.140,printer
dhcp-host=c4:65:16:9e:93:80,192.168.67.150
"""

ONE = LabClient("ltsp01", "b0:0c:d1:5d:d8:e6", "192.168.67.101")


def _ctx(tmp_path: Path, *, dry_run: bool = True, **lab: object) -> Context:
    hosts = tmp_path / "hosts.conf"
    hosts.write_text(HOSTS)
    settings = Settings()
    overrides: dict[str, object] = {"hosts_file": hosts, **lab}
    settings = dataclasses.replace(
        settings,
        lab_clients=dataclasses.replace(
            settings.lab_clients, **overrides  # type: ignore[arg-type]
        ),
    )
    return Context(settings, Runner(dry_run=dry_run))


def _result(
    returncode: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


# ------------------------------------------------------------ the machines


def test_parse_hosts_reads_mac_name_and_address_in_file_order() -> None:
    clients = lab_clients.parse_hosts(HOSTS)
    assert [c.name for c in clients] == ["ltsp01", "ltsp02", "ltsp10", "printer"]
    assert clients[1] == LabClient("ltsp02", "9c:7b:ef:b1:34:b0", "192.168.67.102")


def test_parse_hosts_skips_lease_times_tags_and_lines_without_a_name() -> None:
    clients = lab_clients.parse_hosts(HOSTS)
    assert clients[2].name == "ltsp10"  # not "12h"
    assert clients[3] == LabClient("printer", "c4:65:16:9e:82:a7", "192.168.67.140")
    assert all(c.address != "192.168.67.150" for c in clients)


def test_lab_clients_fails_clearly_without_the_hosts_file(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, hosts_file=tmp_path / "missing.conf")
    with pytest.raises(StepFailed, match="gen.py"):
        lab_clients.lab_clients(ctx)


def test_select_accepts_names_and_bare_numbers_and_keeps_list_order() -> None:
    clients = lab_clients.parse_hosts(HOSTS)
    chosen = lab_clients.select(clients, ["10", "ltsp01"])
    assert [c.name for c in chosen] == ["ltsp01", "ltsp10"]


def test_select_with_nothing_named_means_everything() -> None:
    clients = lab_clients.parse_hosts(HOSTS)
    assert lab_clients.select(clients, []) == clients


def test_select_rejects_unknown_names() -> None:
    clients = lab_clients.parse_hosts(HOSTS)
    with pytest.raises(StepFailed, match="ltsp99"):
        lab_clients.select(clients, ["ltsp99"])


# ------------------------------------------------------------------ SSH


def test_ssh_goes_in_as_root_with_the_admin_key_and_no_prompts(tmp_path: Path) -> None:
    argv = lab_clients.ssh_argv(_ctx(tmp_path), ONE, "true")
    assert argv[-2:] == ["root@192.168.67.101", "true"]
    assert "BatchMode=yes" in argv
    assert argv[argv.index("-i") + 1] == "/home/sysadmin/.ssh/id_ed25519"


SESSIONS = """\
Name=lightdm
Class=greeter
State=online
--
Name=jdoe30
Class=user
State=active
--
Name=old10
Class=user
State=closing
--
"""


def test_a_logged_in_user_wins_over_the_greeter_and_closing_sessions_are_ignored() -> (
    None
):
    state = lab_clients.classify(ONE, _result(0, SESSIONS))
    assert (state.state, state.detail) == (lab_clients.IN_USE, "jdoe30")
    assert state.reached_login


def test_the_probes_own_ssh_session_is_not_someone_logged_in() -> None:
    """Seen on ltsp04 (2026-12-03): the probe's root SSH login made a
    client at its login screen show as "in use" by root.
    """
    output = (
        "Name=root\nRemote=yes\nClass=user\nState=active\n--\n"
        "Name=lightdm\nRemote=no\nClass=greeter\nState=active\n--\n"
    )
    state = lab_clients.classify(ONE, _result(0, output))
    assert state.state == lab_clients.LOGIN_SCREEN


def test_a_greeter_session_alone_is_the_login_screen() -> None:
    state = lab_clients.classify(ONE, _result(0, "Name=lightdm\nClass=greeter\n--\n"))
    assert state.state == lab_clients.LOGIN_SCREEN


def test_up_with_no_sessions_has_not_reached_the_login_screen() -> None:
    state = lab_clients.classify(ONE, _result(0, ""))
    assert state.state == lab_clients.NO_GREETER
    assert not state.reached_login
    assert state.reachable


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (
            "ssh: connect to host 192.168.67.101 port 22: Connection timed out",
            lab_clients.OFF,
        ),
        ("ssh: connect to host x port 22: No route to host", lab_clients.OFF),
        ("ssh: connect to host x port 22: Connection refused", lab_clients.NO_SSH),
        (
            "kex_exchange_identification: read: Connection reset by peer",
            lab_clients.NO_SSH,
        ),
        ("root@x: Permission denied (publickey).", lab_clients.KEY_REFUSED),
        ("something new", lab_clients.UNKNOWN),
    ],
)
def test_ssh_failures_are_told_apart(stderr: str, expected: str) -> None:
    assert lab_clients.classify(ONE, _result(255, stderr=stderr)).state == expected


def test_a_failing_remote_command_is_unknown_not_off() -> None:
    state = lab_clients.classify(ONE, _result(124, stderr="still running after 25s"))
    assert state.state == lab_clients.UNKNOWN
    assert state.detail == "still running after 25s"


def test_off_and_no_ssh_clients_are_not_worth_commanding() -> None:
    assert not ClientState(ONE, lab_clients.OFF).reachable
    assert not ClientState(ONE, lab_clients.NO_SSH).reachable
    assert ClientState(ONE, lab_clients.UNKNOWN).reachable


def test_probe_all_probes_every_client_and_keeps_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(tmp_path)
    clients = lab_clients.lab_clients(ctx)

    def fake_inspect(
        argv: Sequence[str], *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        if argv[-2] == "root@192.168.67.102":
            return _result(255, stderr="Connection timed out")
        return _result(0, "Name=lightdm\nClass=greeter\n--\n")

    monkeypatch.setattr(ctx.runner, "inspect", fake_inspect)
    states = lab_clients.probe_all(ctx, clients)
    assert [s.client.name for s in states] == [c.name for c in clients]
    assert [s.state for s in states][:2] == [lab_clients.LOGIN_SCREEN, lab_clients.OFF]


# ---------------------------------------------------------------- power


def _record_runs(
    ctx: Context, monkeypatch: pytest.MonkeyPatch, returncode: int = 0
) -> list[list[str]]:
    calls: list[list[str]] = []

    def record(
        argv: Sequence[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        calls.append([str(a) for a in argv])
        return _result(returncode, stderr="boom" if returncode else "")

    monkeypatch.setattr(ctx.runner, "run", record)
    return calls


def test_off_arms_wake_on_lan_and_powers_off_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(tmp_path)
    calls = _record_runs(ctx, monkeypatch)
    assert lab_clients.power(ctx, [ONE], "off") == []
    command = calls[0][-1]
    assert "wol g" in command
    assert command.endswith("systemctl --no-block poweroff")


def test_reboot_reports_the_clients_it_could_not_reach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(tmp_path)
    calls = _record_runs(ctx, monkeypatch, returncode=255)
    failed = lab_clients.power(ctx, [ONE], "reboot")
    assert calls[0][-1] == "systemctl --no-block reboot"
    assert failed == [(ONE, "boom")]


def test_power_refuses_unknown_actions(tmp_path: Path) -> None:
    with pytest.raises(StepFailed):
        lab_clients.power(_ctx(tmp_path), [ONE], "explode")


def test_magic_packet_is_six_ff_then_the_mac_sixteen_times() -> None:
    packet = magic_packet("b0:0c:d1:5d:d8:e6")
    assert len(packet) == 102
    assert packet[:6] == b"\xff" * 6
    assert packet[6:12] == bytes.fromhex("b00cd15dd8e6")
    assert packet[6:] == bytes.fromhex("b00cd15dd8e6") * 16


def test_magic_packet_rejects_things_that_are_not_macs() -> None:
    with pytest.raises(StepFailed):
        magic_packet("ltsp01")


def test_wake_uses_the_ltsp_broadcast_address() -> None:
    ctx = Context(Settings(), Runner(dry_run=True))
    assert lab_clients.broadcast_address(ctx) == "192.168.67.255"


def test_wake_sends_one_packet_per_client_with_the_delay_between(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(tmp_path, dry_run=False)
    sent: list[tuple[str, str, int]] = []
    sleeps: list[float] = []
    monkeypatch.setattr(
        ctx.runner,
        "wake_on_lan",
        lambda mac, bcast, port: sent.append((mac, bcast, port)),
    )
    monkeypatch.setattr(time, "sleep", sleeps.append)
    clients = lab_clients.lab_clients(ctx)
    lab_clients.wake(ctx, clients, delay_s=2.0)
    assert [mac for mac, _, _ in sent] == [c.mac for c in clients]
    assert sent[0][1:] == ("192.168.67.255", 9)
    assert sleeps == [2.0] * (len(clients) - 1)


def test_wake_does_not_pause_in_a_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(tmp_path)
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    lab_clients.wake(ctx, lab_clients.lab_clients(ctx))
    assert sleeps == []


def test_waiting_stops_once_everyone_is_at_the_login_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(tmp_path)
    second = LabClient("ltsp02", "9c:7b:ef:b1:34:b0", "192.168.67.102")
    rounds = [
        [
            ClientState(ONE, lab_clients.LOGIN_SCREEN),
            ClientState(second, lab_clients.OFF),
        ],
        [ClientState(second, lab_clients.IN_USE, "jdoe30")],
    ]
    probed: list[list[str]] = []

    def fake_probe_all(
        _ctx: Context, clients: Sequence[LabClient]
    ) -> list[ClientState]:
        probed.append([c.name for c in clients])
        return rounds.pop(0)

    monkeypatch.setattr(lab_clients, "probe_all", fake_probe_all)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    states = lab_clients.wait_for_login_screens(ctx, [ONE, second], 600)
    assert probed == [["ltsp01", "ltsp02"], ["ltsp02"]]
    assert all(s.reached_login for s in states)


def test_waiting_gives_up_at_the_timeout_with_the_last_state_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(tmp_path)
    monkeypatch.setattr(
        lab_clients,
        "probe_all",
        lambda _ctx, clients: [ClientState(c, lab_clients.NO_SSH) for c in clients],
    )
    states = lab_clients.wait_for_login_screens(ctx, [ONE], 0)
    assert [s.state for s in states] == [lab_clients.NO_SSH]


# ------------------------------------------------- SSH access on the clients

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKexamplekeyexamplekeyexamplekeyexample sysadmin@server"

LTSP_CONF = """\
[server]
NFS_HOME=1

[clients]
# Specify an /etc/fstab line for NFS home
FSTAB_HOME="server:/home /home nfs defaults,nolock 0 0"
POST_INIT_CUPS="echo 'ServerName 192.168.67.1' > /etc/cups/client.conf"

# MAC address sections
[b0:0c:d1:5d:d8:e6]
HOSTNAME="ltsp01"
"""


def test_ssh_block_authorizes_only_the_key_without_its_comment() -> None:
    block = lab_clients.ssh_block(KEY)
    assert "sysadmin@server" not in block
    assert "echo 'ssh-ed25519 AAAAC3" in block
    assert 'POST_INIT_SSH_HOSTKEYS="ssh-keygen -A"' in block


def test_ssh_block_turns_off_password_logins() -> None:
    block = lab_clients.ssh_block(KEY)
    assert "PasswordAuthentication no\\n" in block
    assert "AllowUsers root\\n" in block


def test_ssh_block_rejects_something_that_is_not_a_public_key() -> None:
    with pytest.raises(StepFailed):
        lab_clients.ssh_block("-----BEGIN OPENSSH PRIVATE KEY-----")


def test_the_block_goes_after_the_last_clients_setting() -> None:
    updated = lab_clients.with_ssh_block(LTSP_CONF, "# BEGIN x\n# END x")
    lines = updated.splitlines()
    cups = next(i for i, line in enumerate(lines) if line.startswith("POST_INIT_CUPS"))
    assert lines[cups + 1] == "# BEGIN x"
    assert lines.index("[b0:0c:d1:5d:d8:e6]") > cups + 2


def test_applying_the_block_twice_changes_nothing() -> None:
    block = lab_clients.ssh_block(KEY)
    once = lab_clients.with_ssh_block(LTSP_CONF, block)
    assert lab_clients.with_ssh_block(once, block) == once
    assert once.count(lab_clients.SSH_BLOCK_BEGIN) == 1


def test_removing_the_block_restores_the_file() -> None:
    added = lab_clients.with_ssh_block(LTSP_CONF, lab_clients.ssh_block(KEY))
    assert lab_clients.with_ssh_block(added, None) == LTSP_CONF


def test_a_file_without_a_clients_section_is_refused() -> None:
    with pytest.raises(StepFailed, match=r"\[clients\]"):
        lab_clients.with_ssh_block("[server]\nNFS_HOME=1\n", "# BEGIN x")


def test_an_unterminated_block_is_refused() -> None:
    broken = LTSP_CONF + lab_clients.SSH_BLOCK_BEGIN + "\n"
    with pytest.raises(StepFailed, match="by hand"):
        lab_clients.with_ssh_block(broken, None)


def test_enable_ssh_writes_ltsp_conf_and_rebuilds_the_initrd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = tmp_path / "ltsp.conf"
    conf.write_text(LTSP_CONF)
    key = tmp_path / "id_ed25519"
    key.with_name("id_ed25519.pub").write_text(KEY + "\n")
    monkeypatch.setattr(lab_clients, "LTSP_CONF", conf)
    ctx = _ctx(tmp_path, dry_run=False, ssh_key=str(key))
    calls = _record_runs(ctx, monkeypatch)

    assert lab_clients.enable_ssh(ctx)
    assert lab_clients.SSH_BLOCK_BEGIN in conf.read_text()
    assert calls == [["ltsp", "initrd"]]

    assert not lab_clients.enable_ssh(ctx)  # already there: no second initrd
    assert calls == [["ltsp", "initrd"]]

    assert lab_clients.disable_ssh(ctx)
    assert conf.read_text() == LTSP_CONF


def test_enable_ssh_needs_the_public_key(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path, ssh_key=str(tmp_path / "nothing"))
    with pytest.raises(StepFailed, match="public key"):
        lab_clients.enable_ssh(ctx)
