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
"""The state file: which objects on the gateway the agent added itself.

Only objects recorded here may ever be deleted, so a file that is missing
or cannot be used means that the agent owns nothing.
"""

import dataclasses
import ipaddress
import json
import os
import tempfile

from ovn_evpn_offramp import model

VERSION = 1


def _check(value, types):
    if not isinstance(value, types):
        raise ValueError('unexpected value %.80r' % (value,))
    return value


def _parse_objects(cls, items):
    fields = [field.name for field in dataclasses.fields(cls)]
    objects = set()
    for item in _check(items, list):
        _check(item, dict)
        objects.add(cls(**{name: _check(item[name], str) for name in fields}))
    return objects


def _check_values(addresses, routes, announcements):
    """Check what a hand-edited file may have wrong.

    :raises ValueError: something is not an address or network.
    """
    for address in addresses:
        ipaddress.ip_interface(address.cidr)
    for route in routes:
        dst = ipaddress.ip_network(route.dst)
        if ipaddress.ip_address(route.via).version != dst.version:
            raise ValueError('next hop of another address family in %r'
                             % (route,))
    for prefix in announcements:
        ipaddress.ip_network(prefix)


def _dump_objects(objects):
    return sorted((dataclasses.asdict(obj) for obj in objects),
                  key=lambda item: tuple(item.values()))


def _without_partial_times(data):
    """Return what save() writes, but when the partial runs took place."""
    report = dict(data['report'])
    if 'partial' in report:
        report['partial'] = {
            kinds: {**run, 'time': None}
            for kinds, run in report['partial'].items()}
    return {**data, 'report': report}


class State:
    """What the agent owns, plus what it has to remember between runs.

    ``missing_since`` maps the ``repr`` of an object to the wall clock time
    it was first seen to be unwanted. ``guard_checked`` is the time of the
    last run that evaluated the delete guards. ``report`` is the report of the
    last full run of the reconciler, with those of later partial runs under
    ``partial``, and has to be JSON serialisable. ``load_error`` says why
    :meth:`load` could not use an existing file.
    """

    def __init__(self, path):
        self.path = path
        self.addresses = set()
        self.routes = set()
        self.announcements = set()
        self.missing_since = {}
        self.guard_checked = None
        self.report = {}
        self.load_error = None
        # What the last save() of this process wrote, without the times of
        # the partial runs; None if there was none.
        self._saved = None

    @classmethod
    def load(cls, path):
        """Read the state file, never raising because of it.

        A file that does not exist gives an empty state. A file that cannot
        be read or understood gives an empty state with ``load_error`` set.
        """
        state = cls(path)
        try:
            with open(path, encoding='utf-8') as f:
                state._parse(json.load(f))
        except FileNotFoundError:
            pass
        except KeyError as e:
            state = cls(path)
            state.load_error = '%s: missing field %s' % (path, e)
        except (OSError, ValueError, RecursionError) as e:
            state = cls(path)
            state.load_error = '%s: %s' % (path, e)
        return state

    def _parse(self, data):
        _check(data, dict)
        if data['version'] != VERSION:
            raise ValueError('unknown version %.80r' % (data['version'],))
        self.addresses = _parse_objects(model.Address, data['addresses'])
        self.routes = _parse_objects(model.Route, data['routes'])
        self.announcements = {
            _check(prefix, str)
            for prefix in _check(data['announcements'], list)}
        _check_values(self.addresses, self.routes, self.announcements)
        self.missing_since = {
            key: _check(since, (int, float))
            for key, since in _check(data['missing_since'], dict).items()}
        # Without it the timers start over, which is no reason to reject the
        # file.
        guard_checked = data.get('guard_checked')
        if isinstance(guard_checked, (int, float)):
            self.guard_checked = guard_checked
        self.report = _check(data['report'], dict)

    def _data(self):
        """Return what the file has to hold; later changes do not affect it.

        The report is not copied: it is replaced and never changed.
        """
        return {
            'version': VERSION,
            'addresses': _dump_objects(self.addresses),
            'routes': _dump_objects(self.routes),
            'announcements': sorted(self.announcements),
            'missing_since': dict(self.missing_since),
            'guard_checked': self.guard_checked,
            'report': self.report,
        }

    def needs_save(self):
        """Whether the file lacks more than the times of partial runs.

        That is always so before the first successful save().
        """
        return self._saved != _without_partial_times(self._data())

    def save(self):
        """Replace the state file atomically."""
        data = self._data()
        directory = os.path.dirname(self.path) or '.'
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(
            dir=directory, prefix=os.path.basename(self.path) + '.')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            os.unlink(temporary)
            raise
        self._saved = _without_partial_times(data)
