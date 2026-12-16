"""AirVPN Split: GTK 4 window.

A small replacement for Eddie for one job: keep an AirVPN tunnel (WireGuard or
OpenVPN) up that only qBittorrent (or anything else bound to the `airvpn` interface) uses.
"""

import threading
import time

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, GObject, Gtk  # noqa: E402

from . import core  # noqa: E402

APP_ID = "org.airvpnsplit.AirVPNSplit"


def flag(code):
    if len(code) != 2 or not code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code.upper())


def in_main(fn, *args):
    """Run fn on the GTK main thread."""
    GLib.idle_add(lambda: (fn(*args), False)[1])


class ServerItem(GObject.Object):
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self, server):
        super().__init__()
        self.server = server


def _fmt_ping(s):
    if s.ping_ms is None:
        return "…"
    if s.ping_ms < 0:
        return "no reply"
    return "%.0f ms" % s.ping_ms


def _num(value):
    return value if value is not None else float("inf")


# (title, text, sort key, expand, xalign)
COLUMNS = [
    ("Server", lambda s: s.name, lambda s: s.name.lower(), True, 0.0),
    ("Country", lambda s: "%s %s" % (flag(s.country_code), s.country),
     lambda s: s.country.lower(), True, 0.0),
    ("Location", lambda s: s.location, lambda s: s.location.lower(), True, 0.0),
    ("Ping", _fmt_ping, lambda s: _num(s.ping_ms if s.ping_ms and s.ping_ms >= 0 else None),
     False, 1.0),
    ("Load", lambda s: "%d%%" % s.load, lambda s: s.load, False, 1.0),
    ("Users", lambda s: str(s.users), lambda s: s.users, False, 1.0),
    ("Bandwidth", lambda s: "%d / %d Mbit/s" % (s.bw, s.bw_max), lambda s: s.bw_max - s.bw,
     False, 1.0),
    ("Score", lambda s: "—" if s.score is None else "%.0f" % s.score,
     lambda s: _num(s.score), False, 1.0),
    ("Health", lambda s: "OK" if s.healthy else s.health, lambda s: 0 if s.healthy else 1,
     False, 0.5),
]


class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="AirVPN Split")
        self.set_default_size(1120, 720)
        self.settings = core.load_settings()
        self.servers = []
        self.busy = False
        self.exit_info = None
        self.last_exit_check = 0
        self.pinged = 0
        self.resort_pending = False

        self._build_header()
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        root.append(self._build_status())
        root.append(Gtk.Separator())
        root.append(self._build_filters())
        root.append(self._build_table())
        self.footer = Gtk.Label(xalign=0, margin_start=12, margin_end=12,
                                margin_top=6, margin_bottom=6)
        self.footer.add_css_class("dim-label")
        root.append(self.footer)
        self.set_child(root)

        self.update_status()
        GLib.timeout_add_seconds(2, self._tick)
        self.refresh_servers()
        if not self._has_profile():
            GLib.timeout_add(400, lambda: (self.open_settings(first_run=True), False)[1])

    # ---------------------------------------------------------------- UI --
    def _build_header(self):
        header = Gtk.HeaderBar()
        refresh = Gtk.Button(icon_name="view-refresh-symbolic",
                             tooltip_text="Reload the server list and ping every server")
        refresh.connect("clicked", lambda *_: self.refresh_servers())
        header.pack_start(refresh)
        settings = Gtk.Button(icon_name="emblem-system-symbolic", tooltip_text="Settings")
        settings.connect("clicked", lambda *_: self.open_settings())
        header.pack_end(settings)
        self.set_titlebar(header)

    def _build_status(self):
        box = Gtk.Box(spacing=12, margin_start=16, margin_end=16, margin_top=12,
                      margin_bottom=12)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        self.state_label = Gtk.Label(xalign=0)
        self.state_label.add_css_class("title-3")
        self.detail_label = Gtk.Label(xalign=0, wrap=True)
        self.detail_label.add_css_class("dim-label")
        text.append(self.state_label)
        text.append(self.detail_label)
        box.append(text)

        self.btn_best = Gtk.Button(label="Connect best",
                                   tooltip_text="Connect to the server with the lowest score")
        self.btn_best.add_css_class("suggested-action")
        self.btn_best.connect("clicked", lambda *_: self.connect_best())
        self.btn_selected = Gtk.Button(label="Connect selected",
                                       tooltip_text="Connect to the highlighted server "
                                                    "(or double-click a row)")
        self.btn_selected.connect("clicked", lambda *_: self.connect_selected())
        self.btn_reset = Gtk.Button(label="Reset",
                                    tooltip_text="Rebuild the tunnel to the same server")
        self.btn_reset.connect("clicked", lambda *_: self.reset())
        self.btn_stop = Gtk.Button(label="Disconnect")
        self.btn_stop.add_css_class("destructive-action")
        self.btn_stop.connect("clicked", lambda *_: self.disconnect())
        for b in (self.btn_best, self.btn_selected, self.btn_reset, self.btn_stop):
            b.set_valign(Gtk.Align.CENTER)
            box.append(b)
        return box

    def _build_filters(self):
        box = Gtk.Box(spacing=8, margin_start=12, margin_end=12, margin_top=8,
                      margin_bottom=8)
        self.search = Gtk.SearchEntry(placeholder_text="Search server, country or city",
                                      hexpand=True)
        self.search.connect("search-changed", lambda *_: self.refilter())
        box.append(self.search)
        self.country_names = ["All countries"]
        self.country_dd = Gtk.DropDown.new_from_strings(self.country_names)
        self.country_dd.connect("notify::selected", lambda *_: self.refilter())
        box.append(self.country_dd)
        self.healthy_only = Gtk.CheckButton(label="Hide unhealthy",
                                            active=self.settings.get("hide_unhealthy", True))
        self.healthy_only.connect("toggled", self._on_healthy_toggled)
        box.append(self.healthy_only)
        return box

    def _build_table(self):
        self.store = Gio.ListStore(item_type=ServerItem)
        self.filter = Gtk.CustomFilter.new(self._filter_func)
        filtered = Gtk.FilterListModel(model=self.store, filter=self.filter)
        self.view = Gtk.ColumnView(show_row_separators=True, reorderable=True)
        self.sorted = Gtk.SortListModel(model=filtered, sorter=self.view.get_sorter())
        self.selection = Gtk.SingleSelection(model=self.sorted, autoselect=False,
                                             can_unselect=True)
        self.view.set_model(self.selection)
        self.view.connect("activate", self._on_row_activated)

        self.column_sorters = []
        score_column = None
        for title, text_fn, key_fn, expand, xalign in COLUMNS:
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self._cell_setup, xalign)
            factory.connect("bind", self._cell_bind, text_fn)
            factory.connect("unbind", self._cell_unbind)
            column = Gtk.ColumnViewColumn(title=title, factory=factory, expand=expand,
                                          resizable=True)
            sorter = Gtk.CustomSorter.new(self._make_compare(key_fn))
            column.set_sorter(sorter)
            self.column_sorters.append(sorter)
            self.view.append_column(column)
            if title == "Score":
                score_column = column
        self.view.sort_by_column(score_column, Gtk.SortType.ASCENDING)

        scroller = Gtk.ScrolledWindow(vexpand=True)
        scroller.set_child(self.view)
        self.table_scroller = scroller
        # A header click changes the primary sort column or direction; jump to
        # the top then. Re-sorts while pings come in don't touch these, so they
        # leave the scroll position alone.
        view_sorter = self.view.get_sorter()
        view_sorter.connect("notify::primary-sort-column", self._on_header_sort)
        view_sorter.connect("notify::primary-sort-order", self._on_header_sort)
        return scroller

    def _on_header_sort(self, *_):
        # Wait for the list to re-sort before scrolling.
        GLib.idle_add(self._scroll_to_top)

    def _scroll_to_top(self):
        self.table_scroller.get_vadjustment().set_value(0)
        return False

    @staticmethod
    def _make_compare(key_fn):
        def compare(a, b, *_):
            ka, kb = key_fn(a.server), key_fn(b.server)
            if ka == kb:
                return Gtk.Ordering.EQUAL
            return Gtk.Ordering.SMALLER if ka < kb else Gtk.Ordering.LARGER
        return compare

    def _cell_setup(self, _factory, list_item, xalign):
        label = Gtk.Label(xalign=xalign, margin_start=4, margin_end=4)
        list_item.set_child(label)

    def _cell_bind(self, _factory, list_item, text_fn):
        label = list_item.get_child()
        item = list_item.get_item()

        def update(*_):
            s = item.server
            text = text_fn(s)
            if text_fn is COLUMNS[0][1] and s.name == self.settings.get("last_server") \
                    and core.tunnel_up():
                text = "● " + text
            label.set_text(text)

        update()
        label._handler = (item, item.connect("changed", update))

    def _cell_unbind(self, _factory, list_item):
        label = list_item.get_child()
        handler = getattr(label, "_handler", None)
        if handler:
            handler[0].disconnect(handler[1])
            label._handler = None

    # ----------------------------------------------------------- filters --
    def _filter_func(self, item):
        s = item.server
        if self.healthy_only.get_active() and not s.healthy:
            return False
        idx = self.country_dd.get_selected()
        if 0 < idx < len(self.country_names) and s.country != self.country_names[idx]:
            return False
        needle = self.search.get_text().strip().lower()
        if needle and needle not in ("%s %s %s %s" % (s.name, s.country, s.location,
                                                      s.country_code)).lower():
            return False
        return True

    def refilter(self):
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
        self._update_footer()

    def _on_healthy_toggled(self, button):
        self.settings["hide_unhealthy"] = button.get_active()
        core.save_settings(self.settings)
        self.refilter()

    def _resort(self):
        for sorter in self.column_sorters:
            sorter.changed(Gtk.SorterChange.DIFFERENT)

    # ----------------------------------------------------------- servers --
    def refresh_servers(self):
        self.footer.set_text("Loading the AirVPN server list…")

        def work():
            try:
                servers = core.fetch_servers()
            except Exception as exc:  # network errors of every kind
                in_main(self.footer.set_text, "Could not load the server list: %s" % exc)
                return
            in_main(self._set_servers, servers)
            core.ping_all(servers, self._on_ping,
                          entry_index=self.settings.get("entry_index", 1))
            in_main(self._pings_done)

        threading.Thread(target=work, daemon=True).start()

    def _set_servers(self, servers):
        self.servers = servers
        self.pinged = 0
        self.items = {s.name: ServerItem(s) for s in servers}
        self.store.splice(0, self.store.get_n_items(), list(self.items.values()))
        countries = sorted({s.country for s in servers if s.country})
        self.country_names = ["All countries"] + countries
        self.country_dd.set_model(Gtk.StringList.new(self.country_names))
        self.country_dd.set_selected(0)
        self._update_footer()

    def _on_ping(self, server, ms):
        def apply():
            item = self.items.get(server.name)
            if item is None or item.server is not server:
                return  # result from a server list that has since been reloaded
            server.ping_ms = ms
            self.pinged += 1
            item.emit("changed")
            if not self.resort_pending:
                self.resort_pending = True
                GLib.timeout_add(700, self._flush_resort)
            self._update_footer()
        in_main(apply)

    def _flush_resort(self):
        self.resort_pending = False
        self._resort()
        return False

    def _pings_done(self):
        self._resort()
        self._update_footer()

    def _update_footer(self):
        total = len(self.servers)
        if not total:
            return
        shown = self.sorted.get_n_items()
        text = "%d servers, %d shown" % (total, shown)
        if self.pinged < total:
            text += " · measuring ping %d/%d" % (self.pinged, total)
        text += " · Score = ping + 2 × load% + users ÷ 20 (lower is better)"
        self.footer.set_text(text)

    def selected_server(self):
        item = self.selection.get_selected_item()
        return item.server if item else None

    def _on_row_activated(self, _view, position):
        item = self.sorted.get_item(position)
        if item:
            self.connect_server(item.server)

    # ------------------------------------------------------------ tunnel --
    def _set_busy(self, busy, message=None):
        self.busy = busy
        for b in (self.btn_best, self.btn_selected, self.btn_reset, self.btn_stop):
            b.set_sensitive(not busy)
        if message:
            self.state_label.set_text(message)
        if not busy:
            self.update_status()

    def _error(self, title, detail):
        dialog = Gtk.AlertDialog(message=title, detail=str(detail))
        dialog.show(self)

    def _openvpn(self):
        return self.settings.get("protocol") == "openvpn"

    def _has_profile(self):
        return bool(self.settings.get("ovpn_profile" if self._openvpn() else "profile"))

    def _need_profile(self):
        if self._has_profile():
            return False
        if self._openvpn():
            self._error("Import your AirVPN OpenVPN config first",
                        "Open Settings and import an .ovpn file from AirVPN's Config "
                        "Generator (Linux, OpenVPN). Its keys are used for every server.")
        else:
            self._error("Import your AirVPN WireGuard config first",
                        "Open Settings and import the .conf file from Eddie or AirVPN's "
                        "Config Generator. Its keys are used for every server.")
        self.open_settings()
        return True

    def connect_best(self):
        visible = [self.sorted.get_item(i).server for i in range(self.sorted.get_n_items())]
        best = core.best_server(visible)
        if not best:
            self._error("No server can be ranked yet",
                        "Wait for the ping test to finish, or pick a server yourself.")
            return
        self.connect_server(best)

    def connect_selected(self):
        server = self.selected_server()
        if not server:
            self._error("No server selected", "Click a server in the list first.")
            return
        self.connect_server(server)

    def connect_server(self, server):
        if self.busy or self._need_profile():
            return
        try:
            build = (core.build_openvpn_helper_profile if self._openvpn()
                     else core.build_helper_profile)
            payload = build(self.settings["ovpn_profile" if self._openvpn() else "profile"],
                            server, self.settings.get("entry_index", 1),
                            self.settings.get("ipv6", True))
        except (core.ConfigError, KeyError) as exc:
            self._error("Cannot connect", exc)
            return
        self._set_busy(True, "Connecting to %s…" % server.name)

        def work():
            try:
                core.run_helper("connect", payload)
            except core.HelperError as exc:
                in_main(self._error, "Could not connect to %s" % server.name, exc)
                in_main(self._set_busy, False)
                return
            self.settings["last_server"] = server.name
            core.save_settings(self.settings)
            info = self._wait_for_exit_ip()
            in_main(self._connected, server, info)

        threading.Thread(target=work, daemon=True).start()

    def _wait_for_exit_ip(self, attempts=8):
        for _ in range(attempts):
            info = core.exit_ip_check(timeout=6)
            if info and info.get("airvpn"):
                return info
            time.sleep(1.5)
        return info

    def _connected(self, server, info):
        self.exit_info = info
        self.last_exit_check = time.time()
        self._set_busy(False)
        for item in getattr(self, "items", {}).values():
            item.emit("changed")
        if not info or not info.get("airvpn"):
            self._error("Tunnel is up, but no traffic gets through",
                        "The interface started, but AirVPN didn't confirm traffic through "
                        "it. Try another server, check the port in Settings, or make sure "
                        "Eddie and any other AirVPN connection using this device are off.")

    def disconnect(self):
        if self.busy:
            return
        self._set_busy(True, "Disconnecting…")

        def work():
            try:
                core.run_helper("disconnect")
            except core.HelperError as exc:
                in_main(self._error, "Could not disconnect", exc)
            self.exit_info = None
            in_main(self._set_busy, False)
            in_main(lambda: [i.emit("changed") for i in getattr(self, "items", {}).values()])

        threading.Thread(target=work, daemon=True).start()

    def reset(self):
        if self.busy:
            return
        name = self.settings.get("last_server")
        server = next((s for s in self.servers if s.name == name), None)
        if server:
            # Re-writes the config too, so a changed port or MTU takes effect.
            self.connect_server(server)
            return
        self._set_busy(True, "Restarting the tunnel…")

        def work():
            try:
                core.run_helper("restart")
                info = self._wait_for_exit_ip()
                self.exit_info = info
            except core.HelperError as exc:
                in_main(self._error, "Could not restart the tunnel", exc)
            in_main(self._set_busy, False)

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ status --
    def _tick(self):
        if not self.busy:
            self.update_status()
            if core.tunnel_up() and time.time() - self.last_exit_check > 60:
                self.last_exit_check = time.time()

                def work():
                    self.exit_info = core.exit_ip_check()
                    in_main(self.update_status)
                threading.Thread(target=work, daemon=True).start()
        return True

    def update_status(self):
        if self.busy:
            return
        up = core.tunnel_up()
        name = self.settings.get("last_server") or "AirVPN"
        if not up:
            self.state_label.set_text("Disconnected")
            self.detail_label.set_text(
                "Only programs bound to the “airvpn” interface use the VPN. "
                "Foundry and everything else always use your normal connection.")
            self.btn_stop.set_sensitive(False)
            self.btn_reset.set_sensitive(self._has_profile())
            return
        self.btn_stop.set_sensitive(True)
        self.btn_reset.set_sensitive(True)
        counters = core.tunnel_counters()
        traffic = ""
        if counters:
            traffic = "↓ %s  ↑ %s" % (core.human_bytes(counters[0]),
                                      core.human_bytes(counters[1]))
        info = self.exit_info
        if info and info.get("airvpn"):
            self.state_label.set_text("Connected to %s" % name)
            where = (info.get("geo") or {}).get("name", "")
            self.detail_label.set_text("Exit IP %s%s · %s · bind qBittorrent to “airvpn”"
                                       % (info.get("ip", "?"),
                                          " (%s)" % where if where else "", traffic))
        elif info is None:
            self.state_label.set_text("Tunnel up: %s" % name)
            self.detail_label.set_text("Checking traffic through the tunnel… %s" % traffic)
        else:
            self.state_label.set_text("Tunnel up, but not confirmed: %s" % name)
            self.detail_label.set_text("AirVPN doesn't see traffic from this tunnel. "
                                       "Try Reset or another server. %s" % traffic)

    # ---------------------------------------------------------- settings --
    def open_settings(self, first_run=False):
        dialog = SettingsWindow(self, first_run)
        dialog.present()

    def settings_saved(self, autostart_changed):
        core.save_settings(self.settings)
        self.update_status()
        if autostart_changed:
            action = "autostart-on" if self.settings["autostart"] else "autostart-off"

            def work():
                try:
                    core.run_helper(action)
                except core.HelperError as exc:
                    in_main(self._error, "Could not change start-at-boot", exc)
            threading.Thread(target=work, daemon=True).start()


class SettingsWindow(Gtk.Window):
    def __init__(self, main, first_run=False):
        super().__init__(title="Settings", transient_for=main, modal=True)
        self.main = main
        self.set_default_size(560, -1)
        s = main.settings
        self.profile = dict(s["profile"]) if s.get("profile") else None
        self.ovpn = dict(s["ovpn_profile"]) if s.get("ovpn_profile") else None

        grid = Gtk.Grid(column_spacing=12, row_spacing=10, margin_start=18, margin_end=18,
                        margin_top=18, margin_bottom=18)
        row = 0

        def heading(text):
            nonlocal row
            label = Gtk.Label(label=text, xalign=0, margin_top=6 if row else 0)
            label.add_css_class("heading")
            grid.attach(label, 0, row, 2, 1)
            row += 1

        def add(label_text, widget, tooltip=None):
            nonlocal row
            label = Gtk.Label(label=label_text, xalign=0)
            if tooltip:
                label.set_tooltip_text(tooltip)
                widget.set_tooltip_text(tooltip)
            grid.attach(label, 0, row, 1, 1)
            widget.set_hexpand(True)
            grid.attach(widget, 1, row, 1, 1)
            row += 1

        if first_run:
            intro = Gtk.Label(
                label="Import the WireGuard config (or OpenVPN .ovpn file) that Eddie or "
                      "AirVPN's Config Generator gave you. Its keys work for every AirVPN "
                      "server, so you only do this once.", xalign=0, wrap=True,
                max_width_chars=60)
            grid.attach(intro, 0, row, 2, 1)
            row += 1

        heading("Protocol")
        self.protocol = Gtk.DropDown.new_from_strings(["WireGuard (UDP)",
                                                       "OpenVPN (TCP or UDP)"])
        self.protocol.set_selected(1 if s.get("protocol") == "openvpn" else 0)
        add("Tunnel type", self.protocol,
            "WireGuard is faster. OpenVPN over TCP port 443 looks like ordinary HTTPS, "
            "so it gets through networks that block or slow down WireGuard.")

        heading("WireGuard keys")
        self.profile_label = Gtk.Label(xalign=0, wrap=True)
        grid.attach(self.profile_label, 0, row, 2, 1)
        row += 1
        buttons = Gtk.Box(spacing=8)
        import_btn = Gtk.Button(label="Import .conf file…")
        import_btn.connect("clicked", self._import_file)
        buttons.append(import_btn)
        grid.attach(buttons, 0, row, 2, 1)
        row += 1

        heading("OpenVPN keys")
        self.ovpn_label = Gtk.Label(xalign=0, wrap=True)
        grid.attach(self.ovpn_label, 0, row, 2, 1)
        row += 1
        ovpn_buttons = Gtk.Box(spacing=8)
        ovpn_btn = Gtk.Button(label="Import .ovpn file…")
        ovpn_btn.connect("clicked", self._import_file)
        ovpn_buttons.append(ovpn_btn)
        grid.attach(ovpn_buttons, 0, row, 2, 1)
        row += 1
        self.paste = Gtk.TextView(monospace=True, wrap_mode=Gtk.WrapMode.CHAR,
                                  top_margin=6, bottom_margin=6, left_margin=6,
                                  right_margin=6)
        paste_scroll = Gtk.ScrolledWindow(min_content_height=90)
        paste_scroll.set_child(self.paste)
        paste_scroll.add_css_class("frame")
        paste_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        paste_box.append(paste_scroll)
        paste_btn = Gtk.Button(label="Use pasted config", halign=Gtk.Align.START)
        paste_btn.connect("clicked", self._import_paste)
        paste_box.append(paste_btn)
        expander = Gtk.Expander(label="Paste a config instead (WireGuard or OpenVPN)")
        expander.set_child(paste_box)
        grid.attach(expander, 0, row, 2, 1)
        row += 1

        heading("Download keys with an API key (optional)")
        self.api_key = Gtk.PasswordEntry(show_peek_icon=True, text=s.get("api_key", ""))
        add("API key", self.api_key,
            "AirVPN Client Area → API. Only needed for the Download button.")
        self.device = Gtk.Entry(text=s.get("device", ""), placeholder_text="Default")
        add("Device name", self.device,
            "AirVPN Client Area → Devices. Use a device nothing else connects with.")
        dl = Gtk.Button(label="Download keys from AirVPN", halign=Gtk.Align.START,
                        tooltip_text="Downloads keys for the tunnel type chosen above.")
        dl.connect("clicked", self._download)
        grid.attach(dl, 1, row, 1, 1)
        row += 1

        heading("Connection")
        port = (self.profile or {}).get("port", core.DEFAULT_PORT)
        self.port = Gtk.SpinButton.new_with_range(1, 65535, 1)
        self.port.set_value(port)
        add("WireGuard port", self.port,
            "UDP port on the AirVPN server. 1637 is AirVPN's default for WireGuard.")
        self.ovpn_port = Gtk.SpinButton.new_with_range(1, 65535, 1)
        self.ovpn_port.set_value((self.ovpn or {}).get("port", core.DEFAULT_OVPN_PORT))
        add("OpenVPN port", self.ovpn_port,
            "443 is the hardest to block: OpenVPN over TCP 443 looks like HTTPS. "
            "AirVPN also accepts 80, 53, 1194 and others.")
        self.ovpn_proto = Gtk.DropDown.new_from_strings(["TCP", "UDP"])
        self.ovpn_proto.set_selected(1 if (self.ovpn or {}).get("proto") == "udp" else 0)
        add("OpenVPN transport", self.ovpn_proto,
            "TCP gets through more networks; UDP is faster when it isn't blocked.")
        self.entry = Gtk.DropDown.new_from_strings(["Entry IP 1", "Entry IP 2",
                                                    "Entry IP 3", "Entry IP 4"])
        self.entry.set_selected(max(0, min(3, int(s.get("entry_index", 1)) - 1)))
        add("Server address", self.entry,
            "Each AirVPN server has four entry IPs. Try another if one is blocked. "
            "OpenVPN uses 1-2 with tls-auth keys and 3-4 with tls-crypt keys, and "
            "moves to the matching pair by itself.")
        self.mtu = Gtk.SpinButton.new_with_range(1280, 1500, 1)
        self.mtu.set_value((self.profile or {}).get("mtu", 1320))
        add("MTU (WireGuard)", self.mtu)
        self.keepalive = Gtk.SpinButton.new_with_range(0, 120, 1)
        self.keepalive.set_value((self.profile or {}).get("keepalive", 15))
        add("Keepalive (WireGuard, seconds)", self.keepalive)
        self.ipv6 = Gtk.Switch(active=bool(s.get("ipv6", True)), halign=Gtk.Align.START)
        add("Use IPv6 in the tunnel", self.ipv6,
            "Turn off if your PC has IPv6 disabled, or the tunnel fails to start.")
        self.autostart = Gtk.Switch(active=bool(s.get("autostart")), halign=Gtk.Align.START)
        add("Start tunnel at boot", self.autostart,
            "Brings the tunnel up at boot, before you log in, so qBittorrent never "
            "starts without it.")

        # The form scrolls so the window fits short screens; its minimum
        # height is otherwise the whole form and GTK warns when that doesn't
        # fit. Cancel/Save stay outside the scroll area, always visible.
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      propagate_natural_height=True,
                                      max_content_height=560, vexpand=True)
        scroller.set_child(grid)

        actions = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_start=18,
                          margin_end=18, margin_top=10, margin_bottom=14)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        save = Gtk.Button(label="Save")
        save.add_css_class("suggested-action")
        save.connect("clicked", self._save)
        actions.append(cancel)
        actions.append(save)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.append(scroller)
        outer.append(Gtk.Separator())
        outer.append(actions)
        self.set_child(outer)
        self._show_profile()

    def _show_profile(self):
        p = self.profile
        if not p:
            self.profile_label.set_markup("<b>No keys imported yet.</b>")
        else:
            self.profile_label.set_text(
                "Imported. Tunnel address %s · public key %s…"
                % (", ".join(p["addresses"]), p["peer_public_key"][:10]))
        o = self.ovpn
        if not o:
            self.ovpn_label.set_markup("<b>No keys imported yet.</b> Only needed for OpenVPN.")
        else:
            self.ovpn_label.set_text(
                "Imported. %s keys, so entry IPs %s are used."
                % (o["tls_mode"], "3-4" if o["tls_mode"] == "tls-crypt" else "1-2"))

    def _use_text(self, text):
        kind = core.config_kind(text)
        try:
            if kind == "openvpn":
                ovpn = core.parse_openvpn_config(text)
            elif kind == "wireguard":
                profile = core.parse_wireguard_config(text)
            else:
                raise core.ConfigError("It is neither a WireGuard config ([Interface] and "
                                       "[Peer]) nor an OpenVPN config with <ca> and <cert>.")
        except core.ConfigError as exc:
            self.main._error("That doesn't look like an AirVPN config", exc)
            return
        if kind == "openvpn":
            self.ovpn = ovpn
            self.ovpn_port.set_value(ovpn["port"])
            self.ovpn_proto.set_selected(1 if ovpn["proto"] == "udp" else 0)
            self.protocol.set_selected(1)
        else:
            self.profile = profile
            self.port.set_value(profile["port"])
            self.mtu.set_value(profile["mtu"])
            self.keepalive.set_value(profile["keepalive"])
        self._show_profile()

    def _import_file(self, *_):
        chooser = Gtk.FileDialog(title="Import AirVPN config")
        conf_filter = Gtk.FileFilter(name="WireGuard or OpenVPN config")
        conf_filter.add_pattern("*.conf")
        conf_filter.add_pattern("*.ovpn")
        filters = Gio.ListStore(item_type=Gtk.FileFilter)
        filters.append(conf_filter)
        chooser.set_filters(filters)

        def done(dialog, result):
            try:
                gfile = dialog.open_finish(result)
            except GLib.Error:
                return  # cancelled
            try:
                with open(gfile.get_path()) as fh:
                    self._use_text(fh.read(65536))
            except OSError as exc:
                self.main._error("Could not read the file", exc)

        chooser.open(self, None, done)

    def _import_paste(self, *_):
        buf = self.paste.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        if not text.strip():
            self.main._error("Nothing pasted",
                             "Open “Paste a config instead” and paste the config first.")
            return
        self._use_text(text)
        buf.set_text("")  # don't keep the private key on screen

    def _download(self, *_):
        key = self.api_key.get_text().strip()
        if not key:
            self.main._error("Enter your API key first",
                             "AirVPN Client Area → API → enable it and copy the key.")
            return
        healthy = [s for s in self.main.servers if s.healthy]
        server = self.main.selected_server() or (healthy[0] if healthy else None)
        if not server:
            self.main._error("The server list isn't loaded yet", "Try again in a moment.")
            return
        openvpn = self.protocol.get_selected() == 1
        port = int((self.ovpn_port if openvpn else self.port).get_value())
        proto = "udp" if self.ovpn_proto.get_selected() == 1 else "tcp"
        # Entry IP 3 gets tls-crypt keys, the stronger mode; connecting then
        # uses entry IPs 3-4 whatever is picked below.
        entry = 3
        device = self.device.get_text().strip()

        def work():
            try:
                text = core.download_profile(key, device, server.name, port,
                                             kind="openvpn" if openvpn else "wireguard",
                                             proto=proto, entry_index=entry)
            except Exception as exc:
                in_main(self.main._error, "Could not download the config", exc)
                return
            in_main(self._use_text, text)

        threading.Thread(target=work, daemon=True).start()

    def _save(self, *_):
        s = self.main.settings
        if self.profile:
            self.profile["port"] = int(self.port.get_value())
            self.profile["mtu"] = int(self.mtu.get_value())
            self.profile["keepalive"] = int(self.keepalive.get_value())
        s["profile"] = self.profile
        if self.ovpn:
            self.ovpn["port"] = int(self.ovpn_port.get_value())
            self.ovpn["proto"] = "udp" if self.ovpn_proto.get_selected() == 1 else "tcp"
        s["ovpn_profile"] = self.ovpn
        s["protocol"] = "openvpn" if self.protocol.get_selected() == 1 else "wireguard"
        s["api_key"] = self.api_key.get_text().strip()
        s["device"] = self.device.get_text().strip()
        s["entry_index"] = self.entry.get_selected() + 1
        s["ipv6"] = self.ipv6.get_active()
        autostart = self.autostart.get_active()
        changed = autostart != bool(s.get("autostart"))
        s["autostart"] = autostart
        self.main.settings_saved(changed)
        self.close()


class App(Gtk.Application):
    def __init__(self):
        flags = getattr(Gio.ApplicationFlags, "DEFAULT_FLAGS", Gio.ApplicationFlags.FLAGS_NONE)
        super().__init__(application_id=APP_ID, flags=flags)

    def do_activate(self):
        window = self.get_active_window() or MainWindow(self)
        window.present()


def main():
    return App().run(None)
