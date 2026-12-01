Open the add-on's Settings and enable **Use OpenVPN**. It defaults to off.
`GTV_show` first opens the page and loads its players directly. If both `newsid`
and player links are present, it never starts a VPN. If either is missing and
**Use OpenVPN** is enabled, it reloads the page and players using a server in the selected country. This
session covers the page and player requests and disconnects before the result
directory is published. Opening
«Обзоры», listing matches, RuTube requests, and all other functions do not start
a VPN. Errors,
connection timeouts, and Kodi shutdown also close the session. Video playback
starts after disconnection; streams that themselves require a VPN IP may
therefore still fail.

If the URL returns no content after these attempts, the add-on shows **Page not
opened. See Kodi log.** If a page returns content but no usable links, it shows
**Page opened, but no links found.** Both outcomes leave the result list empty. It
does not retry directly again. Detailed failures and both newsid and link
counts stay in Kodi's log.

Install the OpenVPN command-line client on the Linux/Unix machine running Kodi.
If it needs elevated privileges, enable **Use sudo**. This uses `sudo -n` and
requires an existing passwordless sudo policy for OpenVPN; Kodi cannot answer
a terminal password prompt. This add-on does not change sudo policy.

In settings, choose **Choose VPN country (live VPN Gate list)**. Each time this
picker opens, it refreshes available countries from the official CSV feed linked
on [VPN Gate's server-list web page](https://www.vpngate.net/en/). Only countries
with current OpenVPN profiles appear. The selection is saved and displayed as
**Selected VPN country**. Cancelling the picker keeps your previous choice;
Romania remains the initial default for existing installations.

Servers in the selected country are ordered by numeric score. All listed
servers are tried until one connects, with a ten-second TCP connection timeout
and a forty-five-second overall connection deadline per server. If that country no longer has a
server, select another country; the add-on does not silently change countries.
To use your own provider, select a trusted `.ovpn` file in **OpenVPN profile**.
This profile overrides the VPN Gate country selection. The add-on cannot infer
or verify its endpoint location. Relative certificate and credential paths resolve against
the profile's directory. Credentials must be configured in the profile, since
interactive authentication is unsupported.

Profiles must run in the foreground and leave management, logging, and process
lifecycle control to the add-on. Script execution is disabled. Downloaded
profiles additionally allow only ordinary client configuration directives.
Each session has its own private management socket. Cleanup asks that instance
to exit and waits for it; it never runs `killall` or stops unrelated VPNs.
OpenVPN changes system routing during `GTV_show`, so other applications can
also use the tunnel during that interval. DNS setup is system dependent;
profiles requiring DNS update scripts are unsupported.

Kodi logs `Soccer Reviews VPN: connected (CONNECTED,SUCCESS).` only after
OpenVPN confirms connection, followed by `Soccer Reviews VPN: disconnected.`
after normal completion. Connection failures include OpenVPN's exit code,
console output, and management messages for each attempted server.
Each attempt also logs the selected profile source and configuration text at
info level, with private keys, shared secrets, and credentials redacted.

To test all currently advertised VPN Gate servers from your own terminal, run
without sudo:

```sh
python3 /mnt/home/otaranda/.kodi/addons/plugin.video.soccer.reviews/tools/test_vpngate.py
```

The scanner uses four workers, a five-second TCP timeout, and a thirty-second
OpenVPN negotiation timeout. `--country US` restricts the test to one country;
`--limit 5` performs a short trial. It prints progress and the output directory
under `/tmp`, writes results incrementally to `results.csv`, and saves profiles
that negotiate successfully as `.ovpn` files in that directory. Ctrl+C stops
children and retains completed results. Profiles without OpenVPN support,
TCP timeouts, rejected authentication, client/profile errors, and OpenVPN
timeouts are reported separately.

`openvpn_ready` means OpenVPN reported `Initialization Sequence Completed`.
The scanner uses `dev null` and disables interface/route configuration to keep
parallel probes from changing system routing. It tests negotiation, not tunnel
traffic, DNS, exit country, or the privileges needed for the add-on's real TUN
interface. Test a saved candidate as a real connection before relying on it.

Run the offline checks with:

```sh
python3 -m unittest discover -s .kodi/addons/plugin.video.soccer.reviews/tests -v
```
