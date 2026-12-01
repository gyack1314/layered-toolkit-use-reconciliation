# 分层工具箱的实物交接与消耗复核

质量为克，时刻为秒。扫描的候选标签可能含相邻箱读数。使用计数只在同一工具和安装代次单调。

`inputs/site.json` 存放站点设备、业务角色和现场参数。`inputs/events.jsonl` 每行一个 JSON 对象，`received`、`source`、`kind`、`data` 分别表示接收时刻、发送方、消息分类和字段。消息里的现场时刻可能早于系统接收。相同接收时刻按文件先后读取。

## 设备消息复放

兼容 Python 3.11，依赖由标准库提供。复放程序可写入标准输出，也可用 `--port` 连接本机监听程序。消息按接收顺序发送，接收时刻作为数据保留。

```sh
python3 device_feed.py inputs/events.jsonl
python3 -m unittest discover -s tests -v
```

## 现场服务（field_service.py）

工具箱设备、领取点和结算员共用同一套事件账本：按 `received` 顺序消化消息，所有判定保留依据来源（`scan` 扫码 / `scale` 整层称重 / `manual` 人工清点 / `roster` 名册 / `operational` 单据）。

```sh
# 文字报告：实物账本、可再借清单、借用窗口、使用归属、复核队列、结算闸门
python3 field_service.py inputs/events.jsonl

# 机读报告
python3 field_service.py inputs/events.jsonl --format json

# TCP 服务：device_feed 直接喂入；端口 0 时由系统分配并打印 BOUND 行；断连出快照，可反复重连
python3 field_service.py --port 0
python3 device_feed.py inputs/events.jsonl --port <端口>
```

### 受理的消息类型

| kind | 含义 | 关键规则 |
| --- | --- | --- |
| `inventory` | 盘点会话登记 | 只登记层，不推定任何实物状态 |
| `scan` | 手持终端扫码（候选标签） | 非本层标识进**疑似留档**，不从另一层扣减；漏报不推定灭失 |
| `weight` | 整层称重（克） | 只对整层作证；同重量组合或同重在册件使身份存疑，需扫码复查 |
| `check` | 库管人工清点/更正 | 独立实物依据，与设备证据冲突时留更正记录 |
| `request` | 领取申请（能力、替代件、归还时刻、待验证耗材） | 按请求顺序落地承诺预留；资源不足记缺口，不挤占既有承诺 |
| `loan` | 领用（可拆层/重组） | 缺失件、已在外件不可允诺；跨层移动逐项留痕 |
| `reorg` | 显式拆层/重组 | 缺失件或在外件不得参与 |
| `return` | 归还（支持部分归还） | 未回件继续挂在该单；归还后新证据持续刷新该窗口结算快照 |
| `baseline_use` / `use` | 表计基线与使用记录 | 按 `(工具, 代次)` 单调校验；按物理时刻 `at` 归属窗口，允许离线补报 |
| `replace_logger` | 表计更换 | 旧代次封档，新代次从新基线 0 起算；旧代次补报不记给当前借用人 |
| `fault` | 故障工单 | 按物理时刻所在窗口路由复核；工单到库时刻 `received` 不是责任时刻 |

### 规则要点

* **两套账本分开**：`physical_snapshot()` 回答“现场现在哪几件真能再借”（当前实物账本）；`settlement(loan_id)` 回答“某一轮借用能否签结”（归还证据快照）。实物再借出后，旧窗口的结算依据定格不变。
* **结算闸门**：实物未找回（不得按“未使用”签结）、归还证据不足、耗材未确认、故障复核未决都会阻止签结，`signed_off=false` 并在 `blockers` 给出原因。
* **结算员视图**：`group_report(组)` 同时返回还欠的实物盘点（含依据）与用量所归属的借用窗口。
* **离线续传**：TCP 服务实例跨连接持久化，恢复联机后继续受理拆层、领用和归还消息。

## 测试

```sh
python3 -m unittest discover -s tests -v
```

`tests/test_device_feed.py` 覆盖复放格式与本地传输；`tests/test_field_service.py` 覆盖同重歧义、疑似误读、承诺保护、代次/补报归属、故障路由、部分归还、耗材结算闸门与断连续传，共 30 个用例。
