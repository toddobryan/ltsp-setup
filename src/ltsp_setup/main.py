"""The ltsp-setup command line."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.table import Table

from ltsp_setup import config as config_module
from ltsp_setup import plans, stages
from ltsp_setup.lab.virt import Virt
from ltsp_setup.runner import Runner, StepFailed, console
from ltsp_setup.stages import Context
from ltsp_setup.steps import client, image, lab_clients, roster, smoke, students

LOG_FILE = Path("/var/log/ltsp-setup.log")

app = typer.Typer(
    help="Set up an LTSP server and clients on a fresh Linux Mint install.",
    no_args_is_help=True,
)
server_app = typer.Typer(
    help="Set up this machine as the LTSP server.", no_args_is_help=True
)
client_app = typer.Typer(
    help="Set up this machine as the client template.", no_args_is_help=True
)
lab_app = typer.Typer(
    help="Manage the libvirt test VMs on your workstation.", no_args_is_help=True
)
image_app = typer.Typer(
    help="Manage the client-template VM and build the netboot image.",
    no_args_is_help=True,
)
student_app = typer.Typer(
    help="Manage student accounts and their desktop-setting defaults.",
    no_args_is_help=True,
)
app.add_typer(server_app, name="server")
app.add_typer(client_app, name="client")
app.add_typer(lab_app, name="lab")
app.add_typer(image_app, name="image")
clients_app = typer.Typer(
    help="Power the lab computers off, reboot or wake them, and check on them.",
    no_args_is_help=True,
)
app.add_typer(student_app, name="student")
app.add_typer(clients_app, name="clients")

DebugOption = Annotated[
    bool,
    typer.Option(
        "--debug/--no-debug",
        help="Show what would happen without doing it. On by default, "
        "so a real run has to say --no-debug.",
    ),
]
ConfigOption = Annotated[
    Optional[Path],
    typer.Option("--config", help="TOML file of setting overrides."),
]


def _setup_logging() -> None:
    """Log to /var/log if we can, and to stderr otherwise."""
    handlers: list[logging.Handler] = []
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(LOG_FILE))
    except OSError:
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=handlers,
    )


def _context(debug: bool, config_file: Path | None) -> Context:
    """Load settings and build the context every command needs."""
    _setup_logging()
    settings = config_module.load(config_file)
    return Context(settings=settings, runner=Runner(dry_run=debug))


def _require_root(debug: bool) -> None:
    """Refuse to make real changes unless we are root."""
    if not debug and os.geteuid() != 0:
        raise typer.BadParameter(
            "A real run changes system files, so it has to be run as root. "
            "Try: sudo ltsp-setup ... --no-debug"
        )


def _require_root_to_look(command: str) -> None:
    """Refuse even a dry run unless we are root.

    For commands whose *preview* has to read inside student home
    directories, which are mode 0750 and owned by the student: as anyone
    but root, the dry run doesn't produce a cautious preview, it dies on
    the first account with a PermissionError. Better to say so up front
    than to hand back a traceback (2026-09-14).
    """
    if os.geteuid() != 0:
        raise typer.BadParameter(
            f"'{command}' has to look inside student home directories, which "
            f"only root can do -- so even a dry run needs sudo. Try: "
            f"sudo ltsp-setup {command} ..."
        )


RebootOption = Annotated[
    bool,
    typer.Option(
        "--reboot/--no-reboot",
        help="--no-reboot runs every stage back to back instead of stopping "
        "at the first one that wants a reboot. Handy for reviewing a whole "
        "plan with --debug; not what you want on a real machine.",
    ),
]


def _run_plan(
    role: str,
    debug: bool,
    config_file: Path | None,
    *,
    install_unit: bool,
    reboot: bool = True,
) -> None:
    """Shared body of the server/client start and resume commands."""
    _require_root(debug)
    ctx = _context(debug, config_file)
    plan = plans.PLANS[role]
    if install_unit:
        stages.install_boot_unit(ctx.runner, role, config_file)
    plan.run(ctx, reboot=reboot)


# ---------------------------------------------------------------- server


@server_app.command("start")
def server_start(
    debug: DebugOption = True,
    config: ConfigOption = None,
    reboot: RebootOption = True,
) -> None:
    """Begin the server setup, installing the unit that resumes it after reboots."""
    _run_plan("server", debug, config, install_unit=True, reboot=reboot)


@server_app.command("resume")
def server_resume(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Carry on from wherever the last reboot left off. Run at boot by systemd."""
    _run_plan("server", debug, config, install_unit=False)


@server_app.command("stage")
def server_stage(
    name: str, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Run one server stage on its own, without touching recorded progress."""
    _require_root(debug)
    ctx = _context(debug, config)
    plans.SERVER.stage(name).func(ctx)


# ---------------------------------------------------------------- client


@client_app.command("start")
def client_start(
    debug: DebugOption = True,
    config: ConfigOption = None,
    reboot: RebootOption = True,
) -> None:
    """Begin the client-template setup."""
    _run_plan("client", debug, config, install_unit=True, reboot=reboot)


@client_app.command("resume")
def client_resume(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Carry on from wherever the last reboot left off. Run at boot by systemd."""
    _run_plan("client", debug, config, install_unit=False)


@client_app.command("stage")
def client_stage(
    name: str, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Run one client stage on its own, without touching recorded progress."""
    _require_root(debug)
    ctx = _context(debug, config)
    plans.CLIENT.stage(name).func(ctx)


@client_app.command("cleanup")
def client_cleanup(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Remove this project's own checkout and venv from the template.

    Not part of the plan -- run this by hand as the last step before
    shutting the template down, after using `client stage ...` to configure
    it. The template's whole disk becomes the client image, so anything
    left here ships to every real thin client.
    """
    _require_root(debug)
    client.cleanup_setup_tooling(_context(debug, config))


# ------------------------------------------------------------------- lab


def _virt(debug: bool, config_file: Path | None) -> Virt:
    ctx = _context(debug, config_file)
    return Virt(settings=ctx.settings, runner=ctx.runner)


@lab_app.command("build-golden")
def lab_build_golden(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Start the one-time interactive Mint install that becomes the golden image."""
    _virt(debug, config).build_golden()


@lab_app.command("create-server")
def lab_create_server(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Create (or recreate) the server VM as a clone of the golden image."""
    _virt(debug, config).create_server()


@lab_app.command("create-client")
def lab_create_client(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Create (or recreate) the client VM as a clone of the golden image."""
    _virt(debug, config).create_client()


@lab_app.command("create-client-template")
def lab_create_client_template(
    debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Create the client-template VM as a clone of the golden image.

    Lab-only convenience: production builds this with a fresh interactive
    install directly on the server. This overlay, on the workstation, is
    for testing steps/image.py's convert/build pieces without needing a
    full second Mint install inside the disk-constrained server VM.
    """
    _virt(debug, config).create_client_template()


@lab_app.command("reset")
def lab_reset(
    name: str, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Throw one lab VM away and rebuild it clean from the golden image."""
    _virt(debug, config).reset(name)


@lab_app.command("netboot")
def lab_netboot(
    name: str,
    on: Annotated[
        bool, typer.Option("--on/--off", help="Boot from network first?")
    ] = True,
    debug: DebugOption = True,
    config: ConfigOption = None,
) -> None:
    """Flip a lab VM between netbooting and booting from its own disk."""
    _virt(debug, config).set_netboot(name, on)


@lab_app.command("network")
def lab_network(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Define and start the isolated LTSP network."""
    _virt(debug, config).ensure_networks()


@lab_app.command("status")
def lab_status(config: ConfigOption = None) -> None:
    """Show the lab VMs and networks."""
    console.print(_virt(False, config).status())


# ------------------------------------------------------------------ image


@image_app.command("create-template")
def image_create_template(
    debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Start the one-time interactive Mint install for the client template."""
    _require_root(debug)
    image.create_client_template(_context(debug, config))


@image_app.command("build")
def image_build(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Shut the client template down and rebuild the netboot image.

    Publishes the build but does not make it live -- run `image set-default`
    once it's been tested.
    """
    _require_root(debug)
    name = image.build_image(_context(debug, config))
    console.print(f"[bold green]Built:[/bold green] {name}")
    console.print(
        f"Not live yet. Test it, then run:  "
        f"sudo ltsp-setup image set-default {name} --no-debug"
    )


@image_app.command("set-default")
def image_set_default(
    name: str, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Point DEFAULT_IMAGE at a published build and regenerate the boot menu.

    Also how to revert: pass the name of a previous, still-on-disk build
    (see `image list`) to fall back to it immediately, no rebuild needed.
    """
    _require_root(debug)
    image.set_default_image(_context(debug, config), name)


@image_app.command("list")
def image_list(config: ConfigOption = None) -> None:
    """Show every published build and which one is currently live."""
    ctx = _context(False, config)
    current = image.current_default_image(ctx)
    names = image.list_published_images(ctx)
    if not names:
        console.print(f"No images published yet under {image.PUBLISHED_IMAGE_DIR}.")
        return
    for name in names:
        marker = "[bold green]* live[/bold green]" if name == current else ""
        console.print(f"  {name}  {marker}")
    if current is not None and current not in names:
        console.print(
            f"[yellow]warning:[/yellow] DEFAULT_IMAGE is {current!r}, which "
            f"isn't among the published images above."
        )
    # Whether the others are reachable from a client's console is the other
    # half of "what will actually boot", and this is the command you run
    # when something is wrong.
    timeout = image.current_menu_timeout(ctx)
    if timeout == -1:
        console.print(
            "\nBoot menu is [bold]hidden[/bold]; clients boot the live image "
            "and nothing else."
        )
        if len(names) > 1:
            console.print(
                "  To let a client pick one of the others:  "
                "sudo ltsp-setup image show-menu --no-debug"
            )
    else:
        shown = 5000 if timeout is None else timeout
        console.print(
            f"\nBoot menu is [bold]shown[/bold] for {shown / 1000:g}s, so a "
            "client can boot any image above."
        )
        console.print(
            "  Hide it again with:  sudo ltsp-setup image hide-menu --no-debug"
        )


@image_app.command("refresh")
def image_refresh(
    stage: Annotated[
        Optional[list[str]],
        typer.Option(
            "--stage",
            help="Client stage to run on the template before building. Repeat "
            "for more than one. Defaults to just `mirrors` (apt update and "
            "upgrade); add `--stage apps` after adding a package, or "
            "`--stage desktop` after changing a system-wide desktop default.",
        ),
    ] = None,
    publish: Annotated[
        bool,
        typer.Option(
            "--publish",
            help="Make the build live, smoke-test it by netbooting the test "
            "client, and roll DEFAULT_IMAGE back if it doesn't come up. What "
            "the weekly timer runs; without it the build is left for a human "
            "to test and publish by hand.",
        ),
    ] = False,
    debug: DebugOption = True,
    config: ConfigOption = None,
) -> None:
    """Boot the template, bring it up to date, and build a fresh image.

    The whole by-hand routine in one command: start the template VM,
    re-install this tool on it, run the requested stages, strip the tooling
    back off, shut it down, and build.

    Stops short of making the build live unless --publish is given. Test it
    first, then run the two commands this prints (`image set-default`, then
    `image prune`).
    """
    _require_root(debug)
    ctx = _context(debug, config)
    name = image.refresh_image(ctx, stage or ["mirrors"], publish=publish)
    console.print(f"[bold green]Built:[/bold green] {name}")
    if publish:
        console.print("Live, and it netbooted the test client successfully.")
        console.print(
            "To go back to the previous build:  "
            "sudo ltsp-setup image set-default <name> --no-debug  (see `image list`)"
        )
        return
    console.print("Not live yet. Test it by netbooting a client, then run:")
    console.print(f"  sudo ltsp-setup image set-default {name} --no-debug")
    console.print("  sudo ltsp-setup image prune --no-debug")


@image_app.command("prune")
def image_prune(
    keep: Annotated[
        Optional[int],
        typer.Option(
            "--keep",
            help="How many superseded builds to keep as rollback targets, on "
            "top of the live one. Defaults to image_refresh.keep_rollback_images "
            "(1). Pass 0 to leave only the live image.",
        ),
    ] = None,
    debug: DebugOption = True,
    config: ConfigOption = None,
) -> None:
    """Delete superseded images, keeping the live one and --keep rollbacks.

    Removes both halves of each stale build -- the squashfs `ltsp ipxe`
    builds the boot menu from, and the kernel/initrd that entry would have
    booted -- so an old build can no longer be netbooted, accidentally or
    otherwise. A build missing either half is never kept as a rollback,
    since there would be nothing bootable to roll back to. Reading the
    published-images directory needs root regardless of --debug (it's
    root-owned 0700, same as `image list`), so even a preview needs sudo.
    """
    _require_root(debug)
    ctx = _context(debug, config)
    if keep is None:
        keep = ctx.settings.image_refresh.keep_rollback_images
    pruned = image.prune_published_images(ctx, keep=keep)
    if not pruned:
        console.print("Nothing to prune -- nothing is published but the keepers.")
        return
    console.print(f"[bold]{len(pruned)} image(s) removed:[/bold] {', '.join(pruned)}")


@image_app.command("show-menu")
def image_show_menu(
    seconds: Annotated[
        Optional[float],
        typer.Option(
            "--seconds",
            help="How long the menu waits before booting DEFAULT_IMAGE. "
            "Defaults to pxe_menu_visible_timeout_ms (10s).",
        ),
    ] = None,
    debug: DebugOption = True,
    config: ConfigOption = None,
) -> None:
    """Bring the PXE boot menu back, so a client can pick a different image.

    The escape hatch for a bad image being live: showing the menu is what
    lets someone at a thin client choose the rollback instead, and what
    gets at iPXE's own options (shell, memtest, boot from the local disk)
    when no LTSP image works at all. Run `image hide-menu` afterwards --
    nothing re-hides it on its own.
    """
    _require_root(debug)
    ctx = _context(debug, config)
    ms = (
        ctx.settings.pxe_menu_visible_timeout_ms
        if seconds is None
        else round(seconds * 1000)
    )
    image.set_menu_timeout(ctx, ms)
    console.print(
        f"[bold green]Menu shown:[/bold green] clients wait {ms / 1000:g}s "
        "before booting the default image."
    )
    console.print("  Hide it again with:  sudo ltsp-setup image hide-menu --no-debug")


@image_app.command("hide-menu")
def image_hide_menu(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Hide the PXE boot menu again, so clients boot only DEFAULT_IMAGE.

    The normal state. With the menu up, a student can boot whichever
    published image they like, including the rollback `image prune`
    deliberately keeps around.
    """
    _require_root(debug)
    image.set_menu_timeout(_context(debug, config), -1)
    console.print("[bold green]Menu hidden:[/bold green] clients boot DEFAULT_IMAGE.")


@image_app.command("smoke-test")
def image_smoke_test(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Netboot the test client against the live image and report what happened.

    The same check `image refresh --publish` runs before it decides whether
    to keep a new build. Useful on its own to confirm the lab still boots
    without walking to a machine and turning it on.
    """
    _require_root(debug)
    ctx = _context(debug, config)
    address = smoke.smoke_test_client(ctx)
    if ctx.runner.dry_run:
        return
    console.print(
        f"[bold green]Booted:[/bold green] the live image came up at {address}"
    )


@image_app.command("schedule")
def image_schedule(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Turn on the weekly unattended rebuild (systemd timer).

    Installs a timer that runs `image refresh --publish` on the schedule in
    image_refresh.on_calendar. Re-run it after changing any image_refresh
    setting -- the unit files are generated from config, not read from it.
    """
    _require_root(debug)
    ctx = _context(debug, config)
    image.install_refresh_timer(ctx, Path(config) if config else None)
    console.print(
        f"[bold green]Scheduled:[/bold green] {ctx.settings.image_refresh.on_calendar}"
    )
    console.print(f"  {image.refresh_command(ctx, Path(config) if config else None)}")


@image_app.command("unschedule")
def image_unschedule(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Turn the weekly unattended rebuild back off and remove its units."""
    _require_root(debug)
    image.remove_refresh_timer(_context(debug, config))
    console.print("The weekly rebuild is off.")


@image_app.command("schedule-status")
def image_schedule_status(config: ConfigOption = None) -> None:
    """Show whether the weekly rebuild is scheduled, and when it next runs."""
    console.print(image.refresh_timer_status(_context(False, config)))


@image_app.command("status")
def image_status(config: ConfigOption = None) -> None:
    """Show the client-template VM's current state."""
    console.print(image.status(_context(False, config)))


@image_app.command("import-raw")
def image_import_raw(
    source: str, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Move an already-converted raw image into place and build the squashfs.

    Lab-only convenience for when the template lives elsewhere (e.g. a
    workstation overlay on the golden image) and its raw disk was copied
    here by hand -- see steps/image.py::convert_to_raw.
    """
    _require_root(debug)
    ctx = _context(debug, config)
    image.import_raw_image(ctx, Path(source))
    # import_raw_image just moved the raw source into place under the
    # static configured name (not a dated one) -- run_ltsp_image must be
    # told that explicitly, since its own no-argument default is
    # dated_image_name(), which would look for a source file that was
    # never written and fail with "Image does not exist".
    image.run_ltsp_image(ctx, ctx.settings.client_template.image_name)


# -------------------------------------------------------------- student


@student_app.command("reset-defaults")
def student_reset_defaults(
    username: str, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Delete a student's overrides for the panel/keyboard-layout settings.

    Destructive but narrow: only the files this project manages, not the
    rest of the account. Settings reseed from the system defaults baked
    into the client image on the student's next login.
    """
    _require_root(debug)
    students.reset_defaults(_context(debug, config), username)


def _report_applied(username: str, result: students.AppliedResult) -> None:
    for rel in result.applied:
        console.print(f"  [green]applied[/green] {username}: {rel}")
    for rel, reason in result.skipped:
        console.print(f"  [yellow]skipped[/yellow] {username}: {rel} ({reason})")


@student_app.command("apply-defaults")
def student_apply_defaults(
    username: str, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Write current defaults into one account, patching only the
    properties that are missing or unchanged since we last shipped them.

    Compares each managed setting against a snapshot of the template as it
    stood the last time this ran: unchanged since then -> updated to the
    current default; changed, or no record at all -> left alone. Patches
    at the individual-property level, not whole-file, so a student
    changing one setting doesn't block an unrelated fix elsewhere in the
    same file.
    """
    _require_root(debug)
    result = students.apply_defaults(_context(debug, config), username)
    _report_applied(username, result)


@student_app.command("apply-defaults-all")
def student_apply_defaults_all(
    debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Run apply-defaults across every real student account."""
    _require_root(debug)
    ctx = _context(debug, config)
    for username, result in students.apply_defaults_all(ctx).items():
        _report_applied(username, result)


@student_app.command("remove-stale")
def student_remove_stale(
    debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Delete every real student account and its entire home directory.

    Destructive and NOT narrow -- this removes real content, not just
    settings. Every account is announced with its file count before it's
    touched, in both a dry run and a real one, so check that output
    carefully before re-running with --no-debug.
    """
    _require_root(debug)
    names = students.remove_all(_context(debug, config))
    if not names:
        console.print("No student accounts to remove.")
        return
    console.print(f"[bold]{len(names)} account(s):[/bold] {', '.join(names)}")


@student_app.command("clear-lock")
def student_clear_lock(
    username: str, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Forcibly release a student's concurrent-login lock.

    Clients that log out cleanly release their own lock; a client that
    crashes or loses power leaves one that only clears itself after the
    heartbeat goes stale (~3 minutes, see data/ltsp-session-lock-check.sh).
    Use this instead of waiting.
    """
    _require_root(debug)
    existed = students.clear_session_lock(_context(debug, config), username)
    if existed:
        console.print(f"[green]Cleared[/green] the session lock for {username}.")
    else:
        console.print(f"{username} had no session lock to clear.")


@student_app.command("reset-password")
def student_reset_password(
    username: str, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Reset a student's password and clear their now-stale keyring.

    Runs `passwd <username>` interactively -- have the student there to
    enter and confirm the new password -- then deletes their GNOME keyring,
    since an admin-driven reset can't re-encrypt it (that needs the old
    password). A fresh keyring is created automatically, unlocked with the
    new password, at the student's next login.
    """
    _require_root(debug)
    existed = students.reset_password(_context(debug, config), username)
    if existed:
        console.print(f"[green]Cleared[/green] the stale keyring for {username}.")
    else:
        console.print(f"{username} had no keyring to clear.")


@student_app.command("create-from-roster")
def student_create_from_roster(
    csv_path: Path, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Create accounts for every student in a roster CSV export.

    Idempotent -- a login that already exists is skipped, not recreated, so
    this is safe to re-run later against an updated roster. Refuses to
    create anything at all if the roster would give two different students
    the same login. Generated passwords go to a handout file (printed to
    the console, never the passwords themselves); which Unix group each
    student gets comes from `students.course_groups` in config.
    """
    _require_root(debug)
    result = roster.import_roster(_context(debug, config), csv_path)
    if result.created:
        console.print(f"[bold green]Created:[/bold green] {', '.join(result.created)}")
    if result.skipped_existing:
        console.print(
            f"[yellow]Already existed, skipped:[/yellow] "
            f"{', '.join(result.skipped_existing)}"
        )
    if result.handout_path:
        console.print(f"Handout: {result.handout_path}")
    elif not result.created and not result.skipped_existing:
        console.print("No students in that roster.")


@student_app.command("push")
def student_push(
    files: Annotated[
        list[Path],
        typer.Argument(help="Files to copy into each student's handout directory."),
    ],
    group: Annotated[
        Optional[str],
        typer.Option("--group", help="Push to one Unix group, e.g. a section: r1."),
    ] = None,
    everyone: Annotated[
        bool,
        typer.Option("--all", help="Push to every real student account instead."),
    ] = False,
    dest: Annotated[
        Optional[Path],
        typer.Option(
            "--dest",
            help="Where to put them inside each home directory, relative to "
            "it. Defaults to students.push_dest from config (Desktop).",
        ),
    ] = None,
    overwrite: Annotated[
        bool,
        typer.Option(
            "--overwrite",
            help="Write over a file of the same name instead of adding a "
            "numbered copy beside it. Destroys student work if they did "
            "theirs in that file.",
        ),
    ] = False,
    debug: DebugOption = True,
    config: ConfigOption = None,
) -> None:
    """Copy files into every targeted student's Desktop.

    The generalised form of the old push-lab.sh: takes any files rather
    than two hardcoded lab filenames, and any destination inside the home
    directory rather than always the Desktop. Each file lands owned by the
    student and mode 644, so they can open, edit, and delete it. Pick
    recipients with either --group (members by primary or secondary
    membership, narrowed to real student accounts) or --all.

    Never writes over a file that is already there. Identical content
    already delivered is left alone, so re-running is safe; a file of the
    same name holding something different -- a student's own work in the
    handout you gave them -- keeps its place and the new copy lands beside
    it as lab01-activity-2.html. Pass --overwrite only when you mean to
    replace the file itself.
    """
    if bool(group) == everyone:
        raise typer.BadParameter("Pass either --group <name> or --all, not both.")
    _require_root_to_look("student push")
    result = students.push_files(
        _context(debug, config),
        files,
        group=group,
        dest=dest,
        overwrite=overwrite,
    )
    for entry in result.pushed:
        console.print(f"  [green]pushed[/green] {entry}")
    for entry in result.replaced:
        console.print(f"  [green]replaced[/green] {entry}")
    for entry in result.unchanged:
        console.print(f"  [dim]unchanged[/dim] {entry}")
    for entry, reason in result.skipped:
        console.print(f"  [yellow]skipped[/yellow] {entry} ({reason})")
    if not (result.pushed or result.replaced or result.unchanged or result.skipped):
        console.print("Nobody to push to.")


# --------------------------------------------------------------- clients

ClientNames = Annotated[
    Optional[list[str]],
    typer.Argument(
        help="Which computers, by name (ltsp05) or number (5). Default: all of them.",
        show_default=False,
    ),
]

_STATE_STYLES = {
    lab_clients.LOGIN_SCREEN: "green",
    lab_clients.IN_USE: "cyan",
    lab_clients.OFF: "dim",
}


def _print_client_states(states: list[lab_clients.ClientState]) -> None:
    table = Table("Computer", "Address", "State", "Detail")
    for item in states:
        style = _STATE_STYLES.get(item.state, "yellow")
        table.add_row(
            item.client.name,
            item.client.address,
            f"[{style}]{item.state}[/{style}]",
            item.detail,
        )
    console.print(table)


def _power_clients(
    action: str, names: list[str] | None, debug: bool, config: Path | None
) -> None:
    """Shared body of `clients off` and `clients reboot`."""
    _require_root(debug)
    ctx = _context(debug, config)
    targets = lab_clients.select(lab_clients.lab_clients(ctx), names or [])
    states = lab_clients.probe_all(ctx, targets)
    _print_client_states(states)
    reachable = [s.client for s in states if s.reachable]
    if not reachable:
        console.print("Nothing to do: none of them can be reached over SSH.")
        return
    failed = lab_clients.power(ctx, reachable, action)
    if ctx.runner.dry_run:
        return
    for failed_client, reason in failed:
        console.print(f"[bold red]{failed_client.name}:[/bold red] {reason}")
    done = len(reachable) - len(failed)
    verb = "Powering off" if action == "off" else "Rebooting"
    console.print(f"[bold green]{verb} {done} computer(s).[/bold green]")
    skipped = [s.client.name for s in states if not s.reachable]
    if skipped:
        console.print(f"Skipped (off or unreachable): {', '.join(skipped)}")


@clients_app.command("status")
def clients_status(names: ClientNames = None, config: ConfigOption = None) -> None:
    """Show which lab computers are off, at the login screen, or in use.

    "up, no SSH" means a computer is on but booted without SSH access:
    either before `clients enable-ssh`, or it can't be reached that way.
    """
    ctx = _context(False, config)
    targets = lab_clients.select(lab_clients.lab_clients(ctx), names or [])
    _print_client_states(lab_clients.probe_all(ctx, targets))


@clients_app.command("off")
def clients_off(
    names: ClientNames = None, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Shut lab computers down, arming Wake-on-LAN first so `clients wake` works.

    Anyone still logged in is logged out without warning; the dry run (the
    default) lists who that would be.
    """
    _power_clients("off", names, debug, config)


@clients_app.command("reboot")
def clients_reboot(
    names: ClientNames = None, debug: DebugOption = True, config: ConfigOption = None
) -> None:
    """Restart lab computers. Anyone logged in is logged out without warning."""
    _power_clients("reboot", names, debug, config)


@clients_app.command("wake")
def clients_wake(
    names: ClientNames = None,
    delay: Annotated[
        Optional[float],
        typer.Option(
            "--delay",
            help="Seconds between computers. Defaults to lab_clients.wake_delay_s (1.5).",
        ),
    ] = None,
    wait: Annotated[
        bool,
        typer.Option(
            "--wait/--no-wait",
            help="Afterwards, wait for the login screens and report any that don't appear.",
        ),
    ] = True,
    timeout: Annotated[
        Optional[int],
        typer.Option(
            "--timeout",
            help="Seconds to wait for login screens. Defaults to "
            "lab_clients.boot_timeout_s (480).",
        ),
    ] = None,
    debug: DebugOption = True,
    config: ConfigOption = None,
) -> None:
    """Turn lab computers on with Wake-on-LAN, one at a time.

    Then waits until each shows the login screen (or someone has logged in)
    and lists the ones that never did. Needs Wake-on-LAN turned on in each
    computer's BIOS, and SSH access (`clients enable-ssh`) for the check.
    """
    _require_root(debug)
    ctx = _context(debug, config)
    targets = lab_clients.select(lab_clients.lab_clients(ctx), names or [])
    lab_clients.wake(ctx, targets, delay_s=delay)
    if ctx.runner.dry_run or not wait:
        return
    limit = ctx.settings.lab_clients.boot_timeout_s if timeout is None else timeout
    console.print(f"Waiting up to {limit}s for the login screens...")
    states = lab_clients.wait_for_login_screens(ctx, targets, limit)
    _print_client_states(states)
    missing = [s for s in states if not s.reached_login]
    if not missing:
        console.print(
            f"[bold green]All {len(states)} at the login screen or in use.[/bold green]"
        )
        return
    console.print(
        f"[bold red]{len(missing)} didn't reach the login screen:[/bold red] "
        + ", ".join(f"{s.client.name} ({s.state})" for s in missing)
    )
    raise typer.Exit(1)


@clients_app.command("enable-ssh")
def clients_enable_ssh(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Let the server's admin key in as root on every lab computer.

    Adds a block to ltsp.conf's [clients] section and rebuilds the initrd, so
    it takes effect as each computer next boots. Root by key only; password
    logins over SSH stay off for everyone.
    """
    _require_root(debug)
    ctx = _context(debug, config)
    if lab_clients.enable_ssh(ctx) and not ctx.runner.dry_run:
        console.print(
            "[bold green]Done.[/bold green] Each computer accepts SSH from its next boot."
        )


@clients_app.command("disable-ssh")
def clients_disable_ssh(debug: DebugOption = True, config: ConfigOption = None) -> None:
    """Remove the lab computers' SSH access again, from their next boot."""
    _require_root(debug)
    ctx = _context(debug, config)
    if lab_clients.disable_ssh(ctx) and not ctx.runner.dry_run:
        console.print(
            "[bold green]Done.[/bold green] Takes effect as each computer reboots."
        )


# --------------------------------------------------------------- collect


@app.command("collect")
def collect(
    path: Annotated[
        str,
        typer.Argument(
            help="File to collect, relative to each home directory, e.g. "
            "image-exercises.rkt or labs/fall/programs.py."
        ),
    ],
    groups: Annotated[
        Optional[list[str]],
        typer.Option(
            "--group",
            "-g",
            help="Collect from this section only. Repeat for more than one: "
            "-g r1 -g r4. Defaults to students.collect_groups from config.",
        ),
    ] = None,
    debug: DebugOption = True,
    config: ConfigOption = None,
) -> None:
    """Collect a file from every student in the sections you teach.

    jsmith30's labs/fall/programs.py, with jsmith30 in r1, is copied to
    ~sysadmin/assignments/programs/r1/jsmith30.py and to
    ~jsmith30/turned-in/labs/fall/programs.py, a folder they can read but not
    change. The original stays where it is.

    A student without the file gets turned-in/labs/fall/missing-programs.py.txt
    warning them of a zero, which goes away once the file is collected.

    Nothing is written over: a file that has changed since it was collected
    lands beside the first as jsmith30-2.py, and re-running is safe. Anything
    but a plain file, or anything reached through a symlink, is skipped.
    """
    _require_root_to_look("collect")
    result = students.collect_assignment(_context(debug, config), path, groups=groups)
    verb = "would collect" if debug else "collected"
    for entry in result.collected:
        console.print(f"  [green]{verb}[/green] {entry}")
    for entry in result.already_collected:
        console.print(f"  [dim]already collected[/dim] {entry}")
    for entry in result.missing:
        console.print(f"  [yellow]missing[/yellow] {entry}")
    for entry, reason in result.skipped:
        console.print(f"  [red]skipped[/red] {entry} ({reason})")
    console.print(
        f"{len(result.collected)} {'to collect' if debug else 'collected'}, "
        f"{len(result.already_collected)} already collected, "
        f"{len(result.missing)} missing, {len(result.skipped)} skipped."
    )


# ---------------------------------------------------------------- config


@app.command("config")
def show_config(config: ConfigOption = None) -> None:
    """Print the settings in force, after any TOML overrides."""
    import dataclasses
    import json

    settings = config_module.load(config)
    found = config or config_module.find_config_file()
    console.print(f"[dim]config file: {found or 'none, using defaults'}[/dim]")
    console.print_json(json.dumps(dataclasses.asdict(settings), indent=2, default=str))


@app.command("plan")
def show_plan(role: str = "server") -> None:
    """List the stages for a role, in order."""
    plan = plans.PLANS.get(role)
    if plan is None:
        raise typer.BadParameter(f"role must be one of: {', '.join(plans.PLANS)}")
    for index, stage in enumerate(plan.stages, start=1):
        flag = "  [yellow](reboots)[/yellow]" if stage.reboot_after else ""
        console.print(f"{index}. [bold]{stage.name}[/bold] — {stage.description}{flag}")


def main() -> None:
    """Entry point that turns our own errors into tidy messages."""
    try:
        app()
    except StepFailed as failure:
        console.print(f"[bold red]error:[/bold red] {failure}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
