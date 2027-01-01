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

import json
import os
import tempfile
import unittest
from unittest import mock

from ovn_evpn_edge import model
from ovn_evpn_edge import state

ADDRESS = model.Address('br-ex', '192.0.2.1/24')
ROUTE = model.Route('2001:db8:1::/64', '2001:db8::2', 'br-ex')


class TestState(unittest.TestCase):

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory(dir='/var/tmp')
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        self.path = os.path.join(self.directory, 'state.json')

    def _write(self, content):
        with open(self.path, 'wb') as f:
            f.write(content)

    def _assert_empty(self, loaded):
        self.assertEqual(set(), loaded.addresses)
        self.assertEqual(set(), loaded.routes)
        self.assertEqual(set(), loaded.announcements)
        self.assertEqual({}, loaded.missing_since)
        self.assertEqual({}, loaded.report)

    def test_round_trip(self):
        saved = state.State(self.path)
        saved.addresses = {ADDRESS, model.Address('br-ex', '2001:db8::1/64')}
        saved.routes = {ROUTE}
        saved.announcements = {'192.0.2.0/24', '2001:db8::/64'}
        saved.missing_since = {repr(ROUTE): 1234.5}
        saved.guard_checked = 1300.5
        saved.report = {'mode': 'observe', 'problems': ['one'], 'count': 2}
        saved.save()

        loaded = state.State.load(self.path)

        self.assertIsNone(loaded.load_error)
        self.assertEqual(saved.addresses, loaded.addresses)
        self.assertEqual(saved.routes, loaded.routes)
        self.assertEqual(saved.announcements, loaded.announcements)
        self.assertEqual(saved.missing_since, loaded.missing_since)
        self.assertEqual(saved.guard_checked, loaded.guard_checked)
        self.assertEqual(saved.report, loaded.report)
        with open(self.path) as f:
            self.assertEqual(1, json.load(f)['version'])

    def test_missing_file_is_empty(self):
        loaded = state.State.load(self.path)

        self.assertIsNone(loaded.load_error)
        self._assert_empty(loaded)

    def test_guard_checked_is_optional(self):
        saved = state.State(self.path)
        saved.announcements = {'192.0.2.0/24'}
        saved.save()
        with open(self.path) as f:
            data = json.load(f)
        self.assertIsNone(data.pop('guard_checked'))
        for content in (data, dict(data, guard_checked='yesterday')):
            with self.subTest(content):
                self._write(json.dumps(content).encode())

                loaded = state.State.load(self.path)

                self.assertIsNone(loaded.load_error)
                self.assertIsNone(loaded.guard_checked)
                self.assertEqual({'192.0.2.0/24'}, loaded.announcements)

    def test_bulk_since_of_earlier_versions_is_ignored(self):
        saved = state.State(self.path)
        saved.announcements = {'192.0.2.0/24'}
        saved.save()
        with open(self.path) as f:
            data = json.load(f)
        self.assertIsNone(data['bulk_since'])
        for value in (99.25, None, 'now'):
            with self.subTest(value=value):
                self._write(json.dumps(dict(data, bulk_since=value)).encode())
                loaded = state.State.load(self.path)
                self.assertIsNone(loaded.load_error)
                self.assertEqual({'192.0.2.0/24'}, loaded.announcements)
        del data['bulk_since']
        self._write(json.dumps(data).encode())
        self.assertIsNone(state.State.load(self.path).load_error)

    def test_corrupt_file_is_empty_with_error(self):
        valid = {'version': 1, 'addresses': [], 'routes': [],
                 'announcements': ['192.0.2.0/24'], 'missing_since': {},
                 'report': {}}
        missing_field = dict(valid)
        del missing_field['report']
        contents = {
            'truncated': b'{"version": 1, "addr',
            'not utf-8': b'\xff\xfe\x00',
            'deeply nested': b'[' * 100000,
            'not an object': b'[]',
            'missing field': json.dumps(missing_field).encode(),
        }
        address = {'device': 'br-ex', 'cidr': '192.0.2.1/24'}
        route = {'device': 'br-ex', 'dst': '2001:db8:1::/64',
                 'via': '2001:db8::2'}
        for name, field, item in (
                ('cidr', 'addresses', dict(address, cidr='192.0.2.1/33')),
                ('empty cidr', 'addresses', dict(address, cidr='')),
                ('dst', 'routes', dict(route, dst='2001:db8:1::1/64')),
                ('via', 'routes', dict(route, via='gateway')),
                ('families', 'routes', dict(route, via='192.0.2.2')),
                ('announcement', 'announcements', 'default')):
            # One bad entry beside good ones.
            good = {'addresses': [address], 'routes': [route],
                    'announcements': ['192.0.2.0/24']}
            good[field] = good[field] + [item]
            contents['bad ' + name] = json.dumps(dict(valid, **good)).encode()
        wrong = {
            'addresses': [['br-ex', 1]],
            'routes': [['2001:db8::/64', 'br-ex']],
            'announcements': '192.0.2.0/24',
            'missing_since': {'x': 'yesterday'},
            'report': [],
        }
        for field, value in wrong.items():
            contents['wrong ' + field] = json.dumps(
                dict(valid, **{field: value})).encode()

        for name, content in contents.items():
            with self.subTest(name):
                self._write(content)

                loaded = state.State.load(self.path)

                self.assertTrue(loaded.load_error)
                self._assert_empty(loaded)

    def test_unknown_version_is_empty_with_error(self):
        saved = state.State(self.path)
        saved.announcements = {'192.0.2.0/24'}
        saved.save()
        with open(self.path) as f:
            data = json.load(f)
        data['version'] = 2
        self._write(json.dumps(data).encode())

        loaded = state.State.load(self.path)

        self.assertIn('version', loaded.load_error)
        self._assert_empty(loaded)

    def test_save_is_atomic(self):
        saved = state.State(self.path)
        saved.announcements = {'192.0.2.0/24'}
        saved.save()
        with open(self.path, 'rb') as f:
            before = f.read()
        saved.announcements = {'198.51.100.0/24'}

        with mock.patch.object(os, 'replace', side_effect=OSError('boom')):
            self.assertRaises(OSError, saved.save)

        with open(self.path, 'rb') as f:
            self.assertEqual(before, f.read())
        self.assertEqual(['state.json'], os.listdir(self.directory))

    def test_save_creates_parent_directory(self):
        path = os.path.join(self.directory, 'a', 'b', 'state.json')

        state.State(path).save()

        self.assertIsNone(state.State.load(path).load_error)
        self.assertTrue(os.path.isfile(path))
