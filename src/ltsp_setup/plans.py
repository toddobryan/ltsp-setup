"""The ordered stages that make up a server setup and a client setup."""

from __future__ import annotations

from ltsp_setup.stages import Context, Plan, Stage
from ltsp_setup.steps import apps, client, common, image, server, students


def _server_networking(ctx: Context) -> None:
    server.configure_networking(ctx)


def _mirrors_and_upgrade(ctx: Context) -> None:
    common.set_mirrors(ctx)
    # Refresh the package index against the new mirrors before installing
    # anything from them -- otherwise install_prerequisites resolves
    # dependencies against the stale pre-switch index, which produced real
    # "unmet dependencies" failures on the first real run (git needing
    # liberror-perl, not visible in the old index).
    common.apt_update(ctx)
    common.install_prerequisites(ctx)
    common.apt_upgrade(ctx)
    # Housekeeping, after the upgrade rather than before, so it acts on what
    # the upgrade just superseded. Both matter more here than on an ordinary
    # machine: the client template's whole disk becomes the shipped image,
    # so anything left behind is carried by every thin client, and this runs
    # unattended every week now (Todd, 2026-09-15).
    common.apt_autoremove(ctx)
    common.purge_old_kernels(ctx)


def _apps(ctx: Context) -> None:
    apps.install_all(ctx)


def _server_ltsp(ctx: Context) -> None:
    server.install_ltsp(ctx)
    server.configure_ltsp(ctx)
    server.configure_epoptes(ctx)
    server.configure_admin_shortcuts(ctx)


def _server_nfsd(ctx: Context) -> None:
    server.configure_nfsd_threads(ctx)


def _server_virt(ctx: Context) -> None:
    server.install_virt_tools(ctx)


def _server_nat(ctx: Context) -> None:
    server.configure_nat(ctx)
    # Patched in place rather than through configure_ltsp's template, so
    # this stage is safe to run on its own against production (`server
    # stage nat`), whose ltsp.conf predates the template.
    image.set_server_setting(ctx, "NAT", 0)


def _client_ltsp(ctx: Context) -> None:
    client.install_ltsp(ctx)


def _desktop(ctx: Context) -> None:
    common.configure_dconf(ctx)
    common.configure_autostart(ctx)
    common.configure_racket_mime(ctx)
    common.configure_session_lock(ctx)
    common.configure_chrome_singleton_cleanup(ctx)
    common.configure_chrome_cache_policy(ctx)
    common.configure_xfce_kiosk(ctx)


def _client_monitors(ctx: Context) -> None:
    client.configure_monitors(ctx)


def _skel(ctx: Context) -> None:
    students.configure_skel(ctx)


SERVER = Plan(
    "server",
    [
        Stage(
            "networking",
            "hostname, /etc/hosts and a static address on the LTSP NIC",
            _server_networking,
        ),
        Stage(
            "mirrors",
            "point apt at our mirrors and upgrade everything",
            _mirrors_and_upgrade,
            reboot_after=True,
        ),
        Stage("apps", "Java, Racket, Chrome, VS Code and Rust", _apps),
        Stage(
            "ltsp",
            "LTSP server, dnsmasq, NFS and Epoptes",
            _server_ltsp,
            reboot_after=True,
        ),
        # Its own stage, not part of `ltsp`, so production can take it with
        # `server stage nfsd` -- the `ltsp` stage rewrites ltsp.conf whole.
        Stage(
            "nfsd",
            "enough NFS server threads for a whole class logging in at once",
            _server_nfsd,
        ),
        Stage(
            "virt",
            "KVM and libvirt, to host the client-template VM",
            _server_virt,
        ),
        # After virt, whose libvirt network is what breaks LTSP's own NAT.
        Stage(
            "nat",
            "IP forwarding and NAT so thin clients reach the internet",
            _server_nat,
        ),
        Stage("desktop", "system-wide desktop defaults", _desktop, reboot_after=True),
        Stage(
            "skel",
            "point new-account creation (/etc/skel) at current student defaults",
            _skel,
        ),
    ],
)

CLIENT = Plan(
    "client",
    [
        Stage(
            "mirrors",
            "point apt at our mirrors and upgrade everything",
            _mirrors_and_upgrade,
            reboot_after=True,
        ),
        Stage("apps", "Java, Racket, Chrome, VS Code and Rust", _apps),
        Stage("ltsp", "LTSP client and the Epoptes agent", _client_ltsp),
        Stage("desktop", "system-wide desktop defaults", _desktop, reboot_after=True),
        Stage(
            "monitors",
            "each desk's left and right monitors, and no roaming saved layouts",
            _client_monitors,
        ),
    ],
)

PLANS = {"server": SERVER, "client": CLIENT}
