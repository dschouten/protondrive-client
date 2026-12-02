"""D-Bus interface of protondrive-syncd. See docs/ARCHITECTURE.md for the API summary."""

from __future__ import annotations

import logging
from typing import Any

from gi.repository import Gio, GLib

from .. import DBUS_IFACE, DBUS_PATH
from ..core.errors import DriveError
from ..core.jobs import Job
from ..core.models import Node
from .daemon import DriveService

log = logging.getLogger(__name__)

ERROR_PREFIX = DBUS_IFACE + ".Error."

INTROSPECTION = f"""
<node>
  <interface name="{DBUS_IFACE}">
    <method name="GetStatus">
      <arg name="status" type="a{{sv}}" direction="out"/>
    </method>
    <method name="List">
      <arg name="location" type="s" direction="in"/>
      <arg name="nodes" type="aa{{sv}}" direction="out"/>
      <arg name="listed_at" type="d" direction="out"/>
      <arg name="refreshing" type="b" direction="out"/>
    </method>
    <method name="Refresh">
      <arg name="location" type="s" direction="in"/>
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="Mkdir">
      <arg name="parent" type="s" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="Rename">
      <arg name="location" type="s" direction="in"/>
      <arg name="new_name" type="s" direction="in"/>
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="Move">
      <arg name="locations" type="as" direction="in"/>
      <arg name="target" type="s" direction="in"/>
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="Trash">
      <arg name="locations" type="as" direction="in"/>
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="Restore">
      <arg name="locations" type="as" direction="in"/>
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="Delete">
      <arg name="locations" type="as" direction="in"/>
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="EmptyTrash">
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="Upload">
      <arg name="local_paths" type="as" direction="in"/>
      <arg name="parent" type="s" direction="in"/>
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="Download">
      <arg name="locations" type="as" direction="in"/>
      <arg name="local_folder" type="s" direction="in"/>
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="SignIn">
      <arg name="job" type="s" direction="out"/>
    </method>
    <method name="CancelJob">
      <arg name="job" type="s" direction="in"/>
      <arg name="cancelled" type="b" direction="out"/>
    </method>
    <method name="GetJobs">
      <arg name="jobs" type="aa{{sv}}" direction="out"/>
    </method>
    <signal name="StatusChanged">
      <arg name="status" type="a{{sv}}"/>
    </signal>
    <signal name="NodesChanged">
      <arg name="location" type="s"/>
    </signal>
    <signal name="ListFailed">
      <arg name="location" type="s"/>
      <arg name="error_kind" type="s"/>
      <arg name="message" type="s"/>
    </signal>
    <signal name="JobAdded">
      <arg name="job" type="a{{sv}}"/>
    </signal>
    <signal name="JobProgress">
      <arg name="job" type="s"/>
      <arg name="fraction" type="d"/>
      <arg name="detail" type="s"/>
    </signal>
    <signal name="JobFinished">
      <arg name="job" type="a{{sv}}"/>
    </signal>
  </interface>
</node>
"""


def to_variant_dict(d: dict[str, Any]) -> dict[str, GLib.Variant]:
    out = {}
    for k, v in d.items():
        if isinstance(v, bool):
            out[k] = GLib.Variant("b", v)
        elif isinstance(v, int):
            out[k] = GLib.Variant("x", v)
        elif isinstance(v, float):
            out[k] = GLib.Variant("d", v)
        elif v is None:
            continue
        else:
            out[k] = GLib.Variant("s", str(v))
    return out


def node_to_variant(n: Node) -> dict[str, GLib.Variant]:
    return {
        "uid": GLib.Variant("s", n.uid),
        "name": GLib.Variant("s", n.display_name),
        "name_ok": GLib.Variant("b", n.name is not None),
        "type": GLib.Variant("s", n.type),
        "size": GLib.Variant("x", n.size if n.size is not None else -1),
        "mtime": GLib.Variant("d", n.mtime or 0.0),
        "media_type": GLib.Variant("s", n.media_type or ""),
        "location": GLib.Variant("s", n.location),
        "trash_time": GLib.Variant("d", n.trash_time or 0.0),
        "is_shared": GLib.Variant("b", n.is_shared),
        "revision_uid": GLib.Variant("s", n.revision_uid or ""),
    }


class DBusApi:
    def __init__(self, service: DriveService, connection: Gio.DBusConnection):
        self.service = service
        self.conn = connection
        node_info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION)
        self.reg_id = connection.register_object(
            DBUS_PATH, node_info.interfaces[0], self._on_call, None, None
        )
        service.on_status.append(
            lambda st: self._emit("StatusChanged", "(a{sv})", to_variant_dict(st))
        )
        service.on_nodes_changed.append(lambda loc: self._emit("NodesChanged", "(s)", loc))
        service.on_list_failed.append(
            lambda loc, e: self._emit("ListFailed", "(sss)", loc, e.kind, e.message)
        )
        q = service.queue
        q.on_added.append(lambda j: self._job_signal("JobAdded", j))
        q.on_finished.append(lambda j: self._job_signal("JobFinished", j))
        q.on_progress.append(self._on_progress)

    def close(self) -> None:
        self.conn.unregister_object(self.reg_id)

    # ---------------------------------------------------------------- signals

    def _emit(self, name: str, sig: str, *args) -> None:
        try:
            self.conn.emit_signal(None, DBUS_PATH, DBUS_IFACE, name, GLib.Variant(sig, args))
        except GLib.Error as e:  # connection closing
            log.debug("signal %s not sent: %s", name, e.message)

    def _job_signal(self, name: str, job: Job) -> None:
        if job.kind == "list":
            return  # internal; NodesChanged covers it
        self._emit(name, "(a{sv})", to_variant_dict(self.service.job_info(job)))

    def _on_progress(self, job: Job) -> None:
        if job.kind == "list":
            return
        fraction = -1.0 if job.fraction is None else float(job.fraction)
        self._emit("JobProgress", "(sds)", job.id, fraction, job.detail or "")

    # ---------------------------------------------------------------- methods

    def _on_call(self, conn, sender, path, iface, method, params, invocation):
        s = self.service
        args = params.unpack()
        try:
            if method == "GetStatus":
                ret = GLib.Variant("(a{sv})", (to_variant_dict(s.status),))
            elif method == "List":
                nodes, listed_at, refreshing = s.list(args[0])
                ret = GLib.Variant(
                    "(aa{sv}db)",
                    ([node_to_variant(n) for n in nodes], float(listed_at), refreshing),
                )
            elif method == "GetJobs":
                ret = GLib.Variant("(aa{sv})", ([to_variant_dict(j) for j in s.jobs()],))
            elif method == "CancelJob":
                ret = GLib.Variant("(b)", (s.queue.cancel(args[0]),))
            else:
                job = self._start_job(method, args)
                ret = GLib.Variant("(s)", (job.id,))
        except DriveError as e:
            invocation.return_dbus_error(ERROR_PREFIX + e.kind.title().replace("-", ""), e.message)
            return
        except (ValueError, TypeError, KeyError) as e:
            invocation.return_dbus_error(ERROR_PREFIX + "InvalidArgs", str(e))
            return
        invocation.return_value(ret)

    def _start_job(self, method: str, args: tuple) -> Job:
        s = self.service
        if method == "Refresh":
            return s.refresh(args[0])
        if method == "Mkdir":
            return s.mkdir(*args)
        if method == "Rename":
            return s.rename(*args)
        if method == "Move":
            return s.move(list(args[0]), args[1])
        if method == "Trash":
            return s.trash(list(args[0]))
        if method == "Restore":
            return s.restore(list(args[0]))
        if method == "Delete":
            return s.delete(list(args[0]))
        if method == "EmptyTrash":
            return s.empty_trash()
        if method == "Upload":
            return s.upload(list(args[0]), args[1])
        if method == "Download":
            return s.download(list(args[0]), args[1])
        if method == "SignIn":
            return s.sign_in()
        raise ValueError(f"unknown method {method}")
