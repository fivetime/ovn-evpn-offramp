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

import dataclasses
import inspect
import logging
import os
import socket
import tempfile
import time
import types
import unittest
from unittest import mock

from ovn_evpn_offramp import model
from ovn_evpn_offramp import nb
from ovn_evpn_offramp.tests.unit import nb_fixture
from ovn_evpn_offramp.tests.unit import test_config

UNREACHABLE = 'tcp:127.0.0.1:1'
EXT_GW = {'neutron:is_ext_gw': 'true'}


def route(ip_prefix, nexthop, external_ids=None):
    return types.SimpleNamespace(ip_prefix=ip_prefix, nexthop=nexthop,
                                 external_ids=external_ids or {})


def port(name, *networks):
    return types.SimpleNamespace(name=name, networks=list(networks))


def router(name, ports=(), static_routes=()):
    return types.SimpleNamespace(name=name, ports=list(ports),
                                 static_routes=list(static_routes))


def router_lsp(router_port):
    return types.SimpleNamespace(name='lsp-of-' + router_port, type='router',
                                 options={'router-port': router_port})


def switch(name, *ports):
    return types.SimpleNamespace(name=name, ports=list(ports))


def make_client(on_change=lambda: None, connection=UNREACHABLE, **options):
    conf = test_config.make_conf([])
    for name, value in dict(options, ovn_nb_connection=connection).items():
        conf.set_override(name, value, 'ovn')
    return nb.NbClient(conf, on_change)


class TestBuildSnapshot(unittest.TestCase):

    def test_build_snapshot(self):
        r = router('neutron-r',
                   [port('lrp-int', '192.168.0.1/24'),
                    port('lrp-ext', '100.64.0.245/15')],
                   [route('10.9.0.0/24', '192.168.0.9'),
                    route('0.0.0.0/0', '100.64.0.1', EXT_GW)])
        ext_switch = switch('neutron-ext', router_lsp('lrp-ext'))
        tenant_switch = switch(
            'neutron-tenant', router_lsp('lrp-int'),
            types.SimpleNamespace(name='vm', type='', options={}))
        snap = nb.build_snapshot([r], [ext_switch, tenant_switch])
        self.assertEqual({'lrp-ext': 'neutron-ext',
                          'lrp-int': 'neutron-tenant'}, snap.port_switches)
        self.assertEqual(
            (model.StaticRoute('0.0.0.0/0', '100.64.0.1', True),
             model.StaticRoute('10.9.0.0/24', '192.168.0.9', False)),
            snap.routers[0].static_routes)
        self.assertEqual(
            (model.RouterPort('lrp-ext', ('100.64.0.245/15',)),
             model.RouterPort('lrp-int', ('192.168.0.1/24',))),
            snap.routers[0].ports)

    def test_build_snapshot_feeds_compute_desired(self):
        wanted = {'r1', 'r7'}
        fixture = nb_fixture.real_shape()
        routers = []
        switches = {}
        for r in fixture.routers:
            if r.name not in wanted:
                continue
            routers.append(router(
                r.name, [port(p.name, *p.networks) for p in r.ports],
                [route(s.ip_prefix, s.nexthop, EXT_GW)
                 for s in r.static_routes]))
            for p in r.ports:
                name = fixture.port_switches[p.name]
                switches.setdefault(name, switch(name)).ports.append(
                    router_lsp(p.name))
        desired = model.compute_desired(
            nb.build_snapshot(routers, switches.values()),
            nb_fixture.settings())
        device = nb_fixture.DEVICE
        self.assertEqual(
            {model.Address(device, '100.64.0.1/15'),
             model.Address(device, '203.0.113.1/24'),
             model.Address(device, nb_fixture.V6GW + '/96')},
            desired.addresses)
        self.assertEqual(
            {model.Route('2001:db8:ef28:2a00:2:2:1:0/112',
                         '2001:db8:ef28:2a00:2:1:0:1095', device)},
            desired.routes)
        self.assertEqual((), desired.problems)

    def test_switch_port_without_router_port_option_ignored(self):
        lsp = types.SimpleNamespace(name='lsp', type='router', options={})
        not_router = types.SimpleNamespace(
            name='lsp2', type='', options={'router-port': 'lrp-x'})
        snap = nb.build_snapshot([], [switch('s', lsp, not_router)])
        self.assertEqual({}, snap.port_switches)

    def test_is_ext_gw_only_literal_true(self):
        for ids in ({'neutron:is_ext_gw': 'True'}, {'neutron:is_ext_gw': ''},
                    {}):
            snap = nb.build_snapshot(
                [router('r', static_routes=[route('::/0', 'fd00::1', ids)])],
                [])
            self.assertIs(False, snap.routers[0].static_routes[0].is_ext_gw)

    def test_router_port_on_two_switches_keeps_first_by_name(self):
        switches = [switch('b', router_lsp('lrp')),
                    switch('a', router_lsp('lrp'))]
        for order in (switches, switches[::-1]):
            self.assertEqual({'lrp': 'a'},
                             nb.build_snapshot([], order).port_switches)

    def test_row_order_does_not_matter(self):
        ports = [port('p2', '10.0.0.1/24', 'fd00::1/64'), port('p1')]
        routes = [route('::/0', 'fd00::2'), route('::/0', 'fd00::1'),
                  route('0.0.0.0/0', '10.0.0.2')]
        routers = [router('r2', ports, routes), router('r1')]
        snap = nb.build_snapshot(routers, [])
        ports[0].networks.reverse()
        self.assertEqual(snap, nb.build_snapshot(
            [router('r1'), router('r2', ports[::-1], routes[::-1])], []))
        self.assertEqual(['r1', 'r2'], [r.name for r in snap.routers])
        self.assertEqual(['p1', 'p2'], [p.name for p in snap.routers[1].ports])
        self.assertEqual(
            [('0.0.0.0/0', '10.0.0.2'), ('::/0', 'fd00::1'),
             ('::/0', 'fd00::2')],
            [dataclasses.astuple(s)[:2]
             for s in snap.routers[1].static_routes])


class TestNbClient(unittest.TestCase):

    def setUp(self):
        # Failed connection attempts are logged; keep the output readable.
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def assert_stops_quickly(self, client):
        thread = client._thread
        start = time.monotonic()
        client.stop()
        self.assertLess(time.monotonic() - start, 2)
        self.assertFalse(thread.is_alive())
        self.assertFalse(client.synced())

    def test_tables_are_exactly_the_five(self):
        self.assertEqual(
            ('Logical_Router', 'Logical_Router_Port',
             'Logical_Router_Static_Route', 'Logical_Switch',
             'Logical_Switch_Port'), nb.TABLES)

    def test_missing_connection_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'ovn_nb_connection'):
            nb.NbClient(test_config.make_conf([]), lambda: None)

    def test_empty_remotes_are_dropped(self):
        client = make_client(connection='tcp:192.0.2.1:6641, ,unix:/x,')
        self.assertEqual(['tcp:192.0.2.1:6641', 'unix:/x'], client._remotes)
        for value in (None, '', ' , ,'):
            with self.subTest(value=value), \
                    self.assertRaisesRegex(ValueError, 'ovn_nb_connection'):
                nb.parse_remotes(value)

    def test_snapshot_before_sync_raises(self):
        client = make_client()
        self.assertFalse(client.synced())
        self.assertIsNone(client.sync_id())
        with self.assertRaises(RuntimeError):
            client.snapshot()
        client.stop()

    def test_start_returns_immediately_when_nb_unreachable(self):
        client = make_client()
        start = time.monotonic()
        client.start()
        self.assertLess(time.monotonic() - start, 1)
        self.assertFalse(client.synced())
        self.assert_stops_quickly(client)

    def test_stop_while_server_does_not_answer(self):
        with tempfile.TemporaryDirectory(dir='/var/tmp') as tmp, \
                socket.socket(socket.AF_UNIX) as server:
            path = os.path.join(tmp, 'nb.sock')
            server.bind(path)
            server.listen()
            server.settimeout(10)
            client = make_client(connection='unix:' + path)
            client.start()
            peer, _ = server.accept()
            with peer:
                peer.settimeout(10)
                self.assertIn(b'get_schema', peer.recv(4096))
                self.assertFalse(client.synced())
                self.assert_stops_quickly(client)

    def test_unexpected_error_is_retried(self):
        client = make_client()
        with mock.patch.object(nb, 'RETRY_INTERVAL', 0.01), \
                mock.patch.object(client, '_fetch_schema',
                                  side_effect=OSError('no such file')) as f:
            client.start()
            deadline = time.monotonic() + 10
            while f.call_count < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assert_stops_quickly(client)
        self.assertGreaterEqual(f.call_count, 3)

    def test_failing_callback_does_not_escape(self):
        on_change = mock.Mock(side_effect=Exception('boom'))
        make_client(on_change)._notify_change()
        on_change.assert_called_once_with()

    def test_tls_files_only_set_for_ssl_remotes(self):
        files = {'ovn_nb_private_key': '/k', 'ovn_nb_certificate': '/c',
                 'ovn_nb_ca_cert': '/ca'}
        with mock.patch.object(nb.stream, 'Stream') as stream:
            make_client(connection='tcp:192.0.2.1:6641,unix:/x', **files)
            self.assertEqual([], stream.mock_calls)
            client = make_client(
                connection='tcp:192.0.2.1:6641, ssl:192.0.2.2:6641', **files)
        stream.ssl_set_private_key_file.assert_called_once_with('/k')
        stream.ssl_set_certificate_file.assert_called_once_with('/c')
        stream.ssl_set_ca_cert_file.assert_called_once_with('/ca')
        self.assertEqual(['tcp:192.0.2.1:6641', 'ssl:192.0.2.2:6641'],
                         client._remotes)

    def test_source_contains_no_nb_writes(self):
        src = inspect.getsource(nb)
        for word in ('db_set', 'db_create', 'db_destroy', 'db_add',
                     'db_remove', '.transaction(', 'txn.insert',
                     '.delete()'):
            self.assertNotIn(word, src)


class TestIdl(unittest.TestCase):

    def setUp(self):
        column = {'type': 'string'}
        schema = {'name': 'OVN_Northbound', 'version': '1.0.0',
                  'tables': {
                      name: {'columns': dict.fromkeys(
                          ('name', 'unread', *nb.COLUMNS[name]), column)}
                      for name in nb.TABLES}}
        self.idl = nb.make_idl([UNREACHABLE], schema)
        self.addCleanup(self.idl.close)

    def test_any_cluster_member_will_do(self):
        self.assertFalse(self.idl.leader_only)
        self.assertEqual(set(nb.TABLES), set(self.idl.tables))

    def test_only_columns_of_the_snapshot_are_monitored(self):
        self.assertEqual(set(nb.TABLES), set(nb.COLUMNS))
        self.assertEqual(
            {name: set(columns) for name, columns in nb.COLUMNS.items()},
            {name: set(table.columns)
             for name, table in self.idl.tables.items()})

    def test_in_sync_needs_contents_of_the_current_connection(self):
        idl = self.idl
        idl._session = mock.Mock()
        idl._session.is_connected.return_value = True
        idl._session.get_seqno.return_value = idl._last_seqno = 7
        idl.state = idl.IDL_S_MONITORING
        self.assertTrue(idl.in_sync())
        for state in range(idl.IDL_S_MONITORING):
            idl.state = state
            self.assertFalse(idl.in_sync())
        idl.state = idl.IDL_S_MONITORING
        # A new connection whose contents were not requested yet.
        idl._session.get_seqno.return_value = 9
        self.assertFalse(idl.in_sync())
        idl._session.get_seqno.return_value = 7
        idl._session.is_connected.return_value = False
        self.assertFalse(idl.in_sync())

    def test_update_that_cannot_be_applied_is_not_swallowed(self):
        # The library only logs it and carries on with partial contents. This
        # goes through its private caller, to notice when that is renamed.
        with self.assertRaisesRegex(RuntimeError, 'No_Such_Table'):
            self.idl._Idl__parse_update({'No_Such_Table': {}}, 'update2')
