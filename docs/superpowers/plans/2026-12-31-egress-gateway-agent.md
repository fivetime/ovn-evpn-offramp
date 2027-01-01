# ovn-evpn-offramp 出口网关 agent 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 `ovn-bgp-agent` 的 fork 精简成一个只订阅 OVN NB、在出口网关上自动维护地址池网关地址、租户 IPv6 路由和 BGP `network` 宣告的 agent。

**Architecture:** 一个纯函数 `compute_desired` 从 NB 快照算出应有状态;`Reconciler` 把它和内核(pyroute2)、FRR(vtysh)的实际状态比较,先加后删,只删状态文件里登记为自己加的对象,并带三种删除保护。`Agent` 用标准库线程把 NB 事件(合并 1 秒)和两个周期任务串成一个核对循环。

**Tech Stack:** Python 3.14、ovsdbapp + ovs(NB IDL)、pyroute2、oslo.config、oslo.log、标准库 `threading`/`ipaddress`/`unittest`。

**Spec:** `docs/superpowers/specs/2026-12-31-egress-gateway-agent-design.md`(执行者两份都要读)

## Global Constraints

- 包名 `ovn_evpn_offramp`,命令 `ovn-evpn-offramp`,发行名 `ovn-evpn-offramp`,`python_requires = >=3.12`。
- 运行依赖只有:`pbr`、`ovs`、`ovsdbapp`、`pyroute2`、`oslo.config`、`oslo.log`。不得引入 eventlet、oslo.service、oslo.privsep、stevedore、neutron-lib、Jinja2、tenacity。
  (与设计 6.6/8 的出入,计划作者的决定:不先试 oslo.service,直接用标准库线程;重试由核对循环本身承担,所以不留 tenacity。)
- agent 的代码里不得出现任何写 NB 的调用。
- agent 不得触碰 `network_device_mappings` / `static_pools` 之外的设备,不得改 BGP 邻居、EVPN、loopback。
- 只删除状态文件里登记的对象;NB 未同步时不做任何删除;agent 停止、重启、重读配置时不得改动内核和 FRR。
- 配置项名称和默认值照设计 6.1 原样:`mode`(`observe`/`enforce`,默认 `observe`)、`reconcile_interval=60`、`frr_reconcile_interval=15`、`removal_hold_time=30`、`bgp_as`、`[ovn] ovn_nb_connection / ovn_nb_private_key / ovn_nb_certificate / ovn_nb_ca_cert`、`[offramp] network_device_mappings / tenant_prefixes / pool_prefixes / static_pools / protected_prefixes`。另加 `[DEFAULT] state_file`,默认 `/var/lib/ovn-evpn-offramp/state.json`。
- 所有地址和网段在进入比较之前都用 `ipaddress` 规范化成字符串(`2001:db8:ef28:2a00:2:1:0:1` 与 `…:2:1::1` 是同一个地址)。
- 代码、注释、提交说明用英文;每个新文件带仓库现有的 Apache 许可头。
- 测试用 `unittest.TestCase`,放在 `ovn_evpn_offramp/tests/unit/` 和 `ovn_evpn_offramp/tests/functional/`。每个新测试先在没有实现的代码上看它失败。
- 开发环境:`python3.14 -m venv /var/tmp/ovn-evpn-offramp-venv`,`pip install -e . -r test-requirements.txt`。下文 `$PY` 指 `systemd-run --scope -q -p MemoryMax=8G timeout 300 /var/tmp/ovn-evpn-offramp-venv/bin/python`。
- 提交:分支 `edge-gateway`,按路径提交(`git commit -m … -- <paths>`),不用 `-a`;作者邮箱取 `git -C /root/openstack/parallax log -1 --format=%ae` 经 `-c user.email=` 传入;结尾一行 `Co-authored-by: Claude Fable 5.2 <noreply@anthropic.com>`,不带任何会话链接。不推送。
- 本计划只到"代码和单机测试完成"。设计第 7 节的上线步骤(测试床、放行 NB relay、网关上 observe/enforce、改 netplan)不在本计划内,每一步另行请用户批准。

## Review Focus

设计没有明说、但真实环境一定会遇到的五种情况,各自的测试已加到所属任务里:

1. **NB 里的行不完整或格式异常**(外部口 `networks` 为空、静态路由下一跳不是地址、网段写错):跳过这一行并记入 `problems`,不抛异常,其余路由器照常处理。→ 任务 2
2. **同一个地址的不同写法**(IPv6 压缩与不压缩、大小写、主机位非零的网段):视为同一个对象,不反复加删。→ 任务 2、任务 4
3. **设备不存在或还没起来**(`br-ext` 启动晚于 agent):报告错误、不崩溃、不改状态文件里的归属,下一轮自动重试。→ 任务 6
4. **FRR 不可用**(`vtysh` 失败、FRR 正在重启):内核部分照常核对,BGP 部分记错误,下一轮重试;FRR 重启后丢掉的自有 `network` 自动补回。→ 任务 6
5. **内核里已有别人加的、目的网段相同但下一跳不同的路由**(netplan 里的旧路由):不覆盖、不删除,记为冲突并在状态里报告。→ 任务 6

---

## 文件结构

| 文件 | 职责 |
|---|---|
| `ovn_evpn_offramp/config.py` | 注册选项;`load_settings()` 把字符串选项解析并校验成 `model.Settings` |
| `ovn_evpn_offramp/model.py` | 数据类型;纯函数 `compute_desired` |
| `ovn_evpn_offramp/state.py` | 状态文件:归属、缺席计时、上次报告;原子写入 |
| `ovn_evpn_offramp/kernel.py` | 用 pyroute2 查、加、删设备上的地址和路由 |
| `ovn_evpn_offramp/frr.py` | 调 `vtysh` 读运行配置、增删 `network` |
| `ovn_evpn_offramp/reconciler.py` | 比较、先加后删、归属、三种删除保护、observe |
| `ovn_evpn_offramp/nb.py` | NB IDL 连接(TLS)、变化通知、`snapshot()` |
| `ovn_evpn_offramp/agent.py` | 线程循环、合并事件、SIGHUP 重读、停止 |
| `ovn_evpn_offramp/cmd/main.py` | `ovn-evpn-offramp` 入口,含 `status` 子命令 |
| `etc/ovn-evpn-offramp.conf.sample`、`etc/systemd/ovn-evpn-offramp.service` | 部署样例 |

要改写的原代码用 `git show master:<路径>` 查看(任务 1 之后工作区里不再有)。

---

### Task 1: 清空旧代码,建立新包和配置

**Files:**
- Delete: `ovn_bgp_agent/`、`devstack/`、`playbooks/`、`roles/`、`zuul.d/`、`releasenotes/`、`doc/`、`tools/`、`etc/`(原内容)、`bindep.txt`、`.pre-commit-config.yaml`
- Create: `ovn_evpn_offramp/__init__.py`、`ovn_evpn_offramp/config.py`、`ovn_evpn_offramp/model.py`(本任务只放数据类型)、`ovn_evpn_offramp/tests/__init__.py`、`ovn_evpn_offramp/tests/unit/__init__.py`、`ovn_evpn_offramp/tests/unit/test_config.py`
- Modify: `setup.cfg`、`requirements.txt`、`test-requirements.txt`、`tox.ini`、`.stestr.conf`、`.coveragerc`、`README.rst`

**Interfaces:**
- Produces(`model.py`,全部 `@dataclass(frozen=True)`):
  - `Address(device: str, cidr: str)`,`cidr` 形如 `100.64.0.1/15`
  - `Route(dst: str, via: str, device: str)`
  - `Settings(mappings: dict[str, str], tenant_prefixes: tuple, pool_prefixes: tuple, protected_prefixes: tuple, static_pools: tuple[Address, ...])`,三个 `*_prefixes` 的元素是 `ipaddress` 网络对象
- Produces(`config.py`):`register_opts() -> None`、`init(argv: list[str]) -> None`、`CONF`、`load_settings(conf) -> model.Settings`(格式错误抛 `ValueError`,消息里带出错的那一项)。`mode`、三个间隔和 `[offramp]` 全部选项注册为 `mutable=True`。

- [ ] **Step 1: 建虚拟环境并确认依赖在 Python 3.14 上能导入**

Run: `python3.14 -m venv /var/tmp/ovn-evpn-offramp-venv && /var/tmp/ovn-evpn-offramp-venv/bin/pip install ovs ovsdbapp pyroute2 oslo.config oslo.log pbr flake8 && /var/tmp/ovn-evpn-offramp-venv/bin/python -c "import ovsdbapp.backend.ovs_idl.connection, ovsdbapp.schema.ovn_northbound.impl_idl, pyroute2, oslo_config, oslo_log; print('ok')"`
Expected: 输出 `ok`,且 `pip list` 里没有 eventlet。导入失败则停下报告,不要继续。

- [ ] **Step 2: 写失败的测试 `test_config.py`**

```python
def test_defaults(self):
    conf = make_conf([])                       # helper: fresh ConfigOpts + register_opts
    self.assertEqual('observe', conf.mode)
    self.assertEqual(60, conf.reconcile_interval)
    self.assertEqual(15, conf.frr_reconcile_interval)
    self.assertEqual(30, conf.removal_hold_time)
    self.assertEqual('/var/lib/ovn-evpn-offramp/state.json', conf.state_file)

def test_load_settings(self):
    conf = make_conf_from_text("""
[offramp]
network_device_mappings = neutron-f7b9:br-ext
tenant_prefixes = 2001:db8:ef28:2a00:2:2::/96
static_pools = 203.0.113.1/24:br-ext
protected_prefixes = 10.0.0.0/8, fc00::/7
""")
    s = config.load_settings(conf)
    self.assertEqual({'neutron-f7b9': 'br-ext'}, s.mappings)
    self.assertEqual((ipaddress.ip_network('2001:db8:ef28:2a00:2:2::/96'),), s.tenant_prefixes)
    self.assertEqual((), s.pool_prefixes)
    self.assertEqual((model.Address('br-ext', '203.0.113.1/24'),), s.static_pools)
    self.assertEqual(2, len(s.protected_prefixes))

def test_load_settings_rejects_bad_entries(self):
    for text in ('network_device_mappings = nodevice',
                 'tenant_prefixes = 2400::/200',
                 'static_pools = 203.0.113.1/24',          # device missing
                 'static_pools = 203.0.113.0/24:br-ext'):  # network address, not a host
        with self.assertRaises(ValueError):
            config.load_settings(make_conf_from_text('[offramp]\n' + text))

def test_mode_choices(self):
    with self.assertRaises(Exception):
        make_conf_from_text('[DEFAULT]\nmode = delete-everything').mode
```

- [ ] **Step 3: 运行,确认失败**

Run: `$PY -m unittest ovn_evpn_offramp.tests.unit.test_config -v`
Expected: 失败,原因是 `ovn_evpn_offramp` 不存在。

- [ ] **Step 4: 删除旧目录,改打包文件,实现 `config.py` 和 `model.py` 的数据类型**

`setup.cfg`:`name = ovn-evpn-offramp`,`packages = ovn_evpn_offramp`,`console_scripts` 只有 `ovn-evpn-offramp = ovn_evpn_offramp.cmd.main:main`,删掉 `ovn_bgp_agent.drivers` 和 `oslo.config.opts` 两段,分类器改成 3.12–3.14。`.stestr.conf` 的 `test_path` 改为 `./ovn_evpn_offramp/tests/unit`。`tox.ini` 删 `functional` 里构建 OVS 的部分。`README.rst` 改写为三段:这是什么、怎么配置(指向样例文件)、怎么跑测试。

- [ ] **Step 5: 运行测试和 flake8,确认通过**

Run: `$PY -m unittest ovn_evpn_offramp.tests.unit.test_config -v && /var/tmp/ovn-evpn-offramp-venv/bin/flake8 ovn_evpn_offramp`
Expected: 4 个测试 OK,flake8 无输出。

- [ ] **Step 6: 提交**(说明:`strip ovn-bgp-agent down to an empty ovn_evpn_offramp package with config`)

---

### Task 2: `compute_desired`

**Files:**
- Modify: `ovn_evpn_offramp/model.py`
- Test: `ovn_evpn_offramp/tests/unit/test_model.py`、`ovn_evpn_offramp/tests/unit/nb_fixture.py`

**Interfaces:**
- Consumes: 任务 1 的 `Address`、`Route`、`Settings`
- Produces(全部 `@dataclass(frozen=True)`):
  - `StaticRoute(ip_prefix: str, nexthop: str, is_ext_gw: bool)`
  - `RouterPort(name: str, networks: tuple[str, ...])`
  - `Router(name: str, ports: tuple[RouterPort, ...], static_routes: tuple[StaticRoute, ...])`
  - `Snapshot(routers: tuple[Router, ...], external_ports: dict[str, str])`,`external_ports` 是"路由器口名 → 它所接的 Logical_Switch 名",包含所有接在交换机上的路由器口
  - `Desired(addresses: frozenset[Address], routes: frozenset[Route], networks: frozenset[str], problems: tuple[str, ...])`
  - `compute_desired(snap: Snapshot, settings: Settings) -> Desired`

规则照设计 6.3,另定四点设计没写死的:
- 同一设备上同一前缀 P 出现两个不同的网关地址(两台路由器不一致,或 `static_pools` 与 NB 不一致)→ 这个 P 不出地址也不出宣告,记 `problems`。
- 一台路由器有多个 IPv6 外部地址 → 租户路由的下一跳取其中按 `ipaddress` 排序最小的一个,设备取该地址所在外部口对应的设备。
- 租户网段和下一跳里的链路本地地址(`fe80::/10`)一律忽略。
- 网段的主机位非零(`…:2:2:4:1/112`)→ 按网络地址处理(`strict=False`)。

- [ ] **Step 1: 写 `nb_fixture.py`**

`real_shape() -> Snapshot`:7 台路由器,外部交换机名 `neutron-ext`,另有租户交换机若干。数据(取自 the cluster 的形态):

| 路由器 | 外部口 networks | 默认路由下一跳(`is_ext_gw=True`) | 内部口 networks |
|---|---|---|---|
| r1 | `100.64.0.245/15`、`2001:db8:ef28:2a00:2:1:0:1095/96` | `100.64.0.1`、`2001:db8:ef28:2a00:2:1:0:1` | `192.168.0.1/24`、`2001:db8:ef28:2a00:2:2:1:1/112` |
| r2 | `100.64.1.157/15`、`…:2:1:0:1258/96` | 同上 | `192.168.0.1/24`、`2001:db8:ef28:2a00:2:2:4:0/112` |
| r3 | `100.64.1.64/15`、`…:2:1:0:1300/96` | 同上 | `10.20.0.1/24` |
| r4 | `100.64.2.167/15`、`…:2:1:0:1301/96` | 同上 | `172.16.5.1/24` |
| r5 | `100.64.2.205/15`、`…:2:1:0:1112/96` | 同上 | `192.168.10.1/24` |
| r6 | `100.64.2.7/15`、`…:2:1:0:1302/96` | 同上 | `192.168.0.1/24` |
| r7 | `203.0.113.102/24` | `203.0.113.1` | `10.0.0.1/24` |

`settings()`:`mappings={'neutron-ext': 'br-ext'}`,`tenant_prefixes=(2001:db8:ef28:2a00:2:2::/96,)`,`protected_prefixes=(10.0.0.0/8, fc00::/7)`,其余为空。

- [ ] **Step 2: 写失败的测试 `test_model.py`**

```python
V6GW = '2001:db8:ef28:2a00:2:1:0:1'

def test_real_shape_equals_todays_manual_config(self):
    d = compute_desired(real_shape(), settings())
    self.assertEqual({Address('br-ext', '100.64.0.1/15'),
                      Address('br-ext', '203.0.113.1/24'),
                      Address('br-ext', '2001:db8:ef28:2a00:2:1:0:1/96')}, d.addresses)
    self.assertEqual({Route('2001:db8:ef28:2a00:2:2:1:0/112', '2001:db8:ef28:2a00:2:1:0:1095', 'br-ext'),
                      Route('2001:db8:ef28:2a00:2:2:4:0/112', '2001:db8:ef28:2a00:2:1:0:1258', 'br-ext')}, d.routes)
    self.assertEqual({'100.64.0.0/15', '203.0.113.0/24', '2001:db8:ef28:2a00:2:1::/96'}, d.networks)

def test_ipv4_tenant_subnets_never_routed(self):        # no route whose dst is IPv4, even with no SNAT info
def test_router_on_unmapped_switch_ignored(self):        # router only attached to tenant switches -> nothing
def test_tenant_prefix_outside_allowlist_skipped(self):  # 2001:db8::/64 internal -> no route, no problem
def test_empty_tenant_prefixes_means_no_tenant_routes(self):
def test_tenant_prefix_overlapping_protected_rejected(self):  # allow fc00::/7 in tenant_prefixes, internal fd00:1::/64 -> no route, problem mentions 'protected'
def test_tenant_prefix_overlapping_pool_rejected(self):       # internal 2001:db8:ef28:2a00:2:1:5:0/112 -> no route, problem
def test_two_routers_claiming_overlapping_prefix_get_neither(self):  # r1 …:2:2:1:0/112 and r3 …:2:2:1:0/113 -> neither, one problem
def test_pool_outside_pool_prefixes_rejected(self):      # pool_prefixes=(100.64.0.0/15,) -> 203.0.113.1/24 absent from addresses and networks
def test_pool_overlapping_protected_rejected(self):      # external 10.1.0.5/16 gw 10.1.0.1 -> rejected, problem
def test_prefix_without_gateway_gets_no_address(self):   # external port has v6 network but no v6 default route -> no v6 address
def test_static_pool_added_like_a_pool(self):            # static_pools=(Address('br-ext','192.0.2.1/24'),) -> address + network 192.0.2.0/24
def test_static_pool_conflicting_with_nb_drops_prefix(self):  # static 203.0.113.9/24 vs NB gw 203.0.113.1 -> no 203.0.113.x address, no network, problem
def test_two_gateways_for_one_prefix_drops_prefix(self):
def test_malformed_rows_are_skipped_not_fatal(self):     # networks=('garbage',), nexthop='discard', networks=() -> other routers unaffected, problems non-empty
def test_address_spellings_are_normalised(self):         # nexthop '2001:db8:EF28:2A00:2:1::1' -> same Address as above
def test_host_bits_in_tenant_network_are_masked(self):   # r2's internal …:2:2:4:0/112 written as …:2:2:4:1/112 -> same Route
def test_link_local_ignored(self):
def test_empty_snapshot_is_empty_desired(self):
```

每个只列了名字的测试:在 `real_shape()` 的基础上用 `dataclasses.replace` 改出注释里写的那一处,断言注释里写的结果。

- [ ] **Step 3: 运行,确认失败**(`$PY -m unittest ovn_evpn_offramp.tests.unit.test_model -v`,预期:`compute_desired` 未定义)
- [ ] **Step 4: 实现 `compute_desired`**
- [ ] **Step 5: 运行,确认 19 个测试全部通过;flake8 无输出**
- [ ] **Step 6: 提交**(`model: derive gateway addresses, tenant v6 routes and BGP networks from an NB snapshot`)

---

### Task 3: 状态文件

**Files:**
- Create: `ovn_evpn_offramp/state.py`
- Test: `ovn_evpn_offramp/tests/unit/test_state.py`

**Interfaces:**
- Consumes: `model.Address`、`model.Route`
- Produces:
  - `class State`,属性 `addresses: set[Address]`、`routes: set[Route]`、`networks: set[str]`、`missing_since: dict[str, float]`(键是对象的 `repr`)、`bulk_since: float | None`、`report: dict`
  - `State.load(path: str) -> State`:文件不存在、不是合法 JSON、缺字段 → 返回空的 `State`,并把原因放进 `state.load_error: str | None`
  - `State.save() -> None`:写到同目录临时文件再 `os.replace`;JSON 顶层带 `"version": 1`

- [ ] **Step 1: 写失败的测试**

```python
def test_round_trip(self):            # fill every attribute, save, load -> equal
def test_missing_file_is_empty(self): # load_error is None, all sets empty
def test_corrupt_file_is_empty_with_error(self):   # write b'{"version": 1, "addr', load -> empty sets, load_error set
def test_unknown_version_is_empty_with_error(self):
def test_save_is_atomic(self):        # patch os.replace to raise -> original file content unchanged
def test_save_creates_parent_directory(self):
```

- [ ] **Step 2: 运行,确认失败** → **Step 3: 实现** → **Step 4: 运行,确认 6 个通过** → **Step 5: 提交**(`state: ownership record with atomic save and tolerant load`)

---

### Task 4: 内核后端

**Files:**
- Create: `ovn_evpn_offramp/kernel.py`
- Test: `ovn_evpn_offramp/tests/functional/__init__.py`、`ovn_evpn_offramp/tests/functional/test_kernel.py`

**Interfaces:**
- Produces:
  - `ROUTE_PROTO = 201`
  - `class DeviceNotFound(Exception)`
  - `class Kernel`:
    - `addresses(device: str) -> set[Address]`:全局作用域的 IPv4/IPv6 地址,不含链路本地
    - `routes(device: str) -> set[Route]`:主表里出口为该设备且带下一跳的路由
    - `add_address(a: Address) -> None`、`del_address(a: Address) -> None`:已存在/已不存在都不报错
    - `replace_route(r: Route) -> None`:协议号 `ROUTE_PROTO`,语义是 replace
    - `del_route(r: Route) -> None`:不存在不报错
    - 设备不存在时以上全部抛 `DeviceNotFound`

参考 `git show master:ovn_bgp_agent/privileged/linux_net.py`(`add_ip_address`、`route_create`、`route_delete`),直接调 pyroute2,不要 privsep。

- [ ] **Step 1: 写失败的功能测试**

测试进程本身跑在一个新的网络命名空间里(见 Step 2 的命令),`setUp` 用 pyroute2 建一个 dummy 设备 `edge0` 并置为 up,`tearDown` 删除。

```python
def test_add_list_del_address_v4_v6(self):   # 100.64.0.1/15 and 2001:db8:ef28:2a00:2:1:0:1/96
def test_add_address_twice_is_noop(self):
def test_del_missing_address_is_noop(self):
def test_address_listed_in_normal_form(self):   # add '2001:db8:EF28:2A00:2:1::1/96' -> listed as '2001:db8:ef28:2a00:2:1:0:1/96'
def test_link_local_not_listed(self):
def test_route_replace_list_del(self):          # needs the /96 address first; Route('2001:db8:ef28:2a00:2:2:1:0/112', '…:2:1:0:1095', 'edge0')
def test_route_has_our_proto(self):             # `ip -6 route show proto 201` contains the dst
def test_replace_route_changes_nexthop(self):   # same dst, new via -> exactly one route for dst
def test_del_missing_route_is_noop(self):
def test_connected_routes_not_listed(self):     # 100.64.0.0/15 dev edge0 proto kernel is not in routes()
def test_missing_device_raises(self):           # every method on 'nosuchdev' raises DeviceNotFound
```

- [ ] **Step 2: 运行,确认失败**

Run: `systemd-run --scope -q -p MemoryMax=8G timeout 300 unshare -n /var/tmp/ovn-evpn-offramp-venv/bin/python -m unittest ovn_evpn_offramp.tests.functional.test_kernel -v`
Expected: 失败,`ovn_evpn_offramp.kernel` 不存在。(`unshare -n` 保证测试不碰本机网络;不带它不得运行这组测试,`setUpModule` 里检查当前命名空间没有默认路由,否则 `skipTest`。)

- [ ] **Step 3: 实现** → **Step 4: 同一命令,确认 11 个通过** → **Step 5: 提交**(`kernel: list, add and delete addresses and routes on one device`)

---

### Task 5: FRR 后端

**Files:**
- Create: `ovn_evpn_offramp/frr.py`
- Test: `ovn_evpn_offramp/tests/unit/test_frr.py`

**Interfaces:**
- Produces:
  - `class FrrError(Exception)`
  - `parse_networks(running_config: str, bgp_as: int) -> set[str]`:只取默认 VRF 的 `router bgp <bgp_as>` 段里 `address-family ipv4 unicast` / `ipv6 unicast` 下的 `network <前缀>`(忽略后面的 `route-map …` 等参数),规范化
  - `class Frr(bgp_as: int, run: Callable[[list[str]], str] = <subprocess 实现>)`:
    - `networks() -> set[str]`:跑 `vtysh -c 'show running-config'` 后调 `parse_networks`
    - `add_network(prefix: str) -> None`、`del_network(prefix: str) -> None`:一次 `vtysh` 调用,参数依次为 `-c 'configure terminal' -c 'router bgp <as>' -c 'address-family ipv4|ipv6 unicast' -c '[no ]network <prefix>'`
    - `vtysh` 退出码非零、超时(10 秒)、找不到可执行文件 → 抛 `FrrError`
  - 不写 `write memory`:agent 加的宣告只在运行配置里,FRR 重启后由核对循环补回。

- [ ] **Step 1: 写失败的测试**

```python
SAMPLE = """\
router bgp 4200000001
 bgp router-id 100.64.0.14
 neighbor LEAF peer-group
 !
 address-family ipv4 unicast
  network 100.64.0.0/15
  network 203.0.113.0/24 route-map RM-X
  neighbor LEAF activate
 exit-address-family
 !
 address-family ipv6 unicast
  network 2001:db8:ef28:2a00:2::/80
 exit-address-family
 !
 address-family l2vpn evpn
  advertise-all-vni
 exit-address-family
exit
!
router bgp 4200000001 vrf red
 address-family ipv4 unicast
  network 192.0.2.0/24
 exit-address-family
exit
!
router bgp 65000
 address-family ipv4 unicast
  network 198.51.100.0/24
 exit-address-family
exit
"""

def test_parse_networks(self):
    self.assertEqual({'100.64.0.0/15', '203.0.113.0/24', '2001:db8:ef28:2a00:2::/80'},
                     frr.parse_networks(SAMPLE, 4200000001))
def test_parse_ignores_other_as_and_vrf(self):   # 192.0.2.0/24 and 198.51.100.0/24 absent
def test_parse_empty_config(self):               # '' -> set()
def test_add_network_v4_command(self):
    calls = []; f = frr.Frr(4200000001, run=lambda argv: calls.append(argv) or '')
    f.add_network('192.0.2.0/24')
    self.assertEqual(['-c', 'configure terminal', '-c', 'router bgp 4200000001',
                      '-c', 'address-family ipv4 unicast', '-c', 'network 192.0.2.0/24'], calls[0][1:])
def test_del_network_v6_command(self):           # 'address-family ipv6 unicast', 'no network 2001:db8::/64'
def test_run_failure_raises_frr_error(self):     # run raises CalledProcessError / FileNotFoundError / TimeoutExpired -> FrrError
```

- [ ] **Step 2: 运行,确认失败** → **Step 3: 实现** → **Step 4: 确认 6 个通过** → **Step 5: 提交**(`frr: read and change BGP network statements through vtysh`)

---

### Task 6: 核对器

**Files:**
- Create: `ovn_evpn_offramp/reconciler.py`
- Test: `ovn_evpn_offramp/tests/unit/test_reconciler.py`、`ovn_evpn_offramp/tests/unit/fakes.py`

**Interfaces:**
- Consumes: `Kernel`、`Frr` 的方法(任务 4、5),`State`(任务 3),`Desired`(任务 2)
- Produces:
  - `BULK_MIN = 3`、`BULK_PERSIST = 600`
  - `@dataclass class Report`:`time: float`、`enforce: bool`、`nb_synced: bool`、`added: list[str]`、`deleted: list[str]`、`would_add: list[str]`、`would_delete: list[str]`、`held: list[str]`、`refused: list[str]`、`conflicts: list[str]`、`errors: list[str]`、`problems: list[str]`、`desired: dict | None`、`actual: dict`;`to_dict() -> dict`
  - `class Reconciler(kernel, frr, state: State, now: Callable[[], float] = time.time)`
  - `Reconciler.run(desired: Desired | None, *, devices: set[str], nb_synced: bool, enforce: bool, hold_time: float, frr_only: bool = False) -> Report`
- `fakes.py` 提供 `FakeKernel`、`FakeFrr`:内存里的集合,记录每一次写调用到 `.writes: list[tuple]`,可设 `.fail_devices: set[str]`(对这些设备抛 `DeviceNotFound`)和 `.down: bool`(`FakeFrr` 全部方法抛 `FrrError`)。

行为(设计 6.4,加上设计没写死的几点):
- 顺序:加地址 → 加路由 → 加宣告 → 删宣告 → 删路由 → 删地址。
- 应有对象已存在且不属于自己 → 视为满足,不登记。自己登记的对象还在应有状态里但实际没了 → 补回。
- 宣告:应有前缀 P 若被一条**不属于自己的** `network` 覆盖(相等或更大)→ 不加;P 已由自己登记但后来出现了覆盖它的别人的宣告 → 按"不再需要"走删除流程。
- 路由目的网段相同、下一跳不同:旧的那条是自己登记的 → `replace_route` 并更新登记;不是自己的 → 不动,记入 `conflicts`。
- `desired is None`(NB 状态未知):只把自己登记的、实际缺失的对象补回,不删除、不新增登记之外的东西。
- 删除保护依次判断:`nb_synced` 为假 → 一律不删;对象首次缺席时记 `missing_since`,不满 `hold_time` → 记入 `held`;一轮里到期可删的对象数 > `max(BULK_MIN, 已登记总数 / 2)` → 整轮不删,记入 `refused`,首次出现时记 `bulk_since`,连续满 `BULK_PERSIST` 秒才执行;对象重新出现在应有状态里 → 清掉它的 `missing_since`;不再超限 → 清 `bulk_since`。
- 应有的租户路由,其目的网段不被 FRR 里任何一条 `network`(不论是谁的)覆盖 → 路由照加,另在 `problems` 里记一条"公网回程没有宣告",不自动加宣告(设计第 8 节)。FRR 不可用时不做这项检查。
- `enforce` 为假:不调用任何写方法,不改归属和计时,只填 `would_add` / `would_delete`。
- `frr_only` 为真:只做宣告部分。
- 某个设备抛 `DeviceNotFound`、FRR 抛 `FrrError`:记入 `errors`,跳过那一部分,其余照常;不因此改动归属。
- 每次 `run` 结束把 `report.to_dict()` 放进 `state.report` 并 `state.save()`(observe 也写)。保存失败记日志,不抛出。

- [ ] **Step 1: 写 `fakes.py` 和失败的测试**

公共夹具:`D` = 任务 2 的 `real_shape` 算出的 `Desired`;`today()` 返回一个 `FakeKernel`/`FakeFrr`,其内容等于现网手工配置(三个地址、两条路由、`network 100.64.0.0/15`、`203.0.113.0/24`、`2001:db8:ef28:2a00:2::/80`)。

```python
def test_todays_config_needs_no_writes_and_owns_nothing(self):
    k, f = today(); r = Reconciler(k, f, st, now=clock)
    rep = r.run(D, devices={'br-ext'}, nb_synced=True, enforce=True, hold_time=30)
    self.assertEqual([], k.writes + f.writes)
    self.assertEqual((set(), set(), set()), (st.addresses, st.routes, st.networks))
    self.assertEqual([], rep.added + rep.deleted + rep.conflicts + rep.errors)

def test_empty_gateway_gets_everything_in_order(self):   # writes: 3 add_address, then 2 replace_route, then add_network x3; all owned
def test_covered_network_not_announced(self):            # only the v6 /80 aggregate present -> v6 /96 not added, the two v4 added
def test_observe_writes_nothing_but_reports(self):       # empty gateway, enforce=False -> no writes, would_add has 8 entries, state sets empty, state.report saved
def test_foreign_objects_never_deleted(self):            # today() + desired=empty Desired -> no writes at all
def test_owned_object_readded_when_removed_externally(self):   # own everything, wipe FakeKernel, run -> re-added, still owned
def test_owned_network_readded_after_frr_restart(self):
def test_no_delete_while_nb_unsynced(self):              # own a route, desired drops it, nb_synced=False, clock +1h -> not deleted
def test_delete_waits_for_hold_time(self):               # t=0 held, t=29 held, t=31 deleted and dropped from state
def test_reappearing_object_resets_hold(self):           # missing at t=0, back at t=20, missing at t=25 -> not deleted at t=40
def test_bulk_delete_refused_then_executed_after_persist(self):
    # own 8 objects, desired becomes empty; past hold_time: refused at t=31 and t=600, executed at t=31+600
def test_small_bulk_allowed(self):                       # own 8, 3 to delete -> deleted after hold (3 is not > max(3, 4))
def test_bulk_counter_resets_when_condition_clears(self):
def test_desired_none_only_restores_owned(self):         # own a route, kernel wiped, desired=None -> route restored, nothing else touched, no deletes
def test_route_nexthop_change_replaces_owned_route(self):   # owned Route(dst, via A); desired via B -> replace_route once, state has only B, no del_route
def test_foreign_route_same_dst_other_nexthop_is_conflict(self):  # not owned -> no writes, rep.conflicts names dst
def test_missing_device_reported_and_retried(self):      # fail_devices={'br-ext'} -> errors non-empty, FRR part still done, ownership unchanged; clear failure -> next run adds
def test_frr_down_kernel_part_still_reconciled(self):    # f.down=True -> addresses/routes added, errors mention frr, networks not owned; f.down=False -> added next run
def test_frr_only_touches_only_networks(self):
def test_delete_order_is_networks_routes_addresses(self):
def test_tenant_route_outside_announced_aggregates_is_reported(self):   # drop the v6 /80 from FakeFrr -> routes still added, problems mention both dsts, no network added for them
def test_problems_copied_into_report(self):
def test_state_saved_every_run(self):
def test_restart_changes_nothing(self):
    # run to convergence on an empty gateway; build a NEW Reconciler with State.load(same path) and the same fakes;
    # clear k.writes/f.writes; run again -> no writes, ownership identical
```

- [ ] **Step 2: 运行,确认失败** → **Step 3: 实现** → **Step 4: 确认 24 个通过;flake8** → **Step 5: 提交**(`reconciler: add first, delete only what we own, with hold, bulk and unsynced guards`)

---

### Task 7: NB 客户端

**Files:**
- Create: `ovn_evpn_offramp/nb.py`
- Test: `ovn_evpn_offramp/tests/unit/test_nb.py`

**Interfaces:**
- Consumes: `model.Snapshot` 及其组成类型
- Produces:
  - `TABLES = ('Logical_Router', 'Logical_Router_Port', 'Logical_Router_Static_Route', 'Logical_Switch', 'Logical_Switch_Port')`
  - `build_snapshot(routers: Iterable, switches: Iterable) -> Snapshot`:参数是带 IDL 行同名属性的对象(`name`、`ports`、`static_routes`、`networks`、`ip_prefix`、`nexthop`、`external_ids`、`type`、`options`)。`is_ext_gw` 取 `external_ids.get('neutron:is_ext_gw') == 'true'`;`external_ports` 由 `type == 'router'` 的交换机口的 `options['router-port']` 得出
  - `class NbClient(conf, on_change: Callable[[], None])`:
    - `start() -> None`:立即返回;在后台线程里建立连接,NB 连不上时每 5 秒重试,不抛异常
    - `synced() -> bool`:当前已连接且已完成至少一次完整同步
    - `snapshot() -> Snapshot`:未 `synced()` 时抛 `RuntimeError`
    - `stop() -> None`
  - 任一订阅表的任一行增、删、改 → 调一次 `on_change()`(在 IDL 线程里调用,`on_change` 必须很快返回)

只订阅 `TABLES` 里的表,只读。TLS 设置照搬 `git show master:ovn_bgp_agent/drivers/openstack/utils/ovn.py` 里 `OvnNbIdl._check_and_set_ssl_files` 的做法,事件基类参考 `git show master:ovn_bgp_agent/drivers/openstack/watchers/base_watcher.py`。读行时要在 IDL 的锁保护下或经 ovsdbapp 的只读命令取,避免和 IDL 线程竞争。

- [ ] **Step 1: 写失败的测试**

```python
def test_build_snapshot(self):
    # fake rows (types.SimpleNamespace) for one router with an external and an internal port,
    # one ext-gw default route, one tenant static route; two switches
    snap = nb.build_snapshot([router], [ext_switch, tenant_switch])
    self.assertEqual({'lrp-ext': 'neutron-ext', 'lrp-int': 'neutron-tenant'}, snap.external_ports)
    self.assertEqual((model.StaticRoute('0.0.0.0/0', '100.64.0.1', True),
                      model.StaticRoute('10.9.0.0/24', '192.168.0.9', False)),
                     snap.routers[0].static_routes)
def test_build_snapshot_feeds_compute_desired(self):   # rows mirroring nb_fixture r1 + r7 -> compute_desired gives 3 addresses, 1 route
def test_switch_port_without_router_port_option_ignored(self):
def test_is_ext_gw_only_literal_true(self):            # 'True', '', missing -> False
def test_tables_are_exactly_the_five(self):
def test_snapshot_before_sync_raises(self):            # NbClient built with an unreachable connection string, not started
def test_start_returns_immediately_when_nb_unreachable(self):   # ovn_nb_connection=tcp:127.0.0.1:1 ; start() returns < 1 s; synced() is False; stop() joins
def test_source_contains_no_nb_writes(self):
    src = inspect.getsource(nb)
    for word in ('db_set', 'db_create', 'db_destroy', 'db_add', 'db_remove', '.transaction(', 'txn.insert', '.delete()'):
        self.assertNotIn(word, src)
```

- [ ] **Step 2: 运行,确认失败** → **Step 3: 实现** → **Step 4: 确认 8 个通过;flake8** → **Step 5: 提交**(`nb: read-only NB client that turns rows into a snapshot`)

---

### Task 8: Agent、命令行入口和部署样例

**Files:**
- Create: `ovn_evpn_offramp/agent.py`、`ovn_evpn_offramp/cmd/__init__.py`、`ovn_evpn_offramp/cmd/main.py`、`etc/ovn-evpn-offramp.conf.sample`、`etc/systemd/ovn-evpn-offramp.service`
- Test: `ovn_evpn_offramp/tests/unit/test_agent.py`、`ovn_evpn_offramp/tests/unit/test_main.py`

**Interfaces:**
- Consumes: `config.load_settings`、`compute_desired`、`Reconciler.run`、`State.load`、`NbClient`、`Kernel`、`Frr`
- Produces:
  - `DEBOUNCE = 1.0`
  - `class Agent(conf, nb=None, kernel=None, frr=None, now=time.time)`(后三个参数为 `None` 时用真实实现,测试传假对象)
    - `reconcile_once(frr_only: bool = False) -> Report`
    - `notify() -> None`:NB 变化时调用,只置一个标志
    - `reload() -> None`:`conf.mutate_config_files()` 后重新 `load_settings`;失败则保留旧设置并记错误,不抛出;成功后触发一次核对
    - `run() -> None`:阻塞;启动 NB 客户端,然后循环:被 `notify()` 唤醒后等 `DEBOUNCE` 秒再做一次完整核对;距上次完整核对满 `reconcile_interval` 做一次完整核对;距上次 FRR 核对满 `frr_reconcile_interval` 做一次 `frr_only` 核对
    - `stop() -> None`:让 `run()` 返回;不调用任何后端的写方法
  - `main(argv: list[str] | None = None) -> int`:`ovn-evpn-offramp [--config-file F] [status]`。没有 `status` 时运行 agent,`SIGHUP` → `agent.reload()`,`SIGTERM`/`SIGINT` → `agent.stop()`;启动时配置非法 → 打印错误并返回 2。带 `status` 时读 `state_file` 打印上次报告并返回 0,状态文件不存在返回 1。
  - `format_status(report: dict, now: float) -> str`

`reconcile_once` 的逻辑:`nb.synced()` 为真 → `desired = compute_desired(nb.snapshot(), settings)` 并记为"上一次已知的应有状态";为假 → 用上一次已知的(进程启动以来还没有过则为 `None`),并以 `nb_synced=False` 调 `Reconciler.run`。`devices` = `mappings` 的值加上 `static_pools` 的设备。`enforce` = `conf.mode == 'enforce'`。核对里任何未预料的异常记日志后吞掉,循环继续。

`ovn-evpn-offramp.service`:`Type=simple`、`ExecStart=/opt/ovn-evpn-offramp/bin/ovn-evpn-offramp --config-file /etc/ovn-evpn-offramp/ovn-evpn-offramp.conf`、`ExecReload=/bin/kill -HUP $MAINPID`、`Restart=on-failure`、`User=root`、`SupplementaryGroups=frrvty`、`CapabilityBoundingSet=CAP_NET_ADMIN`、`AmbientCapabilities=CAP_NET_ADMIN`、`NoNewPrivileges=yes`、`StateDirectory=ovn-evpn-offramp`、`After=frr.service network-online.target`。没有 `ExecStop`,没有 `BindsTo=`/`PartOf=`(不得让 agent 的启停牵动 FRR 或网络)。

`ovn-evpn-offramp.conf.sample`:设计 6.1 的全部选项和注释,值用文档保留地址段(`192.0.2.0/24`、`2001:db8::/32`),不出现任何真实地址。

- [ ] **Step 1: 写失败的测试**

`FakeNb`:`synced_value: bool`、`snap: Snapshot`,`synced()`/`snapshot()`/`start()`/`stop()`。

```python
# test_agent.py
def test_reconcile_once_enforce_converges(self):          # FakeNb synced with real_shape, empty FakeKernel/FakeFrr, mode=enforce -> 3 addresses, 2 routes present
def test_observe_is_default_and_writes_nothing(self):
def test_nb_never_synced_does_nothing(self):              # synced_value=False from start, owned state on disk, kernel has everything -> no writes
def test_nb_lost_keeps_last_desired_and_never_deletes(self):
    # converge; then FakeNb.synced_value=False and snap=empty; advance clock 1h; reconcile -> no deletes;
    # wipe one owned address from FakeKernel -> it is re-added
def test_nb_back_with_empty_data_still_honours_hold_and_bulk(self):   # synced again with empty snapshot at t+31 -> refused (bulk), nothing deleted
def test_stop_writes_nothing(self):                       # run() in a thread, stop(), join < 2 s; writes list unchanged since last reconcile
def test_restart_writes_nothing(self):                    # converge with Agent A; new Agent B, same state_file and fakes -> zero writes on first reconcile
def test_reload_picks_up_new_tenant_prefix(self):         # rewrite config file adding 2001:db8:5::/48, FakeNb has a subnet in it -> after reload() route appears
def test_reload_with_bad_config_keeps_old_settings(self): # write 'tenant_prefixes = garbage'; reload() does not raise; next reconcile identical to before; error logged
def test_reload_switches_observe_to_enforce(self):
def test_notify_is_debounced(self):                       # DEBOUNCE patched to 0.05; 20 notify() in 10 ms -> exactly one full reconcile
def test_periodic_full_and_frr_reconcile(self):           # intervals patched small -> both kinds observed
def test_unexpected_exception_does_not_kill_loop(self):   # FakeKernel.addresses raises RuntimeError once -> loop still running, next cycle ok

# test_main.py
def test_status_prints_last_report(self):   # state file from a converged fake run -> output contains 'br-ext', '100.64.0.1/15', the report time, mode
def test_status_without_state_file_returns_1(self):
def test_invalid_config_returns_2(self):
def test_format_status_shows_conflicts_errors_and_pending(self):
```

- [ ] **Step 2: 运行,确认失败** → **Step 3: 实现三个 Python 文件和两个样例文件** → **Step 4: 确认 17 个通过**

- [ ] **Step 5: 全量验证**

Run: `$PY -m unittest discover -s ovn_evpn_offramp/tests/unit -t . -v && systemd-run --scope -q -p MemoryMax=8G timeout 300 unshare -n /var/tmp/ovn-evpn-offramp-venv/bin/python -m unittest ovn_evpn_offramp.tests.functional.test_kernel -v && /var/tmp/ovn-evpn-offramp-venv/bin/flake8 ovn_evpn_offramp && systemd-analyze verify etc/systemd/ovn-evpn-offramp.service; grep -rn 'eventlet\|oslo_service\|privsep\|stevedore\|neutron_lib\|jinja2\|ovn_bgp_agent' ovn_evpn_offramp setup.cfg requirements.txt`
Expected: 全部测试 OK;flake8 无输出;`systemd-analyze` 只允许报"可执行文件不存在";最后的 `grep` 没有任何输出。

- [ ] **Step 6: 用真实入口冒烟一次**

Run: 写一份临时配置(`ovn_nb_connection = tcp:127.0.0.1:1`、`state_file` 指向临时目录、`mode = observe`),在 `unshare -n` 里启动 `ovn-evpn-offramp --config-file <它>`,5 秒后发 `SIGHUP`,再 3 秒后发 `SIGTERM`。
Expected: 进程在 2 秒内以 0 退出;日志里有"NB not connected"一类的重试信息和一次重读配置的记录,没有回溯;`ovn-evpn-offramp --config-file <它> status` 返回 0 并显示 `nb_synced: false`。

- [ ] **Step 7: 提交**(`agent: event-debounced reconcile loop, reload on SIGHUP, status command, deployment samples`)

---

## 设计条目与任务对照

| 设计 | 任务 |
|---|---|
| 6.1 配置 | 1(选项、解析)、8(重读) |
| 6.2 订阅的表、不写 NB | 7 |
| 6.3 ①②③④ | 2;"已被别人的宣告覆盖"在 6 |
| 6.4 触发、顺序、归属、删除保护、observe | 6(核对)、8(触发、合并事件) |
| 6.5 运行方式、停止和重启、reload、status | 8;协议号在 4 |
| 6.6 代码结构、删除、依赖 | 1 |
| 6.7 测试 | 2、6(假后端)、4(命名空间);`frr.py` 对真实 FRR 的测试留到测试床 |
| 反目标 | 6(`test_foreign_objects_never_deleted`、`test_no_delete_while_nb_unsynced`)、2(租户劫持的各条拒绝)、8(`test_stop_writes_nothing`、`test_restart_writes_nothing`) |
| 第 7 节上线步骤 | 不在本计划内 |
