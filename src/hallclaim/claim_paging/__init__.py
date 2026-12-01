"""认领候选翻页（M8）。

柜台从认领检索入口逐页核对失物候选卡。一次翻页会话称为一个 *批次*：
首批请求按当时激活的登记代际计算完整的候选顺序并冻结，之后的页始终沿用
本批顺序（新登记、排位漂移不会导致未读卡被跳过或重复）；批次内尚未送达
的卡若被封存、权限拒绝或核验撤销，则在其页位上被剔除，失效卡不会再次
出现。当变化替换了排序/裁决依据（策略换版、回滚到旧版）时，系统中止本批
并要求重新出批。

翻页凭证（cursor）是紧凑的签名令牌，绑定原查询指纹、批次号与过期时刻；
批次台账原子落盘，进程重启后同一凭证仍得到同一页结果。换查询、跨批/外来
凭证、过期、被中止批次一律抛出明确的 :class:`~hallclaim.model.Conflict`
或 :class:`~hallclaim.model.ContractError` 代码。
"""

from .contracts import (
    BATCH_ABORTED,
    BATCH_MISMATCH,
    BATCH_UNKNOWN,
    CURSOR_EXPIRED,
    CURSOR_INVALID,
    QUERY_MISMATCH,
    Batch,
    CursorClaim,
    Impact,
    PagingSettings,
    binding_hash,
    decode_cursor,
    encode_cursor,
    load_paging_settings,
    validate_paging,
)
from .book import PageJournal
from .service import ClaimPager, build_roster, inspect_key, impact_decision

# 常见服务命名别名。
Pager = ClaimPager
PaginationService = ClaimPager
ClaimPagination = ClaimPager
PageService = ClaimPager

__all__ = [
    "ClaimPager", "Pager", "PaginationService", "ClaimPagination", "PageService",
    "PageJournal", "Batch", "CursorClaim", "Impact", "PagingSettings", "build_roster",
    "inspect_key", "impact_decision", "binding_hash", "encode_cursor", "decode_cursor",
    "load_paging_settings", "validate_paging", "BATCH_ABORTED", "BATCH_MISMATCH",
    "BATCH_UNKNOWN", "CURSOR_EXPIRED", "CURSOR_INVALID", "QUERY_MISMATCH",
]
