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

import math
import os
import tempfile
import unittest

from ovn_evpn_offramp.backends import frr
from ovn_evpn_offramp.backends import kernel
from ovn_evpn_offramp import target
from ovn_evpn_offramp.tests.unit import fakes
from ovn_evpn_offramp.tests.unit import nb_fixture
from ovn_evpn_offramp.tests.unit import test_config


class TestBuild(unittest.TestCase):

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory(dir='/var/tmp')
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, 'state.json')
        self.conf = test_config.make_conf_from_text('[frr]\nbgp_as = 64500\n')
        self.settings = nb_fixture.settings()

    def test_one_instance_for_each_selected_class(self):
        t = target.build('default', self.conf, self.settings, self.path)
        self.assertIsInstance(t.backends['addresses'], kernel.Kernel)
        self.assertIs(t.backends['addresses'], t.backends['routes'])
        self.assertIsInstance(t.backends['announcements'], frr.Frr)
        self.assertEqual(64500, t.backends['announcements'].bgp_as)
        self.assertEqual((t.backends['addresses'],
                          t.backends['announcements']),
                         t.distinct_backends())

    def test_given_backends(self):
        mapping = fakes.mapping(fakes.FakeKernel(), fakes.FakeFrr())
        t = target.build('default', self.conf, self.settings, self.path,
                         backends=mapping, now=lambda: 5,
                         monotonic=lambda: 7)
        self.assertEqual(mapping, t.backends)
        self.assertEqual(2, len(t.distinct_backends()))
        self.assertEqual(('default', self.settings),
                         (t.name, t.settings))
        self.assertEqual(self.path, t.state.path)
        self.assertIs(t.state, t.reconciler.state)
        self.assertEqual(mapping, t.reconciler.backends)
        # Nothing has run yet.
        self.assertEqual((None, None, -math.inf, -math.inf),
                         (t.snapshot, t.snapshot_sync_id, t.last_full,
                          t.last_announcements))

    def test_mapping_the_reconciler_cannot_use(self):
        self.assertRaisesRegex(
            ValueError, 'no backend for announcements',
            target.build, 'default', self.conf, self.settings, self.path,
            backends=fakes.mapping(fakes.FakeKernel()))
