# AvaNTPServerPorts

NTP server, Art-Net and MTC (RTP-MIDI) timecode sender and wall clocks for the **AMX Enzo** (i.MX6Q, Debian 13).
It is the time part of [AVAntpServer](https://github.com/DHPKE/AVAntpServer), reduced to an app: the Enzo's own WebUI
keeps the switch ports, VLANs, addresses and the firewall, and this app only uses the interfaces that exist.

It lives in the folder `SlimPorts-AvaScan` of the AVAntpServer repository. Install it only from this folder: the
appliance at the top of the repository has its own installer, which takes over the network and the firewall.

- **chrony** with your upstream servers; NTP is answered to the networks of the interfaces you switch NTP on for
  (followed live: a new DHCP lease or a changed address is picked up by itself).
- **Watchdog**: probes the internet, nudges chrony when an upstream comes back, and stops serving NTP, Art-Net and MTC
  after the hold time without an upstream (NTP tab).
- **Timecode** per interface, in that interface's time zone: Art-Net (broadcast or unicast) and MTC over RTP-MIDI.
- **Wall clock** per interface, no login: `https://<enzo>:8443/clock/<interface>`.
- **WebUI** on port 8443 (self-signed certificate): monitor, interfaces, NTP, log, software updates from GitHub.

## Install

On the Enzo, as root (Debian 13 only). It runs without a terminal too (stdin `/dev/null`, as the Enzo WebUI starts it):

```
git clone https://github.com/DHPKE/AVAntpServer.git ~/AvaNTPServerPorts-src
sudo ~/AvaNTPServerPorts-src/SlimPorts-AvaScan/deploy/install.sh
printf 'PASSWORD\nPASSWORD\n' | sudo avantp-passwd --stdin admin      # first WebUI user (10 characters or more)
```

It installs `chrony python3 openssl iproute2` (chrony replaces systemd-timesyncd), the code in `/opt/avantp` and these
units: `avantp-web.service` (WebUI, unprivileged), `avantp-heal.service` (watchdog, as `_chrony`),
`avantp-timecode.service` (sender, unprivileged), `avantp-apply.path/.service` (root helper: writes chrony.conf),
`avantp-software.path/.service` (root helper: updates). It does not touch the network, DNS or the firewall.
`sudo avantp-passwd [user]` asks interactively when run in a terminal.

Then open `https://<enzo address>:8443`, log in, pick the interfaces in **INTERFACES**, SAVE, APPLY TO SYSTEM.

## Uninstall

```
sudo /opt/avantp/deploy/uninstall.sh
```

Removes the units, `/opt/avantp`, `/etc/avantp`, `/var/lib/avantp`, the `avantp` user and `avantp-passwd`, purges chrony
and enables systemd-timesyncd again. Non-interactive. The source clone `~/AvaNTPServerPorts-src` is left in place.

## Ports

Allow these in the **Enzo WebUI firewall** on the interfaces you use:

| Port | Direction | What |
|---|---|---|
| tcp 8443 | in | WebUI and wall clocks |
| udp 123 | in | NTP |
| udp 5004, 5005 | in | MTC over RTP-MIDI (AppleMIDI control and data) |
| udp 6454 | out | Art-Net timecode |
| udp 123, DNS, tcp 443 | out, to the internet | upstream NTP, software updates from GitHub |

## Network, VLANs, firewall

All of it is configured in the Enzo WebUI. This app lists the interfaces that exist (switch ports such as `lan1`,
VLAN interfaces such as `lan2.10`) and reads their addresses live; `lo`, `end0` and tunnels cannot be chosen. An
interface that is down or has no address is shown as such, and the timecode sender waits for it.

## Configuration

Stored by the WebUI in `/etc/avantp/config.json` (active) and `/var/lib/avantp/pending.json` (saved, not applied).
Example: [examples/config.json](examples/config.json). Updates: [deploy/UPDATE.md](deploy/UPDATE.md).

## Tests

```
cd SlimPorts-AvaScan && python3 -m unittest discover -s tests -v      # stdlib only; needs tzdata (Linux)
```

`tests/browser/ui-test.mjs` drives the WebUI in headless Chrome against development servers; how to start them is in
its header.
