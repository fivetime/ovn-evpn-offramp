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
"""Functional tests of the NB client against a private ovsdb-server.

The server listens on a unix socket in a temporary directory; nothing else
is contacted. The schema is taken from the file named by the environment
variable OVN_NB_SCHEMA or from the installed OVN.
"""

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from ovn_evpn_offramp import model
from ovn_evpn_offramp import nb
from ovn_evpn_offramp.tests.unit import test_config

SCHEMA = os.environ.get('OVN_NB_SCHEMA', '/usr/share/ovn/ovn-nb.ovsschema')
TOOLS = ('ovsdb-server', 'ovsdb-tool', 'ovsdb-client')
TIMEOUT = 15

SNAPSHOT = model.Snapshot(
    (model.Router(
        'neutron-r1',
        (model.RouterPort('lrp-ext', ('100.64.0.245/15', 'fd00::5/64')),
         model.RouterPort('lrp-int', ('192.168.0.1/24',))),
        (model.StaticRoute('0.0.0.0/0', '100.64.0.1', True),
         model.StaticRoute('10.9.0.0/24', '192.168.0.9', False))),),
    {'lrp-ext': 'neutron-ext', 'lrp-int': 'neutron-tenant'})


def setUpModule():
    if not os.path.exists(SCHEMA):
        raise unittest.SkipTest('no OVN NB schema, set OVN_NB_SCHEMA')
    for tool in TOOLS:
        if shutil.which(tool) is None:
            raise unittest.SkipTest('%s is not installed' % tool)


def wait_for(predicate, timeout=TIMEOUT):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def insert(table, uuid_name, **row):
    return {'op': 'insert', 'table': table, 'uuid-name': uuid_name,
            'row': row}


def refs(*names):
    return ['set', [['named-uuid', name] for name in names]]


def router_lsp(uuid_name, router_port):
    return insert('Logical_Switch_Port', uuid_name, name=uuid_name,
                  type='router',
                  options=['map', [['router-port', router_port]]])


class TestNbClient(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir='/var/tmp')
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.db = os.path.join(self.dir, 'nb.db')
        self.sock = os.path.join(self.dir, 'nb.sock')
        subprocess.run(['ovsdb-tool', 'create', self.db, SCHEMA], check=True,
                       timeout=TIMEOUT)
        self.server = None
        self.addCleanup(self.stop_server)
        self.start_server()
        self.populate()

        self.changes = 0
        conf = test_config.make_conf([])
        conf.set_override('ovn_nb_connection', 'unix:' + self.sock, 'ovn')
        self.client = nb.NbClient(conf, self.on_change)
        self.addCleanup(self.client.stop)

    def on_change(self):
        self.changes += 1

    def start_server(self):
        self.server = subprocess.Popen(
            ['ovsdb-server', self.db, '--remote=punix:' + self.sock,
             '--unixctl=' + os.path.join(self.dir, 'ctl'),
             '-vconsole:off'])
        self.assertTrue(wait_for(self.is_listening), 'server did not start')

    def is_listening(self):
        with socket.socket(socket.AF_UNIX) as sock:
            return sock.connect_ex(self.sock) == 0

    def stop_server(self):
        if self.server is None:
            return
        self.server.terminate()
        try:
            self.server.wait(TIMEOUT)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait()
        self.server = None

    def transact(self, *operations):
        out = subprocess.run(
            ['ovsdb-client', 'transact', 'unix:' + self.sock,
             json.dumps(['OVN_Northbound', *operations])],
            check=True, capture_output=True, text=True, timeout=TIMEOUT)
        for result in json.loads(out.stdout):
            self.assertNotIn('error', result or {})

    def populate(self):
        self.transact(
            insert('Logical_Router_Port', 'ext', name='lrp-ext',
                   mac='02:00:00:00:00:01',
                   networks=['set', ['100.64.0.245/15', 'fd00::5/64']]),
            insert('Logical_Router_Port', 'int', name='lrp-int',
                   mac='02:00:00:00:00:02', networks='192.168.0.1/24'),
            insert('Logical_Router_Static_Route', 'default',
                   ip_prefix='0.0.0.0/0', nexthop='100.64.0.1',
                   external_ids=['map', [['neutron:is_ext_gw', 'true']]]),
            insert('Logical_Router_Static_Route', 'tenant',
                   ip_prefix='10.9.0.0/24', nexthop='192.168.0.9'),
            insert('Logical_Router', 'r1', name='neutron-r1',
                   ports=refs('ext', 'int'),
                   static_routes=refs('default', 'tenant')),
            router_lsp('lsp_ext', 'lrp-ext'),
            router_lsp('lsp_int', 'lrp-int'),
            insert('Logical_Switch', 's_ext', name='neutron-ext',
                   ports=refs('lsp_ext')),
            insert('Logical_Switch', 's_int', name='neutron-tenant',
                   ports=refs('lsp_int')))

    def start_and_sync(self):
        self.client.start()
        self.assertTrue(wait_for(self.client.synced), 'not synced')
        self.assertTrue(wait_for(lambda: self.changes == 1))

    def test_initial_sync_and_snapshot(self):
        self.start_and_sync()
        self.assertEqual(SNAPSHOT, self.client.snapshot())
        self.client.stop()
        self.assertFalse(self.client.synced())
        with self.assertRaises(RuntimeError):
            self.client.snapshot()
        # One call for the whole initial contents, none for stopping.
        self.assertEqual(1, self.changes)

    def test_change_triggers_callback_and_new_snapshot(self):
        self.start_and_sync()

        def names():
            return [r.name for r in self.client.snapshot().routers]

        def change(*operations):
            before = self.changes
            self.transact(*operations)
            self.assertTrue(wait_for(lambda: self.changes > before),
                            'no callback')

        change(insert('Logical_Router', 'r0', name='neutron-r0'))
        self.assertEqual(['neutron-r0', 'neutron-r1'], names())
        where = [['name', '==', 'neutron-r0']]
        change({'op': 'update', 'table': 'Logical_Router', 'where': where,
                'row': {'name': 'neutron-r2'}})
        self.assertEqual(['neutron-r1', 'neutron-r2'], names())
        where = [['name', '==', 'neutron-r2']]
        change({'op': 'delete', 'table': 'Logical_Router', 'where': where})
        self.assertEqual(SNAPSHOT, self.client.snapshot())

        # A row that is only referenced.
        change({'op': 'update', 'table': 'Logical_Router_Port',
                'where': [['name', '==', 'lrp-int']],
                'row': {'networks': '192.168.7.1/24'}})
        self.assertEqual(('192.168.7.1/24',),
                         self.client.snapshot().routers[0].ports[1].networks)

    def test_server_restart_goes_unsynced_then_resyncs(self):
        self.start_and_sync()
        first = self.client.sync_id()
        self.assertIsNotNone(first)
        self.assertEqual(first, self.client.sync_id())
        self.stop_server()
        self.assertTrue(wait_for(lambda: not self.client.synced(), 5),
                        'still synced')
        with self.assertRaises(RuntimeError):
            self.client.snapshot()
        self.assertTrue(wait_for(lambda: self.changes == 2),
                        'no callback for the loss')

        # A server that accepts the connection but has not sent anything:
        # the rows of the previous connection must not count.
        if os.path.exists(self.sock):
            os.unlink(self.sock)
        with socket.socket(socket.AF_UNIX) as silent:
            silent.bind(self.sock)
            silent.listen()
            silent.settimeout(TIMEOUT)
            peer, _ = silent.accept()
            with peer:
                peer.settimeout(TIMEOUT)
                self.assertIn(b'get_schema', peer.recv(4096))
                self.assertFalse(wait_for(self.client.synced, 1))
        os.unlink(self.sock)
        self.assertEqual(2, self.changes)
        self.assertIsNone(self.client.sync_id())

        self.start_server()
        self.assertTrue(wait_for(self.client.synced), 'not synced again')
        self.assertNotIn(self.client.sync_id(), (None, first))
        self.assertEqual(SNAPSHOT, self.client.snapshot())
        self.assertTrue(wait_for(lambda: self.changes == 3),
                        'no callback for the resync')

    def test_starts_over_when_out_of_sync_too_long(self):
        with mock.patch.object(nb, 'SYNC_TIMEOUT', 0.5), \
                mock.patch.object(nb, 'RETRY_INTERVAL', 1), \
                self.assertLogs(nb.LOG, 'WARNING'):
            self.start_and_sync()
            first = self.client._idl
            first_id = self.client.sync_id()
            self.stop_server()
            self.assertTrue(wait_for(lambda: self.client._idl is None),
                            'did not start over')
            self.assertFalse(self.client.synced())
            self.start_server()
            self.assertTrue(wait_for(self.client.synced), 'not synced again')
        self.assertIsNot(first, self.client._idl)
        self.assertNotIn(self.client.sync_id(), (None, first_id))
        self.assertEqual(SNAPSHOT, self.client.snapshot())
        # Synchronised, lost, synchronised.
        self.assertTrue(wait_for(lambda: self.changes == 3))

    def test_only_five_tables_monitored(self):
        self.start_and_sync()
        self.assertEqual(
            {name: set(columns) for name, columns in nb.COLUMNS.items()},
            {name: set(table.columns)
             for name, table in self.client._idl.tables.items()})
        self.transact(insert('NB_Global', 'g', name='x'))
        self.transact(insert('Load_Balancer', 'lb', name='lb'))
        self.assertFalse(wait_for(lambda: self.changes != 1, 1),
                         'callback for a table that is not used')
        # The same kind of change in one of the five is noticed.
        self.transact(insert('Logical_Switch', 's', name='new'))
        self.assertTrue(wait_for(lambda: self.changes == 2))

    def test_unread_column_change_triggers_no_callback(self):
        self.start_and_sync()

        def update(**row):
            self.transact({'op': 'update', 'table': 'Logical_Switch_Port',
                           'where': [['name', '==', 'lsp_ext']], 'row': row})
        update(up=True)
        update(addresses='router')
        self.assertFalse(wait_for(lambda: self.changes != 1, 1),
                         'callback for a column that is not used')
        update(options=['map', [['router-port', 'lrp-other']]])
        self.assertTrue(wait_for(lambda: self.changes == 2))
        self.assertIn('lrp-other', self.client.snapshot().port_switches)
