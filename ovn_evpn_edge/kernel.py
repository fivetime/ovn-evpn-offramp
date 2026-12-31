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
_ROUTE_TYPES = {1: 'unicast', 6: 'blackhole', 7: 'unreachable',
                8: 'prohibit'}


class KernelError(Exception):
    """The kernel could not be read or changed."""


class DeviceNotFound(KernelError):
    """The device does not exist."""


class RouteExists(KernelError):
    """Another route to the destination is in the way."""


@contextlib.contextmanager
def _netlink(device, action):
    """Open netlink and look the device up.

    Netlink errors leave this block as KernelError, with a message built from
    the device and the action.

    :returns: the IPRoute object and the index of the device.
    """
    try:
        with pyroute2.IPRoute() as ipr:
            indexes = ipr.link_lookup(ifname=device)
            if not indexes:
                raise DeviceNotFound('%s: no such device' % device)
            yield ipr, indexes[0]
    except NetlinkError as e:
        message = '%s: cannot %s: %s' % (device, action, e)
        # The device went away after the lookup.
        if e.code == errno.ENODEV:
            raise DeviceNotFound(message) from e
        raise KernelError(message) from e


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


def _main_routes(ipr, family):
    """Yield (destination network, message) for the main table."""
    unspecified = '0.0.0.0' if family == socket.AF_INET else '::'
    for message in ipr.get_routes(family=family):
        if (message.get_attr('RTA_TABLE') or
                message['table']) != _MAIN_TABLE:
            continue
        # A default route carries no destination.
        yield ipaddress.ip_network('%s/%d' % (
            message.get_attr('RTA_DST') or unspecified,
            message['dst_len']), strict=False), message


def _is_route(message, index, via):
    """Whether the message is the single-path route through via."""
    if message['type'] != _UNICAST or message.get_attr('RTA_MULTIPATH'):
        return False
    gateway = message.get_attr('RTA_GATEWAY')
    return (message.get_attr('RTA_OIF') == index and gateway is not None and
            ipaddress.ip_address(gateway) == ipaddress.ip_address(via))


def _describe(ipr, message):
    """Describe a route message for an error message."""
    words = [_ROUTE_TYPES.get(message['type'], 'type %d' % message['type'])]
    for oif, gateway in _next_hops(message):
        if gateway is not None:
            words.append('via %s' % gateway)
        if oif is not None:
            words.append('dev %s' % ipr.get_links(oif)[0].get_attr(
                'IFLA_IFNAME'))
    words.append('metric %d' % (message.get_attr('RTA_PRIORITY') or 0))
    return ' '.join(words)


def _refuse_other_routes(ipr, args, index, device, action):
    """Look at the main-table routes to the destination of a route to add.

    Every one counts, whatever its device, type, metric or protocol: a route
    beside somebody else's takes its traffic if its metric is lower.

    :returns: True if the route to add is there, and nothing else; False if
              the destination has no route.
    :raises RouteExists: there is any other route.
    """
    wanted = ipaddress.ip_network(args['dst'])
    existing = [message
                for dst, message in _main_routes(ipr, args['family'])
                if dst == wanted]
    if not existing:
        return False
    if len(existing) == 1 and _is_route(existing[0], index, args['gateway']):
        return True
    raise RouteExists('%s: cannot %s, there is: %s' % (
        device, action, ', '.join(_describe(ipr, m) for m in existing)))


def _next_hops(message):
    """Return the (device index, gateway) pairs of a route message."""
    paths = message.get_attr('RTA_MULTIPATH')
    if paths:
        return [(path['oif'], path.get_attr('RTA_GATEWAY')) for path in paths]
    return [(message.get_attr('RTA_OIF'), message.get_attr('RTA_GATEWAY'))]


class Kernel:
    """The addresses and routes of the kernel, one device at a time.

    Every method raises KernelError if the kernel cannot do what is asked,
    and its subclass DeviceNotFound if the device does not exist.
    """

    def addresses(self, device):
        """Return the global addresses of the device."""
        addresses = set()
        with _netlink(device, 'list addresses') as (ipr, index):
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
        with _netlink(device, 'list routes') as (ipr, index):
            for family in (socket.AF_INET, socket.AF_INET6):
                for dst, message in _main_routes(ipr, family):
                    if message['type'] != _UNICAST:
                        continue
                    for oif, gateway in _next_hops(message):
                        if oif != index or gateway is None:
                            continue
                        via = ipaddress.ip_address(gateway)
                        routes.add(model.Route(dst.compressed, via.compressed,
                                               device))
        return routes

    def add_address(self, address):
        action = 'add address %s' % address.cidr
        with _netlink(address.device, action) as (ipr, index):
            with _ignore(errno.EEXIST):
                ipr.addr('add', index=index, **_address_args(address))

    def del_address(self, address):
        action = 'delete address %s' % address.cidr
        with _netlink(address.device, action) as (ipr, index):
            with _ignore(errno.EADDRNOTAVAIL):
                ipr.addr('del', index=index, **_address_args(address))

    def add_route(self, route):
        """Add the route without touching any route that is there.

        Nothing is done if exactly this route is installed already, and alone.

        :raises RouteExists: something else is installed for the destination.
        """
        action = 'add route %s via %s' % (route.dst, route.via)
        with _netlink(route.device, action) as (ipr, index):
            args = _route_args(route, index)
            look = (ipr, args, index, route.device, action)
            if _refuse_other_routes(*look):
                return
            try:
                ipr.route('add', proto=ROUTE_PROTO, **args)
            except NetlinkError as e:
                if e.code != errno.EEXIST:
                    raise
                # Somebody added a route since we looked.
                if not _refuse_other_routes(*look):
                    raise RouteExists('%s: cannot %s: %s' % (
                        route.device, action, e)) from e

    def replace_route(self, route):
        """Add the route, or overwrite what is installed for its destination.

        This takes over a route to the same destination whoever added it, also
        one on another device or without a next hop, which routes() does not
        list. Only call it when the route installed for the destination is one
        the agent owns; otherwise use add_route().
        """
        action = 'replace route %s via %s' % (route.dst, route.via)
        with _netlink(route.device, action) as (ipr, index):
            ipr.route('replace', proto=ROUTE_PROTO,
                      **_route_args(route, index))

    def del_route(self, route):
        action = 'delete route %s via %s' % (route.dst, route.via)
        with _netlink(route.device, action) as (ipr, index):
            with _ignore(errno.ESRCH):
                ipr.route('del', **_route_args(route, index))
