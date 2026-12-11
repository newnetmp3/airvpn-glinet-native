"""AirVPN Split: everything except the GTK window.

Server list, ranking, latency tests, WireGuard profile handling, settings, and
calls to the privileged helper.
"""

import io
import json
import os
import re
import socket
import subprocess
import time
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

IFACE = "airvpn"
API = "https://airvpn.org/api"
USER_AGENT = "airvpn-split/1.0"
HELPER = os.environ.get("AIRVPN_SPLIT_HELPER", "/usr/lib/airvpn-split/airvpn-split-helper")
DEFAULT_PORT = 1637


# ---------------------------------------------------------------- settings --

def config_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "airvpn-split")


DEFAULT_SETTINGS = {
    "profile": None,          # dict from parse_wireguard_config()
    "api_key": "",
    "device": "",
    "entry_index": 1,         # which AirVPN entry IP to use (1-4)
    "hide_unhealthy": True,
    "last_server": "",
    "autostart": False,
    "ipv6": True,             # use the profile's IPv6 tunnel address too
}


def load_settings(path=None):
    path = path or os.path.join(config_dir(), "settings.json")
    settings = dict(DEFAULT_SETTINGS)
    try:
        with open(path) as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            settings.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
    except (OSError, ValueError):
        pass
    return settings


def save_settings(settings, path=None):
    path = path or os.path.join(config_dir(), "settings.json")
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    # Holds the WireGuard private key and API key: owner-only.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(settings, fh, indent=2)
    os.replace(tmp, path)


# ------------------------------------------------------- WireGuard profiles --

class ConfigError(ValueError):
    pass


def parse_wireguard_config(text):
    """Pull the fields AirVPN Split needs out of a WireGuard .conf.

    Accepts configs from Eddie, AirVPN's Config Generator, or one already
    edited by hand. Table/PostUp/DNS lines are ignored: the helper writes its
    own.
    """
    section = None
    values = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue
        if "=" not in line or section not in ("interface", "peer"):
            continue
        key, value = line.split("=", 1)
        values.setdefault((section, key.strip().lower()), value.strip())

    def need(section_name, key):
        value = values.get((section_name, key))
        if not value:
            raise ConfigError("The config has no %s in its [%s] section."
                              % (key, section_name.capitalize()))
        return value

    addresses = [a.strip() for a in need("interface", "address").split(",") if a.strip()]
    port = DEFAULT_PORT
    endpoint = values.get(("peer", "endpoint"), "")
    match = re.search(r":(\d+)$", endpoint)
    if match:
        port = int(match.group(1))

    def as_int(section_name, key, default):
        try:
            return int(values.get((section_name, key), default))
        except ValueError:
            return default

    return {
        "private_key": need("interface", "privatekey"),
        "addresses": addresses,
        "peer_public_key": need("peer", "publickey"),
        "preshared_key": values.get(("peer", "presharedkey"), ""),
        "port": port,
        "mtu": as_int("interface", "mtu", 1320),
        "keepalive": as_int("peer", "persistentkeepalive", 15),
    }


def build_helper_profile(profile, server, entry_index=1, ipv6=True):
    """The JSON the helper gets: the saved profile pointed at one server.

    AirVPN uses the same WireGuard server key on every server, so switching
    servers only changes the endpoint address.
    """
    host = server.entry_ip(entry_index)
    if not host:
        raise ConfigError("%s has no IPv4 entry address." % server.name)
    addresses = [a for a in profile["addresses"] if ipv6 or ":" not in a]
    if not addresses:
        raise ConfigError("The imported config has no IPv4 tunnel address, "
                          "so IPv6 can't be turned off.")
    return {
        "private_key": profile["private_key"],
        "peer_public_key": profile["peer_public_key"],
        "preshared_key": profile.get("preshared_key") or "",
        "addresses": addresses,
        "endpoint_host": host,
        "port": int(profile.get("port") or DEFAULT_PORT),
        "mtu": int(profile.get("mtu") or 1320),
        "keepalive": int(profile.get("keepalive") or 0),
        "server_name": server.name,
    }


def extract_config_text(payload):
    """AirVPN's generator may answer with plain text, a zip, or JSON."""
    if payload[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            names = [n for n in zf.namelist() if n.endswith(".conf")] or zf.namelist()
            if names:
                payload = zf.read(names[0])
    text = payload.decode("utf-8", "replace")
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if isinstance(data, list) and data:
            data = data[0]
        if isinstance(data, dict):
            if data.get("result") not in (None, "ok") and "error" in data:
                raise ConfigError("AirVPN said: %s" % data.get("error"))
            for key in ("config", "content", "file"):
                if isinstance(data.get(key), str):
                    text = data[key]
                    break
    start = text.find("[Interface]")
    if start < 0 or "[Peer]" not in text:
        raise ConfigError("AirVPN did not return a WireGuard config. "
                          "Check the API key and device name.")
    return text[start:]


def download_profile(api_key, device, server_name, port=DEFAULT_PORT, timeout=30):
    """Fetch this device's WireGuard config from AirVPN's API."""
    params = {
        "format": "json",
        "system": "linux",
        "download": "auto",
        "protocols": "wireguard_1_udp_%d" % port,
        "servers": server_name.lower(),
        "device": device or "default",
        "resolve": "off",
        "iplayer_entry": "ipv4",
    }
    req = urllib.request.Request(
        API + "/generator/?" + urllib.parse.urlencode(params),
        headers={"API-KEY": api_key, "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = resp.read(1 << 20)
    return extract_config_text(payload)


# ----------------------------------------------------------------- servers --

@dataclass
class Server:
    name: str
    country_code: str
    country: str
    location: str
    continent: str
    bw: int
    bw_max: int
    users: int
    load: int
    health: str
    ipv4: list = field(default_factory=list)
    ping_ms: float = None     # None = not measured yet; -1 = no reply

    @property
    def healthy(self):
        return self.health.lower() in ("ok", "")

    def entry_ip(self, index=1):
        index = min(max(int(index or 1), 1), len(self.ipv4) or 1)
        return self.ipv4[index - 1] if self.ipv4 else None

    @property
    def score(self):
        return rank_score(self)


def parse_status(data):
    servers = []
    for item in data.get("servers", []):
        if not isinstance(item, dict) or not item.get("public_name"):
            continue
        try:
            servers.append(Server(
                name=str(item["public_name"]),
                country_code=str(item.get("country_code", "")).upper(),
                country=str(item.get("country_name", "")),
                location=str(item.get("location", "")),
                continent=str(item.get("continent", "")),
                bw=int(item.get("bw") or 0),
                bw_max=int(item.get("bw_max") or 0),
                users=int(item.get("users") or 0),
                load=int(item.get("currentload") or 0),
                health=str(item.get("health", "")),
                ipv4=[item[k] for k in ("ip_v4_in1", "ip_v4_in2", "ip_v4_in3", "ip_v4_in4")
                      if item.get(k)],
            ))
        except (TypeError, ValueError):
            continue
    return servers


def fetch_servers(timeout=20):
    req = urllib.request.Request(API + "/status/", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return parse_status(json.load(resp))


def rank_score(server):
    """Lower is better. None when the server can't be ranked.

    Latency counts most for a torrent client's responsiveness; load stands for
    how much bandwidth is left; users break ties between similar servers.
    A server that is 50% loaded costs about the same as 100 ms of extra ping.
    """
    if not server.healthy or server.ping_ms is None or server.ping_ms < 0:
        return None
    return round(server.ping_ms + 2.0 * server.load + server.users / 20.0, 1)


def best_server(servers):
    ranked = [s for s in servers if s.score is not None]
    return min(ranked, key=lambda s: s.score) if ranked else None


PING_RE = re.compile(r"= [\d.]+/([\d.]+)/")


def icmp_ping(host, count=2, timeout_s=1):
    """Average ICMP round-trip in ms, or -1."""
    try:
        out = subprocess.run(
            ["ping", "-n", "-q", "-c", str(count), "-i", "0.2", "-W", str(timeout_s), host],
            capture_output=True, text=True, timeout=count * timeout_s + 3,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return -1
    match = PING_RE.search(out)
    return float(match.group(1)) if match else -1


def tcp_ping(host, port=443, count=2, timeout_s=1.5):
    """Time a TCP handshake instead, for networks that drop ping.

    AirVPN servers accept TCP 443 on their entry IPs (OpenVPN over TCP).
    """
    times = []
    for _ in range(count):
        start = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=timeout_s):
                times.append((time.monotonic() - start) * 1000.0)
        except OSError:
            pass
    return round(sum(times) / len(times), 1) if times else -1


def ping(host):
    """Latency in ms over the normal connection (ICMP, else TCP), or -1."""
    ms = icmp_ping(host)
    return ms if ms >= 0 else tcp_ping(host)


def ping_all(servers, on_result, workers=24, entry_index=1):
    """Ping each server's entry IP; on_result(server, ms) runs from worker threads."""
    def one(server):
        ip = server.entry_ip(entry_index)
        ms = ping(ip) if ip else -1
        on_result(server, ms)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, servers))


# ------------------------------------------------------------------ tunnel --

def tunnel_up():
    return os.path.isdir("/sys/class/net/" + IFACE)


def tunnel_counters():
    base = "/sys/class/net/%s/statistics/" % IFACE
    try:
        with open(base + "rx_bytes") as rx, open(base + "tx_bytes") as tx:
            return int(rx.read()), int(tx.read())
    except (OSError, ValueError):
        return None


def exit_ip_check(timeout=10):
    """Ask AirVPN which IP traffic on the tunnel interface leaves from.

    Binding to the interface needs no root on Linux 5.7+, the same way
    qBittorrent binds. Returns the parsed JSON or None.
    """
    try:
        out = subprocess.run(
            ["curl", "-sS", "--max-time", str(timeout), "--interface", IFACE,
             "-A", USER_AGENT, API + "/whatismyip/"],
            capture_output=True, text=True, timeout=timeout + 3,
        )
        if out.returncode != 0:
            return None
        return json.loads(out.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


class HelperError(RuntimeError):
    pass


def run_helper(action, payload=None):
    """Run a helper action as root through pkexec (polkit asks for a password)."""
    stdin = json.dumps(payload) if payload is not None else ""
    try:
        result = subprocess.run(["pkexec", HELPER, action], input=stdin,
                                capture_output=True, text=True, timeout=90)
    except FileNotFoundError:
        raise HelperError("pkexec is not installed (package: polkit).")
    except subprocess.TimeoutExpired:
        raise HelperError("The helper did not finish within 90 seconds.")
    if result.returncode in (126, 127):
        raise HelperError("Authorization was cancelled or refused.")
    if result.returncode != 0:
        raise HelperError((result.stderr or result.stdout).strip() or
                          "The helper failed (exit code %d)." % result.returncode)
    return result.stdout


def human_bytes(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (n, unit)
        n /= 1024.0
