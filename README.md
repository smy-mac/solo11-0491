# 供水停复水作业

系统使用 Python 3.10 及以上版本的标准库。示范数据包含两座水源、两个压力分区、一条联络管和三类用户。示范流程由隔离、临时供水和复水三个班组参与。

```sh
python3 -B -m waterworks.demo
python3 -B -m unittest
```

## 供水评估

`waterworks.network.Network` 接收有向管段、水源和用户。用 `state(positions, cut_zones)` 建立状态，再用 `assess(state)` 查询每户在许可水源和管段容量约束下可取得的最大流量。结果按单户分别计算，可用于检查逐户最低供水量。容量、需求和库存统一使用业务方约定的整数供水单位。阀位 `True` 表示已核定开启，`False` 表示关闭，`None` 或缺失表示未知。未知阀位不计入可用路径。压力分区切断后，其所属管段不计入可用路径。

## 工单与现场作业

通过 `waterworks.operations.Operations(network, state, stocks)` 创建事件作业实例，或使用 `waterworks.demo.build_demo()` 从示范数据开始。实例在进程内保存工单、状态和验收记录。

- `submit` 登记阀门、分区及额外待验收管段。隔离控制覆盖的管段自动纳入验收范围。影响范围包含这些管段及其下游用户，即使用户仍可通过联络管取水。`approve`、`handoff` 和 `isolate` 都会检查与生效工单的范围冲突。`isolate` 由接单班组执行，并在提交阀位和分区变更前检查新增或加重的关键用户缺水。
- `reserve` 从许可备用水库存中扣留数量，`confirm` 将预留纳入隔离前的额度核对。`dispatch` 将已确认的预留交给指定班组，`deliver` 记录该班组的实交量，`return_water` 将未使用的量退回原库存。返工造成新增缺水时，累计需求需要相应的已确认预留。
- `reopen_valve`、`reconnect_zone` 恢复隔离控制，`observe_valve` 登记外部阀位实测或失联。每段分别使用 `verify_valve`、`flush`、`report_lab` 登记证据。复水状态要求管段进水端可从水源连通、管段可通水且证据完整。`invalidate` 撤销单段证据。`rework` 使用工单内覆盖该段的隔离控制重新隔离，并撤销此次隔离直接涉及的管段证据。其他管段依据现有证据和实际连通重新判定。可通过 `acceptance` 和 `reviews` 查看逐段原因和历史记录。
- `complete` 要求工单所有段已验收。`cancel` 用于还未生效的工单。`settle_event` 汇总每张工单每户的应交、实交、退水及待核对数量，并返回与工单和受影响用户关联的后续事项。未结水量可继续录入，再次结算会按当前记录更新结果。

## 管网停水责任单

责任记账是可选功能：未调用 `open_responsibility_account` 的 `Operations` 实例行为与以前完全一致。责任单只用于复盘缺供由哪些作业或现场事件承担，不接收费系统，也不冲抵临供实交。

```python
ops.open_responsibility_account(start_minute=1)          # 开账：所有阀已核定开启、分区均连通
ops.isolate(order, crew, minute=1)                       # 成功的隔离按显式整数分钟记账，归责工单号
ops.observe_valve('V2', False, actor, minute=2, event='EVT-乙')  # 现场观测按事件号归责
ops.reopen_valve(order, 'V1', actor, minute=3)          # 恢复（阀位写 True）同样记账
ops.observe_valve('V2', False, actor, minute=4, event='EVT-乙')  # 重复核定同位也是独立记录
sheet = ops.sign_responsibility_sheet(1, 5)              # 签发 [1,5) 的责任单（左闭右开）
ops.correct_observation('R2', True, actor)               # 按记录编号更正该条观测的历史效力
supplement = ops.issue_responsibility_supplement()       # 补开有符号差额单；无新更正时重复签发返回同一张
```

记账规则固定为“按生效先后的顺序边际”，不提供策略开关：

- 每个整数分钟区间 `[t, t+1)` 从开账基线状态（阀全部 `True`、分区全部连通）重放历史；同一分钟按成功提交顺序（记录序号）生效，每只阀或分区以最后一次成功写入为准。
- 当时最后写入且仍不可用的控制（阀 `False`/`None`、分区切断）按归责对象分组：工单动作归工单号，现场观测归提交时注明的事件号。历史只来自通过原作业门槛后实际成功的状态写入，工单申报的控制范围不作为停水记录；被门槛拒绝的动作不产生记录。
- 分组按各组当前生效写入的先后排序，依次把该组控制叠加到基线状态，调用 `Network.assess` 评估每户在许可水源、有向管段容量和未知阀位规则下的缺口；相邻评估的缺口增量即该组在本区间的份额。份额非负，且同区间同户各份额之和恰好等于相对开账状态的新增缺口，再乘区间分钟数（单位是缺口单位×分钟，不是供水量升数）。
- 重叠时段由先已截断供水的一方承担；后到且未加重缺口的一方从实际接替断水的区间起承担。例如串联标准场景（户需求 4，水源与两段管各供 4；甲第 1 分钟隔离上游阀、乙第 2 分钟报下游阀关闭、甲第 3 分钟重开、乙第 4 分钟再核实关闭、第 5 分钟报开启）首单为甲 8、乙 8、合计 16；把第 2 分钟观测 R2 更正为开启后，重算为甲 8、乙 4，补单差额为甲 0、乙 −4、合计 −4，原单仍保留签发时数值。
- 更正只覆盖目标记录的重放效力，不替换后续重复核定、不改动工单动作，也不触碰当下阀位；更正后 `ops.supply()` 仍反映实时供水。

单据对象提供 `intervals`（每户每个区间的基线/实际缺口、新增量与各方份额）、`customer_totals`、`owner_totals` 与 `total`；`responsibility_records()` 可查阅带记录编号的完整历史，`responsibility_sheets()` / `responsibility_supplements()` 可回查已签单据。完整场景见 `test_responsibility.py`（`python3 -B -m unittest` 一并运行）。
