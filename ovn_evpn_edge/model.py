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
"""Data types of the egress gateway agent."""

import dataclasses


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
    """The parsed ``[edge]`` configuration.

    The ``*_prefixes`` tuples hold ``ipaddress`` network objects.
    """

    mappings: dict[str, str]
    tenant_prefixes: tuple
    pool_prefixes: tuple
    protected_prefixes: tuple
    static_pools: tuple[Address, ...]
