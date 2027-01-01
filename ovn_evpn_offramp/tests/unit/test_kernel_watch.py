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
"""Tests of the watcher of the kernel backend with a fake netlink socket."""

import errno
import threading
import time
import unittest
from unittest import mock

import pyroute2
from pyroute2.netlink.exceptions import NetlinkError
from pyroute2.netlink import rtnl

from ovn_evpn_offramp.backends import kernel

LOGGER = 'ovn_evpn_offramp.backends.kernel'
BOTH = frozenset({'addresses', 'routes'})
OVERFLOW = OSError(errno.ENOBUFS, 'No buffer space available')


class FakeSocket:
    """A subscription; ``get`` is what its get() calls."""

    def __init__(self, get):
        self.get = get
        self.socket = mock.Mock()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def bind(self, groups):
        pass


class Link(dict):
    """A message about the device edge0."""

    def __init__(self):
        super().__init__(header={'type': rtnl.RTM_NEWLINK}, index=7)

    def get_attr(self, name):
        return 'edge0'


class WatcherTestCase(unittest.TestCase):

    def setUp(self):
        self.now = 0.0
        # When each notification came, and how long each back-off was.
        self.notified = []
        self.waits = []
        patch = mock.patch.object(pyroute2, 'IPRSocket', self._subscribe)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch('socket.if_nameindex', return_value=[(7, 'edge0')])
        patch.start()
        self.addCleanup(patch.stop)

    def _subscribe(self):
        return FakeSocket(self._get)

    def _get(self):
        raise OVERFLOW

    def _wait(self, seconds):
        self.waits.append(seconds)
        self._spend(seconds)

    def _spend(self, seconds):
        self.now += seconds
        if self.now >= self.end:
            self.watcher._stopping.set()

    def _run(self, seconds):
        """Run a watcher in this thread, in fake time; return its logs."""
        self.end = seconds
        self.watcher = kernel._Watcher(
            lambda kinds: self.notified.append((self.now, kinds)),
            lambda: {'edge0'}, clock=lambda: self.now, wait=self._wait)
        with self.assertLogs(LOGGER, 'INFO') as logs:
            self.watcher._run()
        return [record.levelname for record in logs.records]


class TestBackOff(WatcherTestCase):

    def test_reads_that_always_fail(self):
        self.assertEqual(['WARNING'], self._run(600))
        self.assertEqual([1, 2, 4, 8, 16, 32] + [60] * 9, self.waits)
        # One for each subscription but the first.
        self.assertEqual([1, 3, 7, 15, 31] + [63 + 60 * i for i in range(9)],
                         [when for when, _ in self.notified])
        self.assertEqual({BOTH}, {kinds for _, kinds in self.notified})

    def test_subscriptions_that_never_become_stable(self):
        def get():
            self._spend(0.5)
            if self.now >= self.fails_at:
                raise OVERFLOW
            raise TimeoutError

        def subscribe():
            self.fails_at = self.now + 59
            return FakeSocket(get)
        with mock.patch.object(pyroute2, 'IPRSocket', subscribe):
            self.assertEqual(['WARNING'], self._run(1000))
        self.assertEqual([1, 2, 4, 8, 16, 32, 60], self.waits[:7])

    def test_failed_opens_share_the_back_off_and_do_not_notify(self):
        attempts = [True, False, False, True, False]

        def subscribe():
            if attempts and not attempts.pop(0):
                raise OSError(errno.EMFILE, 'Too many open files')
            return FakeSocket(self._get)
        with mock.patch.object(pyroute2, 'IPRSocket', subscribe):
            self.assertEqual(['WARNING'], self._run(62))
        self.assertEqual([1, 2, 4, 8, 16, 32], self.waits)
        self.assertEqual([7, 31], [when for when, _ in self.notified])

    def test_isolated_losses_start_again_at_the_shortest_wait(self):
        losses = [10, 200, 201.5]

        def get():
            self._spend(0.5)
            if losses and self.now >= losses[0]:
                losses.pop(0)
                raise OVERFLOW
            raise TimeoutError
        with mock.patch.object(self, '_get', get):
            self.assertEqual(['WARNING', 'INFO', 'WARNING', 'INFO'],
                             self._run(400))
        self.assertEqual([1, 1, 2], self.waits)
        self.assertEqual([11, 201, 203.5],
                         [when for when, _ in self.notified])

    def test_buffer_that_cannot_be_enlarged_is_no_error(self):
        sock = FakeSocket(self._get)
        sock.socket.setsockopt.side_effect = PermissionError('no')

        def get():
            self._spend(1)
            raise TimeoutError
        sock.get = get
        self.end = 5
        self.watcher = kernel._Watcher(None, None, clock=lambda: self.now)
        with (mock.patch.object(pyroute2, 'IPRSocket', return_value=sock),
              self.assertLogs(LOGGER, 'DEBUG') as logs):
            self.watcher._run()
        self.assertEqual(['DEBUG'], [r.levelname for r in logs.records])
        self.assertEqual(5, self.now)


class TestMessages(WatcherTestCase):

    def test_link_message_without_a_name_keeps_the_known_one(self):
        nameless = Link()
        nameless.get_attr = lambda name: None
        address = {'header': {'type': rtnl.RTM_NEWADDR}, 'index': 7}
        messages = [[nameless], [address]]

        def get():
            if not messages:
                self.watcher._stopping.set()
                raise TimeoutError
            return messages.pop(0)
        self.watcher = kernel._Watcher(self.notified.append,
                                       lambda: {'edge0'})
        with mock.patch.object(self, '_get', get):
            self.watcher._run()
        self.assertEqual([BOTH, BOTH], self.notified)
        self.assertEqual({7: 'edge0'}, self.watcher._names)

    def test_only_an_unexpected_error_is_logged_with_a_traceback(self):
        for error, expected in (
                (OVERFLOW, False),
                (NetlinkError(errno.EPERM, 'not permitted'), False),
                (KeyError('index'), True)):
            with self.subTest(error=error):
                self.end = 5
                self.now = 0
                watcher = self.watcher = kernel._Watcher(
                    self.notified.append, set, clock=lambda: self.now,
                    wait=self._wait)
                with (mock.patch.object(self, '_get', side_effect=error),
                      self.assertLogs(LOGGER, 'WARNING') as logs):
                    watcher._run()
                record, = logs.records
                self.assertEqual(expected, bool(record.exc_info))
                if expected:
                    self.assertIs(error, record.exc_info[1])


class TestStop(WatcherTestCase):

    def test_close_during_a_long_back_off(self):
        backend = kernel.Kernel()
        with (mock.patch.object(kernel, '_RETRY_INTERVAL', 60.0),
              self.assertLogs(LOGGER) as logs):
            backend.watch(self.notified.append, set)
            time.sleep(0.05)
            started = time.monotonic()
            backend.close()
        self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(backend._watcher._thread.is_alive())
        self.assertEqual(1, len(logs.output), logs.output)

    def test_thread_that_does_not_end_is_logged(self):
        proceed = threading.Event()
        self.addCleanup(proceed.set)

        def get():
            proceed.wait(10)
            raise TimeoutError
        backend = kernel.Kernel()
        with (mock.patch.object(self, '_get', get),
              mock.patch.object(kernel, '_STOP_TIMEOUT', 0.05),
              self.assertLogs(LOGGER, 'WARNING') as logs):
            backend.watch(self.notified.append, set)
            backend.close()
        self.assertIn('has not ended', logs.output[0])
        proceed.set()
        backend._watcher._thread.join(5)
        self.assertFalse(backend._watcher._thread.is_alive())


class TestFailingFunctions(WatcherTestCase):

    def test_only_the_first_failure_is_logged(self):
        # Which calls fail: three, none, two.
        outcomes = [True, True, True, False, True, True]
        for name in ('notify', 'devices'):
            with self.subTest(name=name):
                left = list(outcomes)
                messages = [[Link()] for _ in outcomes]

                def function(*args):
                    if left.pop(0):
                        raise ValueError('boom')
                    return {'edge0'}

                def get():
                    if not messages:
                        watcher._stopping.set()
                        raise TimeoutError
                    return messages.pop(0)
                watcher = kernel._Watcher(
                    function if name == 'notify' else self.notified.append,
                    function if name == 'devices' else lambda: {'edge0'})
                with (mock.patch.object(self, '_get', get),
                      self.assertLogs(LOGGER, 'INFO') as logs):
                    watcher._run()
                self.assertEqual([], left)
                self.assertEqual(2, len(logs.output), logs.output)
                for output in logs.output:
                    self.assertIn(name, output)
                    self.assertIn('boom', output)
        # From the second round, in which devices() succeeded once.
        self.assertEqual([BOTH], self.notified)
