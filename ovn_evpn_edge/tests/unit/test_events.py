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

import threading
import unittest

from ovn_evpn_edge import events


class FakeClock:

    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class PendingTestCase(unittest.TestCase):

    def setUp(self):
        self.clock = FakeClock()
        self.pending = events.Pending(monotonic=self.clock)


class TestTable(PendingTestCase):

    def test_empty(self):
        self.assertFalse(self.pending.stopping)
        self.assertFalse(self.pending.take_reload())
        self.assertIsNone(self.pending.nb_since)
        self.assertIsNone(self.pending.kinds_since('t'))
        self.assertEqual(frozenset(), self.pending.take_kinds('t'))
        self.assertEqual((), self.pending.targets())

    def test_kinds_of_one_target_are_merged(self):
        for _ in range(1000):
            self.pending.target_changed('t', {'routes'})
            self.clock.now += 1
        self.pending.target_changed('t', ['addresses'])

        self.assertEqual(('t',), self.pending.targets())
        self.assertEqual((frozenset({'addresses', 'routes'}), 100.0),
                         self.pending.kinds_since('t'))
        self.assertIsInstance(self.pending.kinds_since('t')[0], frozenset)

    def test_targets_are_separate(self):
        self.pending.target_changed('a', {'routes'})
        self.clock.now = 101.0
        self.pending.target_changed('b', {'addresses'})

        self.assertEqual({'a', 'b'}, set(self.pending.targets()))
        self.assertEqual(frozenset({'routes'}), self.pending.take_kinds('a'))
        self.assertEqual(('b',), self.pending.targets())
        self.assertEqual((frozenset({'addresses'}), 101.0),
                         self.pending.kinds_since('b'))

    def test_no_kinds_leave_no_entry(self):
        self.pending.target_changed('t', ())
        self.assertEqual((), self.pending.targets())
        self.assertIsNone(self.pending.kinds_since('t'))

    def test_take_some_kinds_keeps_since(self):
        self.pending.target_changed('t', {'addresses', 'routes'})
        self.clock.now = 105.0

        taken = self.pending.take_kinds('t', {'routes', 'announcements'})

        self.assertEqual(frozenset({'routes'}), taken)
        self.assertEqual((frozenset({'addresses'}), 100.0),
                         self.pending.kinds_since('t'))

    def test_take_all_kinds_then_since_starts_again(self):
        self.pending.target_changed('t', {'routes'})
        self.assertEqual(frozenset({'routes'}),
                         self.pending.take_kinds('t', ['routes']))
        self.assertIsNone(self.pending.kinds_since('t'))
        self.assertEqual((), self.pending.targets())
        self.clock.now = 105.0

        self.pending.target_changed('t', {'routes'})

        self.assertEqual(105.0, self.pending.kinds_since('t')[1])

    def test_nb_since_is_the_first_change(self):
        self.pending.nb_changed()
        self.clock.now = 105.0
        self.pending.nb_changed()
        self.assertEqual(100.0, self.pending.nb_since)

        self.pending.take_nb()
        self.assertIsNone(self.pending.nb_since)

        self.pending.nb_changed()
        self.assertEqual(105.0, self.pending.nb_since)

    def test_take_reload_clears(self):
        self.pending.request_reload()
        self.pending.request_reload()
        self.assertTrue(self.pending.take_reload())
        self.assertFalse(self.pending.take_reload())

    def test_stopping_stays(self):
        self.pending.request_stop()
        self.assertTrue(self.pending.stopping)
        self.pending.wait(0)
        self.assertTrue(self.pending.stopping)

    def test_signal_safe_writers_take_no_lock(self):
        # In a thread, so that a writer that takes the lock fails the test
        # instead of hanging it.
        def request():
            self.pending.request_reload()
            self.pending.request_stop()

        thread = threading.Thread(target=request, daemon=True)
        with self.pending._lock:
            thread.start()
            thread.join(0.2)
            self.assertFalse(thread.is_alive())
        self.assertTrue(self.pending.stopping)
        self.assertTrue(self.pending.take_reload())


class TestWait(PendingTestCase):

    WRITERS = (
        ('nb_changed', ()),
        ('target_changed', ('t', {'routes'})),
        ('request_reload', ()),
        ('request_stop', ()),
    )

    def _returns(self, timeout):
        """Whether wait(timeout) returns soon."""
        thread = threading.Thread(target=self.pending.wait, args=(timeout,),
                                  daemon=True)
        thread.start()
        thread.join(0.05)
        returned = not thread.is_alive()
        if not returned:
            self.pending.nb_changed()
            thread.join(1)
        return returned

    def test_times_out(self):
        self.assertFalse(self._returns(10))
        self.assertTrue(self._returns(0.01))

    def test_returns_at_once_without_time_left(self):
        self.assertTrue(self._returns(0))
        self.assertTrue(self._returns(-1))

    def test_writer_in_another_thread_ends_the_wait(self):
        for name, args in self.WRITERS:
            for timeout in (10, None):
                with self.subTest(writer=name, timeout=timeout):
                    waiter = threading.Thread(target=self.pending.wait,
                                              args=(timeout,), daemon=True)
                    waiter.start()
                    waiter.join(0.01)
                    self.assertTrue(waiter.is_alive())

                    getattr(self.pending, name)(*args)

                    waiter.join(0.2)
                    self.assertFalse(waiter.is_alive())

    def test_writer_between_waits_ends_the_next_one_only(self):
        for name, args in self.WRITERS:
            with self.subTest(writer=name):
                getattr(self.pending, name)(*args)
                getattr(self.pending, name)(*args)

                self.assertTrue(self._returns(10))
                self.assertFalse(self._returns(10))

    def test_wakeups_do_not_pile_up(self):
        for _ in range(1000):
            for name, args in self.WRITERS:
                getattr(self.pending, name)(*args)

        self.assertEqual(1, self.pending._wakeups.qsize())


if __name__ == '__main__':
    unittest.main()
