# Security Policy

## Supported versions

| Version | Supported |
|---|---|
| 0.10.x | Yes |
| < 0.10 | No — upgrade |

## Reporting a vulnerability

Please report security issues privately via
[GitHub Security Advisories](https://github.com/akivajp/btrfs-timeline/security/advisories/new)
rather than opening a public issue.

## Threat model

Two things about this tool decide its risk: it **serves the contents of files over
HTTP**, and it **writes files** on request. The Cockpit module carries the same risk
through a different door: it starts the CLI as the logged-in user, without asking for
privilege escalation, so it can reach exactly what that user can reach.

Design assumptions:

- **It runs unprivileged, as the person who started it**, and it deliberately avoids
  `btrfs subvolume list` so that browsing history never needs root. It can therefore read
  exactly what that user can read — and, through `restore`, write what that user can
  write. Running it as root hands that reach to whoever can talk to it.
- **Loopback is the default, and non-loopback without `--auth` is refused**, because
  anyone who can reach the port can read your files and overwrite them. `--allow-no-auth`
  exists for people who mean it.
- **HTTP Basic auth provides no confidentiality.** Deploy behind TLS or a VPN when the
  network is not trusted. There is a single set of credentials, no per-user roles and no
  audit log.
- **Basic auth alone does not stop another site** from making your browser send a
  request, because the browser attaches the credentials itself. Restoring is a `POST`
  and is rejected when the request carries a foreign `Origin`.
- **Without a password, unknown domain names in `Host` are refused**, because a website can
  point its own name at your machine and then counts as the same origin (DNS rebinding).
  Names an attacker cannot aim at an address of their choice are accepted: IP addresses,
  names without a dot, local-only suffixes and `.ts.net`; others need `--allowed-host`.
  With `--auth` there is no check, since the browser does not send the password to another
  domain name. Someone who controls the DNS of the network you are on can still make up a
  local name; use `--auth` there.
- **`--trust-tailscale` trusts the whole tailnet, and is off by default.** Every device that
  Tailscale lets through to the port, including those of people you shared this machine with,
  gets in without a password; the limits are your Tailscale ACLs. A connection counts only if
  both ends have Tailscale addresses, the receiving one belongs to a `tailscale*` interface of
  this machine (carriers use 100.64.0.0/10 too), the route back to the sender goes through
  that interface, and it does not come from this machine itself. The route matters because
  Linux also accepts packets for the Tailscale address on other interfaces: a neighbour on
  the LAN could pick a sender address from the Tailscale range. If it picks one that belongs
  to your tailnet, the replies go to Tailscale and the connection is never established.
  `tailscale serve`, Funnel and reverse proxies on this machine do not count, as they hide
  who is connecting; a proxy on another device of the tailnet cannot be told apart from that
  device. Headers such as `X-Forwarded-For` are ignored. The `Host` and `Origin` checks
  apply to these requests. Without `--auth`, all other connections are refused.
- **`--root` is a confinement, not a sandbox.** It is compared with `realpath`, so a
  symlink inside it cannot be used to read outside it, but it does not defend against a
  local user who can already read those files by other means. `--read-only` disables
  writing entirely.
- **Snapshot contents are not trusted.** Paths inside snapshots are inspected with
  `lstat` and symlinks are never followed out of a snapshot, so a link planted in one
  cannot make the tool report — or restore — live content as if it were old.
- File names and contents are rendered as text by the browser front-end (`textContent`,
  never `innerHTML`), so a crafted file name is not markup.
- **Operations that can lose data require the target to be named, not merely agreed to.**
  A confirmation of "yes" does not distinguish "I meant to do this" from "I meant to do
  this to a different disk"; typing the device does. The check lives in the runner, and
  an operation declared dangerous cannot be constructed without a token.
- **Privilege is never escalated silently.** Operations that need root say so and stop;
  `sudo` is added only when the caller asks for it, and the command that is displayed is
  the command that runs, so a confirmation always refers to what will actually execute.
- **External commands are never run through a shell.** They are argument vectors passed
  to `subprocess` directly, so a path containing shell metacharacters is an argument and
  nothing else. Commands that can lose data declare themselves as such and are refused
  by the runner until a caller confirms them explicitly.
