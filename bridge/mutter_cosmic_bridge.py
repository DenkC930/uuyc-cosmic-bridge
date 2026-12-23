#!/usr/bin/env python3
"""GNOME Mutter -> COSMIC D-Bus compatibility bridge for NetEase UU Remote (uuyc_server).

Exposes:
  - org.gnome.Mutter.DisplayConfig (/org/gnome/Mutter/DisplayConfig)
  - org.gnome.Mutter.RemoteDesktop (/org/gnome/Mutter/RemoteDesktop)
  - org.gnome.Mutter.ScreenCast    (/org/gnome/Mutter/ScreenCast)
  - $XDG_RUNTIME_DIR/wayland-uuyc  (SO_PEERCRED identity socket for uuyc_server)

Screen capture is delegated to org.freedesktop.impl.portal.desktop.cosmic (unattended
via COSMIC v1 restore_data). Input injection uses /dev/uinput directly.
"""
import array
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
import warnings
import xml.etree.ElementTree as ET

warnings.filterwarnings("ignore", category=DeprecationWarning)

import gi
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from uinput_device import UInputController

DISPLAY_CONFIG_XML = """
<node>
  <interface name="org.gnome.Mutter.DisplayConfig">
    <method name="GetCurrentState">
      <arg name="serial" type="u" direction="out"/>
      <arg name="monitors" type="a((ssss)a(siiddada{sv})a{sv})" direction="out"/>
      <arg name="logical_monitors" type="a(iiduba(ssss)a{sv})" direction="out"/>
      <arg name="properties" type="a{sv}" direction="out"/>
    </method>
    <method name="ApplyMonitorsConfig">
      <arg name="serial" type="u" direction="in"/>
      <arg name="method" type="u" direction="in"/>
      <arg name="logical_monitors" type="a(iiduba(ssa{sv}))" direction="in"/>
      <arg name="properties" type="a{sv}" direction="in"/>
    </method>
    <signal name="MonitorsChanged"/>
  </interface>
</node>
"""

REMOTE_DESKTOP_XML = """
<node>
  <interface name="org.gnome.Mutter.RemoteDesktop">
    <method name="CreateSession">
      <arg name="session_path" type="o" direction="out"/>
    </method>
    <property name="SupportedDeviceTypes" type="u" access="read"/>
    <property name="Version" type="i" access="read"/>
  </interface>
</node>
"""

REMOTE_DESKTOP_SESSION_XML = """
<node>
  <interface name="org.gnome.Mutter.RemoteDesktop.Session">
    <method name="Start"/>
    <method name="Stop"/>
    <method name="NotifyPointerMotionRelative">
      <arg name="dx" type="d" direction="in"/>
      <arg name="dy" type="d" direction="in"/>
    </method>
    <method name="NotifyPointerMotionAbsolute">
      <arg name="stream" type="s" direction="in"/>
      <arg name="x" type="d" direction="in"/>
      <arg name="y" type="d" direction="in"/>
    </method>
    <method name="NotifyPointerButton">
      <arg name="button" type="i" direction="in"/>
      <arg name="state" type="b" direction="in"/>
    </method>
    <method name="NotifyPointerAxis">
      <arg name="dx" type="d" direction="in"/>
      <arg name="dy" type="d" direction="in"/>
      <arg name="flags" type="u" direction="in"/>
    </method>
    <method name="NotifyKeyboardKeycode">
      <arg name="keycode" type="u" direction="in"/>
      <arg name="state" type="b" direction="in"/>
    </method>
    <method name="NotifyKeyboardKeysym">
      <arg name="keysym" type="u" direction="in"/>
      <arg name="state" type="b" direction="in"/>
    </method>
    <property name="SessionId" type="s" access="read"/>
    <property name="CapsLockState" type="b" access="read"/>
    <property name="NumLockState" type="b" access="read"/>
    <signal name="Closed"/>
  </interface>
</node>
"""

SCREENCAST_XML = """
<node>
  <interface name="org.gnome.Mutter.ScreenCast">
    <method name="CreateSession">
      <arg name="properties" type="a{sv}" direction="in"/>
      <arg name="session_path" type="o" direction="out"/>
    </method>
    <property name="Version" type="i" access="read"/>
  </interface>
</node>
"""

SCREENCAST_SESSION_XML = """
<node>
  <interface name="org.gnome.Mutter.ScreenCast.Session">
    <method name="Start"/>
    <method name="Stop"/>
    <method name="RecordMonitor">
      <arg name="connector" type="s" direction="in"/>
      <arg name="properties" type="a{sv}" direction="in"/>
      <arg name="stream_path" type="o" direction="out"/>
    </method>
    <signal name="Closed"/>
  </interface>
</node>
"""

SCREENCAST_STREAM_XML = """
<node>
  <interface name="org.gnome.Mutter.ScreenCast.Stream">
    <method name="Start"/>
    <method name="Stop"/>
    <property name="Parameters" type="a{sv}" access="read"/>
    <signal name="PipeWireStreamAdded">
      <arg name="node_id" type="u"/>
    </signal>
    <signal name="Closed"/>
  </interface>
</node>
"""

TRANSFORM_MAP = {
    "normal": 0,
    "rotate90": 1,
    "90": 1,
    "rotate180": 2,
    "180": 2,
    "rotate270": 3,
    "270": 3,
    "flipped": 4,
    "flipped90": 5,
    "flipped180": 6,
    "flipped270": 7,
}


def log(msg: str) -> None:
    print(f"[uuyc-cosmic-bridge] {msg}", flush=True)


def get_cosmic_monitors() -> list[dict]:
    """Parse `cosmic-randr list --kdl` into a list of monitor dicts."""
    out = subprocess.check_output(["cosmic-randr", "list", "--kdl"], text=True)
    monitors: list[dict] = []
    cur: dict | None = None
    in_modes = False

    for raw in out.splitlines():
        line = raw.strip()
        if not line:
            continue

        m_out = re.match(r'^output\s+"([^"]+)"\s+enabled=#(true|false)', line)
        if m_out:
            cur = {
                "name": m_out.group(1),
                "enabled": m_out.group(2) == "true",
                "make": "Generic",
                "model": "Monitor",
                "serial": "",
                "x": 0,
                "y": 0,
                "scale": 1.0,
                "transform": 0,
                "primary": False,
                "width": 1920,
                "height": 1080,
                "refreshRate": 60.0,
                "_has_current": False,
                "_has_preferred": False,
            }
            monitors.append(cur)
            in_modes = False
            continue

        if cur is None:
            continue

        if line == "modes {":
            in_modes = True
            continue
        if line == "}":
            if in_modes:
                in_modes = False
            else:
                cur = None
            continue

        if in_modes:
            m_mode = re.match(r"^mode\s+(\d+)\s+(\d+)\s+(\d+)(.*)$", line)
            if m_mode:
                w = int(m_mode.group(1))
                h = int(m_mode.group(2))
                hz = int(m_mode.group(3)) / 1000.0
                flags = m_mode.group(4)
                is_cur = "current=#true" in flags
                is_pref = "preferred=#true" in flags
                if is_cur:
                    cur["width"] = w
                    cur["height"] = h
                    cur["refreshRate"] = hz
                    cur["_has_current"] = True
                elif is_pref and not cur["_has_current"]:
                    cur["width"] = w
                    cur["height"] = h
                    cur["refreshRate"] = hz
                    cur["_has_preferred"] = True
                elif not cur["_has_current"] and not cur["_has_preferred"]:
                    cur["width"] = w
                    cur["height"] = h
                    cur["refreshRate"] = hz
            continue

        if line.startswith("description "):
            m_make = re.search(r'make="([^"]*)"', line)
            m_model = re.search(r'model="([^"]*)"', line)
            if m_make and m_make.group(1):
                cur["make"] = m_make.group(1)
            if m_model and m_model.group(1):
                cur["model"] = m_model.group(1)
        elif line.startswith("position "):
            m_pos = re.match(r"^position\s+(-?\d+)\s+(-?\d+)", line)
            if m_pos:
                cur["x"] = int(m_pos.group(1))
                cur["y"] = int(m_pos.group(2))
        elif line.startswith("scale "):
            m_sc = re.match(r"^scale\s+([0-9.]+)", line)
            if m_sc:
                cur["scale"] = float(m_sc.group(1))
        elif line.startswith("transform "):
            m_tr = re.search(r'transform\s+"([^"]+)"', line)
            if m_tr:
                cur["transform"] = TRANSFORM_MAP.get(m_tr.group(1).lower(), 0)
        elif line.startswith("xwayland_primary "):
            cur["primary"] = "#true" in line
        elif line.startswith("serial_number "):
            m_sn = re.search(r'serial_number\s+"([^"]*)"', line)
            if m_sn:
                cur["serial"] = m_sn.group(1)

    enabled = [m for m in monitors if m["enabled"]]
    result = enabled if enabled else monitors
    if result and not any(m["primary"] for m in result):
        result[0]["primary"] = True
    return result


class PortalScreenCastSession:
    """Manages an unattended ScreenCast session via org.freedesktop.impl.portal.desktop.cosmic.

    Passes COSMIC v1 restore_data `("COSMIC", 1, ([output], []))` directly so
    xdg-desktop-portal-cosmic starts the PipeWire stream immediately without
    popping up an interactive picker dialog.
    """

    IMPL_BUS = "org.freedesktop.impl.portal.desktop.cosmic"
    IMPL_PATH = "/org/freedesktop/portal/desktop"
    IMPL_IFACE = "org.freedesktop.impl.portal.ScreenCast"
    APP_ID = "uuyc-cosmic-bridge"

    def __init__(self, conn: Gio.DBusConnection, connector: str, on_node_ready, on_failed) -> None:
        self.conn = conn
        self.connector = connector
        self.on_node_ready = on_node_ready
        self.on_failed = on_failed
        self.portal_session_handle: str | None = None

    def _resolve_output(self) -> str:
        if self.connector:
            return self.connector
        try:
            monitors = get_cosmic_monitors()
            for m in monitors:
                if m.get("primary") and m.get("name"):
                    return str(m["name"])
            if monitors and monitors[0].get("name"):
                return str(monitors[0]["name"])
        except Exception:
            pass
        return "eDP-1"

    def start(self, cursor_mode: int = 2) -> None:
        output = self._resolve_output()
        uid = uuid.uuid4().hex[:10]
        sess_path = f"/org/freedesktop/portal/desktop/session/uuyc_{uid}"
        req_create = f"/org/freedesktop/portal/desktop/request/uuyc_c_{uid}"
        req_select = f"/org/freedesktop/portal/desktop/request/uuyc_s_{uid}"
        req_start = f"/org/freedesktop/portal/desktop/request/uuyc_st_{uid}"

        try:
            r1 = self.conn.call_sync(
                self.IMPL_BUS,
                self.IMPL_PATH,
                self.IMPL_IFACE,
                "CreateSession",
                GLib.Variant("(oosa{sv})", (req_create, sess_path, self.APP_ID, {})),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
            code1, _ = r1.unpack()
            if code1 != 0:
                self.on_failed(f"impl CreateSession code={code1}")
                return
            self.portal_session_handle = sess_path

            # COSMIC RestoreData::cosmic_v1 wraps (outputs: Vec<String>, toplevels: Vec<String>)
            v1_inner = GLib.Variant("(asas)", ([output], []))
            opts = {
                "types": GLib.Variant("u", 1),
                "cursor_mode": GLib.Variant("u", 1 if cursor_mode == 0 else 2),
                "persist_mode": GLib.Variant("u", 2),
                "restore_data": GLib.Variant("(suv)", ("COSMIC", 1, v1_inner)),
            }
            r2 = self.conn.call_sync(
                self.IMPL_BUS,
                self.IMPL_PATH,
                self.IMPL_IFACE,
                "SelectSources",
                GLib.Variant("(oosa{sv})", (req_select, sess_path, self.APP_ID, opts)),
                None,
                Gio.DBusCallFlags.NONE,
                5000,
                None,
            )
            code2, _ = r2.unpack()
            if code2 != 0:
                self.on_failed(f"impl SelectSources code={code2}")
                return

            r3 = self.conn.call_sync(
                self.IMPL_BUS,
                self.IMPL_PATH,
                self.IMPL_IFACE,
                "Start",
                GLib.Variant("(oossa{sv})", (req_start, sess_path, self.APP_ID, "", {})),
                None,
                Gio.DBusCallFlags.NONE,
                10000,
                None,
            )
            code3, res3 = r3.unpack()
            if code3 != 0:
                self.on_failed(f"impl Start code={code3}")
                return

            streams = res3.get("streams", [])
            if not streams:
                self.on_failed("no streams returned")
                return
            node_id, props = streams[0]
            self.on_node_ready(int(node_id), props)
        except Exception as e:
            log(f"Unattended impl portal ScreenCast error: {e}")
            self.on_failed(str(e))

    def close(self) -> None:
        if self.portal_session_handle:
            try:
                self.conn.call_sync(
                    self.IMPL_BUS,
                    self.portal_session_handle,
                    "org.freedesktop.impl.portal.Session",
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                )
            except Exception:
                pass
            self.portal_session_handle = None


class WaylandOutputWatcher:
    """Zero-dependency pure-Python Wayland wl_registry watcher for wl_output hotplug."""

    def __init__(self, on_hotplug) -> None:
        self.on_hotplug = on_hotplug
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        wl_disp = os.environ.get("WAYLAND_DISPLAY", "wayland-1")
        if not wl_disp or wl_disp == "wayland-uuyc":
            wl_disp = "wayland-1"
        self.sock_path = wl_disp if os.path.isabs(wl_disp) else os.path.join(runtime_dir, wl_disp)
        self.outputs: dict[int, int] = {}
        self._sock: socket.socket | None = None
        self._source_id = 0
        self._reconnect_id = 0
        self._buf = b""
        self._initial_sync_done = False
        self._closed = False
        self._connect()

    def _connect(self) -> None:
        if self._closed:
            return
        self._cleanup_socket()
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(self.sock_path)
            # wl_display(1).get_registry(op=1, new_id=2) + wl_display(1).sync(op=0, new_id=3)
            sock.sendall(
                struct.pack("<III", 1, (12 << 16) | 1, 2)
                + struct.pack("<III", 1, (12 << 16) | 0, 3)
            )
            sock.setblocking(False)
            self._sock = sock
            self._buf = b""
            self._initial_sync_done = False
            self.outputs.clear()
            self._source_id = GLib.unix_fd_add_full(
                GLib.PRIORITY_DEFAULT,
                sock.fileno(),
                GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
                self._on_fd,
            )
        except OSError as e:
            log(f"Wayland registry watcher connect failed ({self.sock_path}): {e}")
            self._cleanup_socket()
            self._schedule_reconnect()

    def _cleanup_socket(self) -> None:
        if self._source_id:
            try:
                GLib.source_remove(self._source_id)
            except Exception:
                pass
            self._source_id = 0
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _schedule_reconnect(self) -> None:
        if self._closed or self._reconnect_id:
            return
        self._reconnect_id = GLib.timeout_add_seconds(3, self._reconnect_tick)

    def _reconnect_tick(self) -> bool:
        self._reconnect_id = 0
        if not self._closed:
            self._connect()
        return False

    def _on_fd(self, _fd: int, cond: GLib.IOCondition) -> bool:
        if self._closed or self._sock is None:
            self._source_id = 0
            return False
        if cond & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
            log("Wayland registry watcher disconnected (HUP/ERR); scheduling reconnect")
            self._source_id = 0
            self._cleanup_socket()
            self._schedule_reconnect()
            return False
        try:
            while True:
                try:
                    data, ancdata, _flags, _addr = self._sock.recvmsg(4096, 64)
                except BlockingIOError:
                    break
                for cmsg_level, cmsg_type, cmsg_data in ancdata:
                    if cmsg_level == socket.SOL_SOCKET and cmsg_type == socket.SCM_RIGHTS:
                        fds = array.array("i")
                        fds.frombytes(cmsg_data[: len(cmsg_data) - (len(cmsg_data) % fds.itemsize)])
                        for rfd in fds:
                            try:
                                os.close(rfd)
                            except OSError:
                                pass
                if not data:
                    log("Wayland registry watcher reached EOF; scheduling reconnect")
                    self._source_id = 0
                    self._cleanup_socket()
                    self._schedule_reconnect()
                    return False
                self._buf += data
                self._parse_messages()
        except OSError as e:
            log(f"Wayland registry watcher read error: {e}; scheduling reconnect")
            self._source_id = 0
            self._cleanup_socket()
            self._schedule_reconnect()
            return False
        return True

    def _parse_messages(self) -> None:
        while len(self._buf) >= 8:
            oid, size_op = struct.unpack_from("<II", self._buf, 0)
            size = size_op >> 16
            op = size_op & 0xFFFF
            if size < 8:
                log(f"Wayland registry watcher invalid message size={size}; resetting")
                self._buf = b""
                return
            if len(self._buf) < size:
                break
            payload = self._buf[8:size]
            self._buf = self._buf[size:]
            if oid == 3 and op == 0:
                self._initial_sync_done = True
                log(f"Wayland registry watcher ready: outputs={sorted(self.outputs.keys())} ({self.sock_path})")
            elif oid == 2 and op == 0:  # wl_registry.global
                if len(payload) < 8:
                    continue
                name, slen = struct.unpack_from("<II", payload, 0)
                if 8 + slen > len(payload):
                    continue
                iface = payload[8 : 8 + max(0, slen - 1)].decode("utf-8", "replace")
                pad = (slen + 3) & ~3
                if 8 + pad + 4 > len(payload):
                    continue
                (ver,) = struct.unpack_from("<I", payload, 8 + pad)
                if iface == "wl_output":
                    self.outputs[name] = ver
                    if self._initial_sync_done:
                        self.on_hotplug(f"wl_output-added:{name}")
            elif oid == 2 and op == 1:  # wl_registry.global_remove
                if len(payload) < 4:
                    continue
                (name,) = struct.unpack_from("<I", payload, 0)
                if name in self.outputs:
                    self.outputs.pop(name, None)
                    if self._initial_sync_done:
                        self.on_hotplug(f"wl_output-removed:{name}")

    def close(self) -> None:
        self._closed = True
        if self._reconnect_id:
            try:
                GLib.source_remove(self._reconnect_id)
            except Exception:
                pass
            self._reconnect_id = 0
        self._cleanup_socket()


class MutterBridge:
    def __init__(self, conn: Gio.DBusConnection, uinput: UInputController) -> None:
        self.conn = conn
        self.uinput = uinput
        self.serial = 1
        self.counter = 0

        self.rd_sessions: dict[str, dict] = {}
        self.rd_by_id: dict[str, str] = {}
        self.sc_sessions: dict[str, dict] = {}
        self.sc_streams: dict[str, dict] = {}
        self._last_input_at = 0.0
        self._logged_abs = False
        self._last_topology: list[tuple] | None = None
        self._portal_watch_id = 0
        self._idle_reap_sec = float(os.environ.get("UUYC_BRIDGE_IDLE_REAP_SEC", "15"))
        self._last_health_check_at = 0.0
        self._last_portal_restart_at = 0.0
        self._pw_timeout_streak = 0
        self._wedged_running_counts: dict[int, int] = {}
        self._wedged_link_counts: dict[int, int] = {}
        self._pending_health_checks = 1
        self._shutting_down = False
        self._watchdog_id = 0
        self._wl_watcher: WaylandOutputWatcher | None = None

        self.dc_info = Gio.DBusNodeInfo.new_for_xml(DISPLAY_CONFIG_XML).interfaces[0]
        self.rd_info = Gio.DBusNodeInfo.new_for_xml(REMOTE_DESKTOP_XML).interfaces[0]
        self.rd_sess_info = Gio.DBusNodeInfo.new_for_xml(REMOTE_DESKTOP_SESSION_XML).interfaces[0]
        self.sc_info = Gio.DBusNodeInfo.new_for_xml(SCREENCAST_XML).interfaces[0]
        self.sc_sess_info = Gio.DBusNodeInfo.new_for_xml(SCREENCAST_SESSION_XML).interfaces[0]
        self.sc_stream_info = Gio.DBusNodeInfo.new_for_xml(SCREENCAST_STREAM_XML).interfaces[0]

        self._register_root_objects()
        self._watch_portal_owner()
        self._sweep_orphan_portal_sessions("bridge-startup")
        self._wl_watcher = WaylandOutputWatcher(self._on_wayland_output_hotplug)
        self._watchdog_id = GLib.timeout_add_seconds(3, self._watchdog_tick)

    def _register_root_objects(self) -> None:
        self.conn.register_object(
            "/org/gnome/Mutter/DisplayConfig",
            self.dc_info,
            self._handle_dc_method,
            None,
            None,
        )
        self.conn.register_object(
            "/org/gnome/Mutter/RemoteDesktop",
            self.rd_info,
            self._handle_rd_method,
            self._handle_rd_get_prop,
            None,
        )
        self.conn.register_object(
            "/org/gnome/Mutter/ScreenCast",
            self.sc_info,
            self._handle_sc_method,
            self._handle_sc_get_prop,
            None,
        )

    def _next_id(self) -> int:
        self.counter += 1
        return self.counter

    def _watch_portal_owner(self) -> None:
        def _on_owner_changed(_conn, _sender, _path, _iface, _signal, params) -> None:
            name, old_owner, new_owner = params.unpack()
            if name == PortalScreenCastSession.IMPL_BUS and old_owner and old_owner != new_owner:
                log(f"Portal owner changed ({old_owner} -> {new_owner or 'none'}); invalidating cached sessions")
                self.invalidate_all_sessions("portal-owner-changed")

        self._portal_watch_id = self.conn.signal_subscribe(
            "org.freedesktop.DBus",
            "org.freedesktop.DBus",
            "NameOwnerChanged",
            "/org/freedesktop/DBus",
            PortalScreenCastSession.IMPL_BUS,
            Gio.DBusSignalFlags.NONE,
            _on_owner_changed,
        )

    def _sweep_orphan_portal_sessions(self, reason: str) -> None:
        try:
            res = self.conn.call_sync(
                PortalScreenCastSession.IMPL_BUS,
                "/org/freedesktop/portal/desktop/session",
                "org.freedesktop.DBus.Introspectable",
                "Introspect",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            (xml_str,) = res.unpack()
            root = ET.fromstring(xml_str)
        except Exception:
            return

        tracked = {
            st["portal"].portal_session_handle
            for st in self.sc_streams.values()
            if st.get("portal") and st["portal"].portal_session_handle
        }
        for node in root.findall("node"):
            name = node.attrib.get("name", "")
            if not name.startswith("uuyc_"):
                continue
            p = f"/org/freedesktop/portal/desktop/session/{name}"
            if p in tracked:
                continue
            log(f"Closing orphaned portal session {p} ({reason})")
            try:
                self.conn.call_sync(
                    PortalScreenCastSession.IMPL_BUS,
                    p,
                    "org.freedesktop.impl.portal.Session",
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                )
            except Exception:
                pass

    def _emit_monitors_changed(self, reason: str) -> None:
        self.serial += 1
        self._last_topology = None
        try:
            self.conn.emit_signal(
                None,
                "/org/gnome/Mutter/DisplayConfig",
                "org.gnome.Mutter.DisplayConfig",
                "MonitorsChanged",
                None,
            )
            log(f"Emitted MonitorsChanged (serial={self.serial}, reason={reason})")
        except Exception as e:
            log(f"Failed to emit MonitorsChanged ({reason}): {e}")

    def _on_wayland_output_hotplug(self, detail: str) -> None:
        if self._shutting_down:
            return
        log(f"Wayland output hotplug ({detail}); invalidating sessions and notifying uuyc_server")
        self.invalidate_all_sessions(detail)
        self._emit_monitors_changed(detail)
        self._pending_health_checks = max(self._pending_health_checks, 2)
        GLib.timeout_add(
            700,
            lambda: ((not self._shutting_down) and self._emit_monitors_changed(f"{detail}-settled"), False)[1],
        )

    def _restart_wedged_portal(self, reason: str) -> bool:
        now = time.monotonic()
        if now - self._last_portal_restart_at < 30.0:
            return False
        self._last_portal_restart_at = now
        self._pw_timeout_streak = 0
        self._wedged_running_counts.clear()
        self._wedged_link_counts.clear()
        log(
            f"WARNING: Detected wedged xdg-desktop-portal-cosmic ({reason}); "
            "restarting org.freedesktop.impl.portal.desktop.cosmic.service"
        )
        self.invalidate_all_sessions(f"portal-wedged:{reason}")
        try:
            subprocess.run(
                ["systemctl", "--user", "restart", "org.freedesktop.impl.portal.desktop.cosmic.service"],
                timeout=10,
                check=False,
            )
        except Exception as e:
            log(f"Failed to restart org.freedesktop.impl.portal.desktop.cosmic.service: {e}")
        self._emit_monitors_changed("portal-restarted")
        return True

    @staticmethod
    def _query_pipewire_graph() -> tuple[dict[int, dict], dict[int, list[dict]]] | None:
        try:
            out = subprocess.check_output(
                ["pw-dump"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2.5,
            )
        except subprocess.TimeoutExpired:
            raise
        except Exception:
            return None
        try:
            objs = json.loads(out)
        except Exception:
            return None
        nodes: dict[int, dict] = {}
        links_by_out: dict[int, list[dict]] = {}
        for o in objs:
            otype = o.get("type", "")
            oid = o.get("id")
            if oid is None:
                continue
            info = o.get("info") or {}
            if otype == "PipeWire:Interface:Node":
                props = info.get("props") or {}
                nodes[int(oid)] = {
                    "state": info.get("state"),
                    "name": props.get("node.name"),
                }
            elif otype == "PipeWire:Interface:Link":
                out_nid = info.get("output-node-id")
                if out_nid is None:
                    continue
                links_by_out.setdefault(int(out_nid), []).append(
                    {
                        "id": int(oid),
                        "state": info.get("state"),
                        "in_node": info.get("input-node-id"),
                    }
                )
        return nodes, links_by_out

    def _check_pipewire_health(self, reason: str, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_health_check_at < 2.0:
            return
        self._last_health_check_at = now
        try:
            graph = self._query_pipewire_graph()
        except subprocess.TimeoutExpired:
            self._pw_timeout_streak += 1
            if self._pw_timeout_streak >= 2:
                self._restart_wedged_portal(f"pw-dump-timeout:{reason}")
            return
        self._pw_timeout_streak = 0
        if graph is None:
            return
        nodes, links_by_out = graph

        # Check 1: cosmic-screencast nodes stuck in 'running' with 0 links
        seen_wedged_nodes: set[int] = set()
        for nid, ninfo in nodes.items():
            if ninfo.get("name") == "cosmic-screencast":
                nlinks = links_by_out.get(nid, [])
                if ninfo.get("state") == "running" and len(nlinks) == 0:
                    seen_wedged_nodes.add(nid)
                    cnt = self._wedged_running_counts.get(nid, 0) + 1
                    self._wedged_running_counts[nid] = cnt
                    if cnt >= 2:
                        self._restart_wedged_portal(f"node-{nid}-running-with-0-links")
                        return
        for k in list(self._wedged_running_counts.keys()):
            if k not in seen_wedged_nodes:
                self._wedged_running_counts.pop(k, None)

        # Check 2: PipeWire links stuck in 'init' on cosmic-screencast
        seen_init_links: set[int] = set()
        for nid, ninfo in nodes.items():
            if ninfo.get("name") == "cosmic-screencast":
                for lk in links_by_out.get(nid, []):
                    if lk.get("state") == "init":
                        lid = int(lk["id"])
                        seen_init_links.add(lid)
                        cnt = self._wedged_link_counts.get(lid, 0) + 1
                        self._wedged_link_counts[lid] = cnt
                        if cnt >= 2:
                            self._restart_wedged_portal(f"link-{lid}-stuck-in-init-on-node-{nid}")
                            return
        for k in list(self._wedged_link_counts.keys()):
            if k not in seen_init_links:
                self._wedged_link_counts.pop(k, None)

        # Check 3: Tracked sc_streams liveness & idle consumer reaping
        for st_path, st in list(self.sc_streams.items()):
            nid = st.get("node_id")
            created_at = st.get("created_at", now)
            if nid is None:
                if st.get("started") and (now - created_at) >= 15.0:
                    log(f"Stream {st_path} failed to produce PipeWire node within 15s; invalidating")
                    self.invalidate_all_sessions("stream-start-timeout")
                    return
                continue
            if nid not in nodes:
                log(f"PipeWire node {nid} disappeared ({reason}); invalidating cached sessions")
                self.invalidate_all_sessions(f"node-{nid}-disappeared")
                return
            healthy_links = [lk for lk in links_by_out.get(nid, []) if lk.get("state") not in ("error",)]
            if healthy_links:
                st["ever_linked"] = True
                st["unlinked_since"] = None
            else:
                if st.get("unlinked_since") is None:
                    st["unlinked_since"] = now
                unlinked_for = now - st["unlinked_since"]
                input_idle = (now - self._last_input_at) if self._last_input_at > 0 else 999999.0
                age = now - created_at
                if self._idle_reap_sec > 0:
                    if (
                        st.get("ever_linked")
                        and unlinked_for >= self._idle_reap_sec
                        and input_idle >= self._idle_reap_sec
                    ) or (
                        not st.get("ever_linked")
                        and age >= max(30.0, self._idle_reap_sec * 2)
                        and input_idle >= self._idle_reap_sec
                    ):
                        log(
                            f"Stream {st_path} (node {nid}) idle without consumer for {unlinked_for:.1f}s; "
                            "closing session so monitor hotplug cannot wedge portal"
                        )
                        self.invalidate_all_sessions("idle-no-consumer")
                        self._sweep_orphan_portal_sessions("post-idle-reap")
                        return

    def _watchdog_tick(self) -> bool:
        if self._shutting_down:
            return False
        if (
            not self.sc_streams
            and self._pending_health_checks <= 0
            and not self._wedged_running_counts
            and not self._wedged_link_counts
        ):
            return True
        if self._pending_health_checks > 0:
            self._pending_health_checks -= 1
        self._check_pipewire_health("watchdog", force=True)
        return True

    def invalidate_all_sessions(self, reason: str) -> None:
        if not self.rd_sessions and not self.sc_sessions and not self.sc_streams:
            return
        log(f"Invalidating cached remote sessions ({reason})")
        for sc_path in list(self.sc_sessions.keys()):
            self._stop_sc_session(sc_path)
        for st_path in list(self.sc_streams.keys()):
            self._stop_stream(st_path)
        for rd_path in list(self.rd_sessions.keys()):
            self._close_rd_session(rd_path)

    def _prune_stale_streams(self, reason: str) -> None:
        self._check_pipewire_health(reason)

    def shutdown(self) -> None:
        self._shutting_down = True
        if self._watchdog_id:
            try:
                GLib.source_remove(self._watchdog_id)
            except Exception:
                pass
            self._watchdog_id = 0
        if self._portal_watch_id:
            try:
                self.conn.signal_unsubscribe(self._portal_watch_id)
            except Exception:
                pass
            self._portal_watch_id = 0
        if self._wl_watcher is not None:
            self._wl_watcher.close()
            self._wl_watcher = None
        self.invalidate_all_sessions("bridge-shutdown")

    # --- DisplayConfig ---
    def _handle_dc_method(self, conn, sender, path, iface, method, params, invocation):
        if method == "GetCurrentState":
            try:
                self._prune_stale_streams("display-query")
                if self.sc_streams:
                    self.uinput.nudge_wake()
                monitors_list = get_cosmic_monitors()
                # When advertising scale=1.0 for fractional-scaled multi-monitor layouts,
                # lay monitors out in contiguous physical coordinates so regions never overlap.
                sorted_mons = sorted(monitors_list, key=lambda m: (int(m.get("x", 0)), int(m.get("y", 0))))
                next_x = 0
                physical_positions: dict[str, tuple[int, int]] = {}
                for idx, m in enumerate(sorted_mons):
                    name = m.get("name", f"MONITOR-{idx}")
                    w = int(m.get("width", 1920))
                    if len(sorted_mons) == 1:
                        physical_positions[name] = (int(m.get("x", 0)), int(m.get("y", 0)))
                    else:
                        physical_positions[name] = (next_x, 0)
                        next_x += w

                monitors_out = []
                logical_out = []
                topology: list[tuple] = []
                for idx, m in enumerate(monitors_list):
                    name = m.get("name", f"MONITOR-{idx}")
                    make = m.get("make", "Generic") or "Generic"
                    model = m.get("model", "Monitor") or "Monitor"
                    serial = m.get("serial", "") or ""
                    w = int(m.get("width", 1920))
                    h = int(m.get("height", 1080))
                    hz = float(m.get("refreshRate", 60.0))
                    # Advertise scale=1.0 to uuyc_server so DisplayConfig, Stream.Parameters,
                    # PipeWire buffer (physical size), and uinput abs coordinates all match 1:1
                    # without fractional-scale rounding mismatch (e.g. round(2560/1.5)*1.5 != 2560).
                    scale = 1.0
                    x, y = physical_positions.get(name, (int(m.get("x", 0)), int(m.get("y", 0))))
                    transform = int(m.get("transform", 0))
                    primary = bool(m.get("primary", idx == 0))
                    mode_id = f"{w}x{h}@{hz:.3f}"
                    topology.append((name, w, h, round(hz, 3), x, y, transform, primary))

                    mode_props = {
                        "is-current": GLib.Variant("b", True),
                        "is-preferred": GLib.Variant("b", True),
                    }
                    supported_scales = [1.0]
                    modes = [(mode_id, w, h, hz, scale, supported_scales, mode_props)]
                    mon_props = {
                        "display-name": GLib.Variant("s", f"{make} {model}".strip() or name),
                        "is-builtin": GLib.Variant("b", name.startswith("eDP")),
                    }
                    spec = (name, make, model, serial)
                    monitors_out.append((spec, modes, mon_props))
                    logical_out.append((x, y, scale, transform, primary, [spec], {}))

                if self._last_topology is not None and topology != self._last_topology:
                    self.serial += 1
                    try:
                        self.conn.emit_signal(
                            None,
                            "/org/gnome/Mutter/DisplayConfig",
                            "org.gnome.Mutter.DisplayConfig",
                            "MonitorsChanged",
                            None,
                        )
                    except Exception:
                        pass
                self._last_topology = topology

                global_props = {
                    "layout-mode": GLib.Variant("u", 1),
                    "supports-mirroring": GLib.Variant("b", False),
                }
                result = GLib.Variant(
                    "(ua((ssss)a(siiddada{sv})a{sv})a(iiduba(ssss)a{sv})a{sv})",
                    (self.serial, monitors_out, logical_out, global_props),
                )
                invocation.return_value(result)
            except Exception as e:
                log(f"DisplayConfig.GetCurrentState error: {e}")
                invocation.return_dbus_error("org.freedesktop.DBus.Error.Failed", str(e))
        elif method == "ApplyMonitorsConfig":
            invocation.return_value(None)
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    # --- RemoteDesktop ---
    def _handle_rd_get_prop(self, conn, sender, path, iface, prop):
        if prop == "SupportedDeviceTypes":
            return GLib.Variant("u", 3)
        if prop == "Version":
            return GLib.Variant("i", 1)
        return None

    def _handle_rd_method(self, conn, sender, path, iface, method, params, invocation):
        if method == "CreateSession":
            self._prune_stale_streams("rd-create-session")
            self._logged_abs = False
            nid = self._next_id()
            sess_path = f"/org/gnome/Mutter/RemoteDesktop/Session/u{nid}"
            sess_id = f"uuyc-rd-{nid}"
            reg_id = self.conn.register_object(
                sess_path,
                self.rd_sess_info,
                self._handle_rd_sess_method,
                self._handle_rd_sess_get_prop,
                None,
            )
            self.rd_sessions[sess_path] = {
                "id": sess_id,
                "reg_id": reg_id,
                "started": False,
                "sc_paths": [],
            }
            self.rd_by_id[sess_id] = sess_path
            log(f"RemoteDesktop session created: {sess_path}")
            invocation.return_value(GLib.Variant("(o)", (sess_path,)))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _handle_rd_sess_get_prop(self, conn, sender, path, iface, prop):
        sess = self.rd_sessions.get(path)
        if not sess:
            return None
        if prop == "SessionId":
            return GLib.Variant("s", sess["id"])
        if prop == "CapsLockState":
            return GLib.Variant("b", self.uinput.get_caps_lock())
        if prop == "NumLockState":
            return GLib.Variant("b", self.uinput.get_num_lock())
        return None

    def _find_stream(self, stream_ref: str) -> dict | None:
        st = self.sc_streams.get(stream_ref)
        if st:
            return st
        for candidate in self.sc_streams.values():
            if candidate.get("connector") == stream_ref:
                return candidate
        return None

    def _handle_rd_sess_method(self, conn, sender, path, iface, method, params, invocation):
        sess = self.rd_sessions.get(path)
        if not sess:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownObject", path)
            return

        if method == "Start":
            sess["started"] = True
            for sc_path in list(sess["sc_paths"]):
                self._start_sc_session(sc_path)
            invocation.return_value(None)
        elif method == "Stop":
            log(f"RemoteDesktop.Session.Stop: {path}")
            for sc_path in list(sess["sc_paths"]):
                self._stop_sc_session(sc_path)
            self._close_rd_session(path)
            invocation.return_value(None)
        elif method == "NotifyPointerMotionAbsolute":
            self._last_input_at = time.monotonic()
            stream_ref, x, y = params.unpack()
            w, h = 1920, 1080
            st = self._find_stream(stream_ref)
            if st:
                w, h = st["width"], st["height"]
            else:
                try:
                    ms = get_cosmic_monitors()
                    if ms:
                        w, h = int(ms[0]["width"]), int(ms[0]["height"])
                except Exception:
                    pass
            if not self._logged_abs:
                log(f"First NotifyPointerMotionAbsolute: stream={stream_ref!r} x={x:.1f} y={y:.1f} bounds=({w}x{h})")
                self._logged_abs = True
            self.uinput.move_abs(x, y, w, h)
            invocation.return_value(None)
        elif method == "NotifyPointerMotionRelative":
            self._last_input_at = time.monotonic()
            dx, dy = params.unpack()
            self.uinput.move_rel(dx, dy)
            invocation.return_value(None)
        elif method == "NotifyPointerButton":
            self._last_input_at = time.monotonic()
            button, state = params.unpack()
            self.uinput.button(button, state)
            invocation.return_value(None)
        elif method == "NotifyPointerAxis":
            self._last_input_at = time.monotonic()
            dx, dy, _flags = params.unpack()
            self.uinput.axis(dx, dy)
            invocation.return_value(None)
        elif method == "NotifyKeyboardKeycode":
            self._last_input_at = time.monotonic()
            keycode, state = params.unpack()
            self.uinput.key(keycode, state)
            invocation.return_value(None)
        elif method == "NotifyKeyboardKeysym":
            invocation.return_value(None)
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _close_rd_session(self, path: str) -> None:
        sess = self.rd_sessions.pop(path, None)
        if not sess:
            return
        self.rd_by_id.pop(sess["id"], None)
        try:
            self.conn.emit_signal(None, path, "org.gnome.Mutter.RemoteDesktop.Session", "Closed", None)
        except Exception:
            pass
        self.conn.unregister_object(sess["reg_id"])

    # --- ScreenCast ---
    def _handle_sc_get_prop(self, conn, sender, path, iface, prop):
        if prop == "Version":
            return GLib.Variant("i", 4)
        return None

    def _handle_sc_method(self, conn, sender, path, iface, method, params, invocation):
        if method == "CreateSession":
            (props,) = params.unpack()
            nid = self._next_id()
            sess_path = f"/org/gnome/Mutter/ScreenCast/Session/u{nid}"
            reg_id = self.conn.register_object(
                sess_path,
                self.sc_sess_info,
                self._handle_sc_sess_method,
                None,
                None,
            )
            rd_id = props.get("remote-desktop-session-id")
            rd_path = self.rd_by_id.get(rd_id) if rd_id else None
            self.sc_sessions[sess_path] = {
                "reg_id": reg_id,
                "rd_path": rd_path,
                "streams": [],
                "started": False,
            }
            if rd_path and rd_path in self.rd_sessions:
                self.rd_sessions[rd_path]["sc_paths"].append(sess_path)
            invocation.return_value(GLib.Variant("(o)", (sess_path,)))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _handle_sc_sess_method(self, conn, sender, path, iface, method, params, invocation):
        sess = self.sc_sessions.get(path)
        if not sess:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownObject", path)
            return

        if method == "RecordMonitor":
            connector, props = params.unpack()
            log(f"ScreenCast.RecordMonitor: connector={connector!r} props={props}")
            nid = self._next_id()
            stream_path = f"/org/gnome/Mutter/ScreenCast/Stream/u{nid}"
            w, h, x, y = 1920, 1080, 0, 0
            resolved_connector = connector
            try:
                for m in get_cosmic_monitors():
                    if m.get("name") == connector or not connector:
                        resolved_connector = m.get("name", connector)
                        w = int(m.get("width", 1920))
                        h = int(m.get("height", 1080))
                        x = int(m.get("x", 0))
                        y = int(m.get("y", 0))
                        break
            except Exception:
                pass
            reg_id = self.conn.register_object(
                stream_path,
                self.sc_stream_info,
                self._handle_sc_stream_method,
                self._handle_sc_stream_get_prop,
                None,
            )
            self.sc_streams[stream_path] = {
                "reg_id": reg_id,
                "session_path": path,
                "connector": resolved_connector,
                "cursor_mode": int(props.get("cursor-mode", 1)),
                "width": w,
                "height": h,
                "x": x,
                "y": y,
                "portal": None,
                "started": False,
                "node_id": None,
                "created_at": time.monotonic(),
                "ever_linked": False,
                "unlinked_since": None,
            }
            sess["streams"].append(stream_path)
            invocation.return_value(GLib.Variant("(o)", (stream_path,)))
        elif method == "Start":
            self._start_sc_session(path)
            invocation.return_value(None)
        elif method == "Stop":
            self._stop_sc_session(path)
            invocation.return_value(None)
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _handle_sc_stream_get_prop(self, conn, sender, path, iface, prop):
        st = self.sc_streams.get(path)
        if prop == "Parameters" and st:
            return GLib.Variant(
                "a{sv}",
                {
                    "position": GLib.Variant("(ii)", (st["x"], st["y"])),
                    "size": GLib.Variant("(ii)", (st["width"], st["height"])),
                    "mapping-id": GLib.Variant("s", st["connector"] or "default"),
                },
            )
        return None

    def _handle_sc_stream_method(self, conn, sender, path, iface, method, params, invocation):
        st = self.sc_streams.get(path)
        if not st:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownObject", path)
            return
        if method == "Start":
            self._start_stream(path)
            invocation.return_value(None)
        elif method == "Stop":
            self._stop_stream(path)
            invocation.return_value(None)
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _start_sc_session(self, sess_path: str) -> None:
        sess = self.sc_sessions.get(sess_path)
        if not sess or sess["started"]:
            return
        sess["started"] = True
        for stream_path in list(sess["streams"]):
            self._start_stream(stream_path)

    def _start_stream(self, stream_path: str) -> None:
        st = self.sc_streams.get(stream_path)
        if not st or st["started"]:
            return
        st["started"] = True

        def on_ready(node_id: int, props: dict) -> None:
            if stream_path not in self.sc_streams:
                return
            st["node_id"] = node_id
            if "size" in props:
                st["width"], st["height"] = int(props["size"][0]), int(props["size"][1])
            log(f"PipeWire stream ready: node_id={node_id} ({st['width']}x{st['height']}, connector={st['connector']})")
            self.conn.emit_signal(
                None,
                stream_path,
                "org.gnome.Mutter.ScreenCast.Stream",
                "PipeWireStreamAdded",
                GLib.Variant("(u)", (node_id,)),
            )
            # Nudge cursor slightly so COSMIC emits frame #1 immediately on static desktops
            GLib.timeout_add(120, lambda: (self.uinput.nudge_wake(), False)[1])
            GLib.timeout_add(450, lambda: (self.uinput.nudge_wake(), False)[1])

        def on_failed(err: str) -> None:
            log(f"Portal ScreenCast failed: {err}")
            self._stop_stream(stream_path)

        self.uinput.nudge_wake()
        portal = PortalScreenCastSession(self.conn, st["connector"], on_ready, on_failed)
        st["portal"] = portal
        portal.start(cursor_mode=st["cursor_mode"])

    def _stop_stream(self, stream_path: str) -> None:
        st = self.sc_streams.pop(stream_path, None)
        if not st:
            return
        if st.get("portal"):
            st["portal"].close()
        try:
            self.conn.emit_signal(None, stream_path, "org.gnome.Mutter.ScreenCast.Stream", "Closed", None)
        except Exception:
            pass
        self.conn.unregister_object(st["reg_id"])

    def _stop_sc_session(self, sess_path: str) -> None:
        sess = self.sc_sessions.pop(sess_path, None)
        if not sess:
            return
        for stream_path in list(sess["streams"]):
            self._stop_stream(stream_path)
        try:
            self.conn.emit_signal(None, sess_path, "org.gnome.Mutter.ScreenCast.Session", "Closed", None)
        except Exception:
            pass
        self.conn.unregister_object(sess["reg_id"])


def start_wayland_identity_socket() -> tuple[socket.socket, str]:
    """Listen on $XDG_RUNTIME_DIR/wayland-uuyc so SO_PEERCRED matches this bridge PID."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    sock_path = os.path.join(runtime_dir, "wayland-uuyc")
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    os.chmod(sock_path, 0o700)
    srv.listen(16)
    log(f"Listening on {sock_path} (pid={os.getpid()})")

    def _accept_loop():
        while True:
            try:
                cli, _ = srv.accept()
                cli.close()
            except OSError:
                break

    threading.Thread(target=_accept_loop, daemon=True).start()
    return srv, sock_path


def main() -> None:
    loop = GLib.MainLoop()
    wl_srv, wl_path = start_wayland_identity_socket()
    uinput = UInputController(logger=log)
    conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    bridge = MutterBridge(conn, uinput)

    owned = []
    for name in (
        "org.gnome.Mutter.DisplayConfig",
        "org.gnome.Mutter.RemoteDesktop",
        "org.gnome.Mutter.ScreenCast",
    ):
        oid = Gio.bus_own_name_on_connection(
            conn,
            name,
            Gio.BusNameOwnerFlags.REPLACE | Gio.BusNameOwnerFlags.ALLOW_REPLACEMENT,
            lambda _c, n: log(f"Acquired D-Bus name: {n}"),
            lambda _c, n: log(f"Lost D-Bus name: {n}"),
        )
        owned.append(oid)

    def _shutdown(_sig, _frame):
        log("Shutting down...")
        loop.quit()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    try:
        loop.run()
    finally:
        bridge.shutdown()
        for oid in owned:
            Gio.bus_unown_name(oid)
        try:
            wl_srv.close()
            os.unlink(wl_path)
        except OSError:
            pass
        uinput.close()


if __name__ == "__main__":
    main()
