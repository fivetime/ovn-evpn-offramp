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
"""Read, write and watch the addresses and routes of devices over netlink."""

import collections
import contextlib
import errno
import ipaddress
import logging
import socket
import threading
import time
import typing

import pyroute2
from pyroute2.netlink.exceptions import NetlinkDecodeError
from pyroute2.netlink.exceptions import NetlinkError
from pyroute2.netlink import rtnl

from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp import model

LOG = logging.getLogger(__name__)

# Protocol number of the routes the agent adds, so that "ip route show proto"
# tells them apart from the others.
ROUTE_PROTO = 201

_MAIN_TABLE = 254
_SCOPE_UNIVERSE = 0
_UNICAST = 1
_IFA_F_SECONDARY = 0x01
_ROUTE_TYPES = {1: 'unicast', 6: 'blackhole', 7: 'unreachable',
                8: 'prohibit'}

_WATCH_GROUPS = (rtnl.RTMGRP_LINK |
                 rtnl.RTMGRP_IPV4_IFADDR | rtnl.RTMGRP_IPV6_IFADDR |
                 rtnl.RTMGRP_IPV4_ROUTE | rtnl.RTMGRP_IPV6_ROUTE)
_LINK_MESSAGES = (rtnl.RTM_NEWLINK, rtnl.RTM_DELLINK)
_ADDRESS_MESSAGES = (rtnl.RTM_NEWADDR, rtnl.RTM_DELADDR)
_ROUTE_MESSAGES = (rtnl.RTM_NEWROUTE, rtnl.RTM_DELROUTE)
_ROUTES = frozenset({'routes'})
_ADDRESSES_AND_ROUTES = frozenset({'addresses', 'routes'})
# Seconds after which the watcher looks whether it has to end.
_POLL_INTERVAL = 0.5
# Seconds to wait before subscribing again after an error. It doubles with
# every error, up to the maximum, until a subscription has lasted for
# _STABLE_AFTER seconds.
_RETRY_INTERVAL = 1.0
_RETRY_MAX = 60.0
_STABLE_AFTER = 60.0
# Seconds to wait for the thread to end.
_STOP_TIMEOUT = 2
# Bytes, and the socket option that sets them beyond the limit of the system;
# the socket module does not have it.
_RECEIVE_BUFFER = 64 * 1024 * 1024
_SO_RCVBUFFORCE = 33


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


def _in_main_table(message):
    return (message.get_attr('RTA_TABLE') or message['table']) == _MAIN_TABLE


def _main_routes(ipr, family):
    """Yield (destination network, message) for the main table."""
    unspecified = '0.0.0.0' if family == socket.AF_INET else '::'
    for message in ipr.get_routes(family=family):
        if not _in_main_table(message):
            continue
        # A default route carries no destination.
        yield ipaddress.ip_network('%s/%d' % (
            message.get_attr('RTA_DST') or unspecified,
            message['dst_len']), strict=False), message


class _Installed(typing.NamedTuple):
    """What matters of a route that is there, without its destination.

    The messages of a large table would take a lot of memory.
    """

    type: int
    proto: int
    metric: int
    multipath: bool
    # (device index, gateway) pairs
    next_hops: tuple

    @classmethod
    def parse(cls, message):
        return cls(message['type'], message['proto'],
                   message.get_attr('RTA_PRIORITY') or 0,
                   bool(message.get_attr('RTA_MULTIPATH')),
                   tuple(_next_hops(message)))


def _routes_to(ipr, args):
    """Return the main-table routes to exactly the destination in args."""
    wanted = ipaddress.ip_network(args['dst'])
    return [_Installed.parse(message)
            for dst, message in _main_routes(ipr, args['family'])
            if dst == wanted]


class _Table:
    """The main table of a family, as it was when this was created."""

    def __init__(self, ipr, family):
        self._routes = collections.defaultdict(list)
        for dst, message in _main_routes(ipr, family):
            self._routes[dst].append(_Installed.parse(message))
        # Destinations that may have changed since.
        self.outdated = set()

    def routes_to(self, dst):
        return self._routes.get(dst, [])


def _is_single_path(route, index):
    """Whether this is a route through one next hop on the device."""
    if route.type != _UNICAST or route.multipath:
        return False
    (oif, gateway), = route.next_hops
    return oif == index and gateway is not None


def _is_route(route, index, via):
    """Whether this is the single-path route through via."""
    return (_is_single_path(route, index) and
            ipaddress.ip_address(route.next_hops[0][1]) ==
            ipaddress.ip_address(via))


def _device_name(ipr, index):
    """Name a device for an error message; it may be gone by now."""
    try:
        return ipr.get_links(index)[0].get_attr('IFLA_IFNAME')
    except (NetlinkError, IndexError):
        return '#%d' % index


def _describe(ipr, route):
    """Describe an installed route for an error message."""
    words = [_ROUTE_TYPES.get(route.type, 'type %d' % route.type)]
    for oif, gateway in route.next_hops:
        if gateway is not None:
            words.append('via %s' % gateway)
        if oif is not None:
            words.append('dev %s' % _device_name(ipr, oif))
    words.append('proto %d metric %d' % (route.proto, route.metric))
    return ' '.join(words)


def _route_exists(ipr, device, action, existing):
    return RouteExists('%s: cannot %s, there is: %s' % (
        device, action, ', '.join(_describe(ipr, r) for r in existing)))


def _refuse_other_routes(routes_to, ipr, args, index, device, action):
    """Look at the main-table routes to the destination of a route to add.

    Every one counts, whatever its device, type, metric or protocol: a route
    beside somebody else's takes its traffic if its metric is lower.

    :param routes_to: called with ipr and args, returns these routes.
    :returns: True if the route to add is there, and nothing else; False if
              the destination has no route.
    :raises RouteExists: there is any other route.
    """
    existing = routes_to(ipr, args)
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


class _Watcher:
    """A thread that tells when somebody changes a configured device.

    It only filters what the kernel reports and never looks at addresses or
    routes itself. See Backend.watch() for the parameters.
    """

    def __init__(self, notify, devices, clock=time.monotonic, wait=None):
        self._notify = notify
        self._devices = devices
        self._clock = clock
        # The device names by index: only messages about a link have the name,
        # and that of a renamed device has the new one.
        self._names = {}
        # Which of the two functions have failed when last called.
        self._failing = set()
        # Whether there was an error since a subscription was last stable, and
        # how long to wait after the next one.
        self._disturbed = False
        self._delay = _RETRY_INTERVAL
        self._tried = threading.Event()
        self._stopping = threading.Event()
        # stop() ends this wait.
        self._wait = self._stopping.wait if wait is None else wait
        self._thread = threading.Thread(target=self._run, name='kernel-watch',
                                        daemon=True)

    def start(self):
        """Start the thread and wait until it has tried to subscribe.

        Unless that has failed, no later change is missed.
        """
        self._thread.start()
        self._tried.wait()

    def stop(self):
        """End the thread."""
        self._stopping.set()
        self._thread.join(_STOP_TIMEOUT)
        if self._thread.is_alive():
            LOG.warning('the thread that watches the kernel has not ended '
                        'after %s seconds', _STOP_TIMEOUT)

    def _run(self):
        lost = False
        while not self._stopping.is_set():
            try:
                with pyroute2.IPRSocket() as sock:
                    self._enlarge_buffer(sock)
                    sock.bind(_WATCH_GROUPS)
                    sock.socket.settimeout(_POLL_INTERVAL)
                    # After bind(), so that no later name is missed.
                    self._names = dict(socket.if_nameindex())
                    self._tried.set()
                    if lost:
                        lost = False
                        self._send(_ADDRESSES_AND_ROUTES)
                    self._receive(sock)
            except Exception as e:
                lost = True
                self._tried.set()
                self._back_off(e)

    @staticmethod
    def _enlarge_buffer(sock):
        """Make an overflow less likely, if that is allowed."""
        try:
            sock.socket.setsockopt(socket.SOL_SOCKET, _SO_RCVBUFFORCE,
                                   _RECEIVE_BUFFER)
        except OSError as e:
            LOG.debug('cannot enlarge the netlink receive buffer: %s', e)

    def _back_off(self, error):
        """Wait before subscribing again, longer after every error.

        Each new subscription makes the agent list everything, which may take
        so long that the next one overflows as well.
        """
        if not self._disturbed:
            self._disturbed = True
            LOG.warning('some changes in the kernel are not noticed at the '
                        'moment, subscribing again: %s: %s',
                        type(error).__name__, error,
                        # Others are not expected from netlink.
                        exc_info=(None if isinstance(
                            error, (OSError, NetlinkError)) else error))
        delay = self._delay
        self._delay = min(2 * delay, _RETRY_MAX)
        self._wait(delay)

    def _receive(self, sock):
        """Handle messages until told to stop; errors raise."""
        since = self._clock()
        while not self._stopping.is_set():
            if self._disturbed and self._clock() - since >= _STABLE_AFTER:
                self._disturbed = False
                self._delay = _RETRY_INTERVAL
                LOG.info('changes in the kernel are noticed again')
            try:
                messages = sock.get()
            except TimeoutError:
                continue
            for message in messages:
                kinds = self._affected(message)
                if kinds:
                    self._send(kinds)

    def _call(self, name, function, *args):
        """Call a function of the agent; log the first of its failures.

        :returns: its result, None if it has failed.
        """
        try:
            result = function(*args)
        except Exception:
            if name not in self._failing:
                self._failing.add(name)
                LOG.exception('cannot handle changes in the kernel, %s has '
                              'failed', name)
            return None
        self._failing.discard(name)
        return result

    def _send(self, kinds):
        self._call('notify', self._notify, kinds)

    def _configured(self):
        """Return the names of the configured devices, none on failure."""
        return self._call('devices', lambda: frozenset(self._devices())) or ()

    def _affected(self, message):
        """Return the kinds that may need a repair after this change."""
        message_type = message['header']['type']
        if message_type in _LINK_MESSAGES:
            names = self._update_names(message, message_type)
            if not names.isdisjoint(self._configured()):
                return _ADDRESSES_AND_ROUTES
        elif message_type in _ADDRESS_MESSAGES:
            if self._names.get(message['index']) in self._configured():
                return _ADDRESSES_AND_ROUTES
        elif message_type in _ROUTE_MESSAGES and _in_main_table(message):
            if message['proto'] == ROUTE_PROTO:
                return _ROUTES
            names = {self._names.get(oif) for oif, _ in _next_hops(message)}
            if not names.isdisjoint(self._configured()):
                return _ROUTES
        return None

    def _update_names(self, message, message_type):
        """Return the names of a link, before and after the change."""
        index = message['index']
        name = message.get_attr('IFLA_IFNAME')
        names = {self._names.get(index), name}
        if message_type == rtnl.RTM_NEWLINK:
            # Not every message about a link has its name.
            if name is not None:
                self._names[index] = name
        # A port that leaves a bridge is also reported as a deleted link.
        elif message['family'] != socket.AF_BRIDGE:
            self._names.pop(index, None)
        return names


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
                                     scoped=kinds, notifies=True)

    def __init__(self):
        self._watcher = None
        # The tables read so far by family, None outside of a batch.
        self._tables = None

    @contextlib.contextmanager
    def batch(self):
        """Read the main table once for all routes that are added in it.

        The kernel never overwrites a route for an add. Changing and deleting
        one always look again.
        """
        self._tables = {}
        try:
            yield
        finally:
            self._tables = None

    def _known_routes_to(self, ipr, args):
        """Like _routes_to(), but within a batch as of its first call.

        What this object may have changed since is looked up again.
        """
        if self._tables is None:
            return _routes_to(ipr, args)
        family, dst = args['family'], ipaddress.ip_network(args['dst'])
        table = self._tables.get(family)
        if table is None or dst in table.outdated:
            table = self._tables[family] = _Table(ipr, family)
        return table.routes_to(dst)

    def _outdate_route(self, args):
        """To be called before a route to this destination is changed."""
        if self._tables and args['family'] in self._tables:
            self._tables[args['family']].outdated.add(
                ipaddress.ip_network(args['dst']))

    def _outdate_all(self):
        """To be called before an address is changed: routes depend on it."""
        if self._tables:
            self._tables.clear()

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

    def watch(self, notify, devices):
        """Report changes that concern the configured devices, from a thread.

        The own changes of the agent are reported as well.

        :raises RuntimeError: if called a second time.
        """
        if self._watcher is not None:
            raise RuntimeError('the kernel is being watched already')
        self._watcher = _Watcher(notify, devices)
        self._watcher.start()

    def close(self):
        if self._watcher is not None:
            self._watcher.stop()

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
            network = ipaddress.ip_interface(address.cidr).network
            if network.version == 4 and network.prefixlen < 31:
                # As "ip address add ... brd +" and systemd-networkd do.
                args['broadcast'] = network.broadcast_address.compressed
            self._outdate_all()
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
            self._outdate_all()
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
            look = (self._known_routes_to, ipr, args, index, route.device,
                    action)
            if _refuse_other_routes(*look):
                return False
            self._outdate_route(args)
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
            self._outdate_route(args)
            # Unlike an add, a replace takes the place of whatever is there,
            # so what was read earlier in the batch is not good enough.
            existing = _routes_to(ipr, args)
            if not existing:
                # Exclusive, should somebody add one since we looked.
                ipr.route('add', proto=ROUTE_PROTO, **args)
            elif (len(existing) == 1 and
                  _is_route(existing[0], index, route.via)):
                return False
            elif (len(existing) == 1 and
                  existing[0].proto == ROUTE_PROTO and
                  _is_single_path(existing[0], index)):
                # Another metric would add a route instead of replacing it.
                ipr.route('replace', proto=ROUTE_PROTO,
                          priority=existing[0].metric, **args)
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
            self._outdate_route(args)
            # The kernel matches a delete request loosely, so look first.
            for installed in _routes_to(ipr, args):
                if (installed.proto == ROUTE_PROTO and
                        _is_route(installed, index, route.via)):
                    with _ignore(errno.ESRCH):
                        ipr.route('del', proto=ROUTE_PROTO,
                                  priority=installed.metric, **args)
