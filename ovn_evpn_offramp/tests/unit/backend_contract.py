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
"""Tests of the contract every backend has to keep."""

import contextlib
import unittest
from unittest import mock

from ovn_evpn_offramp.backends import base


class BackendContract:
    """Mixin for the ``TestCase`` of one backend.

    The user of the mixin provides:

    * ``make_backend()``: returns a fresh backend with an empty target.
    * ``samples``: {kind: (obj_a, obj_b)}, two different valid objects with
      the same scope for every kind of the backend.
    * ``conflicting``: {kind: (obj, rival)} for the kinds where adding a
      different object in the same place has to raise ``Conflict``.
    * optionally ``make_backend_again()``: returns a new backend that reads
      the target of the one ``make_backend`` returned last.
    * optionally ``add_foreign(backend, kind, obj)``: puts an object of
      somebody else on the target of ``backend``.
    * ``tells_created = False`` if ``add`` cannot tell that an object already
      existed.
    * ``missing_scope``: the name of a device that does not exist.
    """

    samples = {}
    conflicting = {}
    tells_created = True
    missing_scope = 'nodevice0'

    def make_backend(self):
        raise NotImplementedError

    def make_backend_again(self):
        self.skipTest('the backend cannot read the same target again')

    def add_foreign(self, backend, kind, obj):
        self.skipTest('no way to add an object of somebody else')

    @contextlib.contextmanager
    def _only_backend_errors(self):
        try:
            yield
        except (base.BackendError, self.failureException, unittest.SkipTest):
            raise
        except Exception as e:
            self.fail('the backend raised %r, not a BackendError' % e)

    def _for_each_kind(self, check):
        """Call check(backend, kind, listed, obj_a, obj_b) for every kind.

        ``listed(reader=backend)`` lists the sample scope of the kind.
        """
        for kind in sorted(self.make_backend().kinds, key=base.KINDS.index):
            with self.subTest(kind=kind), self._only_backend_errors():
                backend = self.make_backend()
                first, second = self.samples[kind]
                scope = (first.device if kind in backend.capabilities.scoped
                         else None)

                def listed(reader=backend):
                    return reader.list(kind, scope)

                check(backend, kind, listed, first, second)

    def test_capabilities_match_the_kinds(self):
        backend = self.make_backend()
        self.assertLessEqual(backend.kinds, set(base.KINDS))
        self.assertLessEqual(backend.capabilities.replace, backend.kinds)
        self.assertLessEqual(backend.capabilities.scoped, backend.kinds)

    def test_watch_matches_notifies(self):
        backend = self.make_backend()
        if backend.capabilities.notifies:
            self.assertIsNot(base.Backend.watch, type(backend).watch)
            return
        # The agent does not call it. If somebody does, nothing happens.
        notify, devices = mock.Mock(), mock.Mock()
        self.assertIsNone(backend.watch(notify, devices))
        for kind in backend.kinds:
            backend.add(kind, self.samples[kind][0])
        backend.close()
        notify.assert_not_called()
        devices.assert_not_called()

    def test_list_of_an_empty_target(self):
        def check(backend, kind, listed, first, second):
            found = listed()
            self.assertIsInstance(found, (set, frozenset))
            self.assertEqual(set(), found)

        self._for_each_kind(check)

    def test_add(self):
        def check(backend, kind, listed, first, second):
            self.assertIs(True, backend.add(kind, first))
            self.assertEqual({first}, listed())
            # A backend that cannot tell reports success as "created".
            self.assertIs(not self.tells_created, backend.add(kind, first))
            self.assertIs(True, backend.add(kind, second))
            self.assertEqual({first, second}, listed())

        self._for_each_kind(check)

    def test_remove(self):
        def check(backend, kind, listed, first, second):
            backend.add(kind, first)
            backend.add(kind, second)
            backend.remove(kind, first)
            self.assertEqual({second}, listed())
            # Removing what is not there is no error.
            backend.remove(kind, first)
            self.assertEqual({second}, listed())

        self._for_each_kind(check)

    def test_conflict(self):
        def check(backend, kind, listed, first, second):
            if kind not in self.conflicting:
                return
            obj, rival = self.conflicting[kind]
            backend.add(kind, obj)
            self.assertRaises(base.Conflict, backend.add, kind, rival)
            self.assertEqual({obj}, listed())

        self._for_each_kind(check)

    def test_replace(self):
        def check(backend, kind, listed, first, second):
            if (kind not in backend.capabilities.replace or
                    kind not in self.conflicting):
                return
            obj, rival = self.conflicting[kind]
            backend.add(kind, obj)
            self.assertIsInstance(backend.replace(kind, rival), bool)
            found = listed()
            self.assertIn(rival, found)
            self.assertNotIn(obj, found)

        self._for_each_kind(check)

    def test_missing_scope(self):
        def check(backend, kind, listed, first, second):
            if kind not in backend.capabilities.scoped:
                return
            self.assertRaises(base.ScopeNotFound, backend.list, kind,
                              self.missing_scope)

        self._for_each_kind(check)

    def test_foreign_objects_are_left_alone(self):
        def check(backend, kind, listed, first, second):
            obj, rival = self.conflicting.get(kind, (first, None))
            self.add_foreign(backend, kind, obj)
            backend.remove(kind, obj)
            self.assertIn(obj, listed())
            if self.tells_created:
                self.assertIs(False, backend.add(kind, obj))
            if kind in backend.capabilities.replace and rival is not None:
                self.assertRaises(base.Conflict, backend.replace, kind, rival)
                self.assertIn(obj, listed())

        self._for_each_kind(check)

    def test_close_leaves_the_target_alone(self):
        def check(backend, kind, listed, first, second):
            backend.add(kind, first)
            backend.add(kind, second)
            before = listed()
            backend.close()
            self.assertEqual(before, listed(self.make_backend_again()))

        self._for_each_kind(check)
