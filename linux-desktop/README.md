# AirVPN Split (Arch Linux desktop)

A small replacement for Eddie for one job: an AirVPN tunnel (WireGuard, or OpenVPN where WireGuard is blocked or slowed down) that **only the apps you bind to it** use, typically qBittorrent. Everything else on the PC, such as a Foundry VTT server, games and the browser, keeps using your normal connection.

- **Server browser:** every AirVPN server with country, city, load, users, bandwidth, health and your ping to it. Search, filter by country, and sort by any column.
- **Ranking:** score = ping (ms) + 2 × load (%) + users ÷ 20. Lower is better. **Connect best** picks the lowest score among the servers currently shown.
- **Start, stop and reset:** connect to the best or the selected server (or double-click a row), disconnect, or reset (rebuild the tunnel to the same server).
- **Status:** asks AirVPN which IP traffic on the tunnel leaves from, and shows traffic counters.

## How it works

The tunnel is the `airvpn` WireGuard interface, run by `wg-quick@airvpn`. Its routes live in a separate routing table (51820), so it never becomes the PC's default route. Two `ip rule`s send traffic into that table only when it is bound to the `airvpn` interface or to the tunnel address. qBittorrent binds to the interface, so only it uses the VPN. If the tunnel is down, qBittorrent can't connect at all instead of falling back to your real IP.

AirVPN uses the same WireGuard server key on every server. You import your device's config once, and switching servers only changes the endpoint address.

A small root helper (`/usr/lib/airvpn-split/airvpn-split-helper`, run through `pkexec`) writes `/etc/wireguard/airvpn.conf` and starts or stops the service. It builds the file itself from validated fields: keys, IP addresses and numbers only. The window can't make it run arbitrary commands as root. If you already have a hand-written `/etc/wireguard/airvpn.conf`, it is kept once as `airvpn.conf.before-airvpn-split`.

## Install

```bash
cd linux-desktop
makepkg -si
```

This needs `base-devel`. The package depends on `python`, `python-gobject`, `gtk4`, `wireguard-tools`, `polkit`, `iputils`, `iproute2`, `curl` and `systemd`.

Then start **AirVPN Split** from your app menu, or run `airvpn-split`.

## First run

1. **Import your keys:** in Settings, click **Import .conf file…** and choose the WireGuard config from Eddie or AirVPN's Client Area → Config Generator (Linux, WireGuard). You can also paste it, or enter an API key and device name and click **Download keys from AirVPN**.
2. **Use a device of its own:** the AirVPN device whose keys you import must not be connected anywhere else at the same time, including Eddie and your router. AirVPN only accepts one connection per device key.
3. **Close Eddie and keep it from connecting:** it routes the whole PC through the VPN.
4. **Stop the hand-made tunnel** if you set up `wg-quick@airvpn` or a NetworkManager `airvpn` connection by hand:

   ```bash
   nmcli connection delete airvpn
   ```

   AirVPN Split now manages `wg-quick@airvpn` itself.
5. **Connect:** wait for the ping column to fill, then click **Connect best**.

## Bind qBittorrent

In qBittorrent, open **Tools → Options → Advanced**:

- **Network interface:** `airvpn`
- **Optional IP address to bind to:** the IPv4 tunnel address from your config (shown in Settings). With OpenVPN, choose **All addresses** instead: AirVPN gives OpenVPN a different address, which can change between servers. Binding to the interface alone keeps qBittorrent on the tunnel.

Under **Connection**, turn off UPnP/NAT-PMP. For incoming peers, forward a port in AirVPN's Client Area → **Ports** and use that number as qBittorrent's listening port.

To check it, open ipleak.net, start its **Torrent Address detection**, and add the magnet link to qBittorrent. It should list only the AirVPN IP.

## Password prompts

Connecting, disconnecting and resetting run the helper as root, so polkit asks for your password. It's then remembered for a few minutes. To stop the prompts for members of the `wheel` group, create `/etc/polkit-1/rules.d/50-airvpn-split.rules`:

```js
polkit.addRule(function (action, subject) {
    if (action.id == "org.airvpnsplit.helper" && subject.local && subject.active &&
        subject.isInGroup("wheel")) {
        return polkit.Result.YES;
    }
});
```

## OpenVPN

Some ISPs slow down or block WireGuard. OpenVPN over **TCP port 443** looks like ordinary HTTPS traffic and usually gets through at full speed.

1. Install OpenVPN: `sudo pacman -S openvpn`.
2. In AirVPN's Client Area → Config Generator, choose Linux, **OpenVPN**, TCP 443 and any one server, and download the `.ovpn` file. Use the same device as for WireGuard, or one of its own.
3. In Settings, click **Import .ovpn file…**. This also switches **Tunnel type** to OpenVPN. Save, then connect as usual.

The OpenVPN tunnel uses the same `airvpn` interface name and the same routing table 51820 as WireGuard, so the split works the same way: only programs bound to `airvpn` use it. The helper writes `/etc/openvpn/client/airvpn.conf` from validated fields only (certificates, keys and a few values), runs it with `openvpn-client@airvpn`, and ignores the routes and DNS the server pushes. `/usr/lib/airvpn-split/airvpn-split-route` sets up the routing rules when the tunnel comes up. Connecting with one tunnel type stops the other.

AirVPN accepts tls-auth keys on entry IPs 1 and 2 and tls-crypt keys on entry IPs 3 and 4. The app moves to the pair that matches your keys by itself.

## Settings

| Setting | What it does |
| --- | --- |
| Tunnel type | WireGuard (faster) or OpenVPN (gets through networks that block or slow down WireGuard). |
| WireGuard port | UDP port on the AirVPN server. 1637 is AirVPN's default for WireGuard. |
| OpenVPN port / transport | 443 over TCP looks like HTTPS and is the hardest to block. UDP is faster when it gets through. |
| Server address | Which of the server's four entry IPs to use. Try another if your network blocks one. |
| MTU / Keepalive | WireGuard only. Taken from your imported config. 1320 and 15 match AirVPN's defaults. |
| Use IPv6 in the tunnel | Turn off if your PC has IPv6 disabled, or the tunnel fails to start. |
| Start tunnel at boot | Enables `wg-quick@airvpn` or `openvpn-client@airvpn`, whichever you connected with last, (to the last server you connected to), so qBittorrent never starts without it. |

Settings, including your WireGuard and OpenVPN private keys and API key, are stored in `~/.config/airvpn-split/settings.json` and readable only by you.

## Limitations

- Tracker and DHT host names are looked up with your normal DNS, so your ISP can see which trackers you contact. Peers only ever see the AirVPN IP.
- Ping is measured over your normal connection with ICMP. If ICMP is blocked, it falls back to timing a TCP connection to port 443.
- Tested in this repository with unit tests, a WireGuard end-to-end routing test in network namespaces, and rendering the window on a virtual display. It has not been run on a real Arch install against a real AirVPN account. In particular, **Download keys from AirVPN** depends on the exact format of AirVPN's API response, and for OpenVPN on its protocol code (`openvpn_3_tcp_443`). The OpenVPN tunnel is covered by unit tests only.

## Tests

```bash
python3 -m unittest discover -s tests
```
