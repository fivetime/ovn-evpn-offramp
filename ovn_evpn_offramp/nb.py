# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Read-only client of the OVN Northbound database.

A thread keeps a copy of the tables in TABLES up to date with the IDL of the
OVS library and tells the agent when something changed. The copy only counts
while the client is connected and has the full contents that go with that very
connection: rows left over from an earlier connection are never handed out.
"""

import dataclasses
import logging
import threading
import time

from ovs.db import error
from ovs import jsonrpc
from ovs import poller
from ovs import stream
from ovsdbapp.backend.ovs_idl import connection
from ovsdbapp.backend.ovs_idl import idlutils
from ovsdbapp.backend.ovs_idl import vlog

from ovn_evpn_offramp import model

LOG = logging.getLogger(__name__)

SCHEMA = 'OVN_Northbound'
TABLES = ('Logical_Router', 'Logical_Router_Port',
          'Logical_Router_Static_Route', 'Logical_Switch',
          'Logical_Switch_Port')
# The columns that build_snapshot() reads. The others are not monitored: a
# change of the state of some virtual machine must not wake up the agent.
COLUMNS = {
    'Logical_Router': ('name', 'ports', 'static_routes'),
    'Logical_Router_Port': ('name', 'networks'),
    'Logical_Router_Static_Route': ('ip_prefix', 'nexthop', 'external_ids'),
    'Logical_Switch': ('name', 'ports'),
    'Logical_Switch_Port': ('type', 'options'),
}

# Longest time (seconds) between two attempts to connect.
RETRY_INTERVAL = 5
# Start over, with a freshly read schema, after this many seconds out of sync.
SYNC_TIMEOUT = 60
# How often (milliseconds) the thread checks whether it has to stop.
STOP_CHECK_INTERVAL = 500
# How long (seconds) stop() waits for the thread.
STOP_TIMEOUT = 5


def _sorted(items):
    return tuple(sorted(items, key=dataclasses.astuple))


def _build_router(row):
    return model.Router(
        name=row.name,
        ports=_sorted(model.RouterPort(port.name,
                                       tuple(sorted(port.networks)))
                      for port in row.ports),
        static_routes=_sorted(
            model.StaticRoute(
                route.ip_prefix, route.nexthop,
                route.external_ids.get('neutron:is_ext_gw') == 'true')
            for route in row.static_routes))


def build_snapshot(routers, switches):
    """Copy Logical_Router and Logical_Switch rows into a Snapshot.

    The result does not depend on the order of the rows. A router port that
    several switches refer to belongs to the first of them by name.
    """
    port_switches = {}
    for switch in sorted(switches, key=lambda row: row.name):
        for port in switch.ports:
            router_port = port.options.get('router-port')
            if port.type == 'router' and router_port:
                port_switches.setdefault(router_port, switch.name)
    return model.Snapshot(_sorted(_build_router(row) for row in routers),
                          port_switches)


class _NbIdl(connection.OvsdbIdl):
    """The replica of the tables."""

    # Set when a row was added, changed or removed.
    changed = False

    def notify(self, event, row, updates=None):
        self.changed = True

    def in_sync(self):
        """Whether the rows are the contents seen by the current connection.

        IDL_S_MONITORING is entered when the reply with the contents has been
        applied, but is only left when the *next* connection is set up. So
        the session must be connected too, and be the one (they are numbered)
        that the state is about.
        """
        return (self.state == self.IDL_S_MONITORING and
                self._session.is_connected() and
                self._session.get_seqno() == self._last_seqno)

    def _Idl__do_parse_update(self, *args, **kwargs):
        # Overrides a private method of the library, whose caller logs an
        # error.Error and carries on as if the update had been applied.
        try:
            super()._Idl__do_parse_update(*args, **kwargs)
        except error.Error as e:
            raise RuntimeError('cannot apply an update from the OVN NB '
                               'database: %s' % e) from e


def parse_remotes(value):
    """Split the value of ovn_nb_connection into its remotes.

    :raises ValueError: there is none.
    """
    remotes = [remote.strip() for remote in (value or '').split(',')]
    remotes = [remote for remote in remotes if remote]
    if not remotes:
        raise ValueError('[ovn] ovn_nb_connection is not set')
    return remotes


def uses_tls(remotes):
    return any(remote.startswith('ssl:') for remote in remotes)


def make_idl(remotes, schema):
    helper = idlutils.create_schema_helper(schema)
    for table in TABLES:
        helper.register_columns(table, list(COLUMNS[table]))
    idl = _NbIdl(','.join(remotes), helper, leader_only=False)
    _limit_backoff(idl._session)
    return idl


def _limit_backoff(session):
    session.reconnect.set_backoff(1000, RETRY_INTERVAL * 1000)


class NbClient:
    """Follows the OVN NB database in a thread of its own.

    ``on_change`` is called from that thread, without any lock held, after
    rows were added, changed or removed, when the contents have become
    complete and when the connection is lost. Changes that arrive together
    cause one call. It must return quickly.

    A client can be started once.
    """

    def __init__(self, conf, on_change):
        ovn = conf.ovn
        self._remotes = parse_remotes(ovn.ovn_nb_connection)
        if uses_tls(self._remotes):
            self._set_tls_files(ovn)
        self._on_change = on_change
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._run, name='nb-client',
                                        daemon=True)
        # Guards _idl and all the rows in it, and _idl_count.
        self._lock = threading.Lock()
        self._idl = None
        self._idl_count = 0

    @staticmethod
    def _set_tls_files(ovn):
        # The library keeps these for the whole process.
        if ovn.ovn_nb_private_key:
            stream.Stream.ssl_set_private_key_file(ovn.ovn_nb_private_key)
        if ovn.ovn_nb_certificate:
            stream.Stream.ssl_set_certificate_file(ovn.ovn_nb_certificate)
        if ovn.ovn_nb_ca_cert:
            stream.Stream.ssl_set_ca_cert_file(ovn.ovn_nb_ca_cert)

    def start(self):
        """Connect in the background, retrying until stop() is called."""
        # The library does not log at all by default.
        vlog.use_python_logger(max_level=vlog.INFO)
        self._thread.start()

    def stop(self):
        self._stopping.set()
        if self._thread.is_alive():
            self._thread.join(STOP_TIMEOUT)
            if self._thread.is_alive():
                LOG.warning('the OVN NB client thread did not stop')

    def synced(self):
        """Whether snapshot() can be called."""
        with self._lock:
            return self._in_sync()

    def sync_id(self):
        """Identify the connection that the current contents belong to.

        :returns: None when not synchronised, otherwise a value that is
                  different after every loss of the connection.
        """
        with self._lock:
            if not self._in_sync():
                return None
            return self._idl_count, self._idl._last_seqno

    def snapshot(self):
        """Return a consistent copy of the current contents.

        :raises RuntimeError: when not connected or not complete.
        """
        with self._lock:
            if not self._in_sync():
                raise RuntimeError('the OVN NB database is not synchronised')
            return build_snapshot(
                self._idl.tables['Logical_Router'].rows.values(),
                self._idl.tables['Logical_Switch'].rows.values())

    def _in_sync(self):
        return self._idl is not None and self._idl.in_sync()

    def _notify_change(self):
        try:
            self._on_change()
        except Exception:
            LOG.exception('the OVN NB change callback failed')

    def _run(self):
        while not self._stopping.is_set():
            try:
                schema = self._fetch_schema()
                if schema is not None:
                    self._follow(schema)
            except Exception:
                # Missing TLS files, for example. The rows were dropped, so
                # starting over is safe whatever it was.
                LOG.exception('OVN NB client failed, starting over')
            self._stopping.wait(RETRY_INTERVAL)

    def _wait(self, *waiters):
        """Block until there is something to do, or for a short while."""
        block = poller.Poller()
        for wait in waiters:
            wait(block)
        block.timer_wait(STOP_CHECK_INTERVAL)
        block.block()

    def _fetch_schema(self):
        """Read the schema from the first server that provides it.

        idlutils can do this too, but blocks without a time limit.

        :returns: None if the client is being stopped.
        """
        session = jsonrpc.Session.open_multiple(list(self._remotes))
        _limit_backoff(session)
        request = seqno = None
        try:
            while not self._stopping.is_set():
                session.run()
                if session.is_connected():
                    if session.get_seqno() != seqno:
                        seqno = session.get_seqno()
                        request = jsonrpc.Message.create_request(
                            'get_schema', [SCHEMA])
                        session.send(request)
                    reply = session.recv()
                    if reply is not None and reply.id == request.id:
                        if reply.type == jsonrpc.Message.T_REPLY:
                            return reply.result
                        LOG.warning('%s: cannot read the schema: %s',
                                    session.get_name(), reply.error)
                        session.force_reconnect()
                self._wait(session.wait, session.recv_wait)
        finally:
            session.close()

    def _follow(self, schema):
        """Keep the rows up to date until stopped or out of sync too long."""
        idl = make_idl(self._remotes, schema)
        with self._lock:
            self._idl = idl
            self._idl_count += 1
        was_synced = False
        last_synced = time.monotonic()
        try:
            while not self._stopping.is_set():
                with self._lock:
                    idl.changed = False
                    try:
                        idl.run()
                    except Exception:
                        # Possibly half updated: out of reach before the lock
                        # is released.
                        self._idl = None
                        raise
                    synced = idl.in_sync()
                if synced != was_synced:
                    was_synced = synced
                    LOG.info('OVN NB database %s: %s', idl.session_name(),
                             'synchronised' if synced else 'connection lost')
                    self._notify_change()
                elif synced and idl.changed:
                    self._notify_change()
                if synced:
                    last_synced = time.monotonic()
                elif time.monotonic() - last_synced > SYNC_TIMEOUT:
                    LOG.warning('OVN NB database out of sync for %d seconds, '
                                'starting over', SYNC_TIMEOUT)
                    return
                self._wait(idl.wait)
        finally:
            with self._lock:
                self._idl = None
            idl.close()
            if was_synced and not self._stopping.is_set():
                self._notify_change()
