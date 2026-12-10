# CIM2 居民出行需求、票价与换乘函数关系

## 结论

可以通过反编译确认主要函数关系，但不能把居民选择还原成一个没有随机项的单一确定函数。v1.6.3 的实现是：先为公共交通网络寻找一条综合代价最小的路径，再计算该路径的票价和质量，最后把公共交通与步行、私家车进行带随机扰动的比较。

本报告对应的程序集为：

`game_runtime/Managed/Assembly-CSharp.dll`

SHA-256：`2BD1CA1353C228FBBCC04DF2355D9CBC545F29DDD06EC1C10A6DD62D7BFDA4D2`

## 1. 居民群体参数

`CitizenData` 的静态数组按社会群体顺序排列：

| 社会群体 | TimeImportance | MoneyImportance | QualityImportance | CarProbability |
| --- | ---: | ---: | ---: | ---: |
| BlueCollar | 5 | 5 | 3 | 40 |
| WhiteCollar | 7 | 3 | 6 | 50 |
| Student | 3 | 10 | 2 | 20 |
| BusinessPeople | 10 | 1 | 10 | 60 |
| Pensioner | 2 | 4 | 7 | 30 |
| Tourist | 1 | 2 | 9 | 10 |

### 私家车初始概率

`CitizenData.TickInit` 先用居民 ID 派生的固定随机值：

```text
r = ((citizenID >> 11) & 255) * 1,000,000 >> 8
```

随后比较：

```text
r < CarProbability[group]
    * CityData.m_privateCarMultiplier
    * GameState.m_privateMotoring
```

满足时生成私家车车辆预制体，否则不生成。这是“是否有私家车”的门槛，不是公交线路之间的选择概率。

## 2. 公共交通路径搜索

### 调用参数

`CitizenData.TickIdle` 为公共交通创建：

```text
PathFindAction(
    requiredMask = 0,
    groupPenalty = 819200,
    qualityPenalty = QualityImportance[group],
    costPenalty = MoneyImportance[group],
    startSegments,
    endSegments,
    randomSeed
)
```

私家车先通过原生 `FindRoadPosition(walk=false)` 搜索建筑接入位置，再对道路图调用 `PathFindAction`：`requiredMask=32`（PrivateCars）、`groupPenalty=102400`，质量和成本惩罚均为10。原生接入提供候选道路段、车道及偏移，保存图中的有向连接决定可达路径。

### 段代价

`PathFindAction.Execute` 对每个图段使用固定点整数计算：

```text
segmentRef = segmentLength
              * (1024
                 + segmentQuality * qualityPenalty
                 + segmentCost * costPenalty)
              >> 10
```

连接到相邻段时，先加入连接长度：

```text
candidateLength = previousLength
                  + connectionSegmentLength
                  + currentSegmentLength
```

若当前段和前一段的 `m_groupObject` 引用不同，再加：

```text
candidateRef += groupPenalty       // 当前修改版公交请求为 819200
```

每步扩展先计算该段的增量阻抗 `segmentRef`，再从增量中减去 `segmentRef >> 2` 并加上 `FixedMath.Random(seed, segmentRef >> 1)`。随机项最多使该步增量在约 ±25% 的范围内变化。固定存档路网、接入候选、群体参数和种子时，路径和原生阻抗可以重复得到。更换种子可能改变线路和换乘次数。

完成规划后，居民的 `PathData` 保留路径、路径长度和寻路时间。原生搜索的累计阻抗和已完成任务的随机种子没有随该路径保存。公交搜索长度受线路区段速度和停车时间影响，地图距离按保存的道路和线路几何测量。

当前修改版公交请求的组切换惩罚为 819200；原版对照值为 102400。规划进程按存档 general/time-speed 读取规则，并沿用 RulesetData.Apply 的公式 `10000000 × time-speed ÷ 200` 设置帧时长；历史累计历时不用于重建当前帧长。

CimStats 的地图规划调用 Modifier 的公交寻路组件。独立进程绑定存档的路网、班表、模拟时钟和居民速度，使用 Modifier 的行前候选、种子处理、请求队列和班次校验。公交所选路径的阻抗读取 Modifier 的评分函数。上段随机项是原版 v1.6.3 的规则。

建筑行人接入使用原生 `BuildingData.GetDoorPosition`。`planning-building-doors.json` 从安装游戏的原始素材提取各模型的 `m_doorPositions` 整数三元组，由 `map_planning_prefabs.py` 在反序列化前恢复到原生模型。入口选择、旋转及道路搜索继续使用原生方法。该数据独立于底图目录，更新入口数据复用现有道路、建筑与地图缓存。

### 选择接口版本

CimStats 内置 Modifier 0.3.2 算路核，使用选择接口 v1 和步行计时接口 v2。工作进程在未排队的独占请求上通过公开 `InspectTimedChoicesV2` 获得 sampledPaths、deliveredPaths 和完整池概率，不执行最终抽签。匿名乘客采用原生三类混合概率，真实正ID按原生 MixPassengerSeed 只设置一次类别。候选范围读取 RoutingCandidatePercent 的实际0～100整数。

返回概率与分钟分量属于 sampledPaths；提前登车等交付调整后的 deliveredPaths 独立重算用时、费用质量分量和实际登车数。数据分别保留抽样指标、交付指标及几何调整标记。显示前五不会重算分母；全池条数未由接口提供时保留未知。同一交付链的已返回样本合并概率，原始样本及概率逐项保留。新接口的系数是游戏默认参数，属于待标定模型。

接入按 `RoutingWalkTimingVersion` 协商第二版步行接口。`map_planning_walk.py` 为独立反序列化世界准备一次有向换乘距离，分片取出的行人请求在同一隔离路网串行独占执行；不同临时Layer共享的原生搜索暂存字段继续由该工作进程顺序使用。句柄随工作进程关闭而释放。`InspectTimedChoicesV2` 返回送达路径的六列时刻事件与实际评分，前端直接使用其时间分段；换乘距离由单倍定点单位除以1024转换为地图米。`ScoreTimedPathV2` 为居民保存链读取相同口径的评分与事件。首末接驳沿用原请求偏移，保存路径继续只展示可确认的乘车数据。能力、实际内核及参数输入的指纹随规划状态返回。运行时版本仅在实际内核哈希匹配内置清单时标明，外部内核继续报告其实际哈希和接口能力。

### 游戏与规划的输入契约

一致性比较绑定同一存档内容、内核、道路及建筑模型、出发 ticks、居民 ID、社会群体和原始调用种子。公共交通请求按原生 `TickIdle` 创建：`requiredMask=0`；换乘惩罚与群体质量、费用权重从实际内核读取；对建筑 `m_position` 调用原生 `GetStops`，起点偏移为 `-1-2×三维距离`，终点为 `2×三维距离`，终点段按原生规则回退一段。不得用建筑入口或重建道路里程替换这两组公交接入偏移。建筑入口用于原生行人道路接入及步行绘图。

`MixPassengerSeed` 在入队前或独占查询前只调用一次。正 ID 使用原生稳定偏好类别，匿名 ID 0 使用原生混合分布；同一社会群体不等于同一个居民偏好。手动规划采用绑定存档、内核、起终点、群体和出发时间的确定性种子；还原具体游戏请求时必须使用该请求原始种子，不能用手动查询种子冒充。群体、日期或居民身份改变后，结果可随原生模型变化。

帧长从存档 `general/time-speed` 按原生规则换算，步速从 `general/citizen-speed` 读取。班次余量、缓冲、最大线路数、候选范围读取同一内核及游戏任务的实际参数。候选资格、概率、评分和送达事件均由该内核产生；游戏随机抽选和规划按完整池概率展示前五，是输出选择的区别。相同交付链只合并已返回样本的概率，保留原始样本，不对前五重新归一化。

道路几何只生成路径绘图和可确认的物理里程，不覆盖 v2 公交事件的步行、候车、乘车时刻或效用。独立步行和私家车方案的预计用时仍是基于道路、步速或车型和信号规则的估计，不能表述为实际居民的历史通行时间；保存公交链的重新评分也不还原历史误点及碰撞等待。未准备、过期、接口失败与确认无候选分别处理，前几类不得统一显示为不可达。

### `m_groupObject` 的含义边界

`Segment.m_groupObject` 是一个序列化的对象引用。当前静态程序集能够确认它只用于“引用相等比较”，不能仅凭字段名证明它就是公司、线路或换乘站。把它解释为“发生组切换时的惩罚键”是准确的；把它直接解释成“换乘次数”是不准确的。

## 3. 票价函数

票价存放在 `CompanyVehicleTypeData`，字段为：

```text
m_singleLine
m_oneZone
m_twoZones
m_allZones
m_singleLineMonthly
m_oneZoneMonthly
m_twoZonesMonthly
m_allZonesMonthly
```

`CitizenData.TickIdle` 遍历最终路径的每个 `TransportPathSegment`，按线路所属公司和车辆类型 `LineData.m_type.m_loadIndex` 取得对应车型票价，并以 `LineData.GetZone(stopIndex)` 与下一个站点的区域值建立位掩码。

对同一公司、同一车型：

```text
跨越 2 个区域 -> m_twoZones
跨越 1 个区域 -> m_oneZone
其他情况      -> m_allZones
```

在单区域情况下还会计算：

```text
singleLineTotal = m_singleLine * m_tempNumLines
```

如果 `singleLineTotal < m_oneZone` 且为正数，采用单线票价总和；否则采用一区票价。多公司或多车型路径会分别累计，并比较自定义车型票价与 `m_generalVehicleTypeData` 的通用票价，选择较低的有效方案。月票按完全相同的区域分类分别计算。

### 月票的日均等效价格

住所和工作地点之间的通勤路线会进入月票判断：

```text
monthlyPrice * Random(25..40) < regularPrice
```

满足时，普通一次出行价格被替换为：

```text
effectivePrice = (monthlyPrice + 21) / 42
```

因此月票不是简单地按一次乘车收取整月价格，而是转换成带随机门槛的日均等效成本。

### 玩家调价边界

`SetTicketPricesAction.ApplyAction` 直接写入上述七个票价字段，然后调用 `CompanyData.CheckTicketPriceOffsets`。该函数按价格相对于最优价格的偏差进行滞后检查：偏差达到约 ±3 个内部单位后，偏移量在约 ±60 的范围内调整，并向零回归。它影响价格偏移提示/状态，不改变“路径按成本惩罚搜索、再按票价计算效用”的总体结构。

## 4. 公交、私家车、步行的最终比较

### 进入比较的量

在 `CitizenData.TickIdle` 中，局部量可按以下方式对应：

```text
Lwalk = 步行路径长度；无步行路径时为起终点直线距离 + 204800
Lcar  = 私家车路径长度；无私家车路径时为 -1
Lpt   = 公共交通路径长度 + 102400；无公共交通路径时为 -1
Tpt   = 7 * Lpt
Qpt   = 100 - (线路质量总和 / 公共交通段数)
```

私家车和步行的比较基准包含固定范围的随机扰动：

```text
Twalk = Lwalk * Random(17..24)
Tcar  = Lcar  * Random(2..9) + 1024000
Cwalk = (Lwalk * Random(43..58)) >> 19
Ccar  = (Lcar * (fuelPrice + Random(-15..30))) >> 19
Qwalk = Random(73..88)
Qcar  = Random(93..108) + vehicleQuality - 50
```

不存在对应路径时，相应量被钳制为正数或跳过。上述常数是游戏内部固定点单位，不应直接当作分钟或货币单位。

### 三个效用分量

代码把公共交通相对于当前替代方式的差异归一化到百分比量级：

```text
timeScore    = 100 * (Talternative - Tpt) / Talternative
moneyScore   = 100 * (Calternative - fare) / Calternative
qualityScore = 100 * (Qalternative - Qpt) / Qalternative
```

然后：

```text
timeScore    = Clamp(timeScore    * TimeImportance[group]    / 10, -100, 100)
moneyScore   = Clamp(moneyScore   * MoneyImportance[group]   / 10, -10000, 100)
qualityScore = Clamp(qualityScore * QualityImportance[group] / 10, -100, 100)
totalScore = timeScore + moneyScore + qualityScore
```

这里的 `Talternative`、`Calternative`、`Qalternative` 由可用的步行/私家车候选以及 `m_methodFilter` 决定，代码存在两次候选比较和模式过滤分支；因此不应把它简化成“只比较公交和汽车”。

票价增加会使 `moneyScore` 单调下降，时间更长会使 `timeScore` 下降，线路质量变差会使 `qualityScore` 下降；但最终选择仍受随机扰动、路径可达性、方法过滤器和月票分支影响。

### 最终模式值

`local 0x52` 最终被映射为：

```text
0 -> 步行分支（TickInitWalking）
1 -> 私家车分支（TickInitDriving）
2 -> 公共交通分支（TickInitTransport）
```

公共交通候选不可达时不会进入公交分支；私家车路径、车辆预制体或方法过滤器不满足时也会回退。公交出行不是“先抽一条线路再决定换乘”，而是先生成整条公共交通路径，再进入这里的方式比较。

## 5. 换乘决策

### 没有独立换乘概率函数

最终路径保存在：

```text
CitizenData.m_transportPath.m_path[]
```

每个元素是 `TransportPathSegment`，包含：

```text
m_line
m_stopIndex
m_cLenFrom[]
m_cLenTo[]
```

因此，在相邻路径段之间：

```text
path[i].m_line != path[i+1].m_line
=> 乘客在该站换乘
```

`CitizenData.TickTransport` 到达下一目标站后，检查下一段的 `m_line`；线路不同就寻找下一辆对应车辆，递增 `m_transportIndex`，继续执行下一段。换乘本身没有另一个“换乘概率”或“换乘票价函数”。

### 换乘相关的实际代价

连接长度由图中的连接对象提供：

```text
Segment.GetConnectionLengthFrom(i) = m_cLenFrom[i]（数组为空则为 0）
Segment.GetConnectionLengthTo(i)   = m_cLenTo[i]（数组为空则为 0）
```

`Segment.AddConnections` / `TransportPathSegment.AddConnections` 只负责扩充连接对象数组并保存对应长度数组；本身不计算等待时间，也不生成换乘概率。路径搜索把连接长度加入候选段长度，并在 `m_groupObject` 引用变化时增加 `groupPenalty`。这就是静态代码能确认的换乘抑制机制。

等待下一辆车、车辆拥挤导致的不满意、实际换乘失败等，是路径生成后的运行时状态；它们不能从 `PathFindAction` 的静态代价式单独推出。

## 6. 可以验证与不能唯一确定的部分

可以直接由程序集确认：

- 社会群体的时间、金钱、质量和私家车权重；
- 公共交通路径的长度、质量、成本和组切换代价；
- 区域票价、单线票价和月票日均等效公式；
- 最终模式比较中的三个效用分量及其权重；
- 换乘由 `TransportPathSegment` 序列中的线路变化决定。

需要实时对象图或运行日志才能确定：

- 每条实际道路/线路段的 `m_quality`、`m_cost` 数值；
- `m_groupObject` 对应的业务对象类别；
- 某个居民在给定时刻使用的随机种子和随机结果；
- 具体候选路径因 `m_methodFilter` 被过滤的原因；
- 等车、拥挤、不满意和再次规划对后续行为的影响。

因此，基于本程序集可以建立“可执行的模拟器”和可重复的单次决策回放，但不能仅靠静态反编译声称所有居民的总体客流是一个无随机误差的解析函数。

## 7. 对现有解析器的建议

### 首末接驳接口

解析模式与模拟模式共用 `create_modifier_transit`，依据实际加载内核的 `RoutingAccessTimingVersion` 协商调用。V3 使用同一请求、建筑及道路代次生成首末步行事件和轨迹；首末接驳不再另行搜索道路来覆盖原生距离或用时。固定点距离与轨迹坐标只除以 1024 一次。建筑的地图关联仅在缺失时恢复，已属于其他地图的对象必须拒绝。

V4 使用 `InspectTimedChoicesV4`、`ScoreTimedPathV4` 和 `GetAccessSegmentV4`。原生末站完成事件保留下车时刻与原因码，行程显示“下车后由游戏判定到达”。该事件没有道路轨迹或步行距离。已测量的首段、换乘、乘车距离照常展示，居民保存链中的末站完成也仅代表按当前输入评分的结果。安装版内核必须同时具有相应版本的查询、评分和接驳接口，才能作为规划内核使用。

新版源码随附 Cimod 0.3.3 的 V4 算路内核。内置程序集 SHA-256 为 5c06c9a5e2a7401c92aba012c74984c64ef88a92810de08a85a4ab8563c3057f，该私有候选由 Cimod 提交 28e479d355100735d19449dd503b2092adbfeef6 构建，提供方向班表接口 v1，并保留正式内核的 Access4 步行组件。便携版默认从包内同一个内核读取群体权重、惩罚、班次启用状态、最长空档和首班缓冲。需要与特定游戏安装联测时，可显式指定该安装或内核。显式指定的程序集拥有完整 V3 或 V4 接口时，规划使用该实际内核及其参数。显式指定不兼容的算路版本时，公交规划会报告接口不兼容。

保存路径评分需传入原始起终点建筑和居民 ID；这是当前输入下的预测，不当作已保存的历史步行。准备中、过期、失败及视图缺少节点保留各自状态，不能一律转换为不可达。测距种子使用原生约定的独立常数 1337，不等同于居民后续行走随机流。解析版 0.3.2 内置 V3 首末步行修复内核。若实际游戏也需采用相同计时，须使用配套的 Modifier 0.3.2 首末步行修复补丁；旧 Modifier 0.3.2 的 V2 内核不具有该能力。实际接口按 getter 识别，不能只依据版本文字。

现有存档解析应把以下字段作为运行时验证输出，而不是自行拟合：

`LineData.m_estimatedDuration`、`LineData.m_lineLength`、`LineData.m_vehiclesNeededTop`、`TransportPathSegment.m_cLenFrom`、`TransportPathSegment.m_cLenTo`、`Segment.m_quality`、`Segment.m_cost`、`Segment.m_groupObject`。

其中，线路统计中的“换乘次数”可以由相邻 `TransportPathSegment.m_line` 的变化计数得到；“换乘连接长度”应单独汇总 `m_cLenFrom/m_cLenTo`，不能把它误记为线路里程或首末站覆盖半径。

## 8. 重复站点、来回换乘和绕路的交通工程解释

这几类现象通常不是一个错误参数造成的，应分别诊断：

### 同一走廊重复站点

两条或多条线路在同一走廊设置大量重叠站点时，居民会把它们视为多个近似等价的候选。若线路质量、票价和到站等待成本接近，原版寻路的固定点随机扰动可能让不同居民选择不同线路，也可能在重新规划后换到另一条线路。居民寻路比较整条路线所经过的网络段。

### 一直换来换去

从交通工程角度，常见原因是：

1. 换乘惩罚过低，换乘节省的车内时间大于换乘不便；
2. 班次间隔过大或不协调，乘客错过车辆后重新规划；
3. 重叠线路的服务质量/拥挤度快速变化，使另一条线路暂时变成较优方案；
4. `m_groupObject` 没有把两条实际不同的服务组区分开，导致路径层面的组切换惩罚不足；
5. 车辆故障、满载和等待状态触发运行时重新选择。

建议的调整顺序是：

```text
先提高 groupPenalty
再缩短并协调重叠线路的发车间隔
再检查车辆容量、拥挤和故障率
最后才调整价格和群体权重
```

可用于实验的寻路惩罚组为：

```text
0       无换乘抑制
102400  原始值
204800  强换乘抑制
```

如果提高 `groupPenalty` 后仍反复换乘，应优先检查班次间隔、车辆满载、故障和线路方向，而不是继续增大惩罚。

### 刻意绕路

绕路可能是合理的广义费用结果：直达线路虽然距离短，但可能票价更高、质量更差、拥挤更严重，或者步行/接驳连接更长。只有在以下情况下才可视为异常：

- 绕路路线的时间、票价、质量和换乘次数都不占优；
- 绕路只因极小的代价差反复出现；
- 路径包含明显的重复站点或循环段。

此时应检查 `Segment.m_cost`、`Segment.m_quality`、连接长度 `m_cLenFrom/m_cLenTo` 以及线路方向对象，而不能只看线路显示里程。

### 可以调整的参数及交通含义

| 参数 | 交通工程含义 | 对异常行为的作用 |
| --- | --- | --- |
| `groupPenalty` | 换乘惩罚/换乘不便 | 增大可减少不必要换乘和绕路换乘 |
| `qualityPenalty` | 对服务质量差异的敏感度 | 增大后更偏好高质量线路，可能增加绕路以避开拥挤 |
| `costPenalty` | 对线路成本/票价差异的敏感度 | 增大后更偏好便宜线路，可能接受更长路线 |
| `m_cLenFrom/m_cLenTo` | 接驳和站点连接距离 | 过小会使换乘看起来异常便宜，过大会抑制合理换乘 |
| 发车间隔/日期班次 | 等候时间和错过车辆风险 | 间隔过大或不同步会造成重复改道 |
| 车辆容量、质量、故障率 | 运行可靠性和拥挤服务水平 | 满载、故障会触发不满意和重新规划 |
| 票价字段 | 广义费用中的货币成本 | 只应在确认价格导致绕路时调整 |

不建议直接修改 `m_methodFilter` 来“禁止换乘”。它是交通方式可用性过滤器，不是换乘次数控制器；误改可能把整个公共交通方式过滤掉。

## 9. 街机、普通、专家模式是否改变换乘参数

程序集中的难度名称对应 `Arcade`、`Normal`、`Expert`。难度通过 `RulesetData` 应用规则项，已确认的规则项包括：

```text
vehicle-capacity, vehicle-maintenance, vehicle-quality,
vehicle-energy, vehicle-acceleration, vehicle-cost,
depot-speed, depot-capacity, depot-maintenance, depot-energy, depot-cost,
stop-catchment, stop-maintenance, stop-quality, stop-energy, stop-cost,
time-speed, growth-player, car-amount, car-acceleration,
citizen-amount, citizen-speed
```

其中没有 `transfer-penalty`、`group-penalty` 或类似的直接换乘规则项。因此：

- 三种内置难度不会直接把 `groupPenalty` 改成不同数值；
- 它们会通过居民速度、私家车数量、站点覆盖、车辆容量/质量和运营经济条件间接改变公交分担率和换乘次数；
- 如果加载了自定义 ruleset，仍需逐项读取其规则值，不能仅凭“街机/普通/专家”名称假定所有参数相同；
- 多人游戏必须使用一致的规则集和程序集，否则居民路径和重新规划可能出现不同步。

因此，针对重复站点和来回换乘，最有效的工程化做法是单独建立“换乘惩罚 + 班次可靠性 + 拥挤/故障”对照实验，而不是依赖切换难度模式来修正。

解析和模拟的规划工作进程共用 Cimod 的双向班表接口。内核同时提供 Access V4、`RoutingDirectionalTimetableVersion() == 1` 和 `RestoreOfflineTimetables` 时，进程将原始只读存档、原始地图引用及存档时刻交给 Cimod。原生层在站点搜索与步行索引准备前恢复班表，候选搜索和保存路径评分随后共用同一原生班次。接口缺失或恢复失败时，独立方向班表的公交候选和保存链重新计时显示暂不可用。居民已保存的乘车链、独立步行与驾车查询仍可读取。
