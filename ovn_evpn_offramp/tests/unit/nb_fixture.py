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
"""An OVN NB snapshot shaped like the one of a running cloud."""

import ipaddress

from ovn_evpn_offramp import model

EXTERNAL_SWITCH = 'neutron-ext'
DEVICE = 'br-ext'

V4GW = '100.64.0.1'
V6GW = '2001:db8:ef28:2a00:2:1:0:1'

# Router, external networks, default route next hops, internal networks.
ROUTERS = (
    ('r1', ('100.64.0.245/15', '2001:db8:ef28:2a00:2:1:0:1095/96'),
     (V4GW, V6GW),
     ('192.168.0.1/24', '2001:db8:ef28:2a00:2:2:1:1/112')),
    ('r2', ('100.64.1.157/15', '2001:db8:ef28:2a00:2:1:0:1258/96'),
     (V4GW, V6GW),
     ('192.168.0.1/24', '2001:db8:ef28:2a00:2:2:4:0/112')),
    ('r3', ('100.64.1.64/15', '2001:db8:ef28:2a00:2:1:0:1300/96'),
     (V4GW, V6GW), ('10.20.0.1/24',)),
    ('r4', ('100.64.2.167/15', '2001:db8:ef28:2a00:2:1:0:1301/96'),
     (V4GW, V6GW), ('172.16.5.1/24',)),
    ('r5', ('100.64.2.205/15', '2001:db8:ef28:2a00:2:1:0:1112/96'),
     (V4GW, V6GW), ('192.168.10.1/24',)),
    ('r6', ('100.64.2.7/15', '2001:db8:ef28:2a00:2:1:0:1302/96'),
     (V4GW, V6GW), ('192.168.0.1/24',)),
    ('r7', ('203.0.113.102/24',), ('203.0.113.1',), ('10.0.0.1/24',)),
)


def _default_route(nexthop):
    prefix = '::/0' if ':' in nexthop else '0.0.0.0/0'
    return model.StaticRoute(prefix, nexthop, True)


def real_shape():
    routers = []
    port_switches = {}
    for name, external, nexthops, internal in ROUTERS:
        ext_port = model.RouterPort('lrp-%s-ext' % name, external)
        port_switches[ext_port.name] = EXTERNAL_SWITCH
        ports = [ext_port]
        # One router port per tenant subnet.
        for i, network in enumerate(internal):
            port = model.RouterPort('lrp-%s-int%d' % (name, i), (network,))
            port_switches[port.name] = 'neutron-%s-tenant%d' % (name, i)
            ports.append(port)
        routers.append(model.Router(
            name, tuple(ports),
            tuple(_default_route(n) for n in nexthops)))
    return model.Snapshot(tuple(routers), port_switches)


def settings():
    return model.Settings(
        external_network_devices={EXTERNAL_SWITCH: DEVICE},
        public_ipv6_prefixes=(
            ipaddress.ip_network('2001:db8:ef28:2a00:2:2::/96'),),
        allowed_pool_prefixes=(),
        protected_prefixes=(ipaddress.ip_network('10.0.0.0/8'),
                            ipaddress.ip_network('fc00::/7')),
        static_gateway_addresses=())
