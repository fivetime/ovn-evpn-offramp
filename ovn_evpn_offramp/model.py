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
"""Data types of the agent and the derivation of the desired state."""

import collections
import dataclasses
import ipaddress
import itertools


@dataclasses.dataclass(frozen=True)
class Address:
    """An address with its prefix length on a device."""

    device: str
    cidr: str


@dataclasses.dataclass(frozen=True)
class Route:
    """A route to ``dst`` through the next hop ``via`` on a device."""

    dst: str
    via: str
    device: str


@dataclasses.dataclass(frozen=True)
class Settings:
    """The parsed ``[offramp]`` configuration.

    The ``*_prefixes`` tuples hold ``ipaddress`` network objects.
    """

    external_network_devices: dict[str, str]
    public_ipv6_prefixes: tuple
    allowed_pool_prefixes: tuple
    protected_prefixes: tuple
    static_gateway_addresses: tuple[Address, ...]
    aggregate_announcements: tuple = ()


@dataclasses.dataclass(frozen=True)
class StaticRoute:
    """A Logical_Router_Static_Route row."""

    ip_prefix: str
    nexthop: str
    is_ext_gw: bool


@dataclasses.dataclass(frozen=True)
class RouterPort:
    """A Logical_Router_Port row."""

    name: str
    networks: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class Router:
    """A Logical_Router row with the rows it references."""

    name: str
    ports: tuple[RouterPort, ...]
    static_routes: tuple[StaticRoute, ...]


@dataclasses.dataclass(frozen=True)
class Snapshot:
    """The part of the OVN NB database the agent looks at.

    ``port_switches`` maps the name of every router port attached to a
    Logical_Switch to the name of that switch.
    """

    routers: tuple[Router, ...]
    port_switches: dict[str, str]


@dataclasses.dataclass(frozen=True)
class Desired:
    """What the gateway should have.

    ``announcements`` are the prefixes of the address pools to announce over
    BGP; ``problems`` describes what was left out because it is wrong or
    unsafe. ``contested`` holds the routes that would be in ``routes`` if no
    other router claimed an overlapping network: they are not to be added,
    but a claim of somebody else is no reason to remove one either.
    """

    addresses: frozenset[Address]
    routes: frozenset[Route]
    announcements: frozenset[str]
    problems: tuple[str, ...]
    contested: frozenset[Route] = frozenset()


def _parse_interfaces(port, problems):
    """Return the networks of a router port, without link-local ones."""
    interfaces = []
    if not port.networks:
        problems.add('router port %s: no networks' % port.name)
    for value in port.networks:
        try:
            iface = ipaddress.ip_interface(value)
        except ValueError:
            problems.add('router port %s: invalid network "%s"'
                         % (port.name, value))
            continue
        if not iface.is_link_local:
            interfaces.append(iface)
    return interfaces


def _parse_gateways(router, problems):
    """Return the next hops of the external gateway routes of a router."""
    gateways = []
    for route in router.static_routes:
        if not route.is_ext_gw:
            continue
        try:
            gateway = ipaddress.ip_address(route.nexthop)
        except ValueError:
            problems.add('router %s: invalid next hop "%s"'
                         % (router.name, route.nexthop))
            continue
        if not gateway.is_link_local:
            gateways.append(gateway)
    return gateways


def _within(network, prefixes):
    return any(network.version == prefix.version and
               network.subnet_of(prefix) for prefix in prefixes)


def _overlapping(network, prefixes):
    return any(network.overlaps(prefix) for prefix in prefixes)


def _accept_pools(gateways, settings, problems):
    """Turn the gateways seen per (device, pool) into addresses.

    :returns: the addresses, the prefixes of their pools, and the
              (device, pool) pairs that were rejected.
    """
    addresses = set()
    pools = set()
    accepted = set()
    for (device, pool), found in gateways.items():
        if len(found) > 1:
            problems.add('pool %s on %s: conflicting gateway addresses %s'
                         % (pool, device,
                            ', '.join(str(g) for g in sorted(found))))
        elif (settings.allowed_pool_prefixes and
              not _within(pool, settings.allowed_pool_prefixes)):
            problems.add('pool %s on %s: not in allowed_pool_prefixes'
                         % (pool, device))
        elif _overlapping(pool, settings.protected_prefixes):
            problems.add('pool %s on %s: overlaps a protected prefix'
                         % (pool, device))
        else:
            gateway = next(iter(found))
            addresses.add(Address(device, '%s/%d' % (gateway.compressed,
                                                     pool.prefixlen)))
            pools.add(pool.compressed)
            accepted.add((device, pool))
    return addresses, pools, set(gateways) - accepted


def _accept_claims(claims, settings, pools, problems):
    """Filter the tenant networks claimed by the routers.

    :param claims: (router index, router name, network) tuples.
    :returns: the set of claims that may be routed, and the set of those that
              could be if they did not overlap a claim of another router.
    """
    candidates = []
    for claim in claims:
        _, name, network = claim
        # IPv4 tenant networks are never routed, and that is no problem.
        if network.version == 4:
            continue
        if not _within(network, settings.public_ipv6_prefixes):
            continue
        if _overlapping(network, settings.protected_prefixes):
            problems.add('router %s: tenant network %s overlaps a protected '
                         'prefix' % (name, network))
        elif _overlapping(network, pools):
            problems.add('router %s: tenant network %s overlaps an address '
                         'pool' % (name, network))
        else:
            candidates.append(claim)

    contested = set()
    for first, second in itertools.combinations(sorted(candidates), 2):
        if first[0] != second[0] and first[2].overlaps(second[2]):
            problems.add('routers %s and %s claim overlapping tenant '
                         'networks %s and %s'
                         % (first[1], second[1], first[2], second[2]))
            contested.update((first, second))
    return set(candidates) - contested, contested


def _build_routes(claims, next_hops, rejected, problems):
    """Turn claims into routes through the claiming routers.

    :param next_hops: maps a router index to an (address, device, pool) tuple.
    :param rejected: the (device, pool) pairs that no next hop may be in.
    """
    routes = set()
    for index, name, network in claims:
        if index not in next_hops:
            problems.add('router %s: no usable external IPv6 address for '
                         'tenant network %s' % (name, network))
            continue
        address, device, pool = next_hops[index]
        if (device, pool) in rejected:
            problems.add('router %s: no route for tenant network %s, the next '
                         'hop %s is in the rejected pool %s'
                         % (name, network, address, pool))
            continue
        routes.add(Route(network.compressed, address.compressed, device))
    return frozenset(routes)


def compute_desired(snap, settings):
    """Derive the desired state of the gateway from the OVN NB database.

    Only routers attached to a mapped external network are looked at. Rows
    that cannot be used are reported in the problems, never raised.
    """
    problems = set()
    gateways = collections.defaultdict(set)  # (device, pool) -> addresses
    pools = set()  # every pool seen, also the ones without a usable gateway
    claims = set()  # (router index, router name, tenant network)
    next_hops = {}  # router index -> (IPv6 address, device, pool)

    for index, router in enumerate(sorted(snap.routers,
                                          key=lambda r: r.name)):
        external = []
        internal = []
        for port in router.ports:
            device = settings.external_network_devices.get(
                snap.port_switches.get(port.name))
            if device is None:
                internal.append(port)
            else:
                external.append((port, device))
        if not external:
            continue

        router_gateways = _parse_gateways(router, problems)
        usable = []
        for port, device in external:
            for iface in _parse_interfaces(port, problems):
                pools.add(iface.network)
                for gateway in router_gateways:
                    if gateway in iface.network:
                        gateways[device, iface.network].add(gateway)
                if (iface.version == 6 and not _overlapping(
                        iface.network, settings.protected_prefixes)):
                    usable.append((iface.ip, device, iface.network))
        if usable:
            next_hops[index] = min(usable)

        for port in internal:
            for iface in _parse_interfaces(port, problems):
                claims.add((index, router.name, iface.network))

    for static in settings.static_gateway_addresses:
        iface = ipaddress.ip_interface(static.cidr)
        pools.add(iface.network)
        gateways[static.device, iface.network].add(iface.ip)

    addresses, announcements, rejected = _accept_pools(gateways, settings,
                                                       problems)
    # Also the pools without a gateway, which are not looked at there.
    rejected.update((device, pool) for _, device, pool in next_hops.values()
                    if settings.allowed_pool_prefixes and
                    not _within(pool, settings.allowed_pool_prefixes))

    accepted, contested = _accept_claims(claims, settings, pools, problems)
    routes = _build_routes(accepted, next_hops, rejected, problems)
    contested_routes = _build_routes(contested, next_hops, rejected,
                                     problems)

    return Desired(frozenset(addresses), routes, frozenset(announcements),
                   tuple(sorted(problems)), contested_routes)
