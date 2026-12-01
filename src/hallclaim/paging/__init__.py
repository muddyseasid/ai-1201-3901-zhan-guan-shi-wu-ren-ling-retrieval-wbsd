"""翻页子系统的短模块名别名：实现位于 :mod:`hallclaim.claim_paging`。"""

import sys

from ..claim_paging import (
    BATCH_ABORTED,
    BATCH_MISMATCH,
    BATCH_UNKNOWN,
    CURSOR_EXPIRED,
    CURSOR_INVALID,
    QUERY_MISMATCH,
    Batch,
    ClaimPager,
    CursorClaim,
    Impact,
    PageJournal,
    PagingSettings,
    binding_hash,
    build_roster,
    decode_cursor,
    encode_cursor,
    impact_decision,
    inspect_key,
    load_paging_settings,
    validate_paging,
)

# 常见的服务命名别名。
Pager = ClaimPager
PaginationService = ClaimPager
PageService = ClaimPager

__all__ = [
    "ClaimPager", "Pager", "PaginationService", "PageService", "PageJournal",
    "Batch", "CursorClaim", "Impact", "PagingSettings", "build_roster", "inspect_key",
    "impact_decision", "binding_hash", "encode_cursor", "decode_cursor",
    "load_paging_settings", "validate_paging", "BATCH_ABORTED", "BATCH_MISMATCH",
    "BATCH_UNKNOWN", "CURSOR_EXPIRED", "CURSOR_INVALID", "QUERY_MISMATCH",
]

# 让 hallclaim.paging.service / .contracts / .book 直接指向实现子模块。
from ..claim_paging import book as _book  # noqa: E402
from ..claim_paging import contracts as _contracts  # noqa: E402
from ..claim_paging import service as _service  # noqa: E402

for _suffix, _module in (("service", _service), ("contracts", _contracts), ("book", _book)):
    sys.modules[f"{__name__}.{_suffix}"] = _module
del _suffix, _module
