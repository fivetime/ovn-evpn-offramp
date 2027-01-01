# Backend Interface and Event Model Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Put the kernel and FRR behind one backend interface, drive the agent from a pending-work table fed by events, and add kernel change notifications — with version-one behaviour otherwise unchanged.

**Architecture:** `ovn_evpn_offramp/backends/` holds the interface (`base.py`), a registry and the two backends. The reconciler takes a `{kind: backend}` mapping and a set of kinds to look at instead of `kernel, frr, frr_only`. The agent owns a list of `Target` objects (one in this version) and a single-threaded loop that reads an `events.Pending` table; events are hints that never carry the change.

**Tech Stack:** Python 3.12+, stdlib threads, pyroute2, oslo.config, unittest. No new dependencies.

**Spec:** `docs/superpowers/specs/2027-01-01-backends-and-events-design.md` (binding). The safety rules of `docs/superpowers/specs/2026-12-31-egress-gateway-agent-design.md` stay in force.

## Global Constraints

- Machine rules: read `.superpowers/sdd/2026-12-31-egress-gateway-agent/house-rules.md` and obey it. Never connect to a real OVN database. Never run `vtysh`. Tests that change the kernel run only inside `unshare -n`. A test that calls `cmd.main.main` must replace `Agent`. Never start the real agent.
- Nothing was ever deployed: no aliases, no deprecated option names, no compatibility shims for old state files or old names.
- `reconciler.py`, `agent.py`, `events.py`, `target.py` must not import or name a concrete backend (`kernel`, `frr`) when the plan is complete; only `backends/__init__.py` does.
- No safety rule of the earlier design may get weaker. An existing test assertion may change only where this plan names the change (message prefixes, renamed keys, renamed parameters); otherwise an assertion that fails is a regression to fix in the code.
- Kind names and order: `KINDS = ('addresses', 'routes', 'announcements')`. Additions go in this order, deletions in the reverse order.
- Test commands (all must pass at the end of every task):
  - unit: `systemd-run --scope -q -p MemoryMax=8G timeout 300 /var/tmp/ovn-evpn-offramp-venv/bin/python -m unittest discover -s ovn_evpn_offramp/tests/unit -t .`
  - kernel functional: `systemd-run --scope -q -p MemoryMax=8G timeout 300 unshare -n /var/tmp/ovn-evpn-offramp-venv/bin/python -m unittest discover -s ovn_evpn_offramp/tests/functional -t . -p 'test_kernel*.py'`
  - NB functional: `systemd-run --scope -q -p MemoryMax=8G -E OVN_NB_SCHEMA=/root/openstack/ovn/ovn-nb.ovsschema timeout 300 /var/tmp/ovn-evpn-offramp-venv/bin/python -m unittest ovn_evpn_offramp.tests.functional.test_nb`
  - `/var/tmp/ovn-evpn-offramp-venv/bin/flake8 ovn_evpn_offramp` prints nothing.
- No real site data anywhere: only documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`, `2001:db8::/32`) and private AS numbers `64496`–`64511` / `4200000000`+.
- Code, comments and commit messages in English. Commits: author identity of the existing history (`E=$(git log -1 --format=%ae); N=$(git log -1 --format=%an); git -c user.email="$E" -c user.name="$N" commit …`, never print the e-mail), `git add` by explicit path, one trailer `Co-authored-by: Claude Fable 5.2 <noreply@anthropic.com>`, no session link, no amend, no push.
- Do not edit `docs/superpowers/plans/2026-12-31-*` or either spec.

## Review Focus

1. A partial run that sees only routes, while an address, a route and an announcement are all due and a full run has just refused the batch: it must delete nothing. (Task 5)
2. Kernel events arriving every second for minutes: the 15-second announcement run still happens on time. (Task 8)
3. An event that arrives while a reconciliation is running is not lost: it causes a run afterwards. (Task 8)
4. A device added by SIGHUP reload is watched without a restart. (Task 9)
5. The NB connection is replaced and the data is identical: each target still gets a full run, so `nb_synced` is true again. (Task 8)

---

### Task 1: Backend interface, registry and contract tests

**Files:**
- Create: `ovn_evpn_offramp/backends/__init__.py`, `ovn_evpn_offramp/backends/base.py`
- Create: `ovn_evpn_offramp/tests/unit/backend_contract.py`, `ovn_evpn_offramp/tests/unit/test_backends.py`

**Interfaces:**
- Produces (`backends/base.py`):
  - `KINDS = ('addresses', 'routes', 'announcements')`
  - `class BackendError(Exception)`, `class ScopeNotFound(BackendError)`, `class Conflict(BackendError)`
  - `@dataclasses.dataclass(frozen=True) class Capabilities` with `replace: frozenset[str] = frozenset()`, `scoped: frozenset[str] = frozenset()`, `notifies: bool = False`
  - `class Backend` with class attributes `name: str`, `kinds: frozenset[str]`, `capabilities: Capabilities`, and methods exactly as spec §4.2: `check_config(cls, conf)` (classmethod, default: nothing), `from_conf(cls, conf)` (classmethod, default `return cls()`), `list(kind, scope)`, `add(kind, obj) -> bool`, `replace(kind, obj) -> bool` (default raises `NotImplementedError`), `remove(kind, obj)`, `watch(notify, devices)` (default: nothing), `close()` (default: nothing). `list/add/remove` raise `NotImplementedError` in the base.
- Produces (`backends/__init__.py`):
  - `register(cls)` — adds `cls` under `cls.name`; `ValueError` on a duplicate name.
  - `get_class(name) -> type[Backend]` — `ValueError('unknown backend "<name>"')` if not registered.
  - `names() -> tuple[str, ...]` sorted.
- Produces (`tests/unit/backend_contract.py`): `class BackendContract` — a mixin (not a `TestCase`, so it is not collected alone) whose users define `make_backend()` returning a fresh backend and `samples` — a dict `{kind: (obj_a, obj_b)}` of two distinct valid objects per supported kind with the same scope, plus `conflicting` — `{kind: (obj, rival)}` for kinds where a different object in the same place must make `add` raise `Conflict` (may be empty). It checks, for every kind in `backend.kinds`:
  - `capabilities.replace` and `.scoped` are subsets of `kinds`;
  - `list` of an empty target returns an empty set, of type `set` or `frozenset`;
  - `add` of an absent object returns `True` and the object is then listed; for a backend that can tell (`self.tells_created = True`, default) a second `add` returns `False` and raises nothing;
  - `remove` makes it disappear from `list`; `remove` of an absent object raises nothing;
  - `add(kind, rival)` raises `Conflict` after `add(kind, obj)` for each `conflicting` pair, and `obj` is still listed;
  - every exception raised by the backend under test in these checks is a `BackendError`;
  - `close()` after additions leaves `list` results unchanged when a new backend from `make_backend_again()` (optional hook, default: skip) reads the same target.

- [ ] **Step 1:** Write `test_backends.py`: registry tests (`register` twice → `ValueError`; `get_class('nope')` → `ValueError` containing `nope`; `names()` sorted) and a `MemoryBackendContractTest(BackendContract, unittest.TestCase)` over a 30-line in-test `_MemoryBackend(Backend)` serving all three kinds from sets (scoped: addresses, routes; replace: routes; `Conflict` for another route with the same `dst`). Objects: `model.Address('br-a', '192.0.2.1/24')`, `model.Route('2001:db8:1::/64', '2001:db8::1', 'br-a')`, `'192.0.2.0/24'`.
- [ ] **Step 2:** Run the unit suite: the new tests fail on import.
- [ ] **Step 3:** Implement `base.py`, `__init__.py`, `backend_contract.py`.
- [ ] **Step 4:** Run all test commands; unit count grows, nothing else changes.
- [ ] **Step 5:** Commit: `backends: the interface, the registry and contract tests`.

---

### Task 2: Kernel backend

**Files:**
- Move: `ovn_evpn_offramp/kernel.py` → `ovn_evpn_offramp/backends/kernel.py` (`git mv`)
- Modify: `ovn_evpn_offramp/reconciler.py`, `ovn_evpn_offramp/agent.py` (imports only), `ovn_evpn_offramp/tests/unit/fakes.py`, every test importing `ovn_evpn_offramp.kernel`
- Test: `ovn_evpn_offramp/tests/functional/test_kernel_contract.py` (new), `ovn_evpn_offramp/tests/unit/test_backends.py`

**Interfaces:**
- Consumes: Task 1.
- Produces:
  - `KernelError(base.BackendError)`, `DeviceNotFound(KernelError, base.ScopeNotFound)`, `RouteExists(KernelError, base.Conflict)`.
  - `class Kernel(base.Backend)`: `name = 'kernel'`, `kinds = {'addresses', 'routes'}`, `capabilities = Capabilities(replace={'routes'}, scoped={'addresses', 'routes'}, notifies=False)` (Task 9 sets `notifies=True`). Registered in `backends/__init__.py`.
  - `Kernel.list(kind, scope)`, `.add(kind, obj)`, `.replace(kind, obj)`, `.remove(kind, obj)` dispatch to the existing `addresses/routes/add_address/add_route/replace_route/del_address/del_route`, which stay as they are (the functional tests keep calling them). A kind outside `kinds` → `ValueError`.
  - `FakeKernel` in `fakes.py` becomes a `base.Backend` the same way (same class attributes, same dispatch); its `writes` entries keep the old method names (`'add_address'`, …) so existing assertions hold.

- [ ] **Step 1:** Add `FakeKernelContractTest(BackendContract, TestCase)` to `test_backends.py` and `KernelContractTest(BackendContract, TestCase)` to the new functional file (dummy device `edge0` created in `setUp` with pyroute2, as `test_kernel.py` does; `conflicting = {'routes': (route, same dst other via)}`; `make_backend_again` returns a new `Kernel()`).
- [ ] **Step 2:** Run: both fail (no `list`/`add`).
- [ ] **Step 3:** Move the module, fix imports, make the exceptions subclass the base ones, add the dispatch methods to `Kernel` and `FakeKernel`, register `Kernel`.
- [ ] **Step 4:** All test commands pass; the kernel functional command now runs both `test_kernel.py` and `test_kernel_contract.py`.
- [ ] **Step 5:** Commit: `backends: the kernel behind the interface`.

---

### Task 3: FRR backend and its own configuration group

**Files:**
- Move: `ovn_evpn_offramp/frr.py` → `ovn_evpn_offramp/backends/frr.py`
- Modify: `ovn_evpn_offramp/config.py`, `ovn_evpn_offramp/cmd/main.py`, `ovn_evpn_offramp/agent.py`, `ovn_evpn_offramp/reconciler.py` (imports), `ovn_evpn_offramp/tests/unit/fakes.py`, `etc/ovn-evpn-offramp.conf.sample`, `README.rst`, tests importing `ovn_evpn_offramp.frr` or setting `bgp_as`
- Test: `ovn_evpn_offramp/tests/unit/test_backends.py`, `test_frr.py`, `test_config.py`, `test_main.py`

**Interfaces:**
- Produces:
  - `FrrError(base.BackendError)`.
  - `class Frr(base.Backend)`: `name = 'frr'`, `kinds = {'announcements'}`, `capabilities = Capabilities()`. `list('announcements', None)` → `networks()`; `add` → `add_network` then `True` (FRR cannot tell, spec §4.4 rule 1); `remove` → `del_network`. Registered.
  - `Frr.check_config(conf)`: `ValueError('[frr] bgp_as is not set')` when `conf.frr.bgp_as is None`. `Frr.from_conf(conf)` → `cls(conf.frr.bgp_as)`.
  - `config.py`: `bgp_as` leaves `[DEFAULT]`; new group `frr` with `IntOpt('bgp_as')` (same bounds and help as today). `config.frr_opts` exported like `offramp_opts`.
  - `cmd/main.check_config` no longer checks `bgp_as` itself: it calls `Frr.check_config(conf)` for now (Task 7 replaces this with the selected backends).
  - `FakeFrr` becomes a `base.Backend` (dispatching to its existing `networks/add_network/del_network`, `writes` unchanged).
  - `reconciler._add`: the `or kind == 'announcements'` exception is removed — `Frr.add`/`FakeFrr.add` return `True` instead. Nothing else in the reconciler changes in this task.

- [ ] **Step 1:** Tests: `FrrContractTest` (real `Frr` with an injected fake `run` that keeps a running-config string; `tells_created = False`) and `FakeFrrContractTest` in `test_backends.py`; in `test_config.py`/`test_main.py` move `bgp_as` to `[frr]` and add "missing `[frr] bgp_as` exits 2 with a message naming `[frr] bgp_as`".
- [ ] **Step 2:** Run: fail.
- [ ] **Step 3:** Implement; update the sample config (a `[frr]` section with `bgp_as = 64500`) and the README option table.
- [ ] **Step 4:** All test commands pass; `git grep -n "DEFAULT\] bgp_as\|conf\.bgp_as"` prints nothing.
- [ ] **Step 5:** Commit: `backends: FRR behind the interface, bgp_as moves to [frr]`.

---

### Task 4: The reconciler works on a backend mapping

Mechanical: same behaviour, generic code.

**Files:**
- Modify: `ovn_evpn_offramp/reconciler.py`, `ovn_evpn_offramp/agent.py`, `ovn_evpn_offramp/tests/unit/test_reconciler.py`, `test_agent.py`, `test_main.py`

**Interfaces:**
- Produces:
  - `Reconciler(backends, state, now=time.time, monotonic=time.monotonic)` where `backends` maps every kind of `KINDS` to a `Backend` (`ValueError` if a kind is missing or its backend does not serve it).
  - `Reconciler.run(desired, *, devices, nb_synced, enforce, hold_time, kinds=None, guard_gap=GUARD_GAP)`; `kinds=None` means all. In this task only `None` and `frozenset({'announcements'})` are accepted (`ValueError` otherwise — Task 5 lifts this); `frozenset({'announcements'})` behaves exactly as `frr_only=True` does today.
  - `reconciler.py` imports `backends.base` only: `_BACKEND_ERRORS` → `base.BackendError`, `RouteExists` → `base.Conflict`, `DeviceNotFound` → `base.ScopeNotFound`, `_KINDS` → `base.KINDS`.
  - Listing: for each device (sorted), the kinds in `capabilities.scoped` of their backends, in `KINDS` order; `ScopeNotFound` is reported once and skips the device, as today. Then each unscoped kind with scope `None`. **Named message change:** a list error is reported as `'<backend.name>: <error>'` for every backend (today only FRR has the prefix); update the assertions that compare kernel list errors.
  - Route changes use `backend.replace('routes', route)` when `'routes' in backend.capabilities.replace`; otherwise raise `NotImplementedError` for now (Task 5).
  - `Agent(conf, nb=None, backends=None, now=…, monotonic=…)`: `backends` is the `{kind: Backend}` mapping; the default builds `Kernel.from_conf(conf)` and `Frr.from_conf(conf)` once each (Task 7 replaces this with the configured selection). `Agent.reconcile_once(kinds=None)` replaces `frr_only`.
  - The state/report layout is untouched in this task (`frr_check` stays until Task 5).

- [ ] **Step 1:** In the tests replace `Reconciler(kernel, frr, …)` by the mapping, `frr_only=True` by `kinds=frozenset({'announcements'})`, `Agent(…, kernel=k, frr=f)` by `backends=`; add a test that a missing kind and a backend that does not serve its kind raise `ValueError`.
- [ ] **Step 2:** Run: fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** All test commands pass. `grep -n "kernel\|frr" ovn_evpn_offramp/reconciler.py` shows only comments/docstrings that describe `frr_check` (gone in Task 5) — no import, no attribute.
- [ ] **Step 5:** Commit: `reconciler: work on a mapping of kinds to backends`.

---

### Task 5: Partial runs for any set of kinds

**Files:**
- Modify: `ovn_evpn_offramp/reconciler.py`, `ovn_evpn_offramp/state.py` (only if the report layout needs it), `ovn_evpn_offramp/cmd/main.py` (status), `README.rst`
- Test: `ovn_evpn_offramp/tests/unit/test_reconciler.py`, `test_main.py`, `fakes.py`

**Interfaces:**
- Produces — `run(kinds=…)` accepts any non-empty subset of `KINDS`, with the rules of spec §6.4:
  1. Only kinds in the set are listed; kinds outside it are neither added nor deleted.
  2. Kinds outside the set still count for the delete guards exactly as kernel objects do in today's `frr_only` run (ownership-based `unwanted`, hold timers, bulk guard). `test_frr_only_run_does_not_get_around_bulk_guard` and `test_frr_only_run_evaluates_guards` stay, renamed `test_partial_run_…`, assertions unchanged.
  3. When announcements are not listed (outside the set, or their list failed): an existing hold timer of an owned announcement is not cleared by this run; a new timer starts only for an announcement that is not desired at all (today's behaviour on an FRR error, keep `test_frr_networks_error_means_no_frr_writes_but_timers_run` green).
  4. Delete order: a run deletes objects of kind K only if its set contains K and every kind deleted before K (`announcements` → `routes` → `addresses`). So `{'announcements'}` may delete announcements; `{'routes'}`, `{'addresses'}`, `{'addresses', 'routes'}` delete nothing; guards and timers are still evaluated. A full run is unchanged (also when FRR fails to list).
  5. Backend without in-place replace (`'routes' not in capabilities.replace`): when the wanted route differs from exactly one owned route to the same destination on the same device, in one run `remove` the old one, `add` the new one, no hold time; if the `add` fails, `add` the old one back (ownership kept if that succeeds) and report the error. Conflict rules for foreign routes are the same as in the replace branch.
  6. Report storage: the state's `report` is the last full report plus `'partial': {key: report_dict}` where `key` is the sorted kind names joined by `+` (`'announcements'`, `'addresses+routes'`); each partial run overwrites its key; a full run stores `'partial': {}`. The `frr_check` key is gone. The per-run log de-duplication (`self._logged`) is keyed the same way.
  - `ovn-evpn-offramp status` prints each entry of `partial` after the full report under a heading naming the kinds, in place of the FRR check.
- `fakes.py`: `FakeKernel.capabilities` can be overridden per instance to drop `replace` for rule 5 tests.

- [ ] **Step 1:** Write tests, one per rule:
  - rule 1: `kinds={'routes'}` with a missing address and a missing route → only the route is added, no `list`/write of addresses or announcements.
  - rule 2 / Review Focus 1: own 1 address, 3 routes, 1 announcement; desired drops the address, one route and the announcement; run full runs until the hold time has passed and the bulk guard refuses; then `kinds={'routes'}` → nothing deleted, refusal reported; then `kinds={'addresses','routes'}` → nothing deleted.
  - rule 3: an owned announcement covered by a foreign larger prefix has a timer from a full run; a `kinds={'addresses','routes'}` run leaves `state.missing_since` for it unchanged; the next full run after the hold time withdraws it.
  - rule 4: desired drops one route of many (not bulk), hold time passed: `kinds={'routes'}` keeps it, a full run deletes it; `kinds={'announcements'}` deletes a due announcement.
  - rule 5: no-replace backend, next hop changes → writes are `del_route(old)`, `add_route(new)`, ownership moves; with `add_route` failing → old route is back and owned, error reported; a foreign route to the destination → conflict, nothing removed.
  - rule 6: layout after partial, second partial of another key, then full; `status` output shows a partial section and no `frr_check`.
- [ ] **Step 2:** Run: fail.
- [ ] **Step 3:** Implement. Remove the `ValueError` restriction and the `NotImplementedError` of Task 4.
- [ ] **Step 4:** All test commands pass; `git grep -n "frr_check\|frr_only" -- ovn_evpn_offramp README.rst` prints nothing.
- [ ] **Step 5:** Commit: `reconciler: partial runs for any set of kinds`.

---

### Task 6: The pending-work table

**Files:**
- Create: `ovn_evpn_offramp/events.py`
- Test: `ovn_evpn_offramp/tests/unit/test_events.py`

**Interfaces:**
- Produces `class Pending(monotonic=time.monotonic)`:
  - Writers, callable from any thread: `nb_changed()`, `target_changed(target: str, kinds)`. Callable from a signal handler as well (must only set a flag and put to a `queue.SimpleQueue`, no lock): `request_reload()`, `request_stop()`.
  - Reader (the loop thread only):
    - `stopping -> bool` (property; never cleared)
    - `take_reload() -> bool` (returns and clears)
    - `nb_since -> float | None` — monotonic time `nb_changed()` was first called since the last `take_nb()`; `take_nb()` clears it.
    - `kinds_since(target) -> tuple[frozenset[str], float] | None` — pending kinds of the target and when the first of them was recorded; `take_kinds(target, kinds=None) -> frozenset[str]` removes and returns the given kinds (all if `None`); if some remain, their "since" is kept.
    - `targets() -> tuple[str, ...]` with pending kinds.
    - `wait(timeout)` — returns when a writer has been called since the last `wait` returned, or after `timeout` seconds (`None` = forever, `<= 0` = at once).
  - Any number of identical calls leave one entry: memory does not grow with the number of events.
  - Writers that share state with the reader other than the two signal-safe ones may use a `threading.Lock`; the signal-safe ones must not take it.

- [ ] **Step 1:** Tests: merging (`target_changed('t', {'routes'})` ×1000 then `{'addresses'}` → one entry `{'addresses','routes'}`, "since" is the first time, using an injected clock); `take_kinds` partial removal keeps "since"; `take_nb`/`nb_since`; `take_reload` clears, `stopping` stays; `wait` returns early when a writer runs in another thread and times out otherwise; a writer called between two `wait`s makes the second return at once; `request_reload`/`request_stop` work while the lock is held by the test (proves they take no lock).
- [ ] **Step 2:** Run: fail. **Step 3:** Implement. **Step 4:** All test commands pass.
- [ ] **Step 5:** Commit: `events: a table of pending work`.

---

### Task 7: Backend selection and targets

**Files:**
- Create: `ovn_evpn_offramp/target.py`
- Modify: `ovn_evpn_offramp/config.py`, `ovn_evpn_offramp/agent.py`, `ovn_evpn_offramp/cmd/main.py`, `etc/ovn-evpn-offramp.conf.sample`, `README.rst`
- Test: `ovn_evpn_offramp/tests/unit/test_config.py`, `test_agent.py`, `test_main.py`, new `test_target.py`

**Interfaces:**
- Produces (`config.py`, group `[offramp]`, none of them mutable): `address_backend` (default `kernel`), `route_backend` (default `kernel`), `announcement_backend` (default `frr`); `frr_reconcile_interval` is renamed `announcement_reconcile_interval` (same default 15, same bounds, still mutable).
  - `config.selected_backends(conf) -> dict[str, type[Backend]]` keyed by kind; `ValueError` naming the option when the name is not registered or the class does not serve the kind (e.g. `announcement_backend = kernel`).
- Produces (`target.py`):
  ```python
  @dataclasses.dataclass
  class Target:
      name: str
      settings: model.Settings
      backends: dict[str, base.Backend]      # kind -> backend
      state: state.State
      reconciler: reconciler.Reconciler
      snapshot: model.Snapshot | None = None
      snapshot_sync_id: object = None        # as Agent._snapshot_sync_id today
      last_full: float = -math.inf           # monotonic
      last_announcements: float = -math.inf

      def distinct_backends(self) -> tuple[base.Backend, ...]
  ```
  - `target.build(name, conf, settings, state_path, backends=None, now=…, monotonic=…) -> Target`: with `backends=None` it creates one instance per distinct selected class via `from_conf(conf)` and maps the kinds to it.
- `Agent`: holds `self.targets` — a list with one `Target` named `default` using `conf.state_file`; `Agent(conf, nb=None, backends=None, …)` keeps its test hook. The per-target fields replace `Agent._snapshot`, `_snapshot_sync_id`, `_last_full`, `_last_frr`. `Options.frr_reconcile_interval` → `announcement_reconcile_interval`. Loop behaviour is unchanged in this task.
- `cmd/main.check_config`: calls `check_config(conf)` of each distinct selected class (replacing the direct `Frr.check_config` call), so `[frr] bgp_as` is required only when a selected backend is `frr`.
- `agent.py` and `target.py` import no concrete backend.

- [ ] **Step 1:** Tests: defaults select `Kernel, Kernel, Frr`; unknown name and wrong kind → `ValueError` naming the option, and `main` exits 2; the three options are not in the mutable set; one instance serves two kinds (`target.backends['addresses'] is target.backends['routes']`, `len(distinct_backends()) == 2`); with a registered test backend class serving announcements and selected, a missing `[frr] bgp_as` is not an error; existing agent tests pass with the renamed option.
- [ ] **Step 2:** Run: fail. **Step 3:** Implement; sample config and README document the four options. **Step 4:** All test commands pass; `git grep -n "frr_reconcile_interval"` prints nothing outside `docs/`; `grep -n "import.*kernel\|import.*frr" ovn_evpn_offramp/agent.py ovn_evpn_offramp/target.py ovn_evpn_offramp/reconciler.py` prints nothing.
- [ ] **Step 5:** Commit: `agent: backends chosen by configuration, one target object`.

---

### Task 8: The event loop

**Files:**
- Modify: `ovn_evpn_offramp/agent.py`, `ovn_evpn_offramp/cmd/main.py` (signal handlers call the new requests if names change)
- Test: `ovn_evpn_offramp/tests/unit/test_agent.py`

**Interfaces:**
- Consumes: `events.Pending` (Task 6), `Target` (Task 7), `Reconciler.run(kinds=…)` (Task 5).
- Produces: `Agent` keeps `notify()` (→ `pending.nb_changed()`), `request_reload()`, `stop()`, `run()`, `reload()`, `reconcile_once(kinds=None, target=None)`; adds `target_changed(target_name, kinds)` (→ `pending.target_changed`). Constant `DEBOUNCE = 1.0` stays.
- The loop does the first thing that is due, in this order (spec §6.3):
  1. stopping → return.
  2. reload requested → `reload()`; on success a full run of every target at once.
  3. a target whose `last_full + reconcile_interval` has passed → full run of that target.
  4. `nb_since` is at least `DEBOUNCE` old → `take_nb()`, then for each target: skip only if its `snapshot_sync_id` is not `None`, equals `nb.sync_id()`, and `nb.snapshot()` equals its `snapshot` (today's `_is_reconciled`, per target); otherwise a full run.
  5. a target whose pending kinds are at least `DEBOUNCE` old → run with exactly those kinds.
  6. a target whose `last_announcements + announcement_reconcile_interval` has passed → run with `{'announcements'}`.
  7. otherwise `pending.wait(time until the earliest of the above)`.
- Clearing rules:
  - Pending kinds and the NB flag are taken **before** the run lists anything, so what arrives during a run stays pending.
  - A full run takes all pending kinds of its target; a partial run takes only its own.
  - The NB flag is taken only in step 4.
  - `last_announcements` is set only by a run whose kinds include `announcements`; `last_full` only by a full run (a full run sets both).
  - A partial run uses the target's snapshot of its last full run and does not fetch one; `nb_synced` as today.
  - A failed run (exception) still advances the timers, as today, and is logged.
- `guard_gap` as today with the renamed interval.

- [ ] **Step 1:** Tests with a fake clock / the existing loop test helpers and fake backends:
  - order: with several things due at once the loop picks them in the order above;
  - Review Focus 2: `target_changed('default', {'routes'})` once a second for 60 s of fake time → a `{'announcements'}` run happens every 15 s, and a partial `{'routes'}` run at most once a second;
  - Review Focus 3: a fake backend whose `list` calls `agent.target_changed(...)` and `agent.notify()` during the run → another run follows without a new event;
  - Review Focus 5: fake NB whose `sync_id()` changes while `snapshot()` stays equal → step 4 does a full run and the next report has `nb_synced` true;
  - unchanged snapshot and same sync id → step 4 does nothing;
  - debounce counts from the first event (events every 0.5 s do not postpone the run);
  - a full run clears pending kinds; a `{'routes'}` run leaves pending `{'addresses'}`;
  - reload success → immediate full run; reload failure → options kept, no run;
  - a run that raises is logged and the loop goes on at the next interval.
- [ ] **Step 2:** Run: fail. **Step 3:** Implement. **Step 4:** All test commands pass.
- [ ] **Step 5:** Commit: `agent: a loop over pending work`.

---

### Task 9: Kernel change notifications

**Files:**
- Modify: `ovn_evpn_offramp/backends/kernel.py`, `ovn_evpn_offramp/agent.py`, `ovn_evpn_offramp/tests/unit/fakes.py`, `README.rst`
- Test: `ovn_evpn_offramp/tests/functional/test_kernel_watch.py` (new; matched by the kernel functional command), `ovn_evpn_offramp/tests/unit/test_agent.py`

**Interfaces:**
- Produces: `Kernel.capabilities.notifies = True`; `Kernel.watch(notify, devices)` starts one daemon thread that subscribes to netlink link, address and route notifications (IPv4 and IPv6) and calls `notify(kinds)`:
  - a link or address message of a device whose name is in `devices()` (called for every message, so a reload is seen) → `notify(frozenset({'addresses', 'routes'}))`; a device that disappears is matched by the name it had;
  - a route message in the main table whose output device is in `devices()` or whose protocol is `ROUTE_PROTO` → `notify(frozenset({'routes'}))`;
  - everything else → nothing;
  - the thread never reads or writes addresses or routes through the backend; on any error of the subscription it logs once, waits, subscribes again and calls `notify(frozenset({'addresses', 'routes'}))`; an exception raised by `notify` or `devices` is logged and does not end the thread.
  - `Kernel.close()` ends the thread within 2 seconds and is safe to call twice or without `watch`. Calling `watch` twice raises `RuntimeError`.
- `Agent.run()`: after `nb.start()`, for every distinct backend of every target call `backend.watch(lambda kinds, name=target.name: self.target_changed(name, kinds), lambda: self.options.devices)`; on exit call `close()` on each, after `nb.stop()`. Neither changes anything on the target.
- `FakeKernel.watch` records its arguments so tests can fire notifications and read `devices()`.

- [ ] **Step 1:** Functional tests in the namespace (dummy devices `edge0` configured, `other0` not): each of — delete an address of `edge0`; delete a proto-201 route via `edge0`; add a foreign route via `edge0`; delete `edge0` and create it again — produces a notification with the kinds above within 2 s. Adding an address and a route on `other0` produces none within 1 s. After `devices` starts returning `{'edge0', 'other0'}` (Review Focus 4), a change on `other0` notifies. `close()` ends the thread. A `notify` that raises does not stop later notifications.
  Unit tests: `Agent.run()` calls `watch` once per distinct backend and `close` on exit; firing the recorded `notify` with `{'routes'}` leads to a `{'routes'}` run; the recorded `devices()` reflects a reload that adds a device; a removed address is back after the event-driven run while a removed-and-unwanted object is not deleted by it.
- [ ] **Step 2:** Run: fail. **Step 3:** Implement. **Step 4:** All test commands pass.
- [ ] **Step 5:** README: in Operations, say that outside changes on configured devices are repaired within about two seconds, that FRR is polled, and that event-driven runs never delete. Commit: `kernel: notify the agent of outside changes`.
