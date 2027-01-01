# Copyright 2021 Red Hat, Inc.
# Modified for ovn-evpn-offramp.
#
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
"""Configuration options and their parsing."""

import contextlib
import io
import ipaddress

from oslo_config import cfg
from oslo_config import types
from oslo_log import log as logging

from ovn_evpn_offramp import backends
from ovn_evpn_offramp.backends import base
from ovn_evpn_offramp import model

CONF = cfg.CONF

default_opts = [
    cfg.StrOpt('mode',
               choices=['observe', 'enforce'],
               default='observe',
               mutable=True,
               help='"observe" only computes and reports the changes, '
                    '"enforce" applies them.'),
    cfg.IntOpt('reconcile_interval',
               default=60,
               min=1,
               mutable=True,
               help='Time (seconds) between full reconciliations.'),
    cfg.IntOpt('announcement_reconcile_interval',
               default=15,
               min=1,
               mutable=True,
               help='Time (seconds) between checks of the BGP announcements, '
                    'in case the routing daemon is restarted.'),
    cfg.IntOpt('removal_hold_time',
               default=30,
               min=0,
               mutable=True,
               help='Time (seconds) an object must stay unwanted before it '
                    'is removed.'),
    cfg.IntOpt('bulk_removal_hold_time',
               default=600,
               min=0,
               mutable=True,
               help='Time (seconds), on top of removal_hold_time, that every '
                    'object of a bulk removal must stay unwanted before any '
                    'of them is removed. A removal is a bulk one if it has '
                    'an address, all objects of a kind or very many '
                    'objects.'),
    cfg.ListOpt('automatic_removal',
                item_type=types.String(choices=base.KINDS),
                default=list(base.KINDS),
                mutable=True,
                help='The kinds of objects that the agent removes when they '
                     'are not wanted any more. Those of other kinds are only '
                     'reported, to be removed by hand. Empty means that '
                     'nothing is ever removed. "addresses" can only be '
                     'listed together with both others, as a pool must not '
                     'stay announced without its gateway address. Replacing '
                     'a route by another one to the same destination is a '
                     'change, which this does not prevent.'),
    cfg.StrOpt('state_file',
               default='/var/lib/ovn-evpn-offramp/state.json',
               help='File recording the objects added by the agent.'),
]

ovn_opts = [
    cfg.StrOpt('ovn_nb_connection',
               regex=r'^(tcp|ssl|unix):.+',
               help='The connection string for the OVN_Northbound OVSDB.\n'
                    'Use tcp:IP:PORT for TCP connection.\n'
                    'Use unix:FILE for unix domain socket connection.'),
    cfg.StrOpt('ovn_nb_private_key',
               help='The PEM file with private key for SSL connection to '
                    'OVN-NB-DB'),
    cfg.StrOpt('ovn_nb_certificate',
               help='The PEM file with certificate that certifies the '
                    'private key specified in ovn_nb_private_key'),
    cfg.StrOpt('ovn_nb_ca_cert',
               help='The PEM file with CA certificate that OVN should use to'
                    ' verify certificates presented to it by SSL peers'),
]

frr_opts = [
    cfg.IntOpt('bgp_as',
               min=1,
               max=4294967295,
               help='AS number of the BGP router in the FRR configuration.'),
]

# The option that names the backend of each kind of object.
BACKEND_OPTIONS = {'addresses': 'address_backend',
                   'routes': 'route_backend',
                   'announcements': 'announcement_backend'}

offramp_opts = [
    cfg.StrOpt('address_backend',
               default='kernel',
               help='The backend that configures the gateway addresses.'),
    cfg.StrOpt('route_backend',
               default='kernel',
               help='The backend that configures the tenant routes.'),
    cfg.StrOpt('announcement_backend',
               default='frr',
               help='The backend that configures the BGP announcements.'),
    cfg.ListOpt('external_network_devices',
                default=[],
                mutable=True,
                help='List of <network>:<device> entries: the external '
                     'network (name of the Logical_Switch in the OVN NB '
                     'database) and the gateway device attached to it.'),
    cfg.ListOpt('public_ipv6_prefixes',
                default=[],
                mutable=True,
                help='Public (global unicast) IPv6 ranges you hand out to '
                     'tenants: a tenant subnet gets a route on the gateway '
                     'only if it lies inside one of them. IPv4 and unique '
                     'local (ULA) ranges are rejected. Empty means no '
                     'tenant route is added.'),
    cfg.ListOpt('allowed_pool_prefixes',
                default=[],
                mutable=True,
                help='Networks the address pools must belong to. Empty means '
                     'the OVN NB database is trusted.'),
    cfg.ListOpt('static_gateway_addresses',
                default=[],
                mutable=True,
                help='List of <gateway address>/<prefix length>:<device> '
                     'entries for address pools that the OVN NB database '
                     'does not show, such as pools only used by floating '
                     'IPs.'),
    cfg.ListOpt('protected_prefixes',
                default=[],
                mutable=True,
                help='Networks never to be touched (underlay, uplinks). '
                     'Any address or route overlapping them is rejected.'),
    cfg.ListOpt('aggregate_announcements',
                default=[],
                mutable=True,
                help='Prefixes that you announce yourself, with "network" '
                     'statements in the FRR configuration, in place of those '
                     'of the address pools in them. A pool that equals or '
                     'lies inside one of them is not announced by the agent '
                     'while there is a statement for exactly that prefix '
                     'that the agent has not added. The agent never adds or '
                     'removes the statement itself. A default route is '
                     'rejected.'),
]


def register_opts(conf=None):
    conf = CONF if conf is None else conf
    conf.register_opts(default_opts)
    conf.register_opts(ovn_opts, 'ovn')
    conf.register_opts(offramp_opts, 'offramp')
    conf.register_opts(frr_opts, 'frr')


def init(argv, conf=None):
    conf = CONF if conf is None else conf
    conf(args=argv, project='ovn-evpn-offramp')


def read_again(conf):
    """Read the configuration files of conf anew, without changing conf.

    :returns: a ConfigOpts with all options that have been checked to have
              valid values.
    :raises Exception: if anything in the files is wrong.
    """
    fresh = cfg.ConfigOpts()
    register_opts(fresh)
    logging.register_options(fresh)
    args = []
    for option in ('config_file', 'config_dir'):
        for path in conf[option] or ():
            args += ['--' + option.replace('_', '-'), path]
    output = io.StringIO()
    try:
        # oslo.config prints what is wrong with an option that could also be
        # given on the command line, and exits.
        with contextlib.redirect_stderr(output):
            init(args, fresh)
    except SystemExit as e:
        raise ValueError(' '.join(output.getvalue().split())) from e
    # A value is only checked when it is read.
    for value in fresh.values():
        if isinstance(value, cfg.ConfigOpts.GroupAttr):
            dict(value)
    return fresh


def _entries(values):
    return [value.strip() for value in values if value.strip()]


def _bad_entry(option, entry, reason):
    return ValueError('invalid entry "%s" in [offramp] %s: %s'
                      % (entry, option, reason))


def _parse_external_network_devices(values):
    devices = {}
    for entry in _entries(values):
        network, _, device = entry.rpartition(':')
        network, device = network.strip(), device.strip()
        if not network or not device:
            raise _bad_entry('external_network_devices', entry,
                             'expected <network>:<device>')
        if devices.setdefault(network, device) != device:
            raise _bad_entry('external_network_devices', entry,
                             'the network is already mapped to %s'
                             % devices[network])
    return devices


def _parse_prefixes(option, values):
    prefixes = []
    for entry in _entries(values):
        try:
            prefixes.append(ipaddress.ip_network(entry))
        except ValueError as e:
            raise _bad_entry(option, entry, e) from e
    return tuple(prefixes)


# Tenant subnets get a route only when they are global unicast IPv6: unique
# local (fc00::/7) and other ranges are never routed by the gateway, whoever
# lists them.
GLOBAL_UNICAST = ipaddress.ip_network('2000::/3')


def _parse_public_ipv6_prefixes(values):
    prefixes = _parse_prefixes('public_ipv6_prefixes', values)
    for prefix in prefixes:
        if prefix.version != 6 or not prefix.subnet_of(GLOBAL_UNICAST):
            raise _bad_entry('public_ipv6_prefixes', prefix,
                             'not global unicast IPv6 (%s)' % GLOBAL_UNICAST)
    return prefixes


def _parse_aggregate_announcements(values):
    prefixes = _parse_prefixes('aggregate_announcements', values)
    for prefix in prefixes:
        if not prefix.prefixlen:
            raise _bad_entry('aggregate_announcements', prefix,
                             'a default route is no aggregate of pools')
    return tuple(dict.fromkeys(prefixes))


def _parse_static_gateway_addresses(values):
    addresses = []
    for entry in _entries(values):
        # IPv6 addresses contain colons, the device is after the last one.
        cidr, _, device = entry.rpartition(':')
        cidr, device = cidr.strip(), device.strip()
        if '/' not in cidr or not device or '/' in device:
            raise _bad_entry('static_gateway_addresses', entry,
                             'expected <address>/<prefix length>:<device>')
        try:
            iface = ipaddress.ip_interface(cidr)
        except ValueError as e:
            raise _bad_entry('static_gateway_addresses', entry, e) from e
        network = iface.network
        # /31, /32, /127 and /128 have no network or broadcast address.
        if network.num_addresses > 2 and (
                iface.ip == network.network_address or
                (iface.version == 4 and
                 iface.ip == network.broadcast_address)):
            raise _bad_entry('static_gateway_addresses', entry,
                             'not a host address of its network')
        addresses.append(model.Address(device, iface.compressed))
    return tuple(addresses)


def load_automatic_removal(conf):
    """Return the kinds of objects that may be removed automatically.

    :raises ValueError: naming the option, if they cannot be combined.
    """
    kinds = frozenset(conf.automatic_removal)
    reason = base.removal_error(kinds)
    if reason:
        raise ValueError('[DEFAULT] automatic_removal: %s' % reason)
    return kinds


def selected_backends(conf):
    """Return the configured backend class for each kind of object.

    :raises ValueError: naming the option whose backend is not registered,
                        does not serve the kind, or does not list it per
                        device although it is managed like that, or the other
                        way round.
    """
    selected = {}
    for kind in base.KINDS:
        option = BACKEND_OPTIONS[kind]
        try:
            cls = backends.get_class(conf.offramp[option])
        except ValueError as e:
            raise ValueError('[offramp] %s: %s' % (option, e)) from e
        if kind not in cls.kinds:
            raise ValueError('[offramp] %s: the %s backend has no %s'
                             % (option, cls.name, kind))
        reason = base.scope_error(cls, kind)
        if reason:
            raise ValueError('[offramp] %s: %s' % (option, reason))
        selected[kind] = cls
    return selected


def load_settings(conf):
    """Parse the ``[offramp]`` options.

    :raises ValueError: naming the entry that cannot be parsed, or if there
                        is no device to manage.
    """
    offramp = conf.offramp
    settings = model.Settings(
        external_network_devices=_parse_external_network_devices(
            offramp.external_network_devices),
        public_ipv6_prefixes=_parse_public_ipv6_prefixes(
            offramp.public_ipv6_prefixes),
        allowed_pool_prefixes=_parse_prefixes('allowed_pool_prefixes',
                                              offramp.allowed_pool_prefixes),
        protected_prefixes=_parse_prefixes('protected_prefixes',
                                           offramp.protected_prefixes),
        static_gateway_addresses=_parse_static_gateway_addresses(
            offramp.static_gateway_addresses),
        aggregate_announcements=_parse_aggregate_announcements(
            offramp.aggregate_announcements))
    if not (settings.external_network_devices or
            settings.static_gateway_addresses):
        raise ValueError('[offramp] external_network_devices and '
                         'static_gateway_addresses are both empty, there is '
                         'nothing to manage')
    return settings
