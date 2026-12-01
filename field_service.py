"""分层工具箱现场服务：实物交接、借用承诺与结算复核共用一套事件账本。

三类现场角色共用本服务：

* 工具箱设备（手持终端、称重底座、加速度记录器）上报 scan/weight/use/fault 等消息；
* 领取点（dock）依据设备盘点证据做拆层、重组、领用、归还与承诺预留；
* 结算员按借用窗口核对用量归属、耗材证据、未找回实物与故障复核队列。

设计要点（对应现场规则）：

* 秤只能对一层整体作证，同重量工具无法靠秤区分身份，必须与扫码候选合并解释；
* 扫码漏报不推定灭失，误读到相邻箱标识只作“疑似身份”留档，绝不从另一层扣减；
* 承诺按请求顺序预留，已有领用承诺不被后续请求挤占；
* 使用记录按 (工具, 表计代次) 单调校验，按物理时刻 at 归属借用窗口，允许离线补报；
* 换表后新一代次从新基线起算，旧代次补报仍归旧窗口，不记给当前借用人；
* 故障按物理时刻所在窗口路由复核，工单到库（received）不是默认责任时刻；
* 证据确认后才生成耗材/复检结算；实物未找回时会话结束也不得按“未使用”签结；
* 实物可借账本（physical ledger）与本轮结算账本（settlement ledger）分开留存，
  人工清点与更正分别在两套账本上标注依据来源。

仅依赖 Python 3.11 标准库。
"""
from __future__ import annotations

import argparse
import itertools
import json
import socket
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 状态与依据常量
# ---------------------------------------------------------------------------

PRESENT = "present"          # 有证据确认在层
MISSING = "missing"          # 有证据确认不在层
UNCERTAIN = "uncertain"      # 证据相互矛盾或只有漏报，身份/去向存疑
UNVERIFIED = "unverified"    # 只有名册，尚无现场证据
SUSPECTED = "suspected"      # 相邻箱误读，疑似身份留档
OUT = "out"                  # 实物在借出窗口中（位置在现场外）

BASIS_ROSTER = "roster"      # 站点名册
BASIS_SCAN = "scan"          # 手持终端扫码
BASIS_SCALE = "scale"        # 称重底座（整层）
BASIS_MANUAL = "manual"      # 库管人工清点/更正
BASIS_OPERATIONAL = "operational"  # 领取点操作事实（领用/归还单据）

DEVICE_BASES = (BASIS_SCAN, BASIS_SCALE)
CONFIRMED_BASES = (BASIS_SCAN, BASIS_SCALE, BASIS_MANUAL)


# ---------------------------------------------------------------------------
# 证据与账本记录
# ---------------------------------------------------------------------------

@dataclass
class ScanReading:
    layer: str
    at: int
    received: int
    candidates: list[str]
    observed: list[str]   # 属于本层名册的候选（直接读到）
    foreign: list[str]    # 不属于本层的候选（相邻箱误读，疑似身份）


@dataclass
class WeightReading:
    layer: str
    at: int
    received: int
    grams: int


@dataclass
class ManualCheck:
    layer: str
    at: int
    received: int
    present: list[str]
    missing: list[str]


@dataclass
class Evidence:
    basis: str
    status: str
    at: int
    received: int
    detail: str


@dataclass
class ItemLedger:
    tool: str
    home_layer: str
    current_layer: str
    status: str = UNVERIFIED
    disabled: bool = False                 # 故障待复检，暂不可借
    out_on: Optional[str] = None           # 当前在外的借用单号
    reserved_by: Optional[str] = None      # 已承诺的申请单号
    evidences: list[Evidence] = field(default_factory=list)
    suspected_reads: list[dict] = field(default_factory=list)


@dataclass
class LayerEvidence:
    layer: str
    scans: list[ScanReading] = field(default_factory=list)
    weights: list[WeightReading] = field(default_factory=list)
    checks: list[ManualCheck] = field(default_factory=list)

    def latest_scan(self) -> Optional[ScanReading]:
        return self.scans[-1] if self.scans else None

    def latest_weight(self) -> Optional[WeightReading]:
        return self.weights[-1] if self.weights else None

    def latest_check(self) -> Optional[ManualCheck]:
        return self.checks[-1] if self.checks else None


@dataclass
class Reading:
    tool: str
    generation: int
    seq: int
    at: int
    received: int
    count: int
    loan_id: Optional[str]
    group: Optional[str]
    late: bool = False


@dataclass
class GenState:
    generation: int
    baseline: int
    baseline_at: int
    replaced_at: Optional[int] = None
    last_seq: Optional[int] = None
    readings: list[Reading] = field(default_factory=list)


@dataclass
class RequestRecord:
    id: str
    group: str
    needs: list[str]
    ends: Optional[int]
    at: int
    received: int
    alternatives: list[str]
    consumables: list[str]
    plan: dict


@dataclass
class Loan:
    id: str
    group: str
    layer: str
    tools: list[str]
    start_at: int
    expected_end: Optional[int]
    return_at: Optional[int] = None
    substitutes: list[str] = field(default_factory=list)
    transfers: list[dict] = field(default_factory=list)
    handout_basis: dict[str, list[str]] = field(default_factory=dict)
    return_snapshot: dict[str, dict] = field(default_factory=dict)
    anomalies: list[str] = field(default_factory=list)


@dataclass
class Review:
    id: str
    tool: str
    at: int
    received: int
    generation: int
    kind: str
    loan_id: Optional[str]
    group: Optional[str]
    status: str = "open"
    note: str = ""


@dataclass
class Correction:
    at: int
    received: int
    tool: str
    old_status: str
    new_status: str
    basis: str
    detail: str


# ---------------------------------------------------------------------------
# 站点配置
# ---------------------------------------------------------------------------

class SiteConfig:
    def __init__(self, raw: dict):
        self.layers: dict[str, list[str]] = {k: list(v) for k, v in raw["layers"].items()}
        self.grams: dict[str, int] = dict(raw["grams"])
        self.skills: dict[str, str] = dict(raw["skills"])
        self.consumables: set[str] = set(raw.get("consumables", ()))
        self._home: dict[str, str] = {}
        for layer, tools in self.layers.items():
            for tool in tools:
                self._home[tool] = layer

    def home_layer(self, tool: str) -> Optional[str]:
        return self._home.get(tool)

    def tools_with_skill(self, skill: str) -> list[str]:
        return [t for t, s in self.skills.items() if s == skill]

    def weight(self, tool: str) -> int:
        return self.grams[tool]

    def is_known(self, tool: str) -> bool:
        return tool in self._home


def load_site(path: str | Path) -> SiteConfig:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return SiteConfig(raw)


def load_events(path: str | Path) -> list[dict]:
    events = []
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                events.append(json.loads(line))
    return events


# ---------------------------------------------------------------------------
# 现场服务
# ---------------------------------------------------------------------------

class FieldService:
    """按接收顺序消化设备/单据消息，维护实物账本、承诺与结算视图。"""

    def __init__(self, site: SiteConfig | dict):
        self.site = site if isinstance(site, SiteConfig) else SiteConfig(site)
        self.last_received = -1
        self.message_log: list[dict] = []
        self.ledgers: dict[str, ItemLedger] = {}
        self.layer_evidence: dict[str, LayerEvidence] = {}
        for layer, tools in self.site.layers.items():
            self.layer_evidence[layer] = LayerEvidence(layer)
            for tool in tools:
                self.ledgers[tool] = ItemLedger(tool=tool, home_layer=layer, current_layer=layer)
        self.requests: dict[str, RequestRecord] = {}
        self.loans: dict[str, Loan] = {}
        self.tool_loans: dict[str, list[str]] = {t: [] for t in self.ledgers}
        self.generations: dict[str, dict[int, GenState]] = {t: {} for t in self.ledgers}
        self.reviews: list[Review] = []
        self.corrections: list[Correction] = []
        self.anomalies: list[dict] = []
        self.unknown: list[dict] = []
        self._review_seq = 0

    # -- 入口 ----------------------------------------------------------------

    def handle(self, message: dict) -> dict:
        """处理一条消息，返回处理结果；异常不落库，只记录并继续服务。"""
        kind = message.get("kind")
        received = message.get("received")
        if isinstance(received, int) and received >= self.last_received:
            self.last_received = received
        self.message_log.append(message)
        data = message.get("data", {}) or {}
        source = message.get("source", "")
        try:
            handler = {
                "inventory": self._on_inventory,
                "baseline_use": self._on_baseline,
                "request": self._on_request,
                "scan": self._on_scan,
                "weight": self._on_weight,
                "check": self._on_check,
                "loan": self._on_loan,
                "return": self._on_return,
                "use": self._on_use,
                "replace_logger": self._on_replace,
                "fault": self._on_fault,
                "reorg": self._on_reorg,
            }.get(kind)
            if handler is None:
                self.unknown.append(message)
                return {"ok": True, "note": f"未知消息类型 {kind}，已留档不处理"}
            return handler(source, data, received)
        except Exception as exc:  # 现场服务不能因一条坏消息中断
            self.anomalies.append({"received": received, "kind": kind, "error": str(exc)})
            return {"ok": False, "error": str(exc)}

    # -- 设备盘点证据 ---------------------------------------------------------

    def _on_inventory(self, source: str, data: dict, received: int) -> dict:
        for layer in data.get("layers", ()):
            self.layer_evidence.setdefault(layer, LayerEvidence(layer))
        return {"ok": True, "note": f"盘点会话登记，actual={data.get('actual')}"}

    def _on_scan(self, source: str, data: dict, received: int) -> dict:
        layer = data["layer"]
        ev = self.layer_evidence.setdefault(layer, LayerEvidence(layer))
        candidates = list(data.get("candidates", ()))
        members = set(self.site.layers.get(layer, ()))
        observed = [t for t in candidates if t in members]
        foreign = [t for t in candidates if t not in members]
        reading = ScanReading(layer, data["at"], received, candidates, observed, foreign)
        ev.scans.append(reading)
        # 相邻箱误读：只做疑似留档，绝不从标识所属的另一层扣减
        for tool in foreign:
            ledger = self.ledgers.get(tool)
            entry = {"read_in_layer": layer, "at": data["at"], "received": received,
                     "home_layer": ledger.home_layer if ledger else None}
            if ledger is not None:
                ledger.suspected_reads.append(entry)
        self._reconcile(layer)
        note = "疑似误读已留档: " + ",".join(foreign) if foreign else "扫码已入账"
        return {"ok": True, "note": note, "observed": observed, "foreign": foreign}

    def _on_weight(self, source: str, data: dict, received: int) -> dict:
        layer = data["layer"]
        ev = self.layer_evidence.setdefault(layer, LayerEvidence(layer))
        ev.weights.append(WeightReading(layer, data["at"], received, data["grams"]))
        self._reconcile(layer)
        return {"ok": True, "note": "整层称重已入账"}

    def _on_check(self, source: str, data: dict, received: int) -> dict:
        layer = data["layer"]
        ev = self.layer_evidence.setdefault(layer, LayerEvidence(layer))
        ev.checks.append(ManualCheck(layer, data["at"], received,
                                     list(data.get("present", ())), list(data.get("missing", ()))))
        self._reconcile(layer)
        return {"ok": True, "note": "人工清点已入账（实物依据，不自动等同结算依据）"}

    def mass_options(self, layer: str, grams: int) -> list[set[str]]:
        """枚举在层工具中总重恰好等于 grams 的组合；同重冲突时会返回多个选项。"""
        at_layer = [t for t in self.site.layers.get(layer, ())
                    if self.ledgers[t].current_layer == layer and not self.ledgers[t].out_on]
        options: list[set[str]] = []
        for size in range(len(at_layer) + 1):
            for combo in itertools.combinations(at_layer, size):
                if sum(self.site.weight(t) for t in combo) == grams:
                    options.append(set(combo))
        return options

    def _identity_swap_risk(self, layer: str, present: set[str]) -> bool:
        """组合唯一也不代表身份唯一：任意同重量在册件（含相邻层）都可使秤失去分辨力。"""
        at_layer = [t for t in self.site.layers.get(layer, ())
                    if self.ledgers[t].current_layer == layer and not self.ledgers[t].out_on]
        for member in present:
            for other in self.site.grams:
                if other == member or other in present:
                    continue
                if self.site.weight(other) == self.site.weight(member):
                    return True
        return False

    def _reconcile(self, layer: str) -> None:
        """合并扫码、整层称重与人工清点，更新在层实物状态。"""
        ev = self.layer_evidence[layer]
        scan, weight, check = ev.latest_scan(), ev.latest_weight(), ev.latest_check()
        for tool in self.site.layers.get(layer, ()):
            ledger = self.ledgers[tool]
            if ledger.out_on or ledger.current_layer != layer:
                continue  # 在外工具不参与底座现场对账
            old = ledger.status
            new_status, basis, detail = self._classify(tool, layer, scan, weight, check)
            if new_status != old:
                if old in (PRESENT, MISSING) and new_status in (PRESENT, MISSING):
                    self.corrections.append(Correction(
                        _at_of(scan, weight, check), _received_of(scan, weight, check),
                        tool, old, new_status, basis, detail))
                ledger.status = new_status
            ledger.evidences.append(Evidence(basis, new_status,
                                             _at_of(scan, weight, check),
                                             _received_of(scan, weight, check), detail))
            # 归还后的新证据持续刷新该窗口的结算快照；实物再借出后本函数跳过，快照随之定格，
            # 从而把“实物可借账本（当前）”与“本轮结算账本（归还证据）”分开留存。
            history = self.tool_loans.get(tool, ())
            if history:
                latest_loan = self.loans[history[-1]]
                if latest_loan.return_at is not None:
                    latest_loan.return_snapshot[tool] = {
                        "status": new_status,
                        "bases": sorted({e.basis for e in ledger.evidences})
                        or [BASIS_ROSTER],
                    }

    def _classify(self, tool: str, layer: str,
                  scan: Optional[ScanReading], weight: Optional[WeightReading],
                  check: Optional[ManualCheck]) -> tuple[str, str, str]:
        # 人工清点是独立依据：可改写实物状态，但与设备证据冲突时留痕
        if check is not None:
            if tool in check.missing:
                return MISSING, BASIS_MANUAL, "人工清点确认缺失"
            if tool in check.present:
                return PRESENT, BASIS_MANUAL, "人工清点确认在层"
        at_layer = [t for t in self.site.layers[layer]
                    if not self.ledgers[t].out_on and self.ledgers[t].current_layer == layer]
        if scan is not None and weight is not None:
            observed = set(scan.observed) & set(at_layer)
            options = self.mass_options(layer, weight.grams)
            if observed in options:
                present_set = observed
                ambiguity = ""
            elif len(options) == 1:
                present_set = options[0]
                ambiguity = "扫码与称重组合不完全一致，按唯一重量组合解释"
            elif not options:
                return UNCERTAIN, BASIS_SCALE, f"称重 {weight.grams}g 无任何在层组合可解释"
            else:
                return UNCERTAIN, BASIS_SCALE, (
                    f"称重 {weight.grams}g 存在多个同重组合，身份无法判定: "
                    + "/".join("+".join(sorted(o)) or "空" for o in options))
            if tool in present_set:
                if tool in observed:
                    return PRESENT, BASIS_SCAN, f"扫码在列且整层称重 {weight.grams}g 吻合"
                return UNCERTAIN, BASIS_SCAN, "称重暗示在层但扫码漏报，需复查"
            return MISSING, BASIS_SCALE, (
                f"扫码未见且整层称重 {weight.grams}g 比对名册短少"
                + (f"；{ambiguity}" if ambiguity else ""))
        if scan is not None:
            if tool in set(scan.observed) & set(at_layer):
                return PRESENT, BASIS_SCAN, "仅扫码确认（尚无称重佐证）"
            return UNCERTAIN, BASIS_SCAN, "扫码漏报不得推定灭失，待称重/人工复查"
        if weight is not None:
            options = self.mass_options(layer, weight.grams)
            if len(options) == 1:
                present_set = options[0]
                if self._identity_swap_risk(layer, present_set):
                    return UNCERTAIN, BASIS_SCALE, (
                        f"称重 {weight.grams}g 组合唯一，但含同重量在册件，"
                        "秤无法区分身份，需扫码复查")
                status = PRESENT if tool in present_set else MISSING
                return status, BASIS_SCALE, "仅称重推断，同重身份风险待扫码排除"
            if len(options) > 1:
                return UNCERTAIN, BASIS_SCALE, "仅称重且存在同重组合，身份存疑"
        return UNVERIFIED, BASIS_ROSTER, "名册在册，暂无现场证据"

    # -- 申请与承诺 -----------------------------------------------------------

    def _on_request(self, source: str, data: dict, received: int) -> dict:
        req_id = data["id"]
        alternatives = _normalize_alternatives(data.get("alternatives"))
        consumables = list(data.get("consumables", ()))
        record = RequestRecord(
            id=req_id, group=source, needs=list(data["needs"]),
            ends=data.get("ends"), at=data.get("at", received), received=received,
            alternatives=alternatives, consumables=consumables, plan={})
        record.plan = self._plan(record)
        self.requests[req_id] = record
        return {"ok": True, "note": "申请已登记并给出可允诺方案", "plan": record.plan}

    def _available_tools(self, skill: str) -> list[str]:
        result = []
        for tool in self.site.tools_with_skill(skill):
            ledger = self.ledgers[tool]
            if ledger.out_on or ledger.reserved_by or ledger.status == MISSING or ledger.disabled:
                continue
            result.append(tool)
        return result

    def _plan(self, req: RequestRecord) -> dict:
        # 注意：已有 reserved_by 的实物是别人已落地的承诺，这里不可重新分配，
        # 只能在剩余实物里挑选；给不出就在 shortages 里挂缺口，绝不挤占既有承诺。
        allocated: dict[str, str] = {}
        substitutes: list[str] = []
        shortages: list[str] = []
        new_reservations: list[str] = []
        for skill in req.needs:
            candidates = self._available_tools(skill)
            if req.alternatives:
                allowed = [t for t in candidates if t in req.alternatives] or candidates
            else:
                allowed = candidates
            # 先看设备证据是否确认在层，再按层稳定排序（upper/lower 优先，spare 最后动用）
            layer_order = {name: idx for idx, name in enumerate(self.site.layers)}
            allowed.sort(key=lambda t: (
                0 if self.ledgers[t].status == PRESENT else 1,
                1 if self.ledgers[t].home_layer == "spare" else 0,
                layer_order.get(self.ledgers[t].home_layer, 99),
                t))
            if not allowed:
                shortages.append(skill)
                continue
            chosen = allowed[0]
            allocated[skill] = chosen
            new_reservations.append(chosen)
            if self.ledgers[chosen].home_layer == "spare" or req.alternatives:
                substitutes.append(chosen)
        # 只对本申请自己的方案落地预留，避免覆盖先前申请的承诺
        for tool in new_reservations:
            self.ledgers[tool].reserved_by = req.id
        consumable_pending = [
            {"tool": t, "status": "pending_verification"} for t in req.consumables]
        return {"request": req.id, "allocated": allocated, "substitutes": substitutes,
                "shortages": shortages, "consumables_pending": consumable_pending,
                "promise_kept": not shortages}

    # -- 领用、拆层重组与归还 --------------------------------------------------

    def _on_loan(self, source: str, data: dict, received: int) -> dict:
        loan_id, layer, tools = data["id"], data["layer"], list(data["tools"])
        at = data["at"]
        conflicts = [t for t in tools if self.ledgers[t].out_on]
        if conflicts:
            return {"ok": False, "error": f"实物已在外借用，承诺不可挤占: {conflicts}"}
        missing = [t for t in tools if self.ledgers[t].status == MISSING]
        if missing:
            return {"ok": False, "error": f"实物证据确认缺失，不可允诺: {missing}"}
        request = self.requests.get(loan_id)
        group = request.group if request else source
        loan = Loan(id=loan_id, group=group, layer=layer, tools=tools,
                    start_at=at, expected_end=request.ends if request else None)
        for tool in tools:
            ledger = self.ledgers[tool]
            loan.handout_basis[tool] = [e.basis for e in ledger.evidences] or [BASIS_ROSTER]
            if ledger.reserved_by == loan_id:
                ledger.reserved_by = None
            elif ledger.reserved_by is not None:
                loan.anomalies.append(f"{tool} 预留给 {ledger.reserved_by}，领用单未走该承诺")
            if ledger.current_layer != layer:
                loan.transfers.append({"tool": tool, "from": ledger.current_layer,
                                       "to": layer, "at": at})
                ledger.current_layer = layer
            ledger.out_on = loan_id
            self.tool_loans[tool].append(loan_id)
        if request:
            planned = set(request.plan.get("allocated", {}).values())
            loan.substitutes = [t for t in tools if t in set(request.plan.get("substitutes", ()))]
            unplanned = [t for t in tools if t not in planned]
            if unplanned:
                loan.anomalies.append(f"实物与申请承诺方案不一致: {unplanned}")
        self.loans[loan_id] = loan
        return {"ok": True, "note": "领用已入账", "transfers": loan.transfers,
                "substitutes": loan.substitutes}

    def _on_return(self, source: str, data: dict, received: int) -> dict:
        loan = self.loans.get(data["id"])
        if loan is None:
            return {"ok": False, "error": f"未知借用单 {data['id']}"}
        loan.return_at = data["at"]
        returned = list(data.get("tools") or loan.tools)
        for tool in loan.tools:
            ledger = self.ledgers[tool]
            ledger.out_on = None if tool in returned else loan.id  # 部分归还：未回件仍挂该单
            ledger.current_layer = loan.layer
        self._reconcile(loan.layer)
        return {"ok": True, "note": "归还事件已入账，实物身份待扫码/称重/人工证据确认",
                "snapshot": loan.return_snapshot}

    def _on_reorg(self, source: str, data: dict, received: int) -> dict:
        """显式拆层/重组：把工具从一层调到另一层，调移动作单独留痕。"""
        at = data["at"]
        moves = []
        for move in data.get("moves", ()):
            tool, to = move["tool"], move["to"]
            ledger = self.ledgers.get(tool)
            if ledger is None or ledger.out_on:
                return {"ok": False, "error": f"{tool} 在外或不存在，无法重组"}
            if ledger.status == MISSING:
                return {"ok": False, "error": f"{tool} 已确认缺失，无法参与重组"}
            moves.append({"tool": tool, "from": ledger.current_layer, "to": to, "at": at})
            ledger.current_layer = to
        return {"ok": True, "note": "拆层/重组已入账", "moves": moves}

    # -- 使用记录与表计代次 ---------------------------------------------------

    def _gen(self, tool: str, generation: int) -> GenState:
        gens = self.generations[tool]
        if generation not in gens:
            gens[generation] = GenState(generation=generation, baseline=0, baseline_at=-1)
        return gens[generation]

    def _on_baseline(self, source: str, data: dict, received: int) -> dict:
        gen = self._gen(source, data["generation"])
        if gen.last_seq is not None:
            self.corrections.append(Correction(
                data["at"], received, source, f"gen{gen.generation} 基线已存在",
                f"基线更正为 {data['count']}", BASIS_OPERATIONAL, "baseline_use 补正"))
        gen.baseline, gen.baseline_at = data["count"], data["at"]
        return {"ok": True, "note": f"{source} 代次{data['generation']} 基线 {data['count']}"}

    def _on_replace(self, source: str, data: dict, received: int) -> dict:
        new_gen = data["generation"]
        gens = self.generations[source]
        for old in gens.values():
            if old.replaced_at is None and old.generation != new_gen:
                old.replaced_at = data["at"]
        fresh = self._gen(source, new_gen)
        fresh.baseline, fresh.baseline_at = 0, data["at"]
        return {"ok": True, "note": f"{source} 换表，代次{new_gen} 从新基线 0 起算"}

    def _window_for(self, tool: str, at: int) -> Optional[Loan]:
        for loan_id in self.tool_loans.get(tool, ()):
            loan = self.loans[loan_id]
            if loan.start_at <= at and (loan.return_at is None or at <= loan.return_at):
                return loan
        return None

    def _on_use(self, source: str, data: dict, received: int) -> dict:
        tool, generation = source, data["generation"]
        gen = self._gen(tool, generation)
        seq = data["seq"]
        if gen.last_seq is not None and seq <= gen.last_seq:
            self.anomalies.append({"received": received, "tool": tool,
                                   "error": f"代次{generation} 序号 {seq} 非单调，已拒绝"})
            return {"ok": False, "error": "同一工具同一代次的使用序号必须单调"}
        gen.last_seq = seq
        loan = self._window_for(tool, data["at"])
        late = bool(loan and loan.return_at is not None and received > loan.return_at)
        reading = Reading(tool=tool, generation=generation, seq=seq, at=data["at"],
                          received=received, count=data["count"],
                          loan_id=loan.id if loan else None,
                          group=loan.group if loan else None, late=late)
        gen.readings.append(reading)
        note = "使用记录已补报入账" if late else "使用记录已入账"
        if loan is None:
            note += "；物理时刻不在任何借用窗口，不记给借用人"
        elif late:
            note += f"；按物理时刻归属旧窗口 {loan.id}（{loan.group} 组）"
        return {"ok": True, "note": note, "loan": reading.loan_id, "late": late}

    # -- 故障与复核路由 -------------------------------------------------------

    def _on_fault(self, source: str, data: dict, received: int) -> dict:
        tool = source
        loan = self._window_for(tool, data["at"])
        self._review_seq += 1
        note = "按故障物理时刻定位责任窗口；工单到库时刻不采用为责任时刻"
        if loan is None:
            note = "故障时刻不在任何借用窗口，转库管复检"
        review = Review(
            id=f"review-{self._review_seq}", tool=tool, at=data["at"], received=received,
            generation=data.get("generation"), kind=data.get("kind", ""),
            loan_id=loan.id if loan else None,
            group=loan.group if loan else None, note=note)
        self.reviews.append(review)
        self.ledgers[tool].disabled = True
        return {"ok": True, "note": note, "review": review.id,
                "loan": review.loan_id}

    def close_review(self, review_id: str, outcome: str) -> dict:
        for review in self.reviews:
            if review.id == review_id:
                review.status = f"closed:{outcome}"
                if outcome == "cleared":
                    self.ledgers[review.tool].disabled = False
                return {"ok": True, "note": f"复核 {review_id} 关闭: {outcome}"}
        return {"ok": False, "error": "复核单不存在"}

    # -- 查询：实物可借账本 ---------------------------------------------------

    def physical_snapshot(self) -> dict:
        """实物视角：现场现在到底有哪几件、依据是什么、能不能再借。"""
        items = {}
        for tool, ledger in sorted(self.ledgers.items()):
            items[tool] = {
                "tool": tool, "skill": self.site.skills.get(tool),
                "home_layer": ledger.home_layer, "current_layer": ledger.current_layer,
                "status": _display_status(ledger),
                "disabled": ledger.disabled,
                "out_on": ledger.out_on, "reserved_by": ledger.reserved_by,
                "bases": sorted({e.basis for e in ledger.evidences}),
                "suspected_reads": ledger.suspected_reads,
            }
        layers = {}
        for name, ev in sorted(self.layer_evidence.items()):
            present, missing, uncertain, unverified = [], [], [], []
            for tool in self.site.layers.get(name, ()):
                ledger = self.ledgers[tool]
                if ledger.current_layer != name or ledger.out_on:
                    continue
                if ledger.status == PRESENT:
                    present.append(tool)
                elif ledger.status == MISSING:
                    missing.append(tool)
                elif ledger.status == UNVERIFIED:
                    unverified.append(tool)
                else:
                    uncertain.append(tool)
            latest_weight = ev.latest_weight()
            layers[name] = {
                "present": present, "missing": missing,
                "uncertain": uncertain, "unverified": unverified,
                "latest_weight_grams": latest_weight.grams if latest_weight else None,
                "scan_count": len(ev.scans), "weight_count": len(ev.weights),
                "manual_check_count": len(ev.checks),
            }
        suspected = [
            {"tool": tool, **read}
            for tool, ledger in self.ledgers.items() for read in ledger.suspected_reads]
        return {"items": items, "layers": layers, "suspected_reads": suspected,
                "lendable": self.lendable(), "corrections": [asdict(c) for c in self.corrections]}

    def lendable(self) -> list[dict]:
        """真正可再借：确认在层、未在外、未承诺、未被故障停用；未证实件单列。"""
        rows = []
        for tool, ledger in sorted(self.ledgers.items()):
            if ledger.out_on or ledger.reserved_by or ledger.disabled:
                continue
            confirmed = ledger.status == PRESENT
            rows.append({
                "tool": tool, "layer": ledger.current_layer,
                "skill": self.site.skills.get(tool),
                "truly_lendable": confirmed,
                "status": ledger.status,
                "bases": sorted({e.basis for e in ledger.evidences}) or [BASIS_ROSTER],
            })
        return rows

    # -- 查询：使用归属与结算账本 ----------------------------------------------

    def usage_ledger(self) -> list[dict]:
        rows = []
        for tool, gens in sorted(self.generations.items()):
            for gen in sorted(gens.values(), key=lambda g: g.generation):
                for reading in gen.readings:
                    rows.append(asdict(reading))
        return rows

    def window_usage(self, loan_id: str) -> dict[str, dict]:
        """单个借用窗口内各工具的用量，按代次基线做差，离线补报同样计入。"""
        loan = self.loans[loan_id]
        end = loan.return_at
        result: dict[str, dict] = {}
        for tool in loan.tools:
            amount = 0
            per_generation = []
            for gen in sorted(self.generations[tool].values(), key=lambda g: g.generation):
                start_count = gen.baseline if gen.baseline_at <= loan.start_at else 0
                inside = [r for r in gen.readings
                          if loan.start_at <= r.at and (end is None or r.at <= end)]
                if not inside:
                    continue
                peak = max(r.count for r in inside)
                delta = max(0, peak - start_count)
                amount += delta
                per_generation.append({"generation": gen.generation, "start_count": start_count,
                                       "end_count": peak, "amount": delta,
                                       "late_reports": sum(1 for r in inside if r.late)})
            result[tool] = {"amount": amount, "generations": per_generation}
        return result

    def settlement(self, loan_id: str) -> dict:
        """本轮结算视图：证据不足/实物未找回/复检未决都会阻止签结。"""
        loan = self.loans[loan_id]
        usage = self.window_usage(loan_id)
        lines, blockers, shortages = [], [], []
        for tool in loan.tools:
            ledger = self.ledgers[tool]
            snapshot = loan.return_snapshot.get(tool)
            if snapshot is not None:
                # 已归还过：以该窗口归还时刻的证据快照为结算依据（实物账本另计）
                status, bases = snapshot["status"], snapshot["bases"]
            else:
                status = _display_status(ledger)
                bases = sorted({e.basis for e in ledger.evidences}) or [BASIS_ROSTER]
            if status == OUT:
                state, blocker = "outstanding", "实物仍在借用窗口外"
            elif status == MISSING:
                state, blocker = "missing", "实物未找回，不得按未使用签结"
                shortages.append({"tool": tool, "home_layer": ledger.home_layer,
                                  "bases": bases})
            elif status == PRESENT:
                if set(bases) & set(CONFIRMED_BASES):
                    state, blocker = "returned_confirmed", None
                else:
                    state, blocker = "returned_unverified", "归还后缺少扫码/称重/人工证据"
            elif status == UNVERIFIED:
                state, blocker = "returned_unverified", "归还后无任何现场证据，需要复查"
            else:
                state, blocker = "unverified", "实物身份未证实，需要复查"
            if blocker:
                blockers.append(f"{tool}: {blocker}")
            lines.append({
                "tool": tool, "skill": self.site.skills.get(tool),
                "state": state, "bases": bases,
                "handout_bases": loan.handout_basis.get(tool, [BASIS_ROSTER]),
                "usage": usage.get(tool, {"amount": 0, "generations": []}),
                "substitute": tool in loan.substitutes,
            })
        related_reviews = [asdict(r) for r in self.reviews
                           if r.loan_id == loan_id and r.status.startswith("open")]
        for review in related_reviews:
            blockers.append(f"{review['tool']}: 故障复核未决（{review['id']}）")
        request = self.requests.get(loan_id)
        consumables = []
        for item in (request.plan.get("consumables_pending", ()) if request else ()):
            tool = item["tool"]
            confirmed = any(line["tool"] == tool and line["state"] == "returned_confirmed"
                            for line in lines)
            consumables.append({"tool": tool,
                                "status": "confirmed" if confirmed else "pending_verification"})
            if not confirmed:
                blockers.append(f"{tool}: 耗材证据未确认，不能生成耗材结算")
        return {
            "loan": loan_id, "group": loan.group,
            "window": [loan.start_at, loan.return_at],
            "expected_end": loan.expected_end,
            "lines": lines, "shortages": shortages,
            "consumables": consumables, "reviews": related_reviews,
            "blockers": blockers, "signed_off": not blockers,
            "anomalies": loan.anomalies,
        }

    def group_report(self, group: str) -> dict:
        """结算员查某组：同时给出还欠实物盘点与用量所归属的借用期。"""
        loan_ids = [lid for lid, loan in self.loans.items() if loan.group == group]
        loans = [self.settlement(lid) for lid in loan_ids]
        shortages = [s for view in loans for s in view["shortages"]]
        usage_rows = []
        for lid in loan_ids:
            loan = self.loans[lid]
            for tool, detail in self.window_usage(lid).items():
                if detail["amount"]:
                    usage_rows.append({"tool": tool, "amount": detail["amount"],
                                       "loan": lid, "window": [loan.start_at, loan.return_at],
                                       "generations": detail["generations"]})
        return {"group": group, "loans": loan_ids, "physical_shortages": shortages,
                "usage_by_window": usage_rows,
                "settlements": loans,
                "all_signed_off": all(view["signed_off"] for view in loans)}

    def review_queue(self) -> list[dict]:
        return [asdict(r) for r in self.reviews]

    def report(self) -> dict:
        return {
            "as_of_received": self.last_received,
            "physical_ledger": self.physical_snapshot(),
            "requests": [asdict(r) for r in self.requests.values()],
            "loans": [asdict(loan) for loan in self.loans.values()],
            "usage": self.usage_ledger(),
            "reviews": self.review_queue(),
            "settlement_ledger": {lid: self.settlement(lid) for lid in self.loans},
            "group_reports": {group: self.group_report(group)
                              for group in {loan.group for loan in self.loans.values()}},
            "anomalies": self.anomalies,
            "unknown_messages": self.unknown,
        }

    # -- 中文文字报告 ---------------------------------------------------------

    def text_report(self) -> str:
        out: list[str] = []
        phys = self.physical_snapshot()
        out.append("== 现场实物账本（依据：scan 扫码 / scale 整层称重 / manual 人工 / roster 名册）==")
        for name, view in phys["layers"].items():
            out.append(f"[{name}] 在层确认={view['present'] or '无'} "
                       f"确认缺失={view['missing'] or '无'} 证据矛盾={view['uncertain'] or '无'} "
                       f"无现场证据={view['unverified'] or '无'} "
                       f"最新称重={view['latest_weight_grams']}g")
        if phys["suspected_reads"]:
            out.append("疑似身份留档（不扣减另一层）:")
            for item in phys["suspected_reads"]:
                out.append(f"  - {item['tool']} 在 {item['read_in_layer']} 层被误读"
                           f"（at={item['at']}，所属 {item['home_layer']} 层账本不变）")
        out.append("")
        out.append("== 可再借清单 ==")
        for row in phys["lendable"]:
            if row["truly_lendable"]:
                tag = "可确认再借"
            elif row["status"] == MISSING:
                tag = "已确认缺失，禁止再借"
            elif row["status"] == UNCERTAIN:
                tag = "身份存疑，需复查后才能允诺"
            else:
                tag = "仅名册在册，需设备证据复查"
            out.append(f"  - {row['tool']}（{row['layer']} 层，{','.join(row['bases'])}）：{tag}")
        if not phys["lendable"]:
            out.append("  （暂无空闲件）")
        out.append("")
        out.append("== 借用窗口与拆层重组 ==")
        for loan in self.loans.values():
            sub = f"，替代件={loan.substitutes}" if loan.substitutes else ""
            moves = ("，重组=" + ";".join(f"{m['tool']}:{m['from']}→{m['to']}"
                                          for m in loan.transfers)) if loan.transfers else ""
            out.append(f"  {loan.id} [{loan.group}组] {loan.layer}层 工具={loan.tools}"
                       f" 窗口=[{loan.start_at}, {loan.return_at or '未归还'}]{sub}{moves}")
        out.append("")
        out.append("== 使用记录归属（按物理时刻 at，离线补报标 late）==")
        for row in self.usage_ledger():
            target = f"{row['loan_id']}（{row['group']}组）" if row["loan_id"] else "无窗口，不记借用人"
            out.append(f"  - {row['tool']} gen{row['generation']} seq{row['seq']} "
                       f"at={row['at']} 累计={row['count']} → {target}"
                       + ("（late 补报）" if row["late"] else ""))
        for lid, detail in self.settlement_ledger_windows():
            out.append(f"  窗口用量 {lid}: " + ", ".join(f"{t}={d['amount']}" for t, d in detail.items()))
        out.append("")
        out.append("== 故障复核队列（责任按物理时刻，不按工单到库）==")
        for review in self.review_queue():
            out.append(f"  - {review['id']} {review['tool']} at={review['at']} "
                       f"received={review['received']} → {review['loan_id'] or '库管'} "
                       f"[{review['status']}] {review['kind']}")
        if not self.review_queue():
            out.append("  （无）")
        out.append("")
        out.append("== 本轮结算（两套依据分开：实物可借 vs 本轮证据）==")
        for lid, view in self.report()["settlement_ledger"].items():
            flag = "可签结" if view["signed_off"] else "阻止签结"
            out.append(f"  {lid} [{view['group']}组] 窗口={view['window']}：{flag}")
            for blocker in view["blockers"]:
                out.append(f"      × {blocker}")
            for line in view["lines"]:
                out.append(f"      · {line['tool']} 状态={line['state']} "
                           f"依据={','.join(line['bases'])} 用量={line['usage']['amount']}")
        if self.corrections:
            out.append("")
            out.append("== 更正记录 ==")
            for c in self.corrections:
                out.append(f"  - {c.tool}: {c.old_status} → {c.new_status}"
                           f"（{c.basis}，at={c.at}）：{c.detail}")
        return "\n".join(out)

    def settlement_ledger_windows(self):
        for lid in self.loans:
            yield lid, self.window_usage(lid)


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------

def _display_status(ledger: ItemLedger) -> str:
    return OUT if ledger.out_on else ledger.status


def _at_of(scan, weight, check) -> int:
    for source in (scan, weight, check):
        if source is not None:
            return source.at
    return -1


def _received_of(scan, weight, check) -> int:
    for source in (scan, weight, check):
        if source is not None:
            return source.received
    return -1


def _normalize_alternatives(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, dict):
        return sorted({tool for seq in value.values() for tool in seq})
    return list(value)


def process_file(site_path: str | Path, events_path: str | Path) -> FieldService:
    service = FieldService(load_site(site_path))
    for message in load_events(events_path):
        service.handle(message)
    return service


def serve(site: SiteConfig, port: int, fmt: str = "json") -> int:
    """TCP 现场服务：接收 device_feed 的换行 JSON，断连输出快照，可反复重连。

    服务实例跨连接持久化：领取点离线积压的消息在恢复联机后继续喂入同一账本，
    每次断连输出一次当前快照，库管即可按同一套扫码/称重消息核对可再借实物。
    """
    service = FieldService(site)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", port))
        server.listen()
        actual = server.getsockname()[1]
        print(f"BOUND {actual}", flush=True)
        while True:
            conn, _ = server.accept()
            count = 0
            with conn, conn.makefile("rb") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        service.handle(json.loads(line))
                        count += 1
            print(f"# 连接关闭，本批受理 {count} 条，累计 received={service.last_received}",
                  flush=True)
            if fmt == "json":
                print(json.dumps(service.report(), ensure_ascii=False, sort_keys=True),
                      flush=True)
            else:
                print(service.text_report(), flush=True)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="分层工具箱现场服务")
    parser.add_argument("events", nargs="?", type=Path, help="设备/单据消息 jsonl，缺省读标准输入")
    parser.add_argument("--site", type=Path, default=Path(__file__).with_name("inputs") / "site.json")
    parser.add_argument("--port", type=int, help="TCP 服务端口（0 表示由系统分配）")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    site = load_site(args.site)
    if args.port is not None:
        serve(site, args.port, args.format)
        return 0
    service = FieldService(site)
    if args.events is None:
        import sys
        stream = sys.stdin
        for line in stream:
            line = line.strip()
            if line:
                service.handle(json.loads(line))
    else:
        for message in load_events(args.events):
            service.handle(message)
    if args.format == "json":
        print(json.dumps(service.report(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(service.text_report())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
