# Updating AvaNTPServerPorts on the Enzo

The Enzo downloads new versions from GitHub: the folder `SlimPorts-AvaScan` of https://github.com/DHPKE/AVAntpServer,
branch `main`. Only commits that change that folder are new versions of this app.
It needs internet access for that (HTTPS to github.com, and to the Debian mirrors the first time, for git). That is
set up in the Enzo WebUI (network, DNS, firewall); this app opens nothing by itself.

## The easy way: the Software card (WebUI -> SYSTEM)

1. **CHECK FOR UPDATES** asks GitHub for the newest version and shows what is new.
2. **UPDATE NOW** installs the newest version. You see the steps live. The WebUI restarts, the page reloads by itself,
   log in again. It installs nothing when you are already up to date, and it waits while an APPLY is running.

If an update fails, the Software card shows the reason; the details are in LOG -> source "Software".

## By hand

```
sudo /opt/avantp/deploy/update.sh
```

Expected output: `code: <old> -> <new>`, then `installing version <new>` and `installed version <new>: chronyd ...`.
The first time it also installs git and clones the repository into `~/AvaNTPServerPorts-src` (the home of the user who
ran the installer with sudo, else root's).

Then log in to the WebUI again and check:
- SYSTEM -> Software: "Installed" shows the new version.
- MONITOR: SYNCED, the interfaces have their addresses, the timecode card shows your senders.
- LOG (level "Warnings and errors"): nothing new and red.

**MIDI over RTP (macOS):** if your receiver shows the session as connected but nothing arrives,
Audio MIDI Setup -> MIDI Network Setup -> select the participant -> Disconnect -> Connect.

What an update does: it replaces the program files, puts the active config through the new chrony.conf template
(chrony restarts only if that file really changed) and restarts the WebUI, the watchdog and the timecode sender
(Art-Net pauses for a second or two). It does not change your settings, and never the Enzo's network or firewall.

## If something goes wrong

| What you see | Meaning | What to do |
|---|---|---|
| `Could not reach GitHub/Debian. Does the Enzo have internet access ...` | no route, DNS or firewall rule to the internet | Fix it in the Enzo WebUI, run the update again. Nothing was changed. |
| `GitHub answered 404` / `repository not found` | the repository is private or was renamed | See "Private repository" below. |
| New version misbehaves | | Go back, see below. |
| WebUI unreachable after the update | | `sudo systemctl status avantp-web`, `sudo journalctl -u avantp-web -n 40`. |

## Private repository

The Enzo has no GitHub login. If the repository is private, the Software card says "GitHub answered 404" and
`update.sh` "repository not found". Make the repository public (GitHub -> Settings -> Change visibility); nothing else
is needed. Until then, update by hand: copy a checkout to the Enzo and run its `SlimPorts-AvaScan/deploy/install.sh`.

## Going back to an earlier version

```
cd ~/AvaNTPServerPorts-src
git log --oneline -10 -- SlimPorts-AvaScan      # pick the hash of the version you want
git checkout <hash>
sudo ./SlimPorts-AvaScan/deploy/install.sh
```
The next normal update (button or script) returns to the newest version by itself.

## Where things are

| | |
|---|---|
| Installed program (what runs) | `/opt/avantp` (`/opt/avantp/VERSION`) |
| Source clone used for updates | `~/AvaNTPServerPorts-src` |
| Update / uninstall scripts | `/opt/avantp/deploy/update.sh`, `/opt/avantp/deploy/uninstall.sh` |
| Your settings | `/etc/avantp/config.json` (active), `/var/lib/avantp/` (users, certificate, saved changes) |
| Logs | WebUI -> LOG, or `sudo journalctl -u avantp-web -u avantp-apply -u avantp-software -u avantp-timecode -u avantp-heal -n 100` |
