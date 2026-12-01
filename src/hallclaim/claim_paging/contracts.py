"""翻页凭证、批次记录与分页策略契约。

凭证只承载定位与绑定信息（查询指纹、批次、页/偏移、过期时刻）并由台账中的
持久密钥做 HMAC-SHA256 签名；候选顺序与卡片结果保存在批次台账里，因此凭证
长度受控（``Request.cursor`` 上限 600 字符）且重启可校验。
"""

from dataclasses import asdict, dataclass, field
import hashlib
import hmac
import base64
import json

from ..model import ContractError, Conflict, encoded, fingerprint, integer, mapping

#: 凭证/批次被拒绝时使用的稳定错误码（同时是 HTTP 响应 error 与异常标签）。
CURSOR_INVALID = "PAGING_CURSOR_INVALID"
QUERY_MISMATCH = "PAGING_QUERY_MISMATCH"
BATCH_UNKNOWN = "PAGING_BATCH_UNKNOWN"
BATCH_MISMATCH = "PAGING_BATCH_MISMATCH"
CURSOR_EXPIRED = "PAGING_CURSOR_EXPIRED"
BATCH_ABORTED = "PAGING_BATCH_ABORTED"

#: 批次生命周期状态。
ACTIVE = "active"
ABORTED = "aborted"
COMPLETED = "completed"

#: 变化影响裁决。
CONTINUE = "CONTINUE_BATCH_ORDER"
REISSUE = "ABORT_AND_REISSUE"

TOKEN_VERSION = 1
MAX_CURSOR_LENGTH = 600
DEFAULT_TTL_SECONDS = 3600
MIN_TTL_SECONDS = 1
MAX_TTL_SECONDS = 7 * 86400


@dataclass(frozen=True)
class PagingSettings:
    """分页开关与会话时限，取自发布策略的 ``selection`` 段。"""

    pageable: bool = False
    ttl: int = DEFAULT_TTL_SECONDS

    @classmethod
    def load(cls, policy):
        selection = mapping(policy or {}, "catalog policy").get("selection", {})
        params = mapping(selection, "selection")
        pageable = params.get("pageable", False)
        if type(pageable) is not bool:
            raise ContractError("selection.pageable", "BOOLEAN_REQUIRED")
        ttl = integer(params.get("page_ttl", DEFAULT_TTL_SECONDS), "page_ttl",
                      MIN_TTL_SECONDS, MAX_TTL_SECONDS)
        return cls(pageable=pageable, ttl=ttl)


def load_paging_settings(policy):
    return PagingSettings.load(policy)


def validate_paging(policy):
    """发布时校验分页策略（接入 ``Desk.compile`` 的组件校验链）。"""
    return PagingSettings.load(policy)


def binding_payload(request):
    """定义“原查询/原翻页输入”的规范化结构；任何一项变化都算换查询。"""
    return {
        "query": request.query,
        "at": request.at,
        "region": request.region,
        "actor": request.actor,
        "roles": list(request.roles),
        "facets": {key: request.facets[key] for key in sorted(request.facets)},
        "follow_up": request.follow_up,
        "limit": request.limit,
    }


def binding_hash(request):
    return fingerprint(binding_payload(request))


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


@dataclass(frozen=True)
class CursorClaim:
    version: int
    batch_id: str
    page: int
    offset: int
    query_hash: str
    expires_at: int

    def to_body(self) -> dict:
        return {"v": self.version, "b": self.batch_id, "p": self.page,
                "o": self.offset, "q": self.query_hash, "e": self.expires_at}


def encode_cursor(secret: str, claim: CursorClaim) -> str:
    body = _b64encode(encoded(claim.to_body()).encode("utf-8"))
    signature = _b64encode(hmac.new(secret.encode("utf-8"), body.encode("ascii"),
                                    hashlib.sha256).digest())
    return f"{body}.{signature}"


def decode_cursor(secret: str, cursor: str) -> CursorClaim:
    """校验并解析凭证；任何畸形/篡改都抛 :class:`ContractError`。"""
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_LENGTH:
        raise ContractError(CURSOR_INVALID, "MALFORMED_CURSOR")
    parts = cursor.split(".")
    if len(parts) != 2 or not all(parts):
        raise ContractError(CURSOR_INVALID, "MALFORMED_CURSOR")
    body, signature = parts
    expected = _b64encode(hmac.new(secret.encode("utf-8"), body.encode("ascii"),
                                  hashlib.sha256).digest())
    if not hmac.compare_digest(signature, expected):
        raise ContractError(CURSOR_INVALID, "BAD_SIGNATURE")
    try:
        raw = json.loads(_b64decode(body).decode("utf-8"))
    except (ValueError, UnicodeError):
        raise ContractError(CURSOR_INVALID, "MALFORMED_CURSOR") from None
    if not isinstance(raw, dict) or raw.get("v") != TOKEN_VERSION:
        raise ContractError(CURSOR_INVALID, "UNKNOWN_CURSOR_VERSION")
    try:
        claim = CursorClaim(
            version=integer(raw.get("v"), "cursor version", 1, TOKEN_VERSION),
            batch_id=identifier_token(raw.get("b"), "batch id"),
            page=integer(raw.get("p"), "cursor page", 1, 10**6),
            offset=integer(raw.get("o"), "cursor offset", 0, 10**9),
            query_hash=digest_token(raw.get("q"), "query binding"),
            expires_at=integer(raw.get("e"), "cursor expiry", 0, 2**53 - 1),
        )
    except ContractError:
        raise ContractError(CURSOR_INVALID, "BAD_CURSOR_FIELDS") from None
    return claim


def identifier_token(value, label):
    if not isinstance(value, str) or not value or len(value) > 64:
        raise ContractError(CURSOR_INVALID, f"BAD_{label.upper()}")
    if any(not (char.isalnum() or char in "._:-") for char in value):
        raise ContractError(CURSOR_INVALID, f"BAD_{label.upper()}")
    return value


def digest_token(value, label):
    if not isinstance(value, str) or len(value) != 64 or any(
            char not in "0123456789abcdef" for char in value):
        raise ContractError(CURSOR_INVALID, f"BAD_{label.upper()}")
    return value


@dataclass
class Batch:
    """一个翻页批次的冻结状态（持久化到 ``pages.json``）。"""

    id: str
    query_hash: str
    binding: dict
    epoch: int
    version: int
    digest: str
    policy_digest: str
    page_size: int
    ttl: int
    created_at: int
    expires_at: int
    order: list = field(default_factory=list)
    cards: dict = field(default_factory=dict)
    revisions: dict = field(default_factory=dict)
    status: str = ACTIVE
    abort_reason: str = ""
    pages_issued: list = field(default_factory=list)
    dropped: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "Batch":
        data = mapping(raw, "batch record")
        return cls(
            id=identifier_token(data.get("id"), "batch id"),
            query_hash=digest_token(data.get("query_hash"), "query binding"),
            binding=mapping(data.get("binding"), "batch binding"),
            epoch=integer(data.get("epoch"), "batch epoch", 0),
            version=integer(data.get("version"), "batch version", 0),
            digest=str(data.get("digest", "")),
            policy_digest=str(data.get("policy_digest", "")),
            page_size=integer(data.get("page_size"), "page size", 1, 30),
            ttl=integer(data.get("ttl"), "batch ttl", MIN_TTL_SECONDS, MAX_TTL_SECONDS),
            created_at=integer(data.get("created_at"), "created at", 0),
            expires_at=integer(data.get("expires_at"), "expires at", 0),
            order=[identifier_token(key, "roster key") for key in data.get("order", [])],
            cards=dict(data.get("cards", {})),
            revisions={str(k): integer(v, "card revision", 1)
                       for k, v in data.get("revisions", {}).items()},
            status=str(data.get("status", ACTIVE)),
            abort_reason=str(data.get("abort_reason", "")),
            pages_issued=[integer(p, "issued page", 1, 10**6)
                          for p in data.get("pages_issued", [])],
            dropped={str(k): str(v) for k, v in data.get("dropped", {}).items()},
        )

    def total_pages(self) -> int:
        return (len(self.order) + self.page_size - 1) // self.page_size

    def claim_for(self, page: int, offset: int) -> CursorClaim:
        return CursorClaim(TOKEN_VERSION, self.id, page, offset,
                           self.query_hash, self.expires_at)


@dataclass(frozen=True)
class Impact:
    """一次续页时对目录变化的影响裁决。"""

    decision: str
    kind: str
    invalidated: dict
    reason: str = ""

    @property
    def continue_batch(self) -> bool:
        return self.decision == CONTINUE


def reject(code, issue):
    """构造绑定/批次类明确拒绝（Conflict 同时是 ContractError 子类）。"""
    return Conflict(code, issue)


# 编解码与数据结构的常见别名。
make_cursor = encode_cursor
sign_cursor = encode_cursor
issue_cursor = encode_cursor
parse_cursor = decode_cursor
verify_cursor = decode_cursor
PageToken = CursorClaim
PageCursor = CursorClaim
BatchRecord = Batch
