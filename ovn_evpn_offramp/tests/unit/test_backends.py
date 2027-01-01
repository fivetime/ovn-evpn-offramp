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

from ovn_evpn_offramp import backends
from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp.backends import frr
from ovn_evpn_offramp.backends import kernel
from ovn_evpn_offramp import model
from ovn_evpn_offramp.tests.unit import backend_contract
from ovn_evpn_offramp.tests.unit import fakes
from ovn_evpn_offramp.tests.unit import test_config


class _MemoryBackend(base.Backend):
    """All three kinds, kept in sets that stand for the target."""

    name = 'memory'
    kinds = frozenset(base.KINDS)
    capabilities = base.Capabilities(
        replace=frozenset({'routes'}),
        scoped=frozenset({'addresses', 'routes'}))

    devices = frozenset({'br-a'})

    def __init__(self, target=None, created=None):
        self.target = target or {kind: set() for kind in base.KINDS}
        # (kind, object) of what was added through a backend.
        self.created = set() if created is None else created

    def list(self, kind, scope):
        if scope is not None and scope not in self.devices:
            raise base.ScopeNotFound('no device %s' % scope)
        return {obj for obj in self.target[kind]
                if scope is None or obj.device == scope}

    def add(self, kind, obj):
        if obj in self.target[kind]:
            return False
        if kind == 'routes' and any(route.dst == obj.dst
                                    for route in self.target[kind]):
            raise base.Conflict('another route to %s' % obj.dst)
        self.target[kind].add(obj)
        self.created.add((kind, obj))
        return True

    def replace(self, kind, obj):
        if obj in self.target[kind]:
            return False
        for route in [r for r in self.target[kind] if r.dst == obj.dst]:
            if (kind, route) not in self.created:
                raise base.Conflict('the route to %s is not ours' % obj.dst)
            self.remove(kind, route)
        return self.add(kind, obj)

    def remove(self, kind, obj):
        if (kind, obj) in self.created:
            self.created.remove((kind, obj))
            self.target[kind].remove(obj)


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
        return _MemoryBackend(self.backend.target, self.backend.created)

    def add_foreign(self, backend, kind, obj):
        backend.target[kind].add(obj)


class FakeKernelContractTest(backend_contract.BackendContract,
                             unittest.TestCase):

    samples = {kind: MemoryBackendContractTest.samples[kind]
               for kind in ('addresses', 'routes')}
    conflicting = MemoryBackendContractTest.conflicting

    def make_backend(self):
        self.backend = fakes.FakeKernel()
        self.backend.fail_devices.add(self.missing_scope)
        return self.backend

    def make_backend_again(self):
        again = fakes.FakeKernel()
        again.all_addresses = self.backend.all_addresses
        again.all_routes = self.backend.all_routes
        again.owned_proto = self.backend.owned_proto
        return again

    def add_foreign(self, backend, kind, obj):
        if kind == 'addresses':
            # Like the kernel, which does not tell who added an address.
            self.skipTest('an address carries no owner')
        backend.all_routes.add(obj)


class _Vtysh:
    """A vtysh that only knows the running configuration of one BGP router."""

    def __init__(self, bgp_as):
        self.bgp_as = bgp_as
        self.running_config = (
            'router bgp %d\n'
            ' address-family ipv4 unicast\n'
            ' exit-address-family\n'
            ' address-family ipv6 unicast\n'
            ' exit-address-family\n'
            'exit\n' % bgp_as)

    def __call__(self, argv):
        commands = argv[2::2]
        if commands == ['show running-config']:
            return self.running_config
        terminal, router, family, command = commands
        assert (terminal, router) == ('configure terminal',
                                      'router bgp %d' % self.bgp_as)
        head = ' %s\n' % family
        if command.startswith('no '):
            # Like bgpd, which rejects the removal of what is not there.
            if '  %s\n' % command[3:] not in self.running_config:
                return "% Can't find static route specified\n"
            self.running_config = self.running_config.replace(
                '  %s\n' % command[3:], '')
        elif '  %s\n' % command not in self.running_config:
            self.running_config = self.running_config.replace(
                head, '%s  %s\n' % (head, command))
        return ''


class FrrContractTest(backend_contract.BackendContract, unittest.TestCase):

    samples = {'announcements': ('192.0.2.0/24', '2001:db8:1::/64')}
    # The network statement carries no owner.
    tells_created = False

    def make_backend(self):
        self.vtysh = _Vtysh(64500)
        return frr.Frr(64500, run=self.vtysh)

    def make_backend_again(self):
        return frr.Frr(64500, run=self.vtysh)

    def add_foreign(self, backend, kind, obj):
        self.skipTest('FRR does not tell who added a network statement')


class FakeFrrContractTest(backend_contract.BackendContract,
                          unittest.TestCase):

    samples = FrrContractTest.samples
    tells_created = False

    def make_backend(self):
        self.backend = fakes.FakeFrr()
        return self.backend

    def make_backend_again(self):
        again = fakes.FakeFrr()
        again.all_networks = self.backend.all_networks
        return again

    def add_foreign(self, backend, kind, obj):
        self.skipTest('FRR does not tell who added a network statement')


class TestContractDefaultHooks(unittest.TestCase):

    def test_default_hooks_skip(self):
        # Defined here so that it is not collected on its own.
        class DefaultHooks(backend_contract.BackendContract,
                           unittest.TestCase):
            samples = MemoryBackendContractTest.samples
            conflicting = MemoryBackendContractTest.conflicting

            def make_backend(self):
                return _MemoryBackend()

        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(DefaultHooks).run(
            result)
        self.assertEqual([], result.failures + result.errors)
        # One skip per kind for each of the two optional hooks.
        self.assertEqual(2 * len(base.KINDS), len(result.skipped))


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


class TestKernelBackend(unittest.TestCase):

    def test_registered(self):
        self.assertIs(kernel.Kernel, backends.get_class('kernel'))

    def test_errors_are_backend_errors(self):
        self.assertTrue(issubclass(kernel.KernelError, base.BackendError))
        self.assertTrue(issubclass(kernel.DeviceNotFound, base.ScopeNotFound))
        self.assertTrue(issubclass(kernel.RouteExists, base.Conflict))

    def test_kinds_it_does_not_have(self):
        backend = kernel.Kernel()
        self.assertRaises(ValueError, backend.list, 'announcements', None)
        for operation in (backend.add, backend.replace, backend.remove):
            self.assertRaises(ValueError, operation, 'announcements', None)
        self.assertRaises(ValueError, backend.replace, 'addresses', None)


class TestFrrBackend(unittest.TestCase):

    def test_registered(self):
        self.assertIs(frr.Frr, backends.get_class('frr'))

    def test_errors_are_backend_errors(self):
        self.assertTrue(issubclass(frr.FrrError, base.BackendError))

    def test_attributes(self):
        self.assertEqual('frr', frr.Frr.name)
        self.assertEqual({'announcements'}, frr.Frr.kinds)
        self.assertEqual(base.Capabilities(), frr.Frr.capabilities)

    def test_kinds_it_does_not_have(self):
        run = mock.Mock()
        backend = frr.Frr(64500, run=run)
        self.assertRaises(ValueError, backend.list, 'routes', None)
        for operation in (backend.add, backend.replace, backend.remove):
            self.assertRaises(ValueError, operation, 'routes', None)
        self.assertRaises(ValueError, backend.replace, 'announcements', None)
        run.assert_not_called()

    def test_check_config(self):
        conf = test_config.make_conf_from_text('[frr]\nbgp_as = 64500\n')
        self.assertIsNone(frr.Frr.check_config(conf))
        self.assertEqual(64500, frr.Frr.from_conf(conf).bgp_as)
        for text in ('', '[DEFAULT]\nbgp_as = 64500\n'):
            with self.assertRaisesRegex(ValueError,
                                        r'^\[frr\] bgp_as is not set$'):
                frr.Frr.check_config(test_config.make_conf_from_text(text))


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

    def test_backends_that_notify(self):
        self.assertTrue(kernel.Kernel.capabilities.notifies)
        self.assertFalse(frr.Frr.capabilities.notifies)

    def test_operations_are_not_implemented(self):
        backend = base.Backend()
        self.assertRaises(NotImplementedError, backend.list, 'routes', 'br-a')
        for operation in (backend.add, backend.replace, backend.remove):
            self.assertRaises(NotImplementedError, operation, 'routes', None)
