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
"""Read and write the addresses and routes of one device over netlink."""

import contextlib
import errno
import ipaddress
import socket

import pyroute2
from pyroute2.netlink.exceptions import NetlinkError

from ovn_evpn_edge import model

# Protocol number of the routes the agent adds, so that "ip route show proto"
# tells them apart from the others.
ROUTE_PROTO = 201

_MAIN_TABLE = 254
_SCOPE_UNIVERSE = 0
_UNICAST = 1


class DeviceNotFound(Exception):
    """The device does not exist."""


@contextlib.contextmanager
def _netlink(device):
    """Open netlink and look the device up.

    :returns: the IPRoute object and the index of the device.
    """
    with pyroute2.IPRoute() as ipr:
        indexes = ipr.link_lookup(ifname=device)
        if not indexes:
            raise DeviceNotFound(device)
        try:
            yield ipr, indexes[0]
        except NetlinkError as e:
            # The device went away after the lookup.
            if e.code == errno.ENODEV:
                raise DeviceNotFound(device) from e
            raise


@contextlib.contextmanager
def _ignore(code):
    """Ignore the netlink error that says there is nothing to do."""
    try:
        yield
    except NetlinkError as e:
        if e.code != code:
            raise


def _address_args(address):
    iface = ipaddress.ip_interface(address.cidr)
    return {'address': iface.ip.compressed,
            'prefixlen': iface.network.prefixlen}


def _route_args(route, index):
    dst = ipaddress.ip_network(route.dst, strict=False)
    return {'family': socket.AF_INET if dst.version == 4 else socket.AF_INET6,
            'dst': dst.compressed,
            'gateway': route.via,
            'oif': index,
            'table': _MAIN_TABLE}


def _next_hops(message):
    """Return the (device index, gateway) pairs of a route message."""
    paths = message.get_attr('RTA_MULTIPATH')
    if paths:
        return [(path['oif'], path.get_attr('RTA_GATEWAY')) for path in paths]
    return [(message.get_attr('RTA_OIF'), message.get_attr('RTA_GATEWAY'))]


class Kernel:
    """The addresses and routes of the kernel, one device at a time.

    Every method raises DeviceNotFound if the device does not exist, and
    NetlinkError if the kernel refuses a change.
    """

    def addresses(self, device):
        """Return the global addresses of the device."""
        addresses = set()
        with _netlink(device) as (ipr, index):
            for message in ipr.get_addr(index=index):
                if message['scope'] != _SCOPE_UNIVERSE:
                    continue
                # IFA_ADDRESS is the peer on a point-to-point address.
                ip = (message.get_attr('IFA_LOCAL') or
                      message.get_attr('IFA_ADDRESS'))
                iface = ipaddress.ip_interface(
                    '%s/%d' % (ip, message['prefixlen']))
                if not iface.is_link_local:
                    addresses.add(model.Address(device, iface.compressed))
        return addresses

    def routes(self, device):
        """Return the routes of the main table through a next hop."""
        routes = set()
        with _netlink(device) as (ipr, index):
            for family in (socket.AF_INET, socket.AF_INET6):
                unspecified = '0.0.0.0' if family == socket.AF_INET else '::'
                for message in ipr.get_routes(family=family):
                    table = (message.get_attr('RTA_TABLE') or
                             message['table'])
                    if table != _MAIN_TABLE or message['type'] != _UNICAST:
                        continue
                    # A default route carries no destination.
                    dst = ipaddress.ip_network('%s/%d' % (
                        message.get_attr('RTA_DST') or unspecified,
                        message['dst_len']), strict=False)
                    for oif, gateway in _next_hops(message):
                        if oif != index or gateway is None:
                            continue
                        via = ipaddress.ip_address(gateway)
                        routes.add(model.Route(dst.compressed, via.compressed,
                                               device))
        return routes

    def add_address(self, address):
        with _netlink(address.device) as (ipr, index):
            with _ignore(errno.EEXIST):
                ipr.addr('add', index=index, **_address_args(address))

    def del_address(self, address):
        with _netlink(address.device) as (ipr, index):
            with _ignore(errno.EADDRNOTAVAIL):
                ipr.addr('del', index=index, **_address_args(address))

    def replace_route(self, route):
        """Add the route, or change the next hop of its destination."""
        with _netlink(route.device) as (ipr, index):
            ipr.route('replace', proto=ROUTE_PROTO,
                      **_route_args(route, index))

    def del_route(self, route):
        with _netlink(route.device) as (ipr, index):
            with _ignore(errno.ESRCH):
                ipr.route('del', **_route_args(route, index))
