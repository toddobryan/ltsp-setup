# Server/infrastructure TODO

Miscellaneous admin tasks for the real server that aren't student-desktop
tweaks (those go in `desktop-polish-todo.md`) and aren't design decisions
(those go in `DECISIONS.md`). Add freely, check off when done.

## Open

- [ ] **Follow up on the first real `collect`** (Todd, 2026-11-04). Collected
      `arith`, `boolean-functions`, `image-exercises` and `image-functions`
      from all five sections; 47-63 of 128 students had each file, so 65-81
      got a notice warning of a zero. r4 came in high and w3 and w4 low
      (`image-exercises`: 22 of 28 in r4, 6 of 25 in w3).
      - Decide whether those sections had actually been assigned the work. If
        not, they were warned wrongly, and clearing notices needs a way to do
        it, since only collecting the file removes one today.
      - Decide whether to add a report that searches each missing student's
        home for similar filenames, to tell misplaced or misspelled files from
        work that wasn't done.
      - Look at a real `missing-*.txt` notice's owner and mode. One student's
        `turned-in` has been checked, but that student had no notices.
      - Log in as a student and confirm `turned-in` can be read but not
        changed.
      - More grading tools were planned after this one.
- [ ] **A one-command way to edit and rebuild the client image** (Todd,
      2026-08-27) — **implemented 2026-09-09 as `ltsp-setup image refresh`,
      not yet run for real.** Boots the template, re-clones and re-bootstraps
      this tool on it over SSH, runs the requested client stages
      (`--stage`, default `mirrors`), strips the tooling back off, shuts the
      VM down and builds. Uses only sudoers rules the template already had,
      so nothing new is granted (and nothing new ships to the clients).
      Deliberately stops before publishing — `set-default` and `prune` stay
      separate, per "once we're sure it works". One difference from the
      original wish: it runs *named stages* rather than dropping into an
      interactive shell, because the same code path has to work unattended
      for the cron job below. Leave this open until a real run confirms it.
- [ ] **Weekly unattended rebuild** (Todd, 2026-08-27, scoped 2026-09-12) —
      **implemented 2026-09-15, not yet run for real.** `ltsp-setup image
      schedule` installs a systemd timer that runs `image refresh --publish`
      at `image_refresh.on_calendar` (Saturday 14:00 by default, with a
      30-minute randomised delay). Leave open until a weekend run has
      actually happened; see "What to check after the first weekend run"
      below.

      The "should it publish unattended at all?" question resolved to *yes,
      but only behind a real test*: `publish_image` sets `DEFAULT_IMAGE`,
      netboots `pxe-test-client` against it, and puts the old image straight
      back if the client doesn't come up. The human gate didn't disappear —
      it was replaced by something that can run unattended. `image prune` now
      also keeps one superseded build by default
      (`image_refresh.keep_rollback_images`), so reverting by hand is
      `image set-default <name>` and a reboot rather than an hour-long
      rebuild.

      dpkg lock contention is fixed: every `apt-get` this tool runs now
      carries `-o DPkg::Lock::Timeout=` (`Settings.apt_lock_timeout_s`,
      600s), so an `apt-daily` timer holding the lock delays a rebuild
      instead of failing it.
- [ ] **Work out why Epoptes can't shut clients down** (2026-09-09). Todd:
      "I can't kill them with Epoptes, either." Not a missing-agent
      problem — the server had 219 established connections on port 789 at
      the time, so the clients' `epoptes-client` agents are connecting
      fine. So it's likely configuration or permissions (the admin account
      needs to be in the `epoptes` group, and the agent needs to be running
      with enough privilege to power the machine off). Epoptes is the
      purpose-built tool for this and is already installed on both ends, so
      this may be a better answer than sshd (now done; see Done), or a
      complement to it.

      **Found 2026-12-03:** most of those connections are dead. When a
      client stops answering, `daemon/bashplex.py::ping_timed_out` marks it
      timed out but never closes the connection, and stops pinging, so the
      kernel never notices either. Every client switched off uncleanly
      leaves one behind for good: there were 258 for 30 clients, 209 of
      them from `ltsp18`, which was off. The fix is to drop the connection
      in `ping_timed_out` (`self.transport.abortConnection()`); a client that
      was only slow reconnects by itself. Same kind of patch as the
      notification one below. `sudo systemctl restart epoptes` clears them
      in the meantime.

      That doesn't explain everything: that evening, "Shut down" for all
      clients left 10 running, and each of the 10 had a *live* connection
      (answering pings every 10 s). The daemon log shows the GUI's own
      connection to the daemon dropping twice during it (22:06:25,
      22:09:14), which may have cut off the commands partway. Not
      confirmed. Retrying after restarting the daemon didn't help either.
      Now that `ltsp-setup clients off` works, this matters less.

## What to check after the first weekend run

The whole pipeline is written and unit-tested but has never run end to end
against the real lab. In rough order of how likely each is to be the thing
that breaks:

- [ ] **`image refresh` has still never completed a real run.** Its first
      attempt (2026-09-09) died on SSH auth; the fix is committed but
      unverified. The timer can't work until this does.
- [ ] **Does `epoptes-client` really connect at boot, before anyone logs
      in?** The smoke test depends on it. The evidence it was designed
      against is circumstantial — established connections on port 789 from
      clients sitting at the greeter — not a watched cold boot. If it turns
      out to connect only at login, the smoke test needs a different
      signal and will fail every run until it gets one.
- [ ] **Does `pxe-test-client` get a fresh DHCP lease each boot?** The
      lease check compares expiry timestamps, on the assumption that a
      booting client always renews. A client that reuses an unexpired lease
      without touching dnsmasq would time out at stage one.
- [ ] **Check the new image's kernel count and size.** `--stage mirrors`
      now runs `apt autoremove --purge` and `purge_old_kernels` after the
      upgrade. The expected steady state is *two* kernels in the image (the
      one the template booted, plus the one the upgrade installed), not one:
      the running kernel is never removed, and it becomes removable on the
      next run once GRUB has booted the newer one. If the count keeps
      climbing, something about that assumption is wrong.
- [ ] **Run it by hand first**: `sudo ltsp-setup image smoke-test --no-debug`
      against the image that's already live. It should pass in a few
      minutes. That isolates the smoke test from the rebuild, so a failure
      on Saturday afternoon is unambiguous.

## Worth doing sometime

- [ ] **The server itself has 15 kernel versions installed** (noticed
      2026-09-15, ~58 packages). `purge_old_kernels` would take 14 of them
      and keep the running `7.0.0-31`, but nothing calls it against the
      server outside `server stage mirrors`, which also rewrites
      sources.list and runs a full upgrade — far more than is wanted here.
      Either a small `ltsp-setup server purge-kernels`, or just do it by
      hand once.

- [ ] **Make the epoptes notification patch a setup step.** The epoptes
      GUI (run over `ssh -X`) froze ~25 s on every client connect/disconnect:
      `ui/notifications.py` retries a D-Bus notification call that always
      times out when no notification daemon is on the server session bus.
      `patches/epoptes-notifications-timeout.patch` stops retrying after the
      first failure. Applied by hand 2026-12-03; an epoptes package upgrade
      will overwrite it. Re-apply with
      `sudo patch -p1 -d / < patches/epoptes-notifications-timeout.patch`.

      **That patch doesn't work on its own** (found the same evening): the
      freeze came back. `enqueue()` re-runs `__init__` after 10 s without a
      notification, which resets `self.shown_error`, and each failed call
      takes ~25 s, so the flag is always reset before it helps.
      `~sysadmin/epoptes-notify-fix.patch` (made against the
      already-patched file) moves the flag onto the class
      (`NotifyQueue.daemon_missing`), where `__init__` can't reset it. Fold
      both into one patch against the stock file before relying on
      re-applying it.

## Replacing Epoptes

Todd, 2026-12-03: Epoptes is missing things he wants, starting with a
command line. Build on `ltsp-setup clients` instead, which already has root
SSH on every client (`clients enable-ssh`), dry runs, and a machine list.
In this order, since broadcast reuses the lock window:

- [ ] **`clients lock [--message ...]` / `clients unlock`.** A full-screen
      window on each logged-in student's display that grabs the keyboard and
      mouse and shows the message; unlock closes it. Not `loginctl
      lock-sessions`: a student can unlock that with their own password. A
      small Python script copied over SSH and run as the student, so nothing
      goes in the image.
- [ ] **`clients windows` / `clients close PATTERN`.** List every desk's
      window titles (a text view of who is doing what), and close the
      windows whose titles match, with the usual dry run first. Limits: a
      Chrome window's title is only its current tab, so a game in a
      background tab won't match, and closing by title closes the whole
      window.
- [ ] **Block game sites at the server's DNS.** dnsmasq on the server is
      the clients' DNS, so one `address=/site/` line per site blocks it for
      the whole lab, or use Chrome's managed `URLBlocklist` in the image.
      This prevents the problem instead of chasing it, so it may well matter
      more than `close`.
- [ ] **`clients broadcast ltspNN` / `clients broadcast --stop`.** Show one
      student's screen on every desk. `x11vnc -viewonly` on the source,
      `x11vnc -reflect` on the server so the source encodes one stream
      instead of thirty, and a full-screen view-only viewer on every other
      desk with input locked by the lock window. First check which VNC
      server and viewer the image already has (`epoptes-client` usually
      brings `x11vnc`).
- [ ] **Retire Epoptes** once these work, including the screen-assist
      (VNC to one desk) that it does now.

## Done

- [x] **SSH into the clients** (asked for 2026-09-09, done 2026-12-03).
      `openssh-server` was in the image all along. The clients had no host
      keys, because LTSP's `image.excludes` leaves them out, so the
      socket-activated sshd exited on every connection. `ltsp-setup clients
      enable-ssh` (`2c7771e`) adds `POST_INIT_*` lines to `ltsp.conf` that
      make host keys at boot, authorize the admin key for root, and turn off
      password logins for everyone. Nothing changed in the image. Verified on
      `ltsp04`, which also proved Wake-on-LAN works (`clients wake`).

- [x] **Install the HP LaserJet connected by USB** (2026-08-27). Installed
      as `Lexmark-MS810-Series` on the server, confirmed
      `printer-is-shared=true`. Clients pick it up via the `POST_INIT_CUPS`/
      `POST_INIT_NOCUPSD` lines already live in production's
      `/etc/ltsp/ltsp.conf` (`[clients]` section, ported into the tool's own
      `ltsp.conf` template 2026-08-26) — each client points its
      `/etc/cups/client.conf` at the server's CUPS and masks its own local
      `cups`/`cups-browsed`, so the server's shared printers just show up.
