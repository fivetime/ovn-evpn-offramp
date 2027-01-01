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
"""The registry of the backends, by name."""

from ovn_evpn_offramp.backends import frr
from ovn_evpn_offramp.backends import kernel

_REGISTRY = {}


def register(cls):
    """Register a backend class under its name."""
    if cls.name in _REGISTRY:
        raise ValueError('backend "%s" is already registered' % cls.name)
    _REGISTRY[cls.name] = cls


def get_class(name):
    """Return the backend class registered under ``name``."""
    try:
        return _REGISTRY[name]
    except KeyError:
        raise ValueError('unknown backend "%s"' % name) from None


def names():
    """Return the names of the registered backends, sorted."""
    return tuple(sorted(_REGISTRY))


register(kernel.Kernel)
register(frr.Frr)
