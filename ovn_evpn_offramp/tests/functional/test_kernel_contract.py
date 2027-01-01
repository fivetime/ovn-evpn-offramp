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
"""The backend contract, kept by the real kernel.

Like test_kernel, this only runs in a throwaway network namespace::

    unshare -n python -m unittest \\
        ovn_evpn_offramp.tests.functional.test_kernel_contract
"""

import ipaddress
import socket
import unittest

import pyroute2

from ovn_evpn_offramp.backends import kernel
from ovn_evpn_offramp import model
from ovn_evpn_offramp.tests.functional import test_kernel
from ovn_evpn_offramp.tests.unit import backend_contract

# Skips the module unless this is a fresh network namespace.
setUpModule = test_kernel.setUpModule

DEVICE = test_kernel.DEVICE
_PROTO_STATIC = 4
# Link-local next hops need no address on the device, so that the target of
# the routes starts out without any object of the other kind.
ROUTE = model.Route('2001:db8:1::/64', 'fe80::1', DEVICE)


class KernelContractTest(backend_contract.BackendContract,
                         unittest.TestCase):

    samples = {
        'addresses': (model.Address(DEVICE, '192.0.2.1/24'),
                      model.Address(DEVICE, '2001:db8::1/64')),
        'routes': (ROUTE,
                   model.Route('2001:db8:2::/64', 'fe80::1', DEVICE)),
    }
    conflicting = {
        'routes': (ROUTE, model.Route(ROUTE.dst, 'fe80::2', DEVICE)),
    }

    def setUp(self):
        super().setUp()
        with pyroute2.IPRoute() as ipr:
            ipr.link('set', index=ipr.link_lookup(ifname='lo')[0],
                     state='up')
        self.addCleanup(self._delete_device)

    def _delete_device(self):
        # Its addresses and routes go along with it.
        with pyroute2.IPRoute() as ipr:
            for index in ipr.link_lookup(ifname=DEVICE):
                ipr.link('del', index=index)

    def make_backend(self):
        self._delete_device()
        with pyroute2.IPRoute() as ipr:
            ipr.link('add', ifname=DEVICE, kind='dummy')
            ipr.link('set', index=ipr.link_lookup(ifname=DEVICE)[0],
                     state='up')
        return kernel.Kernel()

    def make_backend_again(self):
        return kernel.Kernel()

    def add_foreign(self, backend, kind, obj):
        if kind == 'addresses':
            self.skipTest('the kernel does not tell who added an address')
        dst = ipaddress.ip_network(obj.dst)
        with pyroute2.IPRoute() as ipr:
            ipr.route('add', family=socket.AF_INET6, dst=dst.compressed,
                      gateway=obj.via,
                      oif=ipr.link_lookup(ifname=obj.device)[0],
                      proto=_PROTO_STATIC)


if __name__ == '__main__':
    unittest.main()
