# btrfs-timeline

Browse and restore previous versions of your files from btrfs snapshots — the way
Time Machine does it, from a browser.

[日本語版 README はこちら](README.ja.md)

> **Status: early development.** Browsing history, previewing versions and restoring
> files all work — from the CLI, from a standalone web UI, and as a Cockpit module.
> See [Roadmap](#roadmap).

![The web UI: a file browser on the left, and on the right the versions of the selected file, each with a preview and a restore button](https://raw.githubusercontent.com/akivajp/btrfs-timeline/main/docs/screenshots/screenshot-history-en.png)

Here the history of one file takes five rows: the time before it existed, three versions,
and the file as it is now. There are 56 snapshots behind it; those in which the file did not
change are merged into one row.

## Why this exists

If you run btrfs with automatic snapshots (snapper, btrbk, Timeshift), you already have
your files as they were at each snapshot. Getting one back, however, means knowing where the
snapshots are, guessing which one has the version you want, and comparing files by hand on
the command line. That is hard unless you are used to it.

Existing tools do something else:

| Tool | What it does | Why it may not fit |
| --- | --- | --- |
| [httm](https://github.com/kimono-koans/httm) | Excellent interactive file history for ZFS/btrfs | CLI/TUI only |
| Btrfs Assistant, Snapper GUI | Snapshot management | Desktop app; not per-file history |
| Samba `vfs_shadow_copy2` | "Previous Versions" in Windows Explorer | Requires a Windows client |
| Rockstor, OpenMediaVault | Full NAS web UI with btrfs support | NAS-only distributions; share-level rollback, not per-file |
| Cockpit `storaged` | btrfs filesystem/subvolume creation | No snapshot browsing; multi-device btrfs unsupported |

I found nothing that lets you pick a file in a browser and go back through its versions, so I
wrote this.

## Installation

```shell
pipx install btrfs-timeline          # CLI only, no dependencies
pipx install 'btrfs-timeline[web]'   # with the standalone web UI
```

Requires Python 3.9+ and Linux. `btrfs-progs` is *not* required for browsing history.

## Usage

```shell
# What versions of this file exist?
btrfs-timeline history ~/notes.md

# Machine-readable, for scripts and for the Cockpit module
btrfs-timeline history ~/notes.md --json

# Which snapshots cover this path, and what layout are they in?
btrfs-timeline snapshots ~/

# Which btrfs mounts does this system have?
btrfs-timeline mounts

# What is in this directory? (the web UI uses the same call)
btrfs-timeline browse ~/Documents --json

# What was in it back then — including what has been deleted since
btrfs-timeline browse ~/Documents --snapshot 1729

# What changed between a version and the file as it is now
btrfs-timeline diff ~/notes.md --from 2
btrfs-timeline diff ~/notes.md --from 2 --to 3

# Show a past version
btrfs-timeline preview ~/notes.md --index 2

# Open the web UI
btrfs-timeline serve
```

Example output:

```
/home/akiva/.gitconfig
  # FIRST SEEN           LAST SEEN                  SIZE   SNAPS STATE
  1 2024-10-02 02:00:08  2025-01-01 00:00:00           -       3 (does not exist)
  2 2025-12-01 00:00:08  2026-03-01 00:00:00       268 B       4 ok
  3 2026-04-01 00:00:00  2026-09-23 01:00:00       297 B      28 ok
  4 -                    -                         297 B       - live
```

Thirty-five snapshots, three meaningful versions, and the gap before the file was
created — which is the point.

## Restoring

```shell
# Bring back the newest version found in snapshots, next to the original file
btrfs-timeline restore ~/notes.md

# Pick a version by the number shown in the "#" column of `history`
btrfs-timeline restore ~/notes.md --index 2

# In a script, also pass the "path" that `history --json` gave for that version:
# numbers shift when a snapshot is deleted, and this refuses if they have
btrfs-timeline restore ~/notes.md --index 2 --expect-source /home/.snapshots/7/snapshot/me/notes.md

# Or by snapshot id
btrfs-timeline restore ~/notes.md --snapshot 10129

# Show what would happen and change nothing
btrfs-timeline restore ~/notes.md --dry-run

# Write somewhere else, or overwrite the original (a backup is kept)
btrfs-timeline restore ~/notes.md --to /tmp/notes.old.md
btrfs-timeline restore ~/notes.md --in-place
```

How restoring works:

- **Nothing is overwritten by default.** The restored file is written next to the
  original, as `notes.20260401T000008.md` for example, so that getting an old version back
  cannot cost you the current one. `--in-place` overwrites, and even then the current
  content is kept as `notes.before-restore.<timestamp>.md` unless you pass both
  `--no-backup` and `--force`.
- **It is a reflink where possible.** The restored file shares its data with the snapshot,
  so it takes no time and almost no space, whatever its size. If the destination is on
  another filesystem it is a plain copy. The output says which one it was.
- **An interrupted restore leaves no half-written file.** The content goes to a temporary
  file in the same directory, which `rename(2)` then moves into place.

## Web UI

```shell
pipx install 'btrfs-timeline[web]'
btrfs-timeline serve                       # http://127.0.0.1:8088/
btrfs-timeline serve --root ~/Documents    # only allow reading below this directory
btrfs-timeline serve --read-only           # history only, no restoring
```

Walk the filesystem on the left, click a file, and its versions appear on the right.
Each version can be previewed before you decide, and restored with one button. Restoring
always shows a dry run of exactly what it will write — and where the current content will
be kept — before asking you to confirm.

- Click a **directory** and you get its history too. Pick one of its versions and the
  listing on the left becomes what that directory held at that moment.
- Files that were **deleted since** appear there, struck through. You can see their history
  and restore them like any other file.
- The preview can also show a **diff** against the current file, or against another version
  chosen next to the toggle.

The page has two settings, remembered per browser: the language, and whether to show hidden
files. Those are hidden by default, because home directories tend to be full of dotfiles.

It listens on loopback only by default, and it deliberately refuses to listen on any
other address without `--auth USER:PASSWORD` (also read from `BTRFS_TIMELINE_AUTH`),
because anyone who can reach it can read your files and write over them. `--allow-no-auth`
overrides that if you really mean it. Restoring is a `POST` and is rejected when the
request carries a foreign `Origin`: basic auth alone would not stop another site from
making your browser send the request for you.

Without `--auth`, it also refuses requests for a domain name it does not know, because a
website could otherwise point its own name at your machine and read your files through
your browser (DNS rebinding). IP addresses, names without a dot, and names that only work
locally (`.local`, `.lan`, `.home`, `.corp`, `.internal`, `.home.arpa`, `.localhost`,
`.test`) or in your tailnet (`.ts.net`) always work. Behind a reverse proxy with a domain
of its own, name it with `--allowed-host files.example.com`; repeat the option for more.

### Without a password over Tailscale

`--trust-tailscale` stops asking for the password when you connect through
[Tailscale](https://tailscale.com/), and keeps asking everywhere else:

```shell
btrfs-timeline serve --host 0.0.0.0 --auth USER:PASSWORD --trust-tailscale
btrfs-timeline serve --host 100.x.y.z --trust-tailscale   # Tailscale only, no password at all
```

Without `--auth`, every connection that does not come through Tailscale is refused, including
those from the machine itself.

- **Every device in your tailnet gets in without a password**, and so does any device of the
  people you shared this machine with. They can also restore files unless you add `--read-only`.
  Use Tailscale ACLs to limit who can reach the port.
- **Only direct connections from another device count.** `tailscale serve`, Funnel and reverse
  proxies on the same machine still need the password, because the server cannot tell who is
  behind them. A proxy on *another* device of the tailnet looks like that device: do not point
  one that is open to the internet at this server.
- The domain name check above applies here too. Under an unknown name you are asked for the
  password, or refused if there is none.
- The Tailscale interface is recognized by its name, which has to start with `tailscale`
  (`tailscale0` is the default on Linux). Otherwise the password is still required. The route
  back to the other device must also go through Tailscale, so that a machine on your LAN
  cannot get in by using an address from the Tailscale range.

The server runs as you, so it can only read what you can read. It does not need root.

## Cockpit module

If you already run [Cockpit](https://cockpit-project.org/), the same screen is available
inside it:

```shell
btrfs-timeline cockpit install     # into ~/.local/share/cockpit
btrfs-timeline cockpit install --system   # into /usr/share/cockpit, for every user
btrfs-timeline cockpit uninstall
```

Reload Cockpit and look under Tools for **File history**. Nothing has to be restarted, and no
service is added. The menu entry follows the language of Cockpit.

`index.html`, `app.js`, `i18n.js` and `style.css` are the same files as in the web UI. Only
`transport.js` differs: it calls the CLI instead of an HTTP API.

```js
cockpit.spawn([...COMMAND, 'history', path, '--json'])
```

Browsing and restoring do not ask for administrative access: reading snapshots does not need
root, and restoring writes as the logged-in user. The tests run the same `app.js` through both
transports and check that the screens match.

Because `cockpit.spawn` does not inherit your shell's `PATH`, `install` records the
absolute path of the installation you ran it from. Run it again after you change how
`btrfs-timeline` itself is installed.

## Devices

```shell
btrfs-timeline devices
btrfs-timeline devices --json
```

What each filesystem is made of, which profile every kind of allocation uses, whether a
device is missing, whether an operation is running, and the error counters of each device. If
those go up, a disk, a cable or the power supply may be failing.

![The dashboard: which subvolume is mounted where, the devices with model and temperature, allocation by profile, and the command that was run to read it](https://raw.githubusercontent.com/akivajp/btrfs-timeline/main/docs/screenshots/screenshot-devices-en.png)

This does not need root: it only uses `/sys/fs/btrfs/` and `btrfs device stats --format json`,
which ordinary users can read (`btrfs filesystem show` opens the block devices, so it is not
used).

The commands it runs are shown, along with their risk:

```
  ran: btrfs --format json device stats /  [safe]
```

There are three levels of risk. Everything but the safe operations asks before it runs.

| Risk | Meaning |
| --- | --- |
| safe | changes nothing |
| changes state | changes state, but can be interrupted or resumed |
| dangerous | can lose data if it goes wrong |

## Maintenance

```shell
btrfs-timeline scrub status /home
btrfs-timeline scrub start /home --sudo
btrfs-timeline balance start /home --usage 20 --sudo
```

Scrub reads every block, checks it against its checksum, and repairs what it can from
another copy. Balance rewrites chunks to even allocation out across devices; `--usage 20`
only touches chunks less than 20% full, which is the usual remedy when many half-empty chunks
leave no room, and is much faster than a full balance.

Before it runs, you see the command and its risk, and are asked:

```
$ btrfs-timeline scrub start /home
about to run: btrfs scrub start /home
  risk: changes state - read every block of /home and repair what has a good copy elsewhere
run it? [y/N]
```

Where there is no terminal to ask at, such as in a script, it does not run; pass `--yes` if it
should.

These operations need root, but it does not raise its privileges by itself. It prints the
command with `sudo` and stops, and only runs it through `sudo` if you pass `--sudo`. What runs is
exactly the command you were shown.

`scrub status` can be tried as an ordinary user, but often fails: btrfs writes
`/var/lib/btrfs/scrub.status.<uuid>` readable by root only, so after the first scrub it is
`Permission denied`. It then prints the command with `sudo`. `balance status` always needs root.

### In the browser

The dashboard page of `btrfs-timeline serve`, linked from the history screen, shows the same
information. It highlights devices that have errors or are missing, and shows the state of the
scrub.

You cannot start a scrub or a balance from this page: they need root, and the server runs as
you. It shows the command to run in a terminal instead, with `sudo` and the risk.

### Adding, removing and replacing devices

```shell
btrfs-timeline device add /dev/sdd --path /mnt --sudo
btrfs-timeline device remove /dev/sdc --path /mnt --sudo --confirm /dev/sdc
btrfs-timeline device replace /dev/sdc /dev/sdd --path /mnt --sudo --confirm /dev/sdd
```

`remove` and `replace` can lose the whole filesystem if they go wrong, so they are marked
dangerous, and `--yes` is not enough to run them. You confirm by typing the name of the device,
like typing the name of a repository to delete it on GitHub. This is to catch a wrong disk
before it is too late.

For `replace`, type the name of the new device, the one being overwritten: the contents of the
old one are moved to it, and whatever it held before is lost.

`add` only changes state: btrfs refuses a device that already holds a filesystem, so a typo does
not lose data. `--force` turns that check off, so with it the operation is dangerous and asks for
the name.

### What the dashboard shows

For each filesystem, it shows which subvolume is mounted where (for example `/home` is
`subvol=/@home`), and the model and temperature of each device.

It does not list a device beside each mount. In btrfs, the data of every mount is spread over all
the devices; the one in `mountinfo` is only the one named when mounting, and showing it would
look as if the mount were on that device alone. The allocation table says over how many devices
each profile is spread.

Reading how much of each allocation is on each device needs root:

- **Cockpit module**: shown if administrative access is turned on in Cockpit. If it is not, the
  page points to the switch in Cockpit's header, and reloads itself once you use it. This is the
  only thing for which the module uses administrative access.
- **Standalone web UI**: not shown, because that would mean running a web server that reads and
  writes files as root. It shows the `btrfs device usage` command, and mentions the Cockpit module.
- **CLI**: `btrfs-timeline devices --usage --sudo` shows it.

Scrub, balance and device changes cannot be started from either screen. Run them in a terminal.

The temperature is read from hwmon without root: NVMe drives, and SATA drives if the `drivetemp`
module is loaded. The warning for a hot device uses the limit the device itself reports.

Wear, reallocated sectors and power-on hours need `smartctl` and root. For devices with recorded
errors, the dashboard shows the `smartctl` command to run.

## Design

It is meant to be used in three forms that share one core (the desktop GUI does not exist yet):

```
btrfs_timeline/core/          Library: snapshot discovery, version history, restore
btrfs_timeline/cli.py         CLI with --json on every subcommand  <- the shared contract
btrfs_timeline/web/static/    The screen: index.html + app.js + style.css
                 transport.js   <- the only file a front-end replaces
   |- standalone web   imports core directly (single process)
   |- Cockpit module   cockpit.spawn([... , "--json"])
   `- desktop GUI      imports core, or calls the CLI
```

A Cockpit module has no server side: it is static files plus a `manifest.json`, and reads the
system by starting commands from the browser. That is why the shared core is a CLI that prints
JSON. Every subcommand except `serve` and `cockpit` has `--json`, and its output is treated as a public API.

The screen is built in the browser rather than on the server, because the Cockpit module has no
server to build it. `app.js` gets its data through `transport.js`, the only file that differs:
the web UI uses `fetch('./api/history?…')`, Cockpit uses `cockpit.spawn`. The rest of the screen
and the translations (the JSON catalogs of the CLI) are shared.

Two decisions came from trying things out:

- **`btrfs subvolume list` is not used.** It needs root (`Operation not permitted` otherwise),
  while the files inside snapshots can be read with ordinary permissions. Snapshots are found
  through `/proc/self/mountinfo` and by walking directories, so browsing history does not need
  root.
- **Identical versions are merged.** An unchanged file appears once per snapshot (on the
  author's machine, 35 snapshots became one version). Versions count as identical if their mtime
  and size match. The times when a file did not exist are kept as entries of their own, so a file
  that was deleted and created again does not look continuous.

## Translations

Messages are translated at runtime from JSON catalogs in
[`btrfs_timeline/locales/`](btrfs_timeline/locales/). `en.json` is the reference. Messages
without a translation are shown in English, so a partial translation works too.

```shell
btrfs-timeline history ~/notes.md --lang ja   # this invocation only
BTRFS_TIMELINE_LANG=ja btrfs-timeline ...     # this shell
```

With neither, the language comes from `LC_ALL`, `LC_MESSAGES` or `LANG`, and falls back
to English; `LANG=C` means English. Only human-readable output is translated. `--json` is
byte-identical in every language, because front-ends and scripts consume it.

Messages in the web UI are translated in the browser, not by the server: the language of the
server is set by its environment at startup, and may differ from the one chosen in the page.

### Adding a language

Copy `en.json` to `<code>.json` — an ISO 639-1 code such as `de`, or a regional variant
such as `pt_br`, which falls back to `pt` if that catalog exists — and translate the
values. `language.name` is the name of the language in that language (`日本語`, not `Japanese`);
the language picker of the web UI shows it. No code changes are needed: `--lang` and the picker
find the new catalog by themselves.

The test suite (`pytest tests/test_i18n.py`) enforces two rules:

- Every key from `en.json` is present, and nothing extra is.
- Placeholder names match (`{path}`, `{index}`). Their order within a sentence can change.

Tables are aligned by terminal display width rather than character count, so East Asian
full-width characters line up correctly.

The catalogs are JSON rather than gettext so that Python and the browser can read the same files.

## Supported snapshot layouts

| Layout | Path shape | Typical source |
| --- | --- | --- |
| snapper | `<mount>/.snapshots/<N>/snapshot` + `info.xml` | snapper |
| flat | `<mount>/.snapshots/<name>` | btrbk, manual |
| timeshift | `<top level>/timeshift-btrfs/snapshots/<date>/@` (and `@home`) + `info.json` | Timeshift in BTRFS mode |

Snapshot timestamps come from the metadata file (snapper's `info.xml` records **UTC**,
despite carrying no timezone marker), from a timestamp embedded in the directory name (local
time unless it carries an offset, as btrbk and Timeshift write it), or from
the directory mtime, in that order.

### Timeshift

Timeshift keeps its BTRFS snapshots at the top level of the filesystem, which is normally not
mounted. Mount it once, read-only, and every command, the web UI and the Cockpit module find
the snapshots by themselves; there is nothing to configure:

```shell
sudo mkdir -p /mnt/btrfs-top
sudo mount -o ro,nosuid,nodev,subvolid=5 "$(findmnt -nvo SOURCE /)" /mnt/btrfs-top
btrfs-timeline snapshots /
```

Any mount point will do, as long as you can enter it. To keep it across reboots, add a line to
`/etc/fstab` with the UUID that your `/` line has:

```
UUID=<uuid>  /mnt/btrfs-top  btrfs  ro,nosuid,nodev,subvolid=5  0  0
```

- btrfs-timeline never mounts anything itself. If it finds no snapshots but Timeshift is set to
  BTRFS mode, it prints the command to run.
- `/` is read from `@`, and `/home` from `@home`. **Timeshift leaves `@home` out unless you
  enable it in its settings**; snapshots without it are skipped for files in `/home`. Other
  subvolumes are never in Timeshift's snapshots.
- The top level exposes everything in the filesystem at a second place, with the usual file
  permissions. Mounting it read-only keeps the snapshots from being changed by accident:
  Timeshift makes them writable.
- If `@home` is on a btrfs filesystem of its own, mount the top level of that one too.
- Timeshift's RSYNC mode is not supported.
- Before Linux 5.18, restoring from here makes a full copy instead of a reflink, because the
  snapshot is on a different mount.

## Roadmap

1. **File history browser, standalone web UI** — done
2. **Cockpit module** — done: same CLI, same screen, only `transport.js` differs
3. **Dashboard and device management** — done
4. **Desktop GUI**

Device management (3) can destroy a filesystem when it goes wrong, which is a different
class of risk from reading history. It will stay a separate module with separate
privileges.

## Notes and limitations

- Symlinks are resolved against the *live* filesystem, so history follows the target of a
  link (useful for dotfiles). Links inside snapshots are never followed, so a snapshot
  never reports live content as if it were old.
- Versions are compared by mtime and size, not by content hash. Hashing would mean
  reading every version of every file.
- Restoring a whole directory is not supported yet — only individual files. You can see
  what a directory held at any point and restore the files in it one by one.
- A directory's history comes from the directory's own mtime, which btrfs preserves. That
  changes when entries are added, removed or renamed — not when a file inside is edited.
  For edits, look at the history of the file itself.
- A restored file keeps the original's permissions and mtime. Its owner is kept only when you
  restore as root; otherwise the file belongs to you, since `chown` requires root. ACLs and
  extended attributes are not kept.
- `devices` does not show how much of each device btrfs has allocated unless you ask for it
  with `devices --usage --sudo`: that needs the chunk information, which requires root.
- btrfs RAID 5/6 is still not considered production-ready upstream; this tool does not
  change that.

## Alternatives

If you want a terminal tool rather than a browser, use
[httm](https://github.com/kimono-koans/httm) — it is mature, fast, and covers ZFS too.
If you want a full NAS appliance, use [Rockstor](https://rockstor.com/) or
[OpenMediaVault](https://www.openmediavault.org/).

## License

MIT — see [LICENSE](LICENSE).
