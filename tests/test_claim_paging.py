"""M8 认领候选批次翻页的行为回归。

覆盖任务契约：
- 整段翻页按冻结批次顺序覆盖每张候选卡恰好一次，页码连续，末页无凭证；
- 新登记/排位变化不改动本批顺序（不跳过、不重复），新卡进入下一批；
- 封存、权限拒绝、核验撤销的未读卡在其页位被剔除且不再出现；
- 策略换版/回滚等依据变化中止本批，调用方重新出批；
- 凭证绑定原查询与批次，重启后同一凭证结果一致；
- 换查询、跨批/外来凭证、过期、篡改均明确拒绝；
- ``Desk.find``、CLI、HTTP 三个入口可用，成功页只交付卡片与页码字段。
"""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request as UrlRequest, urlopen

from hallclaim.claim_paging import ClaimPager
from hallclaim.claim_paging.contracts import (
    BATCH_ABORTED,
    BATCH_UNKNOWN,
    CURSOR_EXPIRED,
    CURSOR_INVALID,
    QUERY_MISMATCH,
    CursorClaim,
    binding_hash,
    decode_cursor,
    encode_cursor,
)
from hallclaim.claim_paging.service import build_roster
from hallclaim.http_api import Server
from hallclaim.model import Conflict, ContractError, Request

from tests.fixture import Base

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

PAGE_POLICY = {
    "aliases": {"小梅伞": "梅厅雨伞"},
    "selection": {"pageable": True},
    "guard": {},
    "signal": {},
    "operation": {},
}

PAGE_QUERY = {
    "query": "梅厅雨伞",
    "at": 12000,
    "region": "central",
    "actor": "desk",
    "roles": [],
    "limit": 2,
    "request_id": "paging-shift",
}


def paging_record(index, **overrides):
    record = {
        "key": f"p-{index:02d}",
        "revision": 1,
        "title": f"梅厅雨伞候选卡{index:02d}号",
        "body": "梅厅雨伞失物登记，认领时核对伞柄刻字与丢失时段。",
        "region": "central",
        "group": "umbrella",
        "roles": [],
        "tags": ["梅厅雨伞", "雨具"],
        "facets": {"route": "board/near", "class": "雨具"},
        "starts": 10000,
        "ends": 20000,
        "attributes": {
            "entity": f"ent-{index:02d}",
            "proof": {"observed_at": 11900,
                      "value": round(0.55 + index * 0.04, 2),
                      "method": "manual", "supports": 4},
        },
    }
    record.update(overrides)
    return record


def paging_registry(count=8, policy=None):
    return {
        "expected_epoch": 0,
        "operator": "paging-tester",
        "records": [paging_record(i) for i in range(1, count + 1)],
        "policy": policy if policy is not None else PAGE_POLICY,
    }


def collect_keys(pages):
    return [card["key"] for page in pages for card in page["items"]]


class PagingBase(Base):
    def setUp(self):
        super().setUp()
        self.registry = paging_registry()
        self.desk.catalog.promote(self.registry)
        self.snapshot = self.desk.catalog.read()
        self.query = dict(PAGE_QUERY)
        self.request = Request.parse(self.query)
        self.roster_cards = build_roster(self.snapshot, self.request)
        self.roster = [card["key"] for card in self.roster_cards]
        self.assertEqual(len(self.roster), 8)

    def walk(self, body=None):
        body = dict(body or self.query)
        pages = [self.desk.page_claim(body)]
        while pages[-1]["cursor"]:
            pages.append(self.desk.page_claim({**body, "cursor": pages[-1]["cursor"]}))
        return pages

    def continue_from(self, body, cursor):
        return self.desk.page_claim({**body, "cursor": cursor})

    def promote_delta(self, records, policy=None):
        epoch = self.desk.status()["epoch"]
        return self.desk.catalog.promote(
            {"expected_epoch": epoch, "operator": "paging-tester",
             "records": records, **({"policy": policy} if policy is not None else {})})


class TestBatchTraversal(PagingBase):
    def test_full_traversal_covers_each_visible_card_exactly_once(self):
        pages = self.walk()
        self.assertEqual([page["page"] for page in pages], [1, 2, 3, 4])
        self.assertEqual({page["page_size"] for page in pages}, {2})
        self.assertEqual(pages[0]["total_pages"], 4)
        self.assertEqual(pages[-1]["cursor"], "")
        self.assertTrue(all(page["cursor"] for page in pages[:-1]))
        keys = collect_keys(pages)
        self.assertEqual(keys, self.roster)
        self.assertEqual(len(keys), len(set(keys)))

    def test_success_page_contains_only_cards_and_page_fields(self):
        page = self.desk.page_claim(self.query)
        self.assertEqual(set(page), {"items", "page", "page_size", "total_pages", "cursor"})
        card = page["items"][0]
        expected_card_fields = {
            "key", "title", "score", "revision", "group", "source", "evidence",
            "acceptance_strength", "supporting_entries", "position", "verification_code",
        }
        self.assertTrue(set(card) <= expected_card_fields)
        wire = json.dumps(page, ensure_ascii=False)
        self.assertNotIn("attributes", wire)
        self.assertNotIn("signals", wire)
        self.assertNotIn("selection_metrics", wire)

    def test_cursor_is_signed_and_bound_to_batch_and_query(self):
        first = self.desk.page_claim(self.query)
        self.assertLessEqual(len(first["cursor"]), 600)
        claim = decode_cursor(self.desk.pages.secret(), first["cursor"])
        self.assertEqual(claim.query_hash, binding_hash(self.request))
        self.assertEqual((claim.page, claim.offset), (2, 2))
        batch = self.desk.pages.load_batch(claim.batch_id)
        self.assertIsNotNone(batch)
        self.assertEqual(batch.query_hash, claim.query_hash)
        self.assertEqual(batch.order, self.roster)
        self.assertEqual(claim.expires_at, batch.expires_at)

    def test_additive_registration_joins_next_batch_not_current(self):
        first = self.desk.page_claim(self.query)
        self.assertEqual([c["key"] for c in first["items"]], self.roster[:2])
        extra = [paging_record(i, key=f"new-{i:02d}",
                               attributes={"entity": f"new-ent-{i:02d}",
                                           "proof": {"observed_at": 11900, "value": 0.9,
                                                     "method": "manual", "supports": 2}})
                 for i in range(1, 4)]
        self.promote_delta(extra)

        pages = [first]
        cursor = first["cursor"]
        while cursor:
            nxt = self.continue_from(self.query, cursor)
            pages.append(nxt)
            cursor = nxt["cursor"]
        keys = collect_keys(pages)
        # 本批仍按出批时冻结的顺序覆盖原 8 张，新登记卡不插入、不重复、不跳过。
        self.assertEqual(keys, self.roster)
        self.assertFalse(any(key.startswith("new-") for key in keys))

        refreshed = self.walk({**self.query, "request_id": "after-addition"})
        self.assertEqual(len(collect_keys(refreshed)), 11)

    def test_ranking_revision_keeps_frozen_order_and_frozen_card(self):
        first = self.desk.page_claim(self.query)
        target = self.roster[-1]  # 出批时排位最低的卡
        row = self.snapshot.rows[target]
        revised = dict(row)
        revised["revision"] = row["revision"] + 1
        revised["attributes"] = {
            **row["attributes"],
            "proof": {"observed_at": 11999, "value": 1.0, "method": "manual", "supports": 100},
        }
        self.promote_delta([revised])

        pages = [first]
        cursor = first["cursor"]
        while cursor:
            nxt = self.continue_from(self.query, cursor)
            pages.append(nxt)
            cursor = nxt["cursor"]
        self.assertEqual(collect_keys(pages), self.roster)
        delivered = {card["key"]: card for page in pages for card in page["items"]}
        original = next(card for card in self.roster_cards if card["key"] == target)
        self.assertEqual(delivered[target]["revision"], 1)
        self.assertEqual(delivered[target]["score"], original["score"])


class TestInvalidationDuringBatch(PagingBase):
    def _reach_page_two(self):
        first = self.desk.page_claim(self.query)
        second = self.continue_from(self.query, first["cursor"])
        self.assertEqual(second["page"], 2)
        self.assertEqual([c["key"] for c in second["items"]], self.roster[2:4])
        return first, second

    def test_sealed_card_is_dropped_from_later_page(self):
        first, second = self._reach_page_two()
        target = self.roster[4]  # 位于第 3 页窗口
        self.desk.catalog.hold({
            "expected_epoch": self.desk.status()["epoch"],
            "key": target, "revision": 1, "blocked": True,
            "reason": "counter seal", "operator": "tester"})

        third = self.continue_from(self.query, second["cursor"])
        fourth = self.continue_from(self.query, third["cursor"])
        self.assertEqual(third["page"], 3)
        self.assertEqual([c["key"] for c in third["items"]], [self.roster[5]])
        chain = collect_keys([first, second, third, fourth])
        self.assertNotIn(target, chain)
        self.assertEqual(chain, [key for key in self.roster if key != target])
        self.assertEqual(len(chain), 7)
        self.assertEqual(len(set(chain)), 7)
        self.assertEqual(fourth["cursor"], "")

    def test_role_permission_denied_card_is_dropped(self):
        first, second = self._reach_page_two()
        target = self.roster[4]
        row = self.snapshot.rows[target]
        self.promote_delta([{**row, "revision": row["revision"] + 1, "roles": ["internal"]}])

        third = self.continue_from(self.query, second["cursor"])
        fourth = self.continue_from(self.query, third["cursor"])
        chain = collect_keys([first, second, third, fourth])
        self.assertNotIn(target, chain)
        self.assertEqual(chain, [key for key in self.roster if key != target])
        self.assertEqual(third["items"][0]["key"], self.roster[5])

    def test_owner_audience_denied_card_is_dropped(self):
        first, second = self._reach_page_two()
        target = self.roster[5]  # 第 3 页窗口的第二张
        row = self.snapshot.rows[target]
        attributes = {**row["attributes"], "owners": ["internal"]}
        self.promote_delta([{**row, "revision": row["revision"] + 1, "attributes": attributes}])

        third = self.continue_from(self.query, second["cursor"])
        fourth = self.continue_from(self.query, third["cursor"])
        chain = collect_keys([first, second, third, fourth])
        self.assertNotIn(target, chain)
        self.assertEqual(chain, [key for key in self.roster if key != target])
        self.assertEqual([c["key"] for c in third["items"]], [self.roster[4]])


class TestVerificationRevocation(Base):
    def setUp(self):
        super().setUp()
        records = [
            paging_record(i, attributes={
                "entity": f"ent-{i:02d}",
                "proof": {"observed_at": 11900, "value": 0.8, "method": "manual", "supports": 5},
                "appearance": {"engraving": ["AB-12"], "colour": ["深蓝"], "material": ["帆布"]},
            })
            for i in range(1, 7)
        ]
        self.desk.catalog.promote({"expected_epoch": 0, "operator": "tester",
                                   "records": records, "policy": PAGE_POLICY})
        self.snapshot = self.desk.catalog.read()
        self.query = {**PAGE_QUERY, "limit": 2,
                      "facets": {"engraving": "AB12"}, "request_id": "verify-shift"}
        self.request = Request.parse(self.query)
        self.roster = [c["key"] for c in build_roster(self.snapshot, self.request)]
        self.assertEqual(len(self.roster), 6)

    def continue_from(self, cursor):
        return self.desk.page_claim({**self.query, "cursor": cursor})

    def test_verification_revoked_card_does_not_reappear(self):
        first = self.desk.page_claim(self.query)
        second = self.continue_from(first["cursor"])
        target = self.roster[2]  # 第 2 页首张
        self.assertEqual([c["key"] for c in second["items"]], self.roster[2:4])

        row = self.snapshot.rows[target]
        revised = {**row, "revision": row["revision"] + 1,
                   "attributes": {**row["attributes"],
                                  "appearance": {"engraving": ["ZZ-99"], "colour": ["深蓝"]}}}
        epoch = self.desk.status()["epoch"]
        self.desk.catalog.promote({"expected_epoch": epoch, "records": [revised],
                                   "policy": PAGE_POLICY})

        second_after = self.continue_from(first["cursor"])
        # 同一凭证重放（重启/重试语义）发生在变化之后：目标已被核验撤销。
        self.assertNotIn(target, [c["key"] for c in second_after["items"]])
        third = self.continue_from(second_after["cursor"])
        self.assertEqual(third["page"], 3)
        self.assertEqual(third["cursor"], "")
        chain = collect_keys([first, second_after, third])
        self.assertNotIn(target, chain)
        self.assertEqual(chain, [key for key in self.roster if key != target])
        self.assertEqual(len(chain), 5)
        self.assertEqual(len(set(chain)), 5)


class TestBatchLifecycleAndCredentials(PagingBase):
    def test_policy_replacement_aborts_batch_and_allows_reissue(self):
        first = self.desk.page_claim(self.query)
        cursor = first["cursor"]
        new_policy = {
            "aliases": {},
            "selection": {"pageable": True, "floor": 0.5},
            "guard": {}, "signal": {}, "operation": {},
        }
        self.promote_delta([], policy=new_policy)

        with self.assertRaisesRegex(Conflict, BATCH_ABORTED):
            self.continue_from(self.query, cursor)

        claim = decode_cursor(self.desk.pages.secret(), cursor)
        batch = self.desk.pages.load_batch(claim.batch_id)
        self.assertEqual(batch.status, "aborted")
        self.assertEqual(batch.abort_reason, "PAGING_POLICY_CHANGED")

        with self.assertRaisesRegex(Conflict, BATCH_ABORTED):
            self.continue_from(self.query, cursor)

        reissued = self.desk.page_claim(self.query)
        self.assertEqual(reissued["page"], 1)
        self.assertTrue(reissued["items"])

    def test_rollback_to_older_edition_aborts_batch(self):
        self.promote_delta([paging_record(9)])  # v2：9 张卡
        batch_page = self.desk.page_claim(self.query)
        self.assertTrue(batch_page["cursor"])
        epoch = self.desk.status()["epoch"]
        self.desk.catalog.restore({"expected_epoch": epoch, "version": 1, "operator": "tester"})

        with self.assertRaisesRegex(Conflict, "PAGING_GENERATION_REWOUND"):
            self.continue_from(self.query, batch_page["cursor"])

    def test_changed_query_is_explicitly_rejected(self):
        first = self.desk.page_claim(self.query)
        with self.assertRaisesRegex(Conflict, QUERY_MISMATCH):
            self.desk.page_claim({**self.query, "query": "梅厅钥匙", "cursor": first["cursor"]})
        with self.assertRaisesRegex(Conflict, QUERY_MISMATCH):
            self.desk.page_claim({**self.query, "at": self.query["at"] + 1,
                                  "cursor": first["cursor"]})
        # 原查询的同一凭证仍可续页。
        second = self.continue_from(self.query, first["cursor"])
        self.assertEqual(second["page"], 2)

    def test_foreign_batch_and_tampered_cursor_rejected(self):
        secret = self.desk.pages.secret()
        qhash = binding_hash(self.request)
        foreign = encode_cursor(secret, CursorClaim(
            1, "0123456789abcdef", 2, 2, qhash, 10**12))
        with self.assertRaisesRegex(ContractError, BATCH_UNKNOWN):
            self.desk.page_claim({**self.query, "cursor": foreign})

        first = self.desk.page_claim(self.query)
        tampered = first["cursor"][:-3] + "xyz"
        with self.assertRaisesRegex(ContractError, CURSOR_INVALID):
            self.desk.page_claim({**self.query, "cursor": tampered})

        # 签名合法但字段损坏的凭证同样归一化为凭证无效，而不是内部错误。
        malformed_claim = CursorClaim(1, "b" * 16, 1, 0, "not-a-digest", 10**12)
        signed_bad = encode_cursor(secret, malformed_claim)
        with self.assertRaisesRegex(ContractError, CURSOR_INVALID):
            self.desk.page_claim({**self.query, "cursor": signed_bad})

    def test_expired_credential_rejected(self):
        short_policy = {**PAGE_POLICY, "selection": {"pageable": True, "page_ttl": 30}}
        self.desk.catalog.promote(
            {"expected_epoch": self.desk.status()["epoch"], "policy": short_policy})
        clock = {"now": 1_000_000}
        pager = ClaimPager(self.desk.catalog, self.desk.pages, clock=lambda: clock["now"])
        body = {**self.query, "request_id": "ttl-shift"}
        start = pager.start(body)
        clock["now"] += 31
        with self.assertRaisesRegex(Conflict, CURSOR_EXPIRED):
            pager.page({**body, "cursor": start["cursor"]})

    def test_restart_persists_batch_and_replays_identical_page(self):
        first = self.desk.page_claim(self.query)
        cursor = first["cursor"]
        expected_page = self.desk.page_claim({**self.query, "cursor": cursor})

        restarted = self.restart()
        self.assertEqual(restarted.pages.secret(), self.desk.pages.secret())
        actual_page = restarted.page_claim({**self.query, "cursor": cursor})
        self.assertEqual(actual_page, expected_page)

        keys = [card["key"] for card in actual_page["items"]]
        current = actual_page
        while current["cursor"]:
            current = restarted.page_claim({**self.query, "cursor": current["cursor"]})
            keys.extend(card["key"] for card in current["items"])
        self.assertEqual(keys, self.roster[2:])


class TestEntryPoints(PagingBase):
    def test_find_entry_routes_pageable_policy_to_batch_protocol(self):
        first = self.desk.find(self.query)
        self.assertEqual(first["page"], 1)
        self.assertEqual(first["page_size"], 2)
        self.assertTrue(first["cursor"])
        second = self.desk.find({**self.query, "cursor": first["cursor"]})
        self.assertEqual(second["page"], 2)
        self.assertEqual([c["key"] for c in second["items"]], self.roster[2:4])

    def test_find_cursor_continuation_works_without_pageable_flag(self):
        self.desk.catalog.promote({
            "expected_epoch": self.desk.status()["epoch"],
            "policy": {"aliases": {}, "selection": {}, "guard": {}, "signal": {}, "operation": {}},
        })
        # 无 cursor 的普通 find 仍返回完整裁决信封。
        legacy = self.desk.find(self.query)
        self.assertIn("decision", legacy)
        self.assertNotIn("total_pages", legacy)

        batch = self.desk.page_claim(self.query)
        second = self.desk.find({**self.query, "cursor": batch["cursor"]})
        self.assertEqual(second["page"], 2)

    def test_http_claim_pages_and_binding_rejection(self):
        with Server(("127.0.0.1", 0), self.home) as server:
            runner = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            runner.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"

                def post(path, payload):
                    req = UrlRequest(base + path, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
                    with urlopen(req, timeout=5) as response:
                        return response.status, json.load(response)

                status, first = post("/claim-pages", self.query)
                self.assertEqual(status, 200)
                self.assertEqual(first["page"], 1)
                self.assertEqual(len(first["items"]), 2)
                status, second = post("/claim-pages", {**self.query, "cursor": first["cursor"]})
                self.assertEqual(status, 200)
                self.assertEqual(second["page"], 2)

                _status, via_find = post("/find-claim", self.query)
                self.assertEqual(via_find["page"], 1)

                try:
                    post("/claim-pages", {**self.query, "query": "梅厅钥匙",
                                          "cursor": first["cursor"]})
                    self.fail("query mismatch must be rejected over HTTP")
                except HTTPError as error:
                    self.assertEqual(error.code, 409)
                    body = json.load(error)
                    self.assertIn(QUERY_MISMATCH, body["error"])
                    error.close()
            finally:
                server.shutdown()
                runner.join(timeout=3)

    def test_cli_page_claim_subcommand(self):
        first_file = self.home / "paging-request-1.json"
        first_file.write_text(json.dumps(self.query, ensure_ascii=False), encoding="utf-8")
        env = {**os.environ, "PYTHONPATH": str(SRC)}

        def run_cli(request_file):
            return subprocess.run(
                [sys.executable, "-m", "hallclaim", "--state", str(self.home),
                 "page-claim", str(request_file)],
                capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=30)

        proc = run_cli(first_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        first = json.loads(proc.stdout)
        self.assertEqual(first["page"], 1)
        self.assertTrue(first["cursor"])

        second_file = self.home / "paging-request-2.json"
        second_file.write_text(json.dumps({**self.query, "cursor": first["cursor"]},
                                         ensure_ascii=False), encoding="utf-8")
        proc2 = run_cli(second_file)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        second = json.loads(proc2.stdout)
        self.assertEqual(second["page"], 2)

        bad_file = self.home / "paging-request-bad.json"
        bad_file.write_text(json.dumps({**self.query, "query": "梅厅钥匙",
                                       "cursor": first["cursor"]}, ensure_ascii=False),
                            encoding="utf-8")
        proc3 = run_cli(bad_file)
        self.assertEqual(proc3.returncode, 3)
        self.assertIn(QUERY_MISMATCH, proc3.stderr)
