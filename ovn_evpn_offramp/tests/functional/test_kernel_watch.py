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
"""Functional tests of the notifications of the kernel backend.

They only run in a throwaway network namespace, see test_kernel.
"""

import errno
import os
import subprocess
import threading
import time
import unittest
from unittest import mock

import pyroute2

from ovn_evpn_offramp.backends import kernel
from ovn_evpn_offramp import model
from ovn_evpn_offramp.tests.functional import test_kernel

DEVICE = 'edge0'
OTHER = 'other0'
ROUTES = frozenset({'routes'})
BOTH = frozenset({'addresses', 'routes'})
V4 = model.Address(DEVICE, '192.0.2.1/24')
V6 = model.Address(DEVICE, '2001:db8:1::1/64')
ROUTE = model.Route('2001:db8:2::/64', '2001:db8:1::2', DEVICE)

setUpModule = test_kernel.setUpModule


def ip(*args):
    subprocess.check_call(('ip',) + args)


class Notifications:
    """Collects what a watcher sends."""

    def __init__(self):
        self._changed = threading.Condition()
        self._kinds = []

    def __call__(self, kinds):
        with self._changed:
            self._kinds.append(kinds)
            self._changed.notify_all()

    def wait(self, timeout):
        """Return the different kinds sent, as soon as there are any."""
        with self._changed:
            self._changed.wait_for(lambda: self._kinds, timeout)
            return set(self._kinds)

    def all(self):
        with self._changed:
            return list(self._kinds)

    def settle(self):
        """Forget everything once nothing has come for a while."""
        while True:
            with self._changed:
                self._kinds.clear()
                if not self._changed.wait(0.2):
                    return


class WatchTestCase(unittest.TestCase):

    def setUp(self):
        for device in (DEVICE, OTHER):
            self._create(device)
            self.addCleanup(subprocess.call, ('ip', 'link', 'del', device),
                            stderr=subprocess.DEVNULL)
        self.kernel = kernel.Kernel()
        self.kernel.add_address(V4)
        ip('addr', 'add', V6.cidr, 'dev', DEVICE, 'nodad')
        self.kernel.add_route(ROUTE)
        self.devices = {DEVICE}
        self.notify = self.sent = Notifications()

    def _create(self, device):
        # Without a link-local address, which would appear at any time.
        ip('link', 'add', device, 'type', 'dummy')
        ip('link', 'set', device, 'addrgenmode', 'none')
        ip('link', 'set', device, 'up')

    def _watch(self):
        self.addCleanup(self.kernel.close)
        self.kernel.watch(self.notify, lambda: self.devices)
        self.sent.settle()

    def _assert_sends(self, kinds, *command):
        """Check that an ip command causes these notifications only."""
        self.sent.settle()
        ip(*command)
        self.assertEqual({kinds}, self.sent.wait(2), command)

    def _assert_silent(self, *commands):
        self.sent.settle()
        for command in commands:
            ip(*command)
        self.assertEqual(set(), self.sent.wait(1))


class TestFilter(WatchTestCase):

    def setUp(self):
        super().setUp()
        self._watch()

    def test_address_deleted(self):
        self.sent.settle()
        ip('addr', 'del', V6.cidr, 'dev', DEVICE)
        # Its connected route goes as well, and may be reported first.
        self.assertTrue(self.sent.wait(2))
        time.sleep(0.2)
        self.assertIn(BOTH, self.sent.wait(0))
        self.sent.settle()
        ip('addr', 'del', V4.cidr, 'dev', DEVICE)
        self.assertTrue(self.sent.wait(2))
        time.sleep(0.2)
        self.assertEqual({BOTH, ROUTES}, self.sent.wait(0))

    def test_own_route_deleted(self):
        self._assert_sends(ROUTES, 'route', 'del', ROUTE.dst, 'proto', '201')

    def test_foreign_route_on_the_device(self):
        self._assert_sends(ROUTES, 'route', 'add', '198.51.100.0/24',
                           'via', '192.0.2.2')
        self._assert_sends(ROUTES, 'route', 'del', '198.51.100.0/24')

    def test_multipath_route_with_a_hop_on_the_device(self):
        ip('addr', 'add', '203.0.113.1/24', 'dev', OTHER)
        self._assert_sends(
            ROUTES, 'route', 'add', '198.51.100.0/24',
            'nexthop', 'via', '203.0.113.2', 'dev', OTHER,
            'nexthop', 'via', '192.0.2.2', 'dev', DEVICE)

    def test_device_state_changed(self):
        self._assert_sends(BOTH, 'link', 'set', DEVICE, 'mtu', '1400')

    def test_device_deleted_and_created_again(self):
        self.sent.settle()
        ip('link', 'del', DEVICE)
        self.assertTrue(self.sent.wait(2))
        time.sleep(0.2)
        self.assertIn(BOTH, self.sent.wait(0))
        self.sent.settle()
        self._create(DEVICE)
        self.assertEqual({BOTH}, self.sent.wait(2))
        # The new device has another index.
        self.sent.settle()
        ip('addr', 'add', V6.cidr, 'dev', DEVICE, 'nodad')
        # The route of the prefix may be reported before the address.
        self.assertTrue(self.sent.wait(2))
        time.sleep(0.2)
        self.assertIn(BOTH, self.sent.wait(0))

    def test_device_renamed(self):
        ip('link', 'set', DEVICE, 'down')
        self._assert_sends(BOTH, 'link', 'set', DEVICE, 'name', 'edge1')
        self.addCleanup(ip, 'link', 'del', 'edge1')
        self._assert_silent(('link', 'set', 'edge1', 'mtu', '1400'))
        self._assert_sends(BOTH, 'link', 'set', 'edge1', 'name', DEVICE)
        self._assert_sends(BOTH, 'link', 'set', DEVICE, 'mtu', '1450')
        ip('link', 'set', DEVICE, 'name', 'edge1')

    def test_other_device(self):
        self._assert_silent(
            ('addr', 'add', '203.0.113.1/24', 'dev', OTHER),
            ('addr', 'add', '2001:db8:3::1/64', 'dev', OTHER, 'nodad'),
            # As FRR installs them.
            ('route', 'add', '198.51.100.0/24', 'via', '203.0.113.2',
             'proto', 'bgp'),
            ('route', 'add', '2001:db8:4::/64', 'via', '2001:db8:3::2',
             'proto', 'bgp'),
            ('route', 'add', 'blackhole', '2001:db8:5::/64'),
            ('link', 'set', OTHER, 'mtu', '1400'))

    def test_own_protocol_on_another_device(self):
        ip('addr', 'add', '203.0.113.1/24', 'dev', OTHER)
        self._assert_sends(ROUTES, 'route', 'add', '198.51.100.0/24',
                           'via', '203.0.113.2', 'proto', '201')

    def test_other_tables(self):
        self._assert_silent(
            ('route', 'add', '198.51.100.0/24', 'via', '192.0.2.2',
             'table', '100'),
            ('route', 'add', '198.51.100.0/24', 'via', '192.0.2.2',
             'table', '1000', 'proto', '201'))

    def test_device_configured_later(self):
        self._assert_silent(('link', 'set', OTHER, 'mtu', '1400'))
        self.devices = {DEVICE, OTHER}
        self._assert_sends(BOTH, 'link', 'set', OTHER, 'mtu', '1450')
        ip('addr', 'add', '203.0.113.1/24', 'dev', OTHER)
        self.assertIn(BOTH, self.sent.wait(2))


class TestThread(WatchTestCase):

    def _watchers(self):
        return [t for t in threading.enumerate() if t.name == 'kernel-watch']

    def test_close_ends_the_thread(self):
        self._watch()
        thread, = self._watchers()
        self.assertTrue(thread.daemon)
        started = time.monotonic()
        self.kernel.close()
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(thread.is_alive())
        self.kernel.close()

    def test_close_while_waiting_to_subscribe_again(self):
        with (mock.patch.object(pyroute2, 'IPRSocket',
                                side_effect=OSError(errno.EMFILE, 'x')),
              mock.patch.object(kernel, '_RETRY_INTERVAL', 60),
              self.assertLogs('ovn_evpn_offramp.backends.kernel')):
            self._watch()
            self.kernel.close()
        self.assertEqual([], self._watchers())

    def test_close_without_watch(self):
        self.kernel.close()
        self.kernel.close()

    def test_watch_twice(self):
        self._watch()
        self.assertRaises(RuntimeError, self._watch)
        self.assertEqual(1, len(self._watchers()))

    def test_exceptions_do_not_end_the_thread(self):
        calls = []

        def fail(*args):
            calls.append(args)
            raise ValueError('boom')
        self.notify = fail
        self._watch()
        with self.assertLogs('ovn_evpn_offramp.backends.kernel',
                             'ERROR') as logs:
            ip('link', 'set', DEVICE, 'mtu', '1400')
            deadline = time.monotonic() + 2
            while not calls and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.1)
            before = len(calls)
            ip('link', 'set', DEVICE, 'mtu', '1450')
            time.sleep(0.5)
        self.assertIn('boom', logs.output[0])
        self.assertGreater(len(calls), before)

    def test_exception_of_devices_does_not_end_the_thread(self):
        self._watch()
        good, self.devices = self.devices, None
        with self.assertLogs('ovn_evpn_offramp.backends.kernel', 'ERROR'):
            ip('link', 'set', DEVICE, 'mtu', '1400')
            time.sleep(0.5)
        self.devices = good
        self._assert_sends(BOTH, 'link', 'set', DEVICE, 'mtu', '1450')

    def test_subscribes_again_after_errors(self):
        real = pyroute2.IPRSocket
        broken = real()
        broken.get = mock.Mock(side_effect=OSError(errno.ENOBUFS, 'full'))
        attempts = [broken, OSError(errno.EMFILE, 'x'),
                    OSError(errno.EMFILE, 'x')]

        def subscribe():
            attempt = attempts.pop(0) if attempts else real()
            if isinstance(attempt, Exception):
                raise attempt
            return attempt
        with (mock.patch.object(pyroute2, 'IPRSocket', subscribe),
              mock.patch.object(kernel, '_RETRY_INTERVAL', 0.05),
              self.assertLogs('ovn_evpn_offramp.backends.kernel',
                              'WARNING') as logs):
            self.addCleanup(self.kernel.close)
            self.kernel.watch(self.notify, lambda: self.devices)
            self.assertEqual({BOTH}, self.sent.wait(2))
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertEqual([], attempts)
        self._assert_sends(BOTH, 'link', 'set', DEVICE, 'mtu', '1400')

    def test_subscribing_again_leaks_no_files(self):
        real = pyroute2.IPRSocket
        opened = []

        def subscribe():
            sock = real()
            sock.get = mock.Mock(side_effect=OSError(errno.ENOBUFS, 'full'))
            opened.append(sock)
            return sock
        before = len(os.listdir('/proc/self/fd'))
        with (mock.patch.object(pyroute2, 'IPRSocket', subscribe),
              mock.patch.object(kernel, '_RETRY_INTERVAL', 0.001),
              mock.patch.object(kernel, '_RETRY_MAX', 0.001),
              self.assertLogs('ovn_evpn_offramp.backends.kernel')):
            self.addCleanup(self.kernel.close)
            self.kernel.watch(self.notify, lambda: self.devices)
            time.sleep(0.5)
            self.kernel.close()
        self.assertGreater(len(opened), 20)
        self.assertLessEqual(len(os.listdir('/proc/self/fd')), before)

    def _add_many_routes(self):
        """Let somebody add 50,000 routes on the other device."""
        ip('addr', 'add', '203.0.113.1/24', 'dev', OTHER)
        self.sent.settle()
        subprocess.run(
            ('ip', '-batch', '-'), check=True, text=True,
            input=''.join('route add 10.0.%d.%d/32 via 203.0.113.2 '
                          'proto bgp\n' % (i >> 8, i & 255)
                          for i in range(50000)))

    def test_overflow_causes_one_notification(self):
        # Long enough for all routes to be added before the next subscription.
        with (mock.patch.object(kernel, '_RETRY_INTERVAL', 4),
              mock.patch.object(kernel, '_RECEIVE_BUFFER', 65536),
              self.assertLogs('ovn_evpn_offramp.backends.kernel',
                              'INFO') as logs):
            self._watch()
            self._add_many_routes()
            self.assertEqual([], self.sent.all())
            self.sent.wait(10)
            time.sleep(1)
        self.assertEqual([BOTH], self.sent.all())
        self.assertEqual(1, len(logs.output), logs.output)
        self.assertIn('No buffer space', logs.output[0])

    def test_large_buffer_avoids_an_overflow(self):
        self._watch()
        with self.assertNoLogs('ovn_evpn_offramp.backends.kernel', 'INFO'):
            self._add_many_routes()
            # Comes after all the routes.
            ip('link', 'set', DEVICE, 'mtu', '1400')
            self.assertEqual({BOTH}, self.sent.wait(60))

    def test_reads_and_writes_go_on_beside_it(self):
        self._watch()
        for _ in range(20):
            self.kernel.del_route(ROUTE)
            self.kernel.add_route(ROUTE)
        self.assertEqual({ROUTE}, self.kernel.routes(DEVICE))
        self.assertEqual({ROUTES}, self.sent.wait(2))
