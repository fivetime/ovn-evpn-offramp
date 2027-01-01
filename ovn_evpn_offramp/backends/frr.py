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
"""Read and change the BGP ``network`` statements of FRR through vtysh.

Only the running configuration is changed, never the saved one: what FRR
forgets on a restart has to be added again by the caller.
"""

import ipaddress
import re
import subprocess

from ovn_evpn_offramp.backends import base

TIMEOUT = 10
# of vtysh output quoted in an exception
MAX_DETAIL = 2000

_SHOW = 'show running-config'
_UNICAST = ('address-family ipv4 unicast', 'address-family ipv6 unicast')
# FRR appends "as-notation" to the line when it is set for the instance;
# "vrf <name>" or "view <name>" would make it a non-default instance.
_ROUTER_BGP = re.compile(r'router bgp (\S+)(?: as-notation \S+)?\s*')


class FrrError(base.BackendError):
    """vtysh could not be run or did not accept a command."""


def _normalise(prefix):
    # An IPv6 zone ID may contain anything, including a newline.
    if '%' in prefix:
        raise ValueError('zone ID in prefix %r' % prefix)
    return str(ipaddress.ip_network(prefix, strict=False))


def _error_lines(output):
    return [line for line in output.splitlines()
            if line.lstrip().startswith('%')]


def _parse(running_config, bgp_as):
    """Like parse_networks, but None if the instance is not configured."""
    # asplain, or asdot if FRR is told to print AS numbers that way
    names = {str(bgp_as), '%d.%d' % (bgp_as >> 16, bgp_as & 0xffff)}
    networks = None
    in_router = in_unicast = False
    for line in running_config.splitlines():
        words = line.split()
        if not words:
            continue
        if not line[:1].isspace():
            match = _ROUTER_BGP.fullmatch(line)
            in_router = bool(match) and match.group(1) in names
            in_unicast = False
            if in_router and networks is None:
                networks = set()
        elif not in_router:
            continue
        elif words[0] == 'address-family':
            in_unicast = ' '.join(words) in _UNICAST
        elif words[0] == 'exit-address-family':
            in_unicast = False
        elif in_unicast and words[0] == 'network' and len(words) > 1:
            try:
                networks.add(_normalise(words[1]))
            except ValueError:
                pass
    return networks


def parse_networks(running_config, bgp_as):
    """Return the unicast networks of the default VRF BGP instance.

    The set is empty both for an instance without networks and for a
    configuration without the instance.
    """
    return _parse(running_config, bgp_as) or set()


def _quote(text):
    """Return the lines of vtysh output for an exception, in one line.

    The error lines go first, as the end may be cut off.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    lines.sort(key=lambda line: not line.startswith('%'))
    return '; '.join(lines)[:MAX_DETAIL]


def _run(argv):
    return subprocess.run(argv, check=True, capture_output=True, text=True,
                          errors='replace', timeout=TIMEOUT).stdout


def _method(backend, kind, name):
    """Return the method of the backend for the kind."""
    if kind != 'announcements':
        raise ValueError('the frr backend has no %s' % kind)
    return getattr(backend, name)


class Frr(base.Backend):
    """The default VRF BGP instance ``bgp_as`` of the local FRR.

    ``run`` takes the vtysh argument vector and returns its standard output.
    Every method raises FrrError on failure.
    """

    name = 'frr'
    kinds = frozenset({'announcements'})
    capabilities = base.Capabilities()

    def __init__(self, bgp_as, run=_run):
        self.bgp_as = bgp_as
        self._run = run

    @classmethod
    def check_config(cls, conf):
        if conf.frr.bgp_as is None:
            raise ValueError('[frr] bgp_as is not set')

    @classmethod
    def from_conf(cls, conf):
        return cls(conf.frr.bgp_as)

    def list(self, kind, scope):
        return _method(self, kind, 'networks')()

    def add(self, kind, obj):
        """Announce the prefix.

        FRR does not tell whether it was announced already, so success always
        counts as created.
        """
        _method(self, kind, 'add_network')(obj)
        return True

    def replace(self, kind, obj):
        raise ValueError('the frr backend cannot replace %s' % kind)

    def remove(self, kind, obj):
        delete = _method(self, kind, 'del_network')
        try:
            delete(obj)
        except FrrError:
            # bgpd rejects the removal of what is not there. Rather than
            # rely on its wording, look whether the prefix is gone.
            try:
                gone = _normalise(obj) not in self.networks()
            except (FrrError, ValueError):
                gone = False
            if not gone:
                raise

    def networks(self):
        """Return the unicast networks of the instance.

        An empty set means that the instance has none.  A running
        configuration without the instance (bgpd not running or still
        loading, wrong ``bgp_as``) raises FrrError instead, because
        add_network would create the instance.
        """
        output = self._vtysh(_SHOW)
        networks = _parse(output, self.bgp_as)
        if networks is None:
            detail = '; '.join(_error_lines(output))[:MAX_DETAIL]
            raise FrrError('no "router bgp %d" in the running configuration%s'
                           % (self.bgp_as, detail and ': ' + detail))
        return networks

    def add_network(self, prefix):
        self._configure('network', prefix)

    def del_network(self, prefix):
        self._configure('no network', prefix)

    def _configure(self, command, prefix):
        # The prefix ends up in a vtysh command line.
        try:
            prefix = _normalise(prefix)
        except ValueError as e:
            raise FrrError('invalid prefix: %s' % e) from e
        family = 'ipv6' if ':' in prefix else 'ipv4'
        output = self._vtysh('configure terminal',
                             'router bgp %d' % self.bgp_as,
                             'address-family %s unicast' % family,
                             '%s %s' % (command, prefix))
        # vtysh often exits with status 0 after rejecting a command.
        errors = _error_lines(output)
        if errors:
            raise FrrError('vtysh rejected "%s %s": %s'
                           % (command, prefix, _quote(output)))

    def _vtysh(self, *commands):
        argv = ['vtysh']
        for command in commands:
            argv += ['-c', command]
        try:
            return self._run(argv)
        except subprocess.CalledProcessError as e:
            output = e.output or ''
            if commands == (_SHOW,):
                # A running configuration holds passwords.
                output = '\n'.join(_error_lines(output))
            raise FrrError('%s: %s' % (e, _quote(
                '%s\n%s' % (e.stderr or '', output)))) from e
        except (OSError, subprocess.SubprocessError) as e:
            raise FrrError('cannot run vtysh: %s' % e) from e
