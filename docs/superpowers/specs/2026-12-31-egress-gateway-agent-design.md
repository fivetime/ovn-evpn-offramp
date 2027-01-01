# ovn-evpn-offramp:出口网关自动配置 agent 设计

日期:2026-12-31
状态:已批准(用户 2026-12-31)
后续:后端接口、由配置选后端、事件模型见
`2027-01-01-backends-and-events-design.md`;两份文档说法不一致的地方以那一份为准
(选项 `frr_reconcile_interval` 已改名 `announcement_reconcile_interval`,`bgp_as` 移到
`[frr]` 段,本文已同步)。

## 1. 意图

出口网关 100.64.0.14(VNI 14)是租户网络进出的唯一通道。现在每新增一个带
外部网关的路由器(IPv6 租户子网)或一个浮动 IP 地址池,都要人工改网关的
netplan 和 FRR 配置。本项目把 `ovn-bgp-agent` 的 fork 精简改造成只做一件事
的 agent:订阅 OVN NB 数据库,自动维护网关上这些随租户变化的配置。

## 2. 现状(2026-12-31 实测)

网关上手工维护、随租户变化的内容只有三类:

| 类别 | 现在的写法 | 位置 |
|---|---|---|
| 地址池网关地址 | `br-ext` 上的 `100.64.0.1/15`、`203.0.113.1/24`、`2001:db8:ef28:2a00:2:1::1/96` | netplan |
| 租户 IPv6 子网路由 | `…:2:2:1:0/112 via …:2:1:0:1095`、`…:2:2:4:0/112 via …:2:1:0:1258` | netplan |
| BGP 宣告 | `network 100.64.0.0/15`、`network 203.0.113.0/24`、IPv6 汇总 `…:2::/80`(配黑洞路由) | frr.conf |

其余内容(bond、`vlan-14` 上联、`vxlan-14`、网桥本身、loopback、BGP 邻居、
EVPN、BFD)是固定的,不随租户变化。

NB 里对应的数据(已在 the cluster 核对):

- 路由器外部口 `Logical_Router_Port.networks` 带地址和前缀,例如
  `100.64.2.205/15 2001:db8:ef28:2a00:2:1:0:1112/96`。
- 路由器默认路由 `Logical_Router_Static_Route` 带 `neutron:is_ext_gw=true`,
  下一跳就是地址池的网关地址(`100.64.0.1`、`203.0.113.1`、`…:2:1:0:1`)。
- 路由器内部口的 `networks` 是租户子网。
- OpenStack 的 IPv6 不做 SNAT,租户 IPv6 子网一律靠路由进出。IPv4 有两种
  出口:路由器只要有外部网关就有一个公网地址(SNAT 用),另外是浮动 IP。
  两者都在地址池的直连网段内,不需要路由。
  **(用户 12-31 确认:IPv4 租户子网不加路由)**
- 订阅 NB 而不是 SB:需要的表少、变化少、表结构稳定。**(用户 12-31 决定)**

## 3. 目标、非目标、反目标

**目标**

1. 新增/删除路由器外部网关、租户子网、地址池后,网关上的地址、路由、BGP
   宣告自动跟上,不再改 netplan 和 frr.conf。
2. 数据来源是 OVN NB 的订阅(事件触发)加定期全量核对。**(用户决定)**
3. 内核里的地址和路由被外部动作清掉后(例如 networkd 重启)自动补回。
4. 仓库里只留这件事用得到的代码。**(用户决定:去掉不要的东西)**

**非目标(本次不做)**

- 两台网关主备。agent 本身无状态、可以多实例运行,但同一个网关地址放在两台
  机器上需要单独设计。
- 网关上的转发过滤(默认拒绝)、SSH 加固、租户到节点网段的隔离。
- VNI 14 之外的 EVPN、Type-5、每路由器 VRF。
- 逐个宣告虚拟机地址、负载均衡 VIP。
- 监控指标接入(先提供日志和状态文件,指标另行和 AiOps-Monitor 对接)。

**反目标(出现即为失败)**

- 删除或改动不是 agent 自己加的地址、路由、BGP 宣告。
- NB 断连、重连重同步、数据暂时为空时,把现有配置撤掉。
- 租户通过创建子网让网关把别人的网段或底层网段的流量引到自己的路由器。
- agent 触碰上联口、loopback、BGP 邻居、EVPN 配置。
- agent 停止、重启、升级、崩溃或改配置时,网关上的地址、路由、BGP 宣告
  发生任何变化(agent 不在转发路径上,它不运行时网关照常转发)。

## 4. 约束

- 网关没有 OVS、不是 OVN chassis,没有容器运行时;Python 3.14.4,FRR 10.7.1,
  内核 7.0。
- 网关当前连不到 NB relay(`ovn-nb-relay`,192.0.2.10:6641,负载均衡只放行
  三个来源地址)。放行网关是 GitOps 改动,需要单独批准。
- 网关是全部租户流量的单点,任何改动都先只观察、再接管,每一步可退回。
- 宿主机持久配置放 gitans。

## 5. 方案比较

**方案 A(采用):以 stretched L2 驱动的逻辑为骨架,改成订阅 NB 的单一驱动**

原仓库四个驱动里,只有 `ovn_stretched_l2_bgp_driver` 不绑定本机 chassis:它
遍历所有路由器网关口,给租户子网加"子网 via 路由器外部地址"的路由,前提是
agent 所在机器有一个接口接在外部网络这个网段上(出口网关经 VNI 14 的 VXLAN
接入,不要求物理上同一个二层),和出口网关形态一致。保留它的模型,按第 6 节
改写,数据读取换成 NB。

**方案 B(不采用):保留 NB 驱动,在网关上装 OVS 并注册成 chassis**

NB 驱动三种接线方式都要本机 OVS 网桥、流表和 chassis 身份。给网关装 OVS、
加入 OVN 会把租户流量的唯一出口变成 OVN 的一部分,改动面和风险都大,而且
NB 驱动的逻辑是"宣告落在本机的端口",和网关要做的事不是一回事。

**方案 C(不采用):不用 fork,另写一个定时读 NB 的小脚本**

代码最少,但没有事件订阅,也不符合"fork 这个项目来改"的要求。

**BGP 宣告的做法(方案 A 内的选择)**

- 采用:agent 通过 `vtysh` 增删 `network` 语句,每 15 秒核对一次(沿用原项目
  `frr_sync` 的节奏)。新地址池不用碰 frr.conf。
- 不采用:FRR 里写 `redistribute connected` 加固定的前缀列表。agent 不用碰
  FRR,但新地址池仍要手改前缀列表,达不到目标 1。

## 6. 设计

### 6.1 配置

```ini
[DEFAULT]
mode = observe                 # observe 只算不写;enforce 才真正修改
reconcile_interval = 60        # 全量核对周期(秒)
announcement_reconcile_interval = 15   # 宣告单独核对的周期(秒)
removal_hold_time = 30         # 应删除的对象持续缺席这么久才删
bulk_removal_hold_time = 600   # 批量删除在 removal_hold_time 之外再多等这么久;0 = 不多等
# 允许 agent 自动删除的种类;没列出的种类只报告,由人工删除;空 = 什么都不自动删
# 写了 addresses 就必须同时写 routes 和 announcements,否则配置报错
automatic_removal = addresses, routes, announcements

[frr]
bgp_as = 4200000001

[ovn]
ovn_nb_connection = ssl:192.0.2.10:6641
ovn_nb_private_key / ovn_nb_certificate / ovn_nb_ca_cert = …

[offramp]
# 外部网络(NB 里的 Logical_Switch 名)对应网关上的设备
external_network_devices = neutron-00000000-0000-0000-0000-000000000000:br-ext
# 允许加路由的租户 IPv6 网段;空 = 不加任何租户路由
# (租户建子网时网段是自己填的,不设限就能把别人的网段引到自己的路由器;
#  12-31 核对:现网 Neutron 策略没有限制子网网段,也没有默认子网池)
public_ipv6_prefixes = 2001:db8:ef28:2a00:2:2::/96
# 允许管理的地址池范围;空 = 信任 NB(外部网络只有管理员能建)
allowed_pool_prefixes =
# 一台路由器都没有、只发浮动 IP 的地址池,NB 里看不到,在这里写
# "网关地址/前缀:设备",如 203.0.113.1/24:br-ext
static_gateway_addresses =
# 绝不触碰的范围(底层网、上联);与之重叠的地址/路由一律拒绝
# (loopback 100.64.0.14/32 不用写:它不是 agent 加的,本来就不会被碰)
protected_prefixes = 10.0.0.0/8, fc00::/7
# 由运营自己在 frr.conf 里宣告的汇总;其中的地址池不再逐个宣告(见 6.3 ④)
# 默认空 = 每个地址池都宣告;不接受默认路由
aggregate_announcements = 2001:db8:ef28:2a00:2::/80
```

### 6.2 订阅的表

`Logical_Router`、`Logical_Router_Port`、`Logical_Router_Static_Route`、
`Logical_Switch`、`Logical_Switch_Port`(只为找出哪些路由器口接在外部网络上)。
不订阅负载均衡、DHCP、任何 chassis 相关的列。agent 的代码里不包含任何写 NB
的调用。

### 6.3 从 NB 推出"应有状态"

一个纯函数 `compute_desired(NB 快照, 配置)`,不碰内核,结果是三个集合。

**外部口**:外部网络(`external_network_devices` 里的 Logical_Switch)上类型为
`router` 的端口,其 `router-port` 指向的路由器口。只处理这些路由器。

**① 地址池网关地址**:对每个外部口的每个 `networks` 项,取前缀 P;在同一台
路由器带 `neutron:is_ext_gw=true` 的静态路由里找下一跳落在 P 内的地址 G;
应有地址 = `G/len(P)`,加在对应设备上。找不到 G 的前缀不加地址。

**② 租户子网路由(只做 IPv6)**:对每台有外部口的路由器,取每个非外部口的
`networks` 项的网段 N,依次过滤:

1. N 是 IPv4 → 跳过(IPv4 租户子网一律不加路由,不读 `snat` 行);
2. N 不在 `public_ipv6_prefixes` 内 → 跳过;`public_ipv6_prefixes` 只接受全球单播 IPv6,配置里写了 ULA、链路本地等非全球单播网段会在加载时报错。网关只路由公网 IPv6:租户的 ULA 子网不加路由,彼此重叠与网关无关;
3. N 与 `protected_prefixes` 或任一地址池前缀重叠 → 跳过并报错;
4. N 与另一台路由器声明的网段相同或重叠(有争议)→ 谁都不能因此得到新路由,
   报错。但 agent 已经加过的那条路由冻结:原样保留,不删、不改下一跳、不计
   删除计时,被外部清掉时照常补回,并在状态的 `contested` 里列出。否则租户
   只要建一个重叠的子网就能让别人的路由被撤掉。等争议消失后恢复正常处理:
   原来的声明还在就继续保留;只剩另一方时,另一方按正常流程得到路由,旧路由
   按正常流程删除。

通过的生成路由 `N via <该路由器同地址族的外部地址> dev <设备>`。下一跳所在的
地址池如果被拒绝(不在 `allowed_pool_prefixes` 内,或网关地址冲突),这条路由也不加,
并报错。

**③ 浮动 IP 和路由器公网地址**:不需要任何动作。它们都在 ① 的直连网段里,
按 ARP 直接送达;agent 不订阅 `NAT` 表。没有启用 SNAT 的路由器,IPv4 租户
网段在网关上没有路由,流量自然进不去,不需要专门处理。
只有一种情况 NB 里看不到:地址池里一台路由器都没有、只发浮动 IP。这种池在
`static_gateway_addresses` 里写一行(如 `203.0.113.1/24:br-ext`),按 ① 同样处理。

**④ BGP 宣告**:① 的每个前缀 P 生成一条 `network`。
如果 FRR 里已有不属于 agent、前缀**完全相同**的 `network` 语句,就算已经有人宣告,
agent 不加、不归自己、也不删。只是包含 P 的语句(`0.0.0.0/0`、`::/0`、更大的汇总)
不算:照常宣告 P,已加的也不撤。(原设计把更大的汇总也算作"已宣告";2027-01-01 上线
前验证时改掉:运行配置里有这条语句不等于 FRR 真的宣告了它,而且汇总代替不了地址池
自己的前缀,结果是人工加一条默认路由的 `network`,一分钟内全部地址池的宣告就被
撤掉。)地址池的网关地址不在设备上、这一轮也加不上(或设备不存在)时,不新增这个
地址池的宣告,列在状态的 `held` 里;只核对宣告的那些轮也先看地址在不在。已经有的
宣告不因此撤回,agent 自己的宣告丢了也照常补回。租户子网路由(②)不单独宣告,依靠 frr.conf 里现有的汇总。

例外只有一种:运营在 `aggregate_announcements` 里**明确列出**的汇总。**(用户
2027-01-01 决定)**

- P 等于某个列出的汇总或在它里面,**并且** FRR 运行配置里此刻有前缀与该汇总完全相同、
  不属于 agent 的 `network` 语句时,agent 不宣告 P。没列出的更大语句仍然不算。
- 对运营的要求:列出的汇总,它的 `network` 语句以及 FRR 真正宣告它所需要的东西(例如
  黑洞路由)必须写在 frr.conf 里,不能只在运行配置里。
- 列出了但 FRR 里没有这条语句(没写、被删、FRR 重启后丢了)时,严格在汇总**里面**的 P
  照常由 agent 宣告,并在状态的 `problems` 和日志里写明哪个汇总缺语句。三个例外,此时
  地址池可能没有人宣告:agent 重启后还没有拿到过 NB 数据;状态文件保存不了;地址池的
  网关地址不在(列在 `held` 里)。前两个 `problems` 里会写明,属于双重故障,作为已知
  限制接受,不为它增加状态。
- agent 绝不为列出的汇总创建 `network` 语句。所以 P **等于**列出的汇总、而语句不在时,
  P 不宣告,`problems` 里写明。(否则 FRR 还在读配置的一瞬间 agent 就会把它加成自己的,
  运营的语句回来后也分不清了,汇总里的其他地址池从此逐个宣告,P 离开 NB 时 agent 还会
  删掉运营写在 frr.conf 里的语句。)
- agent 已经拥有的语句,后来被列为汇总:仍算 agent 的,不覆盖任何地址池,`problems` 里
  写明;一旦它从 FRR 里消失,`enforce` 模式下 agent 立即放弃归属,不再补回,之后运营
  加上的同一条语句就算运营的。但 NB 数据已表明不需要它(或还没有 NB 数据)时,不立即放弃,
  走正常的删除流程,这样批量保护仍把它计算在内。因此没有无间隙的移交办法,间隙最短的
  步骤见 README。把 agent 正在宣告的前缀列进来、却没有写进 frr.conf,下次 FRR 重启或
  重载后这个地址池就没有人宣告,直到人工补上语句或把它从列表里去掉。
- 状态的 `desired` 总是列出全部地址池;被覆盖的另外列在 `covered` 里
  (`<地址池>: covered by <汇总>`),只有这一轮列出了 FRR 才有内容。
- agent 已经宣告了 P、后来 P 被汇总覆盖时,P 的宣告变成不需要,走正常的删除流程
  (`removal_hold_time`、批量保护、`automatic_removal`、删后重新列出确认),没有任何捷径。
  汇总的语句消失后,下一次宣告核对就补上 P。
- 只因为被覆盖而等待删除的宣告,等待时间必须是每一轮都看到被覆盖的连续时间。凡是看宣告
  的核对,不管 NB 是否同步、也不管是不是 `observe`,只要发现汇总不在,或者 FRR 列不出来,
  就清掉计时,以后从头计。(NB 数据已表明不需要的宣告不受影响;还没有 NB 数据时,
  一律从头计。)这只会推迟删除。
- FRR 这一轮列不出来时,不对汇总下任何结论:不加也不删。
- agent 从不添加或删除汇总本身的语句,它归运营管理,写在 frr.conf 里。agent 只看有没有
  这条语句,不判断 FRR 是否真的宣告了它(例如缺黑洞路由),这由运营保证。
- 列表里不接受 `0.0.0.0/0` 和 `::/0`。列表为空时,行为与没有这个选项时完全相同。

所有 ①④ 还要通过 `allowed_pool_prefixes`(非空时)和 `protected_prefixes` 检查。

用当前集群数据代入,结果等于现在手工配置的内容(三个网关地址、两条 IPv6 租户
路由、两条 IPv4 `network`),只多一条:IPv6 地址池自己的 `network …:2:1::/96`。
现有的 `…:2::/80` 汇总比它大,不再算作已经宣告了它。在 `aggregate_announcements`
里列出 `…:2::/80` 之后,这一条也不需要,应有状态又正好等于现在手工配置的内容。

### 6.4 核对与写入

- 触发:NB 任一订阅表有变化 → 合并 1 秒内的事件 → 整体重算一次。另外每
  `reconcile_interval` 无条件重算一次。不做逐事件的增量处理(状态很小,整体
  重算更不容易出错)。由变化触发的重算,如果快照和上次成功的全量核对完全
  相同、NB 连接也没有断过,就跳过;定期的重算从不跳过。
- FRR 每 `announcement_reconcile_interval` 单独核对一次,只看 `network` 语句,用的是上次
  全量核对时的 NB 快照,所以新地址池的宣告不会早于它的地址。上次全量核对没有
  正常完成,或之后 NB 连接断过,这份快照就不算已同步,不做删除。
- 比较对象:内核里设备上的地址、主表里出口为该设备的路由、FRR 运行配置里的
  `network` 语句。
- 顺序:先加后删;添加时先地址、再路由、最后 BGP,删除时反过来。同一个目的
  网段(或同一个地址)有替代对象时,替代的装好以后才删旧的;只有旧对象本身
  挡着新对象时才先删后加。
- 归属:agent 加的每个对象记入状态文件
  `/var/lib/ovn-evpn-offramp/state.json`;路由另外用专用的路由协议号标记,方便
  人工用 `ip route show proto` 查看。**只删除状态文件里有记录的对象。** 已经
  存在、不是 agent 加的对象(例如 netplan 里现有的地址)视为满足,不记录、
  也永不删除。只有确实由本进程新建或改动的对象才记录:列出之后、添加之前
  被别人抢先加上的相同对象不算 agent 的(FRR 分不出这种情况,`network` 语句
  除外)。删除之后要重新列出、确认已经不在,才去掉记录。
  每加成一个对象就立即保存一次状态文件,再去加下一个;绝不在加之前先记录(否则
  以后可能删掉别人的对象)。保存失败时这一轮到此为止;之后只补回文件里已有记录的
  对象,不加新的、也不删,直到能保存为止。
- 删除保护:
  - NB 未连接或首次同步未完成时,不做任何删除;
  - 应删除的对象要连续缺席 `removal_hold_time` 才删;
  - 一轮到期要删除的对象满足下面任一条时,整轮拒绝执行并报错,直到这一批里的
    每个对象都已连续缺席 `removal_hold_time` 加 `bulk_removal_hold_time`(默认
    600 秒,即 10 分钟,运营可改)才执行(后加入的对象会让整批重新等):
    超过已有记录的一半(且多于 3 个);其中有地址;某一类
    (地址、路由、`network`)的已有记录全部要删。所以撤掉一个地址池的网关
    地址默认至少要 10 分钟;
  - `automatic_removal` 列出允许自动删除的种类(`addresses`、`routes`、
    `announcements`,默认全部)。没列出的种类 agent 从不删除:缺席满
    `removal_hold_time` 后列在状态的 `manual` 里,由人工删除;归属记录和计时都
    保留,人工删掉、并且缺席满 `removal_hold_time` 加 `bulk_removal_hold_time`
    以后,agent 才去掉记录。例如不写 `addresses`,地址池的网关地址
    就不会在无人确认时被撤掉。把某个种类重新写进来并重读配置后,等待时间已满的
    对象会立即被删除;
  - `automatic_removal` 里有 `addresses` 时,必须同时有 `routes` 和
    `announcements`。否则网关地址删掉以后,地址池还在宣告、租户路由还在,外面的
    流量会继续被引到一个已经没有直连网段的网关。不符合时启动报错退出(返回 2),
    重读配置时整份不生效、保留原值;
  - 留给人工删除的对象,缺席未满 `removal_hold_time` 加 `bulk_removal_hold_time`
    之前,判断这一轮是不是批量删除时仍把它算作要删除的(已经被人工删掉的也算)。所以
    和留给人工的地址同时变成不需要的对象,等待时间与默认配置相同。满了以后不再
    算,免得一直没人处理的对象永远拖慢后面的修改;因此比地址晚变成不需要的对象,
    可能比默认配置更早删除,但绝不早于它自己的 `removal_hold_time`。留给人工的
    对象不会让别的对象重新等,不列在 `refused` 里;只要归属记录还在,就计入 agent
    已有记录的总数;
  - 没列出的种类"从不删除"只有一个例外,它是修改,不是删除:同一目的网段仍然
    需要、只是换了下一跳或设备的路由,不管此项怎么写,都照常替换或搬过去。旧路由
    已经去掉而新路由加不上时,报告错误,以后每次核对都重试添加。地址改前缀长度
    不算例外,旧地址要人工删除;
  - 两个计时只算真正评估过删除保护的时间:距上次评估超过 `GUARD_GAP`(180 秒,
    核对周期较长时取周期的 3 倍)就重新计时,未同步、`observe` 和停机期间都
    不算。进程内按单调时钟计时,改系统时间不影响;状态文件里存墙上时间,只为
    跨重启延续。
- `mode = observe` 时只把"将要加/将要删"写进日志和状态文件,不改任何东西。

### 6.5 运行方式

- 安装前提:`git`(版本号由 pbr 从 git 检出里取)、`python3-venv`、能访问 PyPI 或
  本地 wheel 镜像。
- 网关上用 Python 虚拟环境安装,systemd 单元以 root 运行,能力只留
  `CAP_NET_ADMIN`,并加入 `frrvty` 组以调用 `vtysh`。
- 配置文件、systemd 单元、证书位置登记在 gitans 的网关主机目录下。
- 停止和重启:agent 退出时不撤任何东西。核对进行到一半时收到停止信号,做完手上的
  一个改动就结束,报告标为 `incomplete`(换下一跳时"先删旧、再加新"算一个改动)。启动后在 NB 首次同步完成之前,只把
  状态文件里属于 agent、但已经不在的对象补回,不加别的,也不删;同步完成、算出
  应有状态之后才开始比较。对象都还在时,重启不会写入任何东西,所以不中断出口
  流量。
- 同一个状态文件只允许一个 agent:启动时对 `<状态文件>.lock` 加独占锁,拿不到
  就报错退出(返回 2)。`status` 不加锁。
- 改配置不需要重启:`systemctl reload`(SIGHUP)重新读取配置文件并立即
  核对一次。文件有任何错误就整份不生效,日志写明"reload rejected";但命令只是发
  信号,仍然返回 0,要看日志或 `status`。
- 停止期间"什么都不变"只针对 agent 自己。网桥由 netplan/systemd-networkd 管理时,
  每次 `netplan apply`、每次 systemd-networkd 重启(包括软件包升级引起的)都会把
  networkd 自己没有配置的地址和路由全部清掉,哪怕配置没变,网桥也不会重建。agent
  在运行时约 1 秒补回;停着时就一直没有。
  要两个设置一起用,地址和路由才都保留:`networkd.conf` 的 `[Network]` 段里的 `ManageForeignRoutes=no`,
  加上该网桥 `.network` 文件 `[Network]` 段里的 `KeepConfiguration=static`(这个文件由
  netplan 生成,所以要用 drop-in 文件)。下表是在 systemd 259 上对 `netplan apply` 和
  networkd 重启的实测结果;换了版本可能不同,必须在网关的实际版本上重新验证:

  | 设置 | 地址 | 协议号 201 的路由 |
  |---|---|---|
  | 默认 | 丢失 | 丢失 |
  | 只有 `ManageForeignRoutes=no` | 丢失 | 保留 |
  | 只有 `KeepConfiguration=static` | 保留 | 丢失 |
  | `ManageForeignRoutes=no` 加 `KeepConfiguration=static`(或 `yes`,或 netplan 的 `critical: true`) | 保留 | 保留 |

  没有 `ManageForeignAddresses=` 这个设置。
- 把地址从 netplan 文件里去掉时,即使设了 `KeepConfiguration=`,networkd 也会把它删掉
  一次;运行中的 agent 约 1 秒后补回,从此归 agent 所有。有一个陷阱:如果 agent 刚加上
  IPv6 地址、约 1 秒之内 networkd 就重启,networkd 会把这个地址当成外来的。这时有
  `KeepConfiguration=` 的话,从 netplan 去掉之后地址仍然在,而 agent 并不拥有它。所以
  做完这一步要检查 `status` 里的 `owned`。
- FRR 上的 `write memory`(或任何保存运行配置的操作)会把 agent 加的 `network` 也
  写进 frr.conf。FRR 重启后它们从文件里回来;如果这期间 agent 已经撤掉了它,就被
  当成别人的,永不删除。每次这样保存之后,要拿 frr.conf 和 `status` 的 `owned`
  对照,把属于 agent 的语句从文件里去掉。
- FRR 重载(`systemctl reload frr`)或重启后,agent 的宣告全部消失,直到下一次宣告
  核对才补回(最长 `announcement_reconcile_interval`,实测 12.6 秒)。
- 日志里和上一轮相同的条目不重复记录,所以不能用日志统计补回了多少次。
- NB 数据库变空或被清空时,按默认值约 630 秒后开始删除(实测第一次删除在 632 秒后)。在那
  之前 `status` 和日志里会出现 `refused`,要对它设告警。
- 内存:主路由表很小时 52 MiB,5,000 条路由 94 MiB,50,000 条 364 MiB,大量变动之后
  最高 579 MiB,路由消失后不归还。后来再测:5,000 条约 95 MiB,50,000 条约 400 MiB。
- 主路由表很大时的耗时(FRR 10.7.1 实测):添加和补回每轮只读几次主表;每条改下一跳的
  路由、每条要删除的路由各读一次,主表 5,000 条时每条约 0.8 秒,50,000 条时约 8 秒,
  这期间不做别的补回,也不核对宣告。没有任何改动的全量核对约 1 秒 / 11 秒。切到
  `enforce` 之前要先数一下主表有多少条路由。
- 进程被强行杀掉时,"已加上、还没记入状态文件"的时间窗实测:地址或路由约 3 毫秒,
  宣告 25–30 毫秒;最多只有正在处理的那一个对象失去归属。
- 状态:`ovn-evpn-offramp status` 打印应有状态、实际状态、差异、上次核对时间;
  同样内容写入状态文件。上次全量核对之后单独做的 FRR 核对显示在 `frr_check`
  下。日志进 journald。

### 6.6 代码结构

包改名为 `ovn_evpn_offramp`,入口 `ovn-evpn-offramp`。

| 文件 | 内容 | 来源 |
|---|---|---|
| `cmd/main.py` | 命令行、启动检查、锁、信号、`status` | 新写 |
| `agent.py` | 主循环:合并事件、两个周期任务、重读配置(标准库线程) | 新写 |
| `config.py` | 第 6.1 节的选项 | 原文件精简 |
| `nb.py` | NB 的 IDL 连接和 TLS,只订阅用到的列,有变化时通知,生成快照 | 新写,取代原 `utils/ovn.py` 和各 watcher |
| `model.py` | `compute_desired` 纯函数 | 新写;模型取自 stretched L2 驱动 |
| `kernel.py` | 地址/路由的查、加、删 | 原 `utils/linux_net.py` + `privileged/linux_net.py` 精简 |
| `frr.py` | 调 `vtysh`、读运行配置、增删 `network` | 原 `utils/frr.py` + `privileged/vtysh.py` 精简 |
| `state.py`、`reconciler.py` | 归属记录、比较与写入、删除保护 | 新写 |

**删除**:`ovn_bgp_driver`、`nb_ovn_bgp_driver`、`ovn_evpn_driver`、
`ovn_stretched_l2_bgp_driver` 及三个 watcher;`wire.py`、`evpn.py`、`ovs.py`、
`privileged/ovs_vsctl.py`;负载均衡/端口/路由器工具函数;`[local_ovn_cluster]`
配置;devstack 插件、playbooks、roles、tempest 多节点 CI、原设计文档和
release notes;对应单测。

**依赖**:去掉 stevedore(只剩一个驱动)、neutron-lib、Jinja2、oslo.privsep
(整个进程以受限 root 运行,不再需要特权分离)、oslo.service、tenacity。
保留 ovs、ovsdbapp、pyroute2、oslo.config、oslo.log。

### 6.7 测试

- `model.py`:用从 the cluster NB 导出的真实形态数据做固定样例(7 台路由器、
  双栈、IPv4 租户子网不加路由、`static_gateway_addresses`、重叠网段、落入保护范围)。
- `reconciler.py`:假的内核和 FRR 后端,覆盖先加后删、只删自己的、三种删除
  保护、observe 模式零写入、进程重启前后内核和 FRR 零变化、SIGHUP 重读配置。
- `kernel.py`、`frr.py`:在网络命名空间里做功能测试(需要 root),沿用原仓库
  功能测试的做法。
- 每个新测试先在没有对应实现的代码上看它失败。

## 7. 上线步骤(每一步单独批准)

1. 测试床验证。
2. 给网关放行 NB relay(GitOps 改 `ovn-nb-relay` 的来源范围和网络策略)。
3. 网关上以 `observe` 运行。**验收标准:算出的应有状态与现在手工配置一致,
   差异只允许是下面两项已知遗留,以及 IPv6 地址池自己的 `network` 语句(6.3 ④)。**
   在 `aggregate_announcements` 里列出网关现有的汇总(`…:2::/80`)后,连这条 `network`
   也不应出现在 `would_add` 里,`problems` 里也不应有缺汇总语句的报告。
   切换之前还要做两件事:比较网关地址的前缀长度(设备上有同一个地址、只是前缀长度
   不同时,`observe` 仍把它列在 `would_add` 里,到 `enforce` 才报错);数一下主路由表
   有多少条路由(耗时见 6.5)。
4. 改为 `enforce`。此时现有对象都已存在,agent 只会加上第 3 步列在 `would_add` 里的
   那条 IPv6 地址池宣告;已列出网关现有的汇总时,agent 不会写入任何东西。
5. 从 netplan 和 frr.conf 里去掉第 2 节那三类内容,让 agent 接管。这一步会
   动网关的网络配置,要选时间窗口并准备回退(恢复原文件)。地址从 netplan 去掉之前,
   必须先在网关上设好并验证让 networkd 保留外来地址和路由的两个设置(见 6.5),否则以后每次
   `netplan apply` 或 networkd 重启,全部地址池都会短暂没有网关。去掉之后检查 `status` 的
   `owned` 里有没有这些地址。列在 `aggregate_announcements` 里的汇总语句(和它的黑洞路由)
   要留在 frr.conf 里,agent 不会接管它;去掉它,agent 就会改为逐个宣告其中的地址池。

已知遗留(agent 不会碰,需要人工决定):

- netplan 里的 `…:2:2:0:0/112 via …:2:1:0:1164`:对应的路由器已不存在,下一跳
  不可达。
- `br-ext` 上的 `2001:db8:ef28:2a00:3:1::1/96`:NB 里没有对应的地址池。

## 8. 留给实现者的事项和风险

- **Python 3.14 兼容性**:`oslo.service` 的周期任务默认依赖 eventlet,在
  Python 3.14 上未必可用。已改用标准库线程,去掉 oslo.service。
- **NB relay 只读**:relay 会转发写请求。agent 代码不含写调用;能否在 relay
  上给网关单独开只读监听,部署时再查。
- **连接 NB 用的证书**:网关不在 K8s 里,需要从 OVN 的 CA 单独签一张客户端
  证书放到网关上。这是部署步骤,和放行 NB relay 一起批准。(我的决定)
- **路由协议号**:agent 加的路由用固定的自定义协议号 201。仓库里的
  `etc/iproute2/rt_protos.d/ovn-evpn-offramp.conf` 给它登记名字 `ovn-evpn-offramp`,
  部署时放到 `/etc/iproute2/rt_protos.d/`。(我的决定)
- 租户网段如果落在 frr.conf 现有汇总之外,agent 会加路由但公网回程没有
  宣告,此时在状态里报警,不自动加宣告。(我的决定)
- 状态文件损坏或丢失时的行为:视为"没有任何对象属于 agent",只加不删。
- 归属标记是否改用内核的地址协议字段(`IFA_PROTO`),取决于 pyroute2 是否
  支持;状态文件是保底做法。

## 9. 已按建议处理、可推翻的两点

1. 纯浮动 IP 池用 `static_gateway_addresses` 一行配置(6.3 ③),不做逐个主机路由和 /32
   宣告。
2. 这一版按单网关做,不为 ECMP 预留任何代码。agent 无状态,多网关时每台各跑
   一份即可。
3. 出口网关留在 OVN 之外,不并进 OVN。**(用户 12-31 确认)** 租户流量分两站:
   第 1 站是 OVN 的网关 chassis,做 SNAT 和浮动 IP 转换,必须有状态,高可用由
   OVN 自己的主备实现;第 2 站是出口网关,只做无状态转发。OVN 的"复制网关"
   (多台节点共用一个 chassis 名和任播封装地址,见 OVN 源码
   `Documentation/topics/replicated-gateway.rst`)只支持无状态转发,不能承载
   第 1 站,所以不采用。
4. 出向 ECMP 只针对第 2 站:多台出口网关共用 VTEP 地址、网关地址和 MAC,由
   底层交换机按流分担;agent 从 NB 写静态邻居(那时要重新订阅 `NAT` 表)。
   另立设计,先在测试床验证。
