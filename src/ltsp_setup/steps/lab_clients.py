"""Power the lab computers off, reboot or wake them, and check on them.

Epoptes can do the first two, but not reliably (Todd, 2026-12-03), and it
can't tell you which machines came back up. This does both over plain SSH,
as root, with the admin user's key -- see ``enable_ssh`` for how the clients
come to accept it.

Why the clients need help to run SSH at all: LTSP leaves
``etc/ssh/ssh_host_*`` out of every image (``image.excludes``), so a netbooted
client has no host keys. On Mint 22.3 sshd is socket-activated, so port 22
still answers, but each connection starts an sshd that exits for want of a
key, and after a few of those systemd gives up on ``ssh.socket`` altogether:
the first attempt is reset, later ones are refused.

Waking uses Wake-on-LAN, which needs nothing on the client but a BIOS
setting. "Reached the login screen" means logind has a ``greeter`` session
(LightDM's login screen) or a ``user`` one (someone already logged in).
"""

from __future__ import annotations

import ipaddress
import re
import subprocess
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from ltsp_setup.runner import StepFailed
from ltsp_setup.stages import Context
from ltsp_setup.steps.server import LTSP_CONF

SSH_BLOCK_BEGIN = "# BEGIN ltsp-setup client-ssh"
SSH_BLOCK_END = "# END ltsp-setup client-ssh"

# First match wins in sshd's config, and Ubuntu's sshd_config includes this
# directory before its own settings, so a low number puts these first.
SSHD_DROP_IN = "/etc/ssh/sshd_config.d/00-ltsp-setup.conf"
SSHD_SETTINGS = (
    "PermitRootLogin prohibit-password",
    "PasswordAuthentication no",
    "KbdInteractiveAuthentication no",
    "AllowUsers root",
)

# Prints each logind session as Key=value lines, with "--" after each one.
SESSIONS_COMMAND = (
    "for s in $(loginctl list-sessions --no-legend | awk '{print $1}'); do "
    'loginctl show-session "$s" -p Class -p Name -p State -p Remote; '
    "echo --; done"
)

# Linux often turns Wake-on-LAN off on the way down, so arm it on every
# physical NIC first. Errors are ignored: a NIC without WoL, or no ethtool,
# must not stop the machine shutting down. --no-block returns before the
# shutdown starts, so the SSH session ends cleanly instead of being cut off.
POWEROFF_COMMAND = (
    "for dev in /sys/class/net/*/device; do nic=${dev%/device}; "
    'ethtool -s "${nic##*/}" wol g 2>/dev/null; done; '
    "systemctl --no-block poweroff"
)
REBOOT_COMMAND = "systemctl --no-block reboot"

LOGIN_SCREEN = "login screen"
IN_USE = "in use"
NO_GREETER = "up, no login screen"
NO_SSH = "up, no SSH"
OFF = "off"
KEY_REFUSED = "key refused"
UNKNOWN = "unknown"

# States in which an SSH command can't possibly get through.
_UNREACHABLE = (OFF, NO_SSH, KEY_REFUSED)

_MAC = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")
_LEASE_TIME = re.compile(r"^(\d+[smhdw]?|infinite)$")
_PUBLIC_KEY = re.compile(r"^(ssh-[a-z0-9-]+|ecdsa-sha2-[a-z0-9-]+) [A-Za-z0-9+/]+=*$")


@dataclass(frozen=True)
class LabClient:
    """One lab computer: its name, MAC, and fixed address."""

    name: str
    mac: str
    address: str


@dataclass(frozen=True)
class ClientState:
    """What a probe found. ``detail`` holds usernames, or the error seen."""

    client: LabClient
    state: str
    detail: str = ""

    @property
    def reached_login(self) -> bool:
        """At the login screen, or past it with someone logged in."""
        return self.state in (LOGIN_SCREEN, IN_USE)

    @property
    def reachable(self) -> bool:
        """Worth sending a command to over SSH."""
        return self.state not in _UNREACHABLE


# ------------------------------------------------------------ the machines


def _is_ipv4(text: str) -> bool:
    try:
        ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return True


def parse_hosts(content: str) -> list[LabClient]:
    """Lab clients from dnsmasq ``dhcp-host=`` lines, in file order.

    The generated file has ``dhcp-host=MAC,NAME,ADDRESS``, but dnsmasq allows
    the fields in other orders and alongside tags, client ids and lease
    times, so each field is recognised by its shape rather than position.
    A line without all three of a MAC, a name and an IPv4 address is not a
    lab client and is skipped.
    """
    found: list[LabClient] = []
    for line in content.splitlines():
        key, _, value = line.strip().partition("=")
        if key.strip() != "dhcp-host" or not value:
            continue
        mac = name = address = None
        for raw in value.split(","):
            item = raw.strip()
            if _MAC.match(item.lower()):
                mac = item.lower()
            elif _is_ipv4(item):
                address = item
            elif (
                item
                and ":" not in item
                and item != "ignore"
                and not _LEASE_TIME.match(item)
            ):
                name = item
        if mac and name and address:
            found.append(LabClient(name, mac, address))
    return found


def lab_clients(ctx: Context) -> list[LabClient]:
    """Every lab computer, from ``lab_clients.hosts_file``."""
    path = ctx.settings.lab_clients.hosts_file
    if not ctx.runner.exists(path):
        raise StepFailed(
            f"No list of lab computers at {path}. It is generated from "
            "~/lab-machines.csv by ~/lab-hosts/gen.py and installed by "
            "~/lab-hosts/apply.sh; or point lab_clients.hosts_file elsewhere."
        )
    found = parse_hosts(ctx.runner.read_text(path))
    if not found:
        raise StepFailed(
            f"{path} has no dhcp-host= lines with a MAC, a name and an address."
        )
    return found


def _number(name: str) -> int | None:
    match = re.search(r"(\d+)$", name)
    return int(match.group(1)) if match else None


def select(clients: Sequence[LabClient], wanted: Sequence[str]) -> list[LabClient]:
    """The clients named in ``wanted``, in list order; all of them if it's empty.

    A bare number matches the client whose name ends in it, so ``5`` and
    ``ltsp05`` are the same machine.
    """
    if not wanted:
        return list(clients)
    chosen: set[str] = set()
    unknown: list[str] = []
    for item in wanted:
        if item.isdigit():
            matches = [c.name for c in clients if _number(c.name) == int(item)]
        else:
            matches = [c.name for c in clients if c.name == item]
        if matches:
            chosen.update(matches)
        else:
            unknown.append(item)
    if unknown:
        raise StepFailed(
            f"No lab computer called {', '.join(unknown)}. They run from "
            f"{clients[0].name} to {clients[-1].name}."
        )
    return [c for c in clients if c.name in chosen]


# ------------------------------------------------------------------ SSH


def client_ssh_key(ctx: Context) -> Path:
    """The private key that reaches the clients as root."""
    configured = ctx.settings.lab_clients.ssh_key
    if configured:
        return Path(configured).expanduser()
    return Path("/home") / ctx.settings.admin_user / ".ssh" / "id_ed25519"


def ssh_argv(ctx: Context, client: LabClient, command: str) -> list[str]:
    """``ssh`` as root to ``client``, running ``command``.

    Host key checking is off because there is nothing stable to check:
    every client makes new host keys at each boot (see ``ssh_block``).
    The trade is acceptable on the lab's own network, and the key still
    keeps anyone else from logging in.
    """
    timeout = ctx.settings.lab_clients.connect_timeout_s
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout}",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-i",
        str(client_ssh_key(ctx)),
        f"root@{client.address}",
        command,
    ]


def parse_sessions(output: str) -> list[dict[str, str]]:
    """``SESSIONS_COMMAND`` output as one dict per logind session."""
    sessions: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in output.splitlines():
        line = line.strip()
        if line == "--":
            if current:
                sessions.append(current)
            current = {}
        elif "=" in line:
            key, value = line.split("=", 1)
            current[key] = value
    if current:
        sessions.append(current)
    return sessions


def classify(
    client: LabClient, result: subprocess.CompletedProcess[str]
) -> ClientState:
    """Turn one SSH probe's result into a state.

    ssh exits 255 for its own failures and otherwise with the remote
    command's status, so anything else means it did connect.

    Remote sessions are left out: the probe's own SSH login is one, and
    logind counts it as a user session. Someone at the computer, and its
    login screen, are both local.
    """
    if result.returncode == 0:
        sessions = [
            s
            for s in parse_sessions(result.stdout)
            if s.get("State") != "closing" and s.get("Remote") != "yes"
        ]
        users = sorted(
            {s.get("Name", "?") for s in sessions if s.get("Class") == "user"}
        )
        if users:
            return ClientState(client, IN_USE, ", ".join(users))
        if any(s.get("Class") == "greeter" for s in sessions):
            return ClientState(client, LOGIN_SCREEN)
        return ClientState(client, NO_GREETER)

    error = (result.stderr or "").strip()
    first_line = error.splitlines()[0] if error else f"exit status {result.returncode}"
    if result.returncode != 255:
        return ClientState(client, UNKNOWN, first_line)
    lowered = error.lower()
    if "permission denied" in lowered:
        return ClientState(client, KEY_REFUSED, first_line)
    if any(
        sign in lowered
        for sign in (
            "connection refused",
            "connection reset",
            "kex_exchange_identification",
            "connection closed",
        )
    ):
        return ClientState(client, NO_SSH)
    if any(
        sign in lowered
        for sign in (
            "connection timed out",
            "no route to host",
            "host is unreachable",
            "network is unreachable",
        )
    ):
        return ClientState(client, OFF)
    return ClientState(client, UNKNOWN, first_line)


def probe(ctx: Context, client: LabClient) -> ClientState:
    """Find out what ``client`` is doing. Read-only, so it runs even in a dry run."""
    timeout = ctx.settings.lab_clients.connect_timeout_s + 20
    result = ctx.runner.inspect(
        ssh_argv(ctx, client, SESSIONS_COMMAND), timeout=timeout
    )
    return classify(client, result)


def probe_all(ctx: Context, clients: Sequence[LabClient]) -> list[ClientState]:
    """Probe every client at once, up to ``lab_clients.parallel`` at a time."""
    workers = max(1, ctx.settings.lab_clients.parallel)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda client: probe(ctx, client), clients))


# ---------------------------------------------------------------- power


def power(
    ctx: Context, clients: Sequence[LabClient], action: str
) -> list[tuple[LabClient, str]]:
    """Power ``clients`` off (``action="off"``) or reboot them.

    Returns the clients whose command didn't go through, with the reason.
    """
    commands = {"off": POWEROFF_COMMAND, "reboot": REBOOT_COMMAND}
    if action not in commands:
        raise StepFailed(f"Unknown power action {action!r}.")
    command = commands[action]

    def one(client: LabClient) -> tuple[LabClient, subprocess.CompletedProcess[str]]:
        argv = ssh_argv(ctx, client, command)
        return client, ctx.runner.run(argv, check=False, capture=True)

    workers = max(1, ctx.settings.lab_clients.parallel)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, clients))
    failed = []
    for client, result in results:
        if result.returncode != 0:
            error = (result.stderr or "").strip()
            failed.append((client, error or f"exit status {result.returncode}"))
    return failed


def broadcast_address(ctx: Context) -> str:
    """The LTSP network's broadcast address, from ``networking.ltsp_address``."""
    network = ipaddress.ip_interface(ctx.settings.networking.ltsp_cidr).network
    return str(network.broadcast_address)


def wake(
    ctx: Context, clients: Sequence[LabClient], *, delay_s: float | None = None
) -> None:
    """Send each client a Wake-on-LAN packet, ``delay_s`` seconds apart.

    Waking one that is already on does nothing, so there's no need to
    check first. No pause in a dry run, since nothing is being sent.
    """
    settings = ctx.settings.lab_clients
    delay = settings.wake_delay_s if delay_s is None else delay_s
    broadcast = broadcast_address(ctx)
    for index, client in enumerate(clients):
        if index and delay > 0 and not ctx.runner.dry_run:
            time.sleep(delay)
        ctx.runner.wake_on_lan(client.mac, broadcast, settings.wake_port)


def wait_for_login_screens(
    ctx: Context, clients: Sequence[LabClient], timeout_s: int
) -> list[ClientState]:
    """Probe until every client is at the login screen, or ``timeout_s`` passes.

    Only the clients not there yet are probed again. Returns the last state
    seen for each client, in list order.
    """
    settings = ctx.settings.lab_clients
    deadline = time.monotonic() + timeout_s
    latest: dict[str, ClientState] = {}
    pending = list(clients)
    reported = -1
    while True:
        for state in probe_all(ctx, pending):
            latest[state.client.name] = state
        pending = [c for c in pending if not latest[c.name].reached_login]
        if not pending or time.monotonic() >= deadline:
            break
        done = len(clients) - len(pending)
        if done != reported:
            ctx.runner.announce(
                f"{done} of {len(clients)} at the login screen; still waiting for "
                + ", ".join(c.name for c in pending)
            )
            reported = done
        time.sleep(settings.poll_interval_s)
    return [latest[c.name] for c in clients]


# ------------------------------------------------- SSH access on the clients


def ssh_block(public_key: str) -> str:
    """The ``ltsp.conf`` lines that let the server's key in as root.

    Each runs at client boot (``POST_INIT_*``, see ``man ltsp.conf``):

    - new host keys, since the image has none. Made fresh at every boot
      rather than shipped, because anything in ltsp.conf or the initrd can
      be downloaded by anyone on the lab network;
    - ``public_key`` as root's only authorized key;
    - an sshd drop-in that allows root, by key only, and nobody else.
      Without it, any student could SSH into a client with their own
      password.
    """
    key = " ".join(public_key.split()[:2])
    if not _PUBLIC_KEY.match(key):
        raise StepFailed(
            "That doesn't look like an SSH public key: "
            f"{public_key.strip()[:40]!r}..."
        )
    # A literal backslash-n for printf, inside single quotes in the shell.
    settings = "\\n".join(SSHD_SETTINGS) + "\\n"
    return "\n".join(
        [
            SSH_BLOCK_BEGIN,
            "# Root SSH from the server's admin key, for `ltsp-setup clients`.",
            "# Host keys are made at each boot: LTSP leaves them out of the image.",
            'POST_INIT_SSH_HOSTKEYS="ssh-keygen -A"',
            'POST_INIT_SSH_ROOTKEY="install -d -m 700 /root/.ssh && '
            f"echo '{key}' > /root/.ssh/authorized_keys\"",
            f"POST_INIT_SSH_CONFIG=\"printf '{settings}' > {SSHD_DROP_IN}\"",
            SSH_BLOCK_END,
        ]
    )


def with_ssh_block(content: str, block: str | None) -> str:
    """``ltsp.conf`` with our block set to ``block``, or removed if it's None.

    Any existing block is taken out first, so this is safe to repeat. The
    new one goes at the end of the ``[clients]`` section, after its last
    setting, leaving everything else in a hand-written file as it was.
    """
    kept: list[str] = []
    inside = False
    for line in content.splitlines():
        if line.strip() == SSH_BLOCK_BEGIN:
            inside = True
        elif inside:
            if line.strip() == SSH_BLOCK_END:
                inside = False
        else:
            kept.append(line)
    if inside:
        raise StepFailed(
            f"{LTSP_CONF} has '{SSH_BLOCK_BEGIN}' with no '{SSH_BLOCK_END}' "
            "after it. Fix it by hand."
        )
    if block is None:
        return "\n".join(kept) + "\n"

    start = next(
        (i for i, line in enumerate(kept) if line.strip() == "[clients]"), None
    )
    if start is None:
        raise StepFailed(f"{LTSP_CONF} has no [clients] section. Add one by hand.")
    insert_at = start + 1
    for i in range(start + 1, len(kept)):
        stripped = kept[i].strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            break
        if stripped and not stripped.startswith("#"):
            insert_at = i + 1
    kept[insert_at:insert_at] = block.splitlines()
    return "\n".join(kept) + "\n"


def _update_ltsp_conf(ctx: Context, block: str | None) -> bool:
    """Write ``block`` into ``ltsp.conf`` and rebuild the initrd if it changed.

    Clients read ltsp.conf from the initrd (``ltsp.img``), so ``ltsp initrd``
    is what makes the change reach them, at their next boot.
    """
    if not ctx.runner.exists(LTSP_CONF):
        raise StepFailed(f"{LTSP_CONF} does not exist.")
    current = ctx.runner.read_text(LTSP_CONF)
    updated = with_ssh_block(current, block)
    if updated == current:
        ctx.runner.announce(f"{LTSP_CONF} is already up to date")
        return False
    ctx.runner.write(LTSP_CONF, updated, mode=0o660)
    ctx.runner.run(["ltsp", "initrd"])
    return True


def enable_ssh(ctx: Context) -> bool:
    """Let the admin user's key in as root on every client, from its next boot."""
    key = client_ssh_key(ctx)
    public = key.with_name(key.name + ".pub")
    if not ctx.runner.exists(public):
        raise StepFailed(
            f"No public key at {public} to authorize on the clients. Point "
            "lab_clients.ssh_key at a key pair that has one."
        )
    return _update_ltsp_conf(ctx, ssh_block(ctx.runner.read_text(public)))


def disable_ssh(ctx: Context) -> bool:
    """Take the clients' SSH access back out, from their next boot."""
    return _update_ltsp_conf(ctx, None)
