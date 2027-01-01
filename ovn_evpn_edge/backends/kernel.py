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
from pyroute2.netlink.exceptions import NetlinkDecodeError
from pyroute2.netlink.exceptions import NetlinkError

from ovn_evpn_edge.backends import base
from ovn_evpn_edge import model

# Protocol number of the routes the agent adds, so that "ip route show proto"
# tells them apart from the others.
ROUTE_PROTO = 201

_MAIN_TABLE = 254
_SCOPE_UNIVERSE = 0
_UNICAST = 1
_IFA_F_SECONDARY = 0x01
_ROUTE_TYPES = {1: 'unicast', 6: 'blackhole', 7: 'unreachable',
                8: 'prohibit'}


class KernelError(base.BackendError):
    """The kernel could not be read or changed."""


class DeviceNotFound(KernelError, base.ScopeNotFound):
    """The device does not exist."""


class RouteExists(KernelError, base.Conflict):
    """Another route to the destination is in the way."""


@contextlib.contextmanager
def _netlink(device, action):
    """Open netlink and look the device up.

    Netlink and operating system errors leave this block as KernelError, with
    a message built from the device and the action.

    :returns: the IPRoute object and the index of the device.
    """
    try:
        with pyroute2.IPRoute() as ipr:
            indexes = ipr.link_lookup(ifname=device)
            if not indexes:
                raise DeviceNotFound('%s: no such device' % device)
            yield ipr, indexes[0]
    except (NetlinkError, NetlinkDecodeError, OSError) as e:
        # NetlinkDecodeError keeps the cause in an attribute only.
        message = '%s: cannot %s: %s' % (device, action,
                                         getattr(e, 'exception', e))
        # The device went away after the lookup.
        if isinstance(e, NetlinkError) and e.code == errno.ENODEV:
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


def _interfaces(ipr, index, **filters):
    """Yield (interface, message) for the addresses of a device."""
    for message in ipr.get_addr(index=index, **filters):
        # IFA_ADDRESS is the peer on a point-to-point address.
        ip = (message.get_attr('IFA_LOCAL') or
              message.get_attr('IFA_ADDRESS'))
        yield ipaddress.ip_interface(
            '%s/%d' % (ip, message['prefixlen'])), message


def _promotes_secondaries(device):
    for name in ('all', device):
        with open('/proc/sys/net/ipv4/conf/%s/promote_secondaries'
                  % name) as f:
            if int(f.read()):
                return True
    return False


def _lost_secondaries(ipr, index, iface):
    """Return the addresses the kernel would delete along with iface."""
    primary = False
    secondaries = []
    for other, message in _interfaces(ipr, index, family=socket.AF_INET):
        secondary = message['flags'] & _IFA_F_SECONDARY
        if other == iface:
            primary = not secondary
        # The kernel compares the peer address, where there is one.
        elif (secondary and
              message['prefixlen'] == iface.network.prefixlen and
              ipaddress.ip_address(message.get_attr('IFA_ADDRESS'))
              in iface.network):
            secondaries.append(other.compressed)
    return secondaries if primary else []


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


def _routes_to(ipr, args):
    """Return the main-table routes to exactly the destination in args."""
    wanted = ipaddress.ip_network(args['dst'])
    return [message
            for dst, message in _main_routes(ipr, args['family'])
            if dst == wanted]


def _is_single_path(message, index):
    """Whether the message is a route through one next hop on the device."""
    return (message['type'] == _UNICAST and
            not message.get_attr('RTA_MULTIPATH') and
            message.get_attr('RTA_OIF') == index and
            message.get_attr('RTA_GATEWAY') is not None)


def _is_route(message, index, via):
    """Whether the message is the single-path route through via."""
    return (_is_single_path(message, index) and
            ipaddress.ip_address(message.get_attr('RTA_GATEWAY')) ==
            ipaddress.ip_address(via))


def _metric(message):
    return message.get_attr('RTA_PRIORITY') or 0


def _device_name(ipr, index):
    """Name a device for an error message; it may be gone by now."""
    try:
        return ipr.get_links(index)[0].get_attr('IFLA_IFNAME')
    except (NetlinkError, IndexError):
        return '#%d' % index


def _describe(ipr, message):
    """Describe a route message for an error message."""
    words = [_ROUTE_TYPES.get(message['type'], 'type %d' % message['type'])]
    for oif, gateway in _next_hops(message):
        if gateway is not None:
            words.append('via %s' % gateway)
        if oif is not None:
            words.append('dev %s' % _device_name(ipr, oif))
    words.append('proto %d metric %d' % (message['proto'], _metric(message)))
    return ' '.join(words)


def _route_exists(ipr, device, action, existing):
    return RouteExists('%s: cannot %s, there is: %s' % (
        device, action, ', '.join(_describe(ipr, m) for m in existing)))


def _refuse_other_routes(ipr, args, index, device, action):
    """Look at the main-table routes to the destination of a route to add.

    Every one counts, whatever its device, type, metric or protocol: a route
    beside somebody else's takes its traffic if its metric is lower.

    :returns: True if the route to add is there, and nothing else; False if
              the destination has no route.
    :raises RouteExists: there is any other route.
    """
    existing = _routes_to(ipr, args)
    if not existing:
        return False
    if len(existing) == 1 and _is_route(existing[0], index, args['gateway']):
        return True
    raise _route_exists(ipr, device, action, existing)


def _next_hops(message):
    """Return the (device index, gateway) pairs of a route message."""
    paths = message.get_attr('RTA_MULTIPATH')
    if paths:
        return [(path['oif'], path.get_attr('RTA_GATEWAY')) for path in paths]
    return [(message.get_attr('RTA_OIF'), message.get_attr('RTA_GATEWAY'))]


def _method(backend, kind, addresses, routes):
    """Return the method of the backend that serves the kind."""
    if kind == 'addresses':
        return getattr(backend, addresses)
    if kind == 'routes':
        return getattr(backend, routes)
    raise ValueError('the kernel backend has no %s' % kind)


class Kernel(base.Backend):
    """The addresses and routes of the kernel, one device at a time.

    Every method raises KernelError if the kernel cannot do what is asked,
    and its subclass DeviceNotFound if the device does not exist.
    """

    name = 'kernel'
    kinds = frozenset({'addresses', 'routes'})
    capabilities = base.Capabilities(replace=frozenset({'routes'}),
                                     scoped=kinds)

    def list(self, kind, scope):
        return _method(self, kind, 'addresses', 'routes')(scope)

    def add(self, kind, obj):
        return _method(self, kind, 'add_address', 'add_route')(obj)

    def replace(self, kind, obj):
        if kind not in self.capabilities.replace:
            raise ValueError('the kernel backend cannot replace %s' % kind)
        return self.replace_route(obj)

    def remove(self, kind, obj):
        _method(self, kind, 'del_address', 'del_route')(obj)

    def addresses(self, device):
        """Return the global addresses of the device."""
        addresses = set()
        with _netlink(device, 'list addresses') as (ipr, index):
            for iface, message in _interfaces(ipr, index):
                if message['scope'] != _SCOPE_UNIVERSE:
                    continue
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
        """Add the address. Nothing is done if it is there already.

        :returns: True if this call added it, False if it was there.
        :raises KernelError: also if the address is on the device with another
                             prefix length.
        """
        action = 'add address %s' % address.cidr
        with _netlink(address.device, action) as (ipr, index):
            args = _address_args(address)
            try:
                ipr.addr('add', index=index, **args)
            except NetlinkError as e:
                if e.code != errno.EEXIST:
                    raise
                wanted = ipaddress.ip_interface(address.cidr)
                found = [iface for iface, _ in _interfaces(ipr, index)
                         if iface.ip == wanted.ip]
                if wanted not in found:
                    raise KernelError('%s: cannot %s, there is: %s' % (
                        address.device, action,
                        ', '.join(i.compressed for i in found) or e)) from e
                return False
            return True

    def del_address(self, address):
        """Delete the address. Nothing is done if it is not there.

        As always when an address goes, the kernel also drops the routes that
        depend on it, whoever added them. Other addresses are never dropped:

        :raises KernelError: deleting this IPv4 primary address would delete
                             its secondaries too (promote_secondaries is off).
        """
        action = 'delete address %s' % address.cidr
        with _netlink(address.device, action) as (ipr, index):
            iface = ipaddress.ip_interface(address.cidr)
            if iface.version == 4:
                lost = _lost_secondaries(ipr, index, iface)
                if lost and not _promotes_secondaries(address.device):
                    raise KernelError(
                        '%s: cannot %s, promote_secondaries is off and this '
                        'would also delete %s'
                        % (address.device, action, ', '.join(lost)))
            with _ignore(errno.EADDRNOTAVAIL):
                ipr.addr('del', index=index, **_address_args(address))

    def add_route(self, route):
        """Add the route without touching any route that is there.

        Nothing is done if exactly this route is installed already, and alone.

        :returns: True if this call added it, False if it was there.
        :raises RouteExists: something else is installed for the destination.
        """
        action = 'add route %s via %s' % (route.dst, route.via)
        with _netlink(route.device, action) as (ipr, index):
            args = _route_args(route, index)
            look = (ipr, args, index, route.device, action)
            if _refuse_other_routes(*look):
                return False
            try:
                ipr.route('add', proto=ROUTE_PROTO, **args)
            except NetlinkError as e:
                if e.code != errno.EEXIST:
                    raise
                # Somebody added a route since we looked.
                if not _refuse_other_routes(*look):
                    raise RouteExists('%s: cannot %s: %s' % (
                        route.device, action, e)) from e
                return False
            return True

    def replace_route(self, route):
        """Add the route, or change the next hop of the one the agent owns.

        The route installed for the destination is only replaced if it is the
        only one, has one next hop on the device and has our protocol number.
        Nothing is done if it is exactly this route already, whoever added it.

        :returns: True if this call added or changed it, False if it was there.
        :raises RouteExists: any other route to the destination is installed.
        """
        action = 'replace route %s via %s' % (route.dst, route.via)
        with _netlink(route.device, action) as (ipr, index):
            args = _route_args(route, index)
            existing = _routes_to(ipr, args)
            if not existing:
                # Exclusive, should somebody add one since we looked.
                ipr.route('add', proto=ROUTE_PROTO, **args)
            elif (len(existing) == 1 and
                  _is_route(existing[0], index, route.via)):
                return False
            elif (len(existing) == 1 and
                  existing[0]['proto'] == ROUTE_PROTO and
                  _is_single_path(existing[0], index)):
                # Another metric would add a route instead of replacing it.
                ipr.route('replace', proto=ROUTE_PROTO,
                          priority=_metric(existing[0]), **args)
            else:
                raise _route_exists(ipr, route.device, action, existing)
            return True

    def del_route(self, route):
        """Delete the route the agent added.

        Only a route with our protocol number and exactly this destination,
        single next hop and device is deleted. Anything else is left alone.
        """
        action = 'delete route %s via %s' % (route.dst, route.via)
        with _netlink(route.device, action) as (ipr, index):
            args = _route_args(route, index)
            # The kernel matches a delete request loosely, so look first.
            for message in _routes_to(ipr, args):
                if (message['proto'] == ROUTE_PROTO and
                        _is_route(message, index, route.via)):
                    with _ignore(errno.ESRCH):
                        ipr.route('del', proto=ROUTE_PROTO,
                                  priority=_metric(message), **args)
