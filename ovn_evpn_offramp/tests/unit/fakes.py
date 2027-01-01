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
"""In-memory stand-ins for the kernel and FRR.

They refuse what the real ones refuse. ``writes`` records every write call,
also the refused ones and those that change nothing.
"""

import ipaddress

from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp.backends import frr
from ovn_evpn_offramp.backends import kernel


class FakeKernel(base.Backend):
    """Like kernel.Kernel, on sets of addresses and routes.

    ``owned_proto`` holds the routes that carry the protocol number of the
    agent. ``fail_devices`` do not exist; the methods named in ``fail_writes``
    raise a plain KernelError; a (method, object) pair there only does so for
    that object. The objects in ``appearing`` are added by somebody else just
    before the agent adds them. ``capabilities`` replaces those of the real
    one. ``watches`` has the (notify, devices) of every call of watch().
    """

    name = kernel.Kernel.name
    kinds = kernel.Kernel.kinds
    capabilities = kernel.Kernel.capabilities
    list = kernel.Kernel.list
    add = kernel.Kernel.add
    replace = kernel.Kernel.replace
    remove = kernel.Kernel.remove

    def __init__(self, addresses=(), routes=(), capabilities=None):
        if capabilities is not None:
            self.capabilities = capabilities
        self.all_addresses = set(addresses)
        self.all_routes = set(routes)
        self.owned_proto = set()
        self.fail_devices = set()
        self.fail_writes = set()
        self.appearing = set()
        self.writes = []
        self.watches = []

    def wipe(self):
        """Drop everything, as a restart of the network service would."""
        self.all_addresses.clear()
        self.all_routes.clear()
        self.owned_proto.clear()

    def watch(self, notify, devices):
        self.watches.append((notify, devices))

    def _look_up(self, device):
        if device in self.fail_devices:
            raise kernel.DeviceNotFound('%s: no such device' % device)

    def _write(self, method, obj):
        self.writes.append((method, obj))
        self._look_up(obj.device)
        if self.fail_writes & {method, (method, obj)}:
            raise kernel.KernelError('%s: %s refused' % (obj.device, method))

    def _routes_to(self, dst):
        return {r for r in self.all_routes if r.dst == dst}

    def addresses(self, device):
        self._look_up(device)
        return {a for a in self.all_addresses if a.device == device}

    def routes(self, device):
        self._look_up(device)
        return {r for r in self.all_routes if r.device == device}

    def add_address(self, address):
        self._write('add_address', address)
        if address in self.appearing:
            self.all_addresses.add(address)
        if address in self.all_addresses:
            return False
        # An IPv6 address exists once on a device, whatever its prefix length.
        new = ipaddress.ip_interface(address.cidr)
        for other in self.addresses(address.device) - {address}:
            if new.version == 6 and new.ip == ipaddress.ip_interface(
                    other.cidr).ip:
                raise kernel.KernelError('%s: there is: %s' % (
                    address.device, other.cidr))
        self.all_addresses.add(address)
        return True

    def del_address(self, address):
        self._write('del_address', address)
        self.all_addresses.discard(address)

    def _let_appear(self, route):
        if route in self.appearing:
            existing = self._routes_to(route.dst)
            self.all_routes -= existing
            self.owned_proto -= existing
            self.all_routes.add(route)

    def add_route(self, route):
        self._write('add_route', route)
        self._let_appear(route)
        existing = self._routes_to(route.dst)
        if existing == {route}:
            return False
        if existing:
            raise kernel.RouteExists('%s: there is: %s' % (
                route.device, sorted(existing, key=repr)))
        self.all_routes.add(route)
        self.owned_proto.add(route)
        return True

    def replace_route(self, route):
        self._write('replace_route', route)
        self._let_appear(route)
        existing = self._routes_to(route.dst)
        if existing == {route}:
            return False
        if len(existing) != 1 or not existing <= self.owned_proto:
            raise kernel.RouteExists('%s: there is: %s' % (
                route.device, sorted(existing, key=repr)))
        self.all_routes -= existing
        self.owned_proto -= existing
        self.all_routes.add(route)
        self.owned_proto.add(route)
        return True

    def del_route(self, route):
        self._write('del_route', route)
        if route in self.owned_proto:
            self.owned_proto.discard(route)
            self.all_routes.discard(route)


class FakeFrr(base.Backend):
    """Like frr.Frr, on a set of prefixes. ``down`` fails every method."""

    name = frr.Frr.name
    kinds = frr.Frr.kinds
    capabilities = frr.Frr.capabilities
    list = frr.Frr.list
    add = frr.Frr.add
    replace = frr.Frr.replace
    remove = frr.Frr.remove

    def __init__(self, networks=()):
        self.all_networks = set(networks)
        self.down = False
        self.writes = []

    def _check_up(self):
        if self.down:
            raise frr.FrrError('frr is down')

    def networks(self):
        self._check_up()
        return set(self.all_networks)

    def add_network(self, prefix):
        self.writes.append(('add_network', prefix))
        self._check_up()
        self.all_networks.add(prefix)

    def del_network(self, prefix):
        self.writes.append(('del_network', prefix))
        self._check_up()
        if prefix not in self.all_networks:
            raise frr.FrrError("% Can't find static route specified")
        self.all_networks.remove(prefix)


def mapping(*backends):
    """Return the backends by the kinds they serve."""
    return {kind: backend for backend in backends for kind in backend.kinds}
