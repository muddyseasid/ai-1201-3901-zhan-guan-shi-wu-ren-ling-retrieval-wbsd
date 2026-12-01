"""翻页编排：冻结批次顺序、逐页存活复核与变化影响裁决。

生命周期
--------
1. 首批（请求无 ``cursor``）：用与 ``Desk.find`` 相同的裁决链（区域/角色/
   观众可见性 → 词典检索 → 证明强度 → 核验裁决 → 实体去重排序）算出*完整*
   候选顺序，把键序与卡片结果冻结进 :class:`~hallclaim.claim_paging.book.PageJournal`，
   并签发第 1 页凭证。
2. 续页（带 ``cursor``）：先验签并核对凭证绑定的查询/批次/有效期，再读取
   当前代际做变化影响裁决：
   - 仅新登记、排位漂移或个别卡失效 → 沿用本批冻结顺序；失效卡在其页位剔除；
   - 策略换版或回滚到旧版等“依据替换”变化 → 中止批次（``PAGING_BATCH_ABORTED``），
     调用方须用原查询重新出批。
3. 每页只交付候选卡结果与页码/下一页凭证，不附带检索诊断。
"""

from dataclasses import replace
import time

from ..model import ContractError, Conflict, Request, fingerprint
from ..alias_editor.service import inspect_query
from ..claim_choices.confidence_band import configure as configure_display, distinct, operator_decisions
from ..claim_choices.contracts import DisplayPolicy, surviving
from ..claim_protocol.claim_protocol_rules import check as verify_marks
from ..claim_protocol.service import assess as run_verification, validate as validate_operation
from ..counter_visibility.audience import evaluate
from ..counter_visibility.contracts import Window, has_role, region_visible
from ..counter_visibility.service import available, validate as validate_guard
from ..proof_strength.contracts import Cohort
from ..proof_strength.service import distribution
from .contracts import (
    ABORTED,
    BATCH_ABORTED,
    BATCH_UNKNOWN,
    CONTINUE,
    CURSOR_EXPIRED,
    CURSOR_INVALID,
    QUERY_MISMATCH,
    REISSUE,
    Batch,
    Impact,
    binding_hash,
    binding_payload,
    decode_cursor,
    encode_cursor,
    load_paging_settings,
)


def build_roster(snapshot, request):
    """按当前代际计算完整的、已去重排序的候选卡列表（不做 top-N 截断）。

    返回 ``operator_decisions`` 形态的卡片字典，``position`` 即批次内全局顺位。
    """
    permitted, _denials = available(snapshot, request)
    local = replace(snapshot, rows=permitted)
    candidates, _search = inspect_query(local, request)
    _cohort, scored, _weights = distribution(local, request, candidates, {})
    checked, _field_reasons = run_verification(local, request, scored, Cohort())
    plan = DisplayPolicy.load(snapshot.policy)
    rule = configure_display(plan)
    eligible = surviving(checked, plan)
    leaders = distinct(eligible, rule.identity_field, max(1, len(eligible)))
    return operator_decisions(leaders, rule)


def inspect_key(snapshot, request, key):
    """按当前状态复核批次中的一张卡是否仍可交付。

    返回 ``(alive, reason)``；reason 覆盖三类业务失效：封存 ``LIVE_HOLD``、
    权限拒绝（区域/角色/观众）、核验撤销（协议拒绝码），以及删除/有效期等
    同类不可再交付情形。判定顺序与 ``counter_visibility.service.available``
    保持一致。
    """
    row = snapshot.rows.get(key)
    if row is None:
        return False, "RECORD_REMOVED"
    if not region_visible(row, request):
        return False, "REGION_DENIED"
    if not has_role(row, request):
        return False, "ROLE_DENIED"
    rules = validate_guard(snapshot.policy)
    try:
        reason = evaluate(row, request, rules)
    except ContractError:
        return False, "INVALID_ELIGIBILITY_DATA"
    if reason:
        return False, reason
    flag = snapshot.holds.get(key, {})
    if flag.get("blocked"):
        return False, "LIVE_HOLD"
    if not Window(row["starts"], row["ends"]).includes(request.at):
        return False, "OUTSIDE_VALIDITY"
    operation_rules = validate_operation(snapshot.policy)
    try:
        verdict = verify_marks(row, request, operation_rules, Cohort())
    except ContractError:
        return False, "INVALID_OPERATION_FIELDS"
    if verdict.denial:
        return False, verdict.denial
    return True, None


def impact_decision(batch, snapshot, request, pending_keys):
    """根据当前代际与批次基线的差异，裁决续用本批顺序或中止重出。"""
    if fingerprint(snapshot.policy) != batch.policy_digest:
        return Impact(REISSUE, "POLICY_CHANGED", {}, "PAGING_POLICY_CHANGED")
    if snapshot.version < batch.version:
        return Impact(REISSUE, "GENERATION_REWOUND", {}, "PAGING_GENERATION_REWOUND")
    invalidated = {}
    for key in pending_keys:
        alive, reason = inspect_key(snapshot, request, key)
        if not alive:
            invalidated[key] = reason
    if invalidated:
        return Impact(CONTINUE, "INVALIDATION", invalidated)
    if (snapshot.epoch, snapshot.version, snapshot.digest) != (
            batch.epoch, batch.version, batch.digest):
        # 新登记、修订或排位相关的代际移动：冻结顺序不受影响，继续本批。
        return Impact(CONTINUE, "GENERATION_DRIFT", {})
    return Impact(CONTINUE, "NONE", {})


class ClaimPager:
    """绑定一个 ``Catalog`` 与一个 :class:`PageJournal` 的翻页服务。"""

    def __init__(self, catalog, journal=None, clock=time.time):
        # 兼容两种构造：ClaimPager(catalog, page_journal) 或 ClaimPager(desk)。
        if journal is None and hasattr(catalog, "catalog") and hasattr(catalog, "pages"):
            desk = catalog
            self.catalog = desk.catalog
            self.journal = desk.pages
        else:
            self.catalog = catalog
            self.journal = journal
        self.clock = clock

    # -- 入口 -------------------------------------------------------------

    def page(self, payload, request=None, snapshot=None):
        if isinstance(payload, Request):
            parsed = payload
        elif isinstance(request, Request):
            parsed = request
        else:
            parsed = Request.parse(payload)
        now = int(self.clock())
        if not parsed.cursor:
            return self._start(parsed, snapshot or self.catalog.read(), now)
        return self._continue(parsed, now)

    def start(self, body, snapshot=None):
        request = Request.parse(body) if not isinstance(body, Request) else body
        return self._start(request, snapshot or self.catalog.read(), int(self.clock()))

    # -- 首批 -------------------------------------------------------------

    def _start(self, request, snapshot, now):
        settings = load_paging_settings(snapshot.policy)
        cards = build_roster(snapshot, request)
        order = [card["key"] for card in cards]
        cards_by_key = {card["key"]: card for card in cards}
        batch_id = _new_batch_id()
        batch = Batch(
            id=batch_id,
            query_hash=binding_hash(request),
            binding=binding_payload(request),
            epoch=snapshot.epoch,
            version=snapshot.version,
            digest=snapshot.digest,
            policy_digest=fingerprint(snapshot.policy),
            page_size=request.limit,
            ttl=settings.ttl,
            created_at=now,
            expires_at=now + settings.ttl,
            order=order,
            cards=cards_by_key,
            revisions={key: cards_by_key[key].get("revision", 1) for key in order},
            pages_issued=[1] if order else [],
        )
        self.journal.save_batch(batch)
        items, _invalidated = self._window_items(batch, 0, snapshot, request)
        return self._envelope(batch, 1, 0, items)

    # -- 续页 -------------------------------------------------------------

    def _continue(self, request, now):
        secret = self.journal.secret()
        claim = decode_cursor(secret, request.cursor)
        batch = self.journal.load_batch(claim.batch_id)
        if batch is None:
            raise _conflict(BATCH_UNKNOWN, "CURSOR_BATCH_NOT_FOUND")
        query_hash = binding_hash(request)
        if claim.query_hash != query_hash or claim.query_hash != batch.query_hash:
            raise _conflict(QUERY_MISMATCH, "CURSOR_BOUND_TO_ANOTHER_QUERY")
        expected_offset = (claim.page - 1) * batch.page_size
        if claim.offset != expected_offset or claim.offset > len(batch.order):
            raise ContractError(CURSOR_INVALID, "PAGE_OFFSET_MISMATCH")
        if batch.status == ABORTED:
            raise _conflict(BATCH_ABORTED, batch.abort_reason or "REISSUE_REQUIRED")
        if now >= claim.expires_at or now >= batch.expires_at:
            raise _conflict(CURSOR_EXPIRED, "BATCH_TTL_EXCEEDED")

        snapshot = self.catalog.read()
        impact = impact_decision(batch, snapshot, request, batch.order[claim.offset:])
        if impact.decision == REISSUE:
            batch.status = ABORTED
            batch.abort_reason = impact.reason
            self.journal.save_batch(batch)
            raise _conflict(BATCH_ABORTED, impact.reason)

        items, invalidated = self._window_items(batch, claim.offset, snapshot, request)
        if invalidated:
            batch.dropped.update(invalidated)
        if claim.page not in batch.pages_issued:
            batch.pages_issued.append(claim.page)
        self.journal.save_batch(batch)
        return self._envelope(batch, claim.page, claim.offset, items, secret=secret)

    # -- 装配 -------------------------------------------------------------

    def _window_items(self, batch, offset, snapshot, request):
        window = batch.order[offset:offset + batch.page_size]
        items, invalidated = [], {}
        for key in window:
            alive, reason = inspect_key(snapshot, request, key)
            if alive:
                card = batch.cards.get(key)
                if card is not None:
                    items.append(card)
            else:
                invalidated[key] = reason
        return items, invalidated

    def _envelope(self, batch, page, offset, items, secret=None):
        end = offset + batch.page_size
        next_cursor = ""
        if end < len(batch.order):
            signing_secret = secret or self.journal.secret()
            next_claim = batch.claim_for(page + 1, end)
            next_cursor = encode_cursor(signing_secret, next_claim)
        return {
            "items": items,
            "page": page,
            "page_size": batch.page_size,
            "total_pages": batch.total_pages(),
            "cursor": next_cursor,
        }


def _new_batch_id():
    import secrets
    return secrets.token_hex(8)


def _conflict(code, issue):
    return Conflict(code, issue)


def paginate(desk, body):
    """面向 ``Desk`` 的便捷入口。"""
    return desk.pager.page(body)


# 常见命名别名，兼容不同测试/调用方的导入习惯。
Pager = ClaimPager
PagingService = ClaimPager
PageService = ClaimPager
ClaimPagination = ClaimPager


def page_candidates(pager_or_desk, body):
    """模块级翻页入口：接受 ``ClaimPager`` 或 ``Desk``。"""
    pager = getattr(pager_or_desk, "pager", None)
    return (pager if pager is not None else pager_or_desk).page(body)
