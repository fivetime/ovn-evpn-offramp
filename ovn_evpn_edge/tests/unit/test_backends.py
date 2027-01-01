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

import unittest
from unittest import mock

from ovn_evpn_edge import backends
from ovn_evpn_edge.backends import base
from ovn_evpn_edge import model
from ovn_evpn_edge.tests.unit import backend_contract


class _MemoryBackend(base.Backend):
    """All three kinds, kept in sets that stand for the target."""

    name = 'memory'
    kinds = frozenset(base.KINDS)
    capabilities = base.Capabilities(
        replace=frozenset({'routes'}),
        scoped=frozenset({'addresses', 'routes'}))

    def __init__(self, target=None):
        self.target = target or {kind: set() for kind in base.KINDS}

    def list(self, kind, scope):
        return {obj for obj in self.target[kind]
                if scope is None or obj.device == scope}

    def add(self, kind, obj):
        if obj in self.target[kind]:
            return False
        if kind == 'routes' and any(route.dst == obj.dst
                                    for route in self.target[kind]):
            raise base.Conflict('another route to %s' % obj.dst)
        self.target[kind].add(obj)
        return True

    def remove(self, kind, obj):
        self.target[kind].discard(obj)


class MemoryBackendContractTest(backend_contract.BackendContract,
                                unittest.TestCase):

    samples = {
        'addresses': (model.Address('br-a', '192.0.2.1/24'),
                      model.Address('br-a', '198.51.100.1/24')),
        'routes': (model.Route('2001:db8:1::/64', '2001:db8::1', 'br-a'),
                   model.Route('2001:db8:2::/64', '2001:db8::1', 'br-a')),
        'announcements': ('192.0.2.0/24', '198.51.100.0/24'),
    }
    conflicting = {
        'routes': (model.Route('2001:db8:1::/64', '2001:db8::1', 'br-a'),
                   model.Route('2001:db8:1::/64', '2001:db8::2', 'br-a')),
    }

    def make_backend(self):
        self.backend = _MemoryBackend()
        return self.backend

    def make_backend_again(self):
        return _MemoryBackend(self.backend.target)


class TestRegistry(unittest.TestCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(backends._REGISTRY, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_register_and_get(self):
        backends.register(_MemoryBackend)
        self.assertIs(_MemoryBackend, backends.get_class('memory'))

    def test_register_twice(self):
        backends.register(_MemoryBackend)
        self.assertRaises(ValueError, backends.register, _MemoryBackend)

    def test_unknown_name(self):
        with self.assertRaisesRegex(ValueError, 'unknown backend "nope"'):
            backends.get_class('nope')

    def test_names_are_sorted(self):
        for name in ('zulu', 'alpha', 'mike'):
            backends.register(type(name, (base.Backend,), {'name': name}))
        self.assertEqual(('alpha', 'mike', 'zulu'), backends.names())


class TestBackendBase(unittest.TestCase):

    def test_kinds_order(self):
        self.assertEqual(('addresses', 'routes', 'announcements'), base.KINDS)

    def test_errors(self):
        self.assertTrue(issubclass(base.ScopeNotFound, base.BackendError))
        self.assertTrue(issubclass(base.Conflict, base.BackendError))

    def test_defaults(self):
        backend = base.Backend.from_conf(mock.sentinel.conf)
        self.assertIsInstance(backend, base.Backend)
        self.assertIsNone(base.Backend.check_config(mock.sentinel.conf))
        self.assertIsNone(backend.watch(mock.Mock(), set))
        self.assertIsNone(backend.close())
        self.assertEqual(base.Capabilities(), backend.capabilities)
        self.assertFalse(backend.capabilities.notifies)

    def test_operations_are_not_implemented(self):
        backend = base.Backend()
        self.assertRaises(NotImplementedError, backend.list, 'routes', 'br-a')
        for operation in (backend.add, backend.replace, backend.remove):
            self.assertRaises(NotImplementedError, operation, 'routes', None)
