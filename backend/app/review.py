"""独立回执核对中心。

完成回执出现争议后，原模块本身没有“由另一岗位受理、核对并留下凭证”的方式。
本模块提供一条与业务模块分离的核对链路：

* 身份目录：经办人、副岗、别名、独立核对岗（``U11`` / ``V11`` ...）；
* 材料：旧签收、迟到补交、异议材料分别登记、分别可查；
* 异议：可单独处理，也可并案；并案保留已经作出的处分；
* 核对入口：校验经办人身份、岗位归属和独立性，拒绝本人（含别名/副岗）复核；
* 核对凭证：只有独立核对岗生效的“通过”意见才会签发，回执结案以凭证为依据；
* 并发：补交材料与核对确认共用 ``BEGIN IMMEDIATE`` 事务，并用版本/摘要识别相遇，
  新补交会使已签发凭证失效，避免“带病结案”。

对外接口统一挂在 ``/api/review`` 下，路由在通用 ``/api/{module}`` 之前注册。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict


router = APIRouter(prefix="/api/review", tags=["独立回执核对"])


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------
class ReviewError(HTTPException):
    """带机器可读 code 的核对领域错误。"""

    def __init__(self, status: int, code: str, message: str, **extra: Any):
        detail = {"code": code, "message": message}
        detail.update({k: v for k, v in extra.items() if v is not None})
        super().__init__(status_code=status, detail=detail)


# ---------------------------------------------------------------------------
# 入参模型
# ---------------------------------------------------------------------------
class LooseModel(BaseModel):
    # 核对入口面向多个调用方，允许携带上下文字段；未知字段不报错。
    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)


class OpinionIn(LooseModel):
    case_id: int | None = None
    reference: str | None = None
    reviewer: str | None = None
    subject: str | None = None
    operator: str | None = None
    post: str | None = None
    position: str | None = None
    conclusion: str | None = None
    decision: str | None = None
    opinion: str | None = None
    content: str | None = None
    evidence_ids: list[int] | None = None
    expected_version: int | None = None
    confirmation: str | None = None
    consolidate: bool = True

    def actor(self) -> str:
        return (self.reviewer or self.subject or self.operator or "").strip()

    def post_label(self) -> str:
        return (self.post or self.position or "").strip()

    def verdict(self) -> str:
        return (self.conclusion or self.decision or "").strip()

    def note(self) -> str:
        return (self.opinion or self.content or "").strip()


class EvidenceIn(LooseModel):
    kind: str = "补交"
    summary: str | None = None
    content: str | None = None
    submitted_by: str | None = None
    submitted_post: str | None = None
    received_at: str | None = None


class DisputeIn(LooseModel):
    code: str | None = None
    reason: str | None = None
    description: str | None = None
    raised_by: str | None = "申请方"
    evidence_ids: list[int] | None = None
    case_id: int | None = None


class CaseIn(LooseModel):
    reference: str
    title: str | None = None
    dispute_ids: list[int] | None = None
    evidence_ids: list[int] | None = None


class ConsolidateIn(LooseModel):
    case_ids: list[int] | None = None
    dispute_ids: list[int] | None = None
    actor: str | None = None
    reviewer: str | None = None
    post: str | None = None


class ConfirmationIn(LooseModel):
    reviewer: str | None = None
    subject: str | None = None
    operator: str | None = None
    post: str | None = None
    position: str | None = None

    def actor(self) -> str:
        return (self.reviewer or self.subject or self.operator or "").strip()

    def post_label(self) -> str:
        return (self.post or self.position or "").strip()


class SanctionIn(LooseModel):
    kind: str = "书面警告"
    detail: str | None = None
    decided_by: str | None = None
    post: str | None = None


class ResolveIn(LooseModel):
    outcome: str = "已处理"
    note: str | None = None
    actor: str | None = None
    reviewer: str | None = None
    post: str | None = None

    def actor_name(self) -> str:
        return (self.actor or self.reviewer or "").strip()


class ReceiptIn(LooseModel):
    reference: str
    title: str | None = None
    submitted_by: str | None = None
    submitted_post: str | None = None


class CloseIn(LooseModel):
    credential: str | None = None
    token: str | None = None

    def value(self) -> str:
        return (self.credential or self.token or "").strip()


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS identities (
    subject TEXT PRIMARY KEY,
    person TEXT NOT NULL,
    name TEXT NOT NULL,
    posts TEXT NOT NULL,
    aliases TEXT NOT NULL,
    can_review INTEGER NOT NULL DEFAULT 0,
    independent INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS review_receipts (
    reference TEXT PRIMARY KEY,
    title TEXT,
    status TEXT NOT NULL,
    submitted_by TEXT,
    submitted_post TEXT,
    created_at TEXT NOT NULL,
    closed_at TEXT,
    credential_id TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference TEXT NOT NULL,
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    content TEXT,
    submitted_by TEXT,
    submitted_post TEXT,
    received_at TEXT NOT NULL,
    digest TEXT NOT NULL,
    reviewed INTEGER NOT NULL DEFAULT 0,
    case_id INTEGER
);
CREATE TABLE IF NOT EXISTS disputes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference TEXT NOT NULL,
    code TEXT NOT NULL UNIQUE,
    reason TEXT NOT NULL,
    state TEXT NOT NULL,
    raised_by TEXT,
    case_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sanctions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dispute_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT,
    decided_by TEXT,
    decided_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference TEXT NOT NULL,
    state TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    credential_id TEXT,
    merged_into INTEGER
);
CREATE TABLE IF NOT EXISTS case_disputes (
    case_id INTEGER NOT NULL,
    dispute_id INTEGER NOT NULL,
    PRIMARY KEY (case_id, dispute_id)
);
CREATE TABLE IF NOT EXISTS case_evidence (
    case_id INTEGER NOT NULL,
    evidence_id INTEGER NOT NULL,
    PRIMARY KEY (case_id, evidence_id)
);
CREATE TABLE IF NOT EXISTS opinions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL,
    subject TEXT NOT NULL,
    person TEXT NOT NULL,
    post TEXT NOT NULL,
    conclusion TEXT NOT NULL,
    content TEXT,
    effective INTEGER NOT NULL DEFAULT 0,
    rejected_code TEXT,
    rejected_reason TEXT,
    evidence_ids TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    case_version INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS confirmations (
    token TEXT PRIMARY KEY,
    case_id INTEGER NOT NULL,
    subject TEXT NOT NULL,
    person TEXT NOT NULL,
    post TEXT NOT NULL,
    case_version INTEGER NOT NULL,
    evidence_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS credentials (
    token TEXT PRIMARY KEY,
    case_id INTEGER NOT NULL,
    reference TEXT NOT NULL,
    opinion_id INTEGER NOT NULL,
    subject TEXT NOT NULL,
    person TEXT NOT NULL,
    post TEXT NOT NULL,
    evidence_ids TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    invalidated_at TEXT,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS review_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference TEXT,
    case_id INTEGER,
    event TEXT NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _db_path() -> Path:
    return Path(os.environ.get("REVIEW_DB", "runtime/review.sqlite3"))


_INIT_LOCK = threading.Lock()
_INITIALIZED: set[str] = set()


def _ensure(path: Path) -> None:
    """建表与种子只做一次；读请求不再写库，避免与写事务互相锁住。"""
    key = str(path.resolve())
    if key in _INITIALIZED:
        return
    with _INIT_LOCK:
        if key in _INITIALIZED:
            return
        conn = sqlite3.connect(path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            conn.executescript(SCHEMA)
            _seed(conn)
            conn.commit()
        finally:
            conn.close()
        _INITIALIZED.add(key)


def _opened():
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    _ensure(path)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def _connect():
    conn = _opened()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _write():
    """单个核对动作一个写事务；BEGIN IMMEDIATE 让补交与确认真正串行。"""
    conn = _opened()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 种子场景：Q11 两项异议、旧签收、迟到补交、已作出的处分
# ---------------------------------------------------------------------------
def _seed(conn: sqlite3.Connection) -> None:
    identities = [
        ("U11", "P-U11", "经办人 U11", ["回执经办", "回执经办（副岗）"],
         ["u11", "U-11", "operator-u11"], 1, 0, 1),
        ("U11-D", "P-U11", "U11 映射副岗", ["副岗", "回执经办（副岗）"],
         ["u11-d", "U11_D", "deputy-u11"], 1, 0, 1),
        ("V11", "P-V11", "独立核对员 V11", ["独立核对岗"],
         ["v11", "V-11"], 1, 1, 1),
        ("R11", "P-R11", "核对员 R11", ["回执核对岗"],
         ["r11", "R-11"], 1, 1, 1),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO identities VALUES (?,?,?,?,?,?,?,?)",
        [(s, p, n, _json(posts), _json(aliases), c, i, a)
         for s, p, n, posts, aliases, c, i, a in identities],
    )
    conn.execute(
        "INSERT OR IGNORE INTO review_receipts"
        "(reference,title,status,submitted_by,submitted_post,created_at,closed_at,credential_id)"
        " VALUES (?,?,?,?,?,?,?,?)",
        ("Q11", "Q11 完成回执", "争议中", "U11", "回执经办",
         "2026-11-01T08:30:00+00:00", None, None),
    )
    conn.execute(
        "INSERT OR IGNORE INTO evidence"
        "(id,reference,kind,summary,content,submitted_by,submitted_post,received_at,digest,reviewed,case_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (1, "Q11", "签收", "原始签收记录（旧签收）",
         "2026-11-01 09:00 U11 以回执经办岗位完成签收", "U11", "回执经办",
         "2026-11-01T09:00:00+00:00",
         hashlib.sha256("Q11|签收|原始签收记录".encode()).hexdigest(), 0, 1),
    )
    conn.execute(
        "INSERT OR IGNORE INTO evidence"
        "(id,reference,kind,summary,content,submitted_by,submitted_post,received_at,digest,reviewed,case_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (2, "Q11", "补交", "迟到补交件：补充签收影像",
         "2026-11-03 18:20 原操作人 U11 补交签收影像", "U11", "回执经办",
         "2026-11-03T18:20:00+00:00",
         hashlib.sha256("Q11|补交|迟到补交件".encode()).hexdigest(), 0, 2),
    )
    disputes = [
        (1, "Q11", "Q11-D1", "签收时刻与排期不一致", "处理中", "申请方-甲", 1,
         "2026-11-02T09:05:00+00:00"),
        (2, "Q11", "Q11-D2", "补交材料迟到，签收有效性存疑", "待处理", "申请方-乙", 2,
         "2026-11-02T16:40:00+00:00"),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO disputes"
        "(id,reference,code,reason,state,raised_by,case_id,created_at) VALUES (?,?,?,?,?,?,?,?)",
        disputes,
    )
    conn.execute(
        "INSERT OR IGNORE INTO sanctions"
        "(id,dispute_id,kind,detail,decided_by,decided_at,active) VALUES (?,?,?,?,?,?,?)",
        (1, 1, "书面警告", "首次签收记录不完整，已对 U11 作出书面警告",
         "R11", "2026-11-02T10:00:00+00:00", 1),
    )
    cases = [
        (1, "Q11", "核对中", 1, "2026-11-02T09:00:00+00:00",
         "2026-11-02T09:00:00+00:00", None, None),
        (2, "Q11", "核对中", 1, "2026-11-02T16:45:00+00:00",
         "2026-11-02T16:45:00+00:00", None, None),
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO cases"
        "(id,reference,state,version,created_at,updated_at,credential_id,merged_into)"
        " VALUES (?,?,?,?,?,?,?,?)",
        cases,
    )
    conn.executemany(
        "INSERT OR IGNORE INTO case_disputes(case_id,dispute_id) VALUES (?,?)",
        [(1, 1), (2, 2)],
    )
    conn.executemany(
        "INSERT OR IGNORE INTO case_evidence(case_id,evidence_id) VALUES (?,?)",
        [(1, 1), (2, 2)],
    )
    conn.commit()


def _log(conn, reference, case_id, event, detail):
    conn.execute(
        "INSERT INTO review_log(reference,case_id,event,detail,created_at) VALUES (?,?,?,?,?)",
        (reference, case_id, event, _json(detail), _now()),
    )


# ---------------------------------------------------------------------------
# 身份
# ---------------------------------------------------------------------------
def _identity_rows(conn) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM identities ORDER BY subject").fetchall()


def _resolve_identity(conn, identifier: str | None) -> sqlite3.Row:
    key = (identifier or "").strip()
    if not key:
        raise ReviewError(401, "identity_required", "核对入口必须提供经办人身份")
    matches = []
    for row in _identity_rows(conn):
        aliases = [str(a) for a in _list(row["aliases"])]
        if key == row["subject"] or key.casefold() == row["subject"].casefold():
            matches.append(row)
        elif any(key.casefold() == alias.casefold() for alias in aliases):
            matches.append(row)
    if not matches:
        raise ReviewError(403, "identity_unknown", f"经办人身份「{key}」不存在")
    if len(matches) > 1:
        raise ReviewError(403, "identity_ambiguous", f"经办人身份「{key}」指向多个主体")
    return matches[0]


def _person_of(conn, identifier: str | None) -> str | None:
    if not identifier:
        return None
    try:
        return _resolve_identity(conn, identifier)["person"]
    except ReviewError:
        return None


def _authorize(
    conn,
    actor: str | None,
    post: str | None,
    *,
    require_independent: bool = True,
    reference: str | None = None,
) -> tuple[sqlite3.Row, str]:
    """校验身份、岗位归属、核对权限与独立性；任何越权都返回 403。

    校验顺序刻意把“本人复核”放在权限之前：同一自然人即使拥有核对权限、改用
    别名或换成另一个岗位标签，也会先被识别为提交人本人而拒绝。
    """
    row = _resolve_identity(conn, actor)
    if not row["active"]:
        raise ReviewError(403, "identity_inactive", f"经办人「{row['subject']}」已停用")
    posts = [str(p) for p in _list(row["posts"])]
    label = (post or "").strip()
    if label and label not in posts:
        raise ReviewError(
            403, "post_not_owned",
            f"岗位「{label}」不属于经办人「{row['subject']}」，拒绝越权操作",
            allowed_posts=posts,
        )
    effective_post = label or (posts[0] if posts else "")
    if reference:
        _assert_independent_from_submission(conn, row, reference)
    if not row["can_review"]:
        raise ReviewError(
            403, "not_reviewer",
            f"经办人「{row['subject']}」没有回执核对权限，拒绝越权操作",
        )
    if require_independent and not row["independent"]:
        raise ReviewError(
            403, "not_independent",
            f"「{row['subject']}」不是独立核对岗，不能形成生效核对意见",
        )
    return row, effective_post


def _participant_persons(conn, reference: str, case_id: int | None = None) -> set[str]:
    persons: set[str] = set()
    receipt = conn.execute(
        "SELECT * FROM review_receipts WHERE reference=?", (reference,)
    ).fetchone()
    if receipt and receipt["submitted_by"]:
        person = _person_of(conn, receipt["submitted_by"])
        if person:
            persons.add(person)
    evidence_rows = conn.execute(
        "SELECT submitted_by FROM evidence WHERE reference=?", (reference,)
    ).fetchall()
    for row in evidence_rows:
        person = _person_of(conn, row["submitted_by"])
        if person:
            persons.add(person)
    dispute_rows = conn.execute(
        "SELECT raised_by FROM disputes WHERE reference=?", (reference,)
    ).fetchall()
    for row in dispute_rows:
        person = _person_of(conn, row["raised_by"])
        if person:
            persons.add(person)
    return persons


def _assert_independent_from_submission(conn, actor_row, reference: str) -> None:
    participants = _participant_persons(conn, reference)
    if actor_row["person"] in participants:
        raise ReviewError(
            403,
            "self_review_forbidden",
            "同一经办人不得复核本人提交：别名、副岗或另一岗位标签都视为同一人",
            subject=actor_row["subject"],
            person=actor_row["person"],
        )

# ---------------------------------------------------------------------------
# 查询辅助
# ---------------------------------------------------------------------------
def _receipt(conn, reference: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM review_receipts WHERE reference=?", (reference,)
    ).fetchone()


def _case(conn, case_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
    if row is None:
        raise ReviewError(404, "case_not_found", f"核对案件 {case_id} 不存在")
    return row


def _case_by_reference(conn, reference: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM cases WHERE reference=? AND state NOT IN ('已并入','已撤销')"
        " ORDER BY id LIMIT 1",
        (reference,),
    ).fetchone()
    if row is None:
        raise ReviewError(404, "case_not_found", f"回执 {reference} 没有进行中的核对案件")
    return row


def _case_evidence_ids(conn, case_id: int) -> list[int]:
    return [
        int(row["evidence_id"])
        for row in conn.execute(
            "SELECT evidence_id FROM case_evidence WHERE case_id=? ORDER BY evidence_id",
            (case_id,),
        )
    ]


def _case_dispute_ids(conn, case_id: int) -> list[int]:
    return [
        int(row["dispute_id"])
        for row in conn.execute(
            "SELECT dispute_id FROM case_disputes WHERE case_id=? ORDER BY dispute_id",
            (case_id,),
        )
    ]


def _digest(conn, evidence_ids: list[int]) -> str:
    if not evidence_ids:
        return hashlib.sha256(b"").hexdigest()
    marks = ",".join("?" for _ in evidence_ids)
    rows = conn.execute(
        f"SELECT id,digest FROM evidence WHERE id IN ({marks}) ORDER BY id", evidence_ids
    ).fetchall()
    material = "|".join(f"{row['id']}:{row['digest']}" for row in rows)
    return hashlib.sha256(material.encode()).hexdigest()


def _sanctions_for(conn, dispute_id: int) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM sanctions WHERE dispute_id=? AND active=1 ORDER BY id",
            (dispute_id,),
        )
    ]


def _effective_opinion(conn, case_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM opinions WHERE case_id=? AND effective=1"
        " ORDER BY id DESC LIMIT 1",
        (case_id,),
    ).fetchone()
    if row is None:
        return None
    return _opinion_public(row)


def _opinion_public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "case_id": row["case_id"],
        "subject": row["subject"],
        "person": row["person"],
        "post": row["post"],
        "conclusion": row["conclusion"],
        "content": row["content"],
        "effective": bool(row["effective"]),
        "evidence_ids": _list(row["evidence_ids"]),
        "evidence_digest": row["evidence_digest"],
        "case_version": row["case_version"],
        "created_at": row["created_at"],
    }


def _credential_public(conn, row: sqlite3.Row, *, with_evidence: bool = False) -> dict[str, Any]:
    data = dict(row)
    data["valid"] = data["status"] == "有效"
    data["evidence_ids"] = _list(data["evidence_ids"])
    if with_evidence:
        ids = data["evidence_ids"]
        if ids:
            marks = ",".join("?" for _ in ids)
            data["evidence"] = [
                _evidence_public(item)
                for item in conn.execute(
                    f"SELECT * FROM evidence WHERE id IN ({marks}) ORDER BY id", ids
                )
            ]
        else:
            data["evidence"] = []
    return data


def _credential(conn, token: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM credentials WHERE token=?", (token,)
    ).fetchone()
    if row is None:
        raise ReviewError(404, "credential_not_found", "独立核对凭证不存在")
    return row


def _evidence_public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "reference": row["reference"],
        "kind": row["kind"],
        "summary": row["summary"],
        "content": row["content"],
        "submitted_by": row["submitted_by"],
        "submitted_post": row["submitted_post"],
        "received_at": row["received_at"],
        "digest": row["digest"],
        "independently_reviewed": bool(row["reviewed"]),
        "case_id": row["case_id"],
    }


def _dispute_public(conn, row: sqlite3.Row) -> dict[str, Any]:
    sanctions = _sanctions_for(conn, int(row["id"]))
    return {
        "id": row["id"],
        "reference": row["reference"],
        "code": row["code"],
        "reason": row["reason"],
        "state": row["state"],
        "actionable": row["state"] in ("待处理", "处理中"),
        "raised_by": row["raised_by"],
        "case_id": row["case_id"],
        "sanctions": sanctions,
        "sanctioned": bool(sanctions),
        "created_at": row["created_at"],
    }


def _case_public(conn, row: sqlite3.Row) -> dict[str, Any]:
    credential = None
    if row["credential_id"]:
        cred = conn.execute(
            "SELECT * FROM credentials WHERE token=?", (row["credential_id"],)
        ).fetchone()
        if cred:
            credential = _credential_public(conn, cred)
    return {
        "id": row["id"],
        "reference": row["reference"],
        "state": row["state"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "merged_into": row["merged_into"],
        "dispute_ids": _case_dispute_ids(conn, int(row["id"])),
        "evidence_ids": _case_evidence_ids(conn, int(row["id"])),
        "effective_opinion": _effective_opinion(conn, int(row["id"])),
        "credential": credential,
    }


def resolve_reference(reference: str) -> str | None:
    """回执编号或异议编号都能定位到所属回执，方便申请方按任一编号回查。"""
    if not reference:
        return None
    with _connect() as conn:
        if _receipt(conn, reference):
            return reference
        row = conn.execute(
            "SELECT reference FROM disputes WHERE code=?", (reference,)
        ).fetchone()
        return row["reference"] if row else None


def application_view(reference: str) -> dict[str, Any]:
    """申请方视图：只看独立岗位已生效的意见，以及逐份可回查的材料和待处理异议。"""
    resolved = resolve_reference(reference)
    reference = resolved or reference
    with _connect() as conn:
        receipt = _receipt(conn, reference)
        if receipt is None:
            raise ReviewError(404, "receipt_not_found", f"回执 {reference} 不在核对范围")
        evidence = [
            _evidence_public(row)
            for row in conn.execute(
                "SELECT * FROM evidence WHERE reference=? ORDER BY id", (reference,)
            )
        ]
        disputes = [
            _dispute_public(conn, row)
            for row in conn.execute(
                "SELECT * FROM disputes WHERE reference=? ORDER BY id", (reference,)
            )
        ]
        cases = [
            _case_public(conn, row)
            for row in conn.execute(
                "SELECT * FROM cases WHERE reference=? ORDER BY id", (reference,)
            )
        ]
        effective = [
            case["effective_opinion"]
            for case in cases
            if case["effective_opinion"] is not None
        ]
        credential = None
        if receipt["credential_id"]:
            cred = conn.execute(
                "SELECT * FROM credentials WHERE token=?", (receipt["credential_id"],)
            ).fetchone()
            if cred:
                credential = _credential_public(conn, cred)
        return {
            "reference": reference,
            "title": receipt["title"],
            "status": receipt["status"],
            "closed": receipt["status"] == "已结案",
            "submitted_by": receipt["submitted_by"],
            "submitted_post": receipt["submitted_post"],
            "created_at": receipt["created_at"],
            "closed_at": receipt["closed_at"],
            "evidence": evidence,
            "reviewed_evidence": [
                item for item in evidence if item["independently_reviewed"]
            ],
            "disputes": disputes,
            "actionable_disputes": [
                item for item in disputes if item["actionable"]
            ],
            "cases": cases,
            "effective_opinions": effective,
            "effective_opinion": effective[-1] if effective else None,
            "credential": credential,
        }


# ---------------------------------------------------------------------------
# 对外：身份、回执、材料、异议
# ---------------------------------------------------------------------------
@router.get("/operators", summary="列出经办人及岗位/别名映射")
def list_operators() -> dict[str, Any]:
    with _connect() as conn:
        return {
            "items": [
                {
                    "subject": row["subject"],
                    "person": row["person"],
                    "name": row["name"],
                    "posts": _list(row["posts"]),
                    "aliases": _list(row["aliases"]),
                    "can_review": bool(row["can_review"]),
                    "independent": bool(row["independent"]),
                    "active": bool(row["active"]),
                }
                for row in _identity_rows(conn)
            ]
        }


@router.get("/operators/{subject}", summary="查询经办人身份")
def get_operator(subject: str) -> dict[str, Any]:
    with _connect() as conn:
        row = _resolve_identity(conn, subject)
        return {
            "subject": row["subject"],
            "person": row["person"],
            "name": row["name"],
            "posts": _list(row["posts"]),
            "aliases": _list(row["aliases"]),
            "can_review": bool(row["can_review"]),
            "independent": bool(row["independent"]),
            "active": bool(row["active"]),
        }


@router.post("/receipts", status_code=201, summary="把完成回执纳入独立核对")
def register_receipt(payload: ReceiptIn) -> dict[str, Any]:
    with _write() as conn:
        exists = _receipt(conn, payload.reference)
        if exists:
            return dict(exists)
        conn.execute(
            "INSERT INTO review_receipts"
            "(reference,title,status,submitted_by,submitted_post,created_at,closed_at,credential_id)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (payload.reference, payload.title or f"{payload.reference} 完成回执", "争议中",
             payload.submitted_by, payload.submitted_post, _now(), None, None),
        )
        _log(conn, payload.reference, None, "receipt_registered", {})
        return dict(_receipt(conn, payload.reference))


@router.get("/receipts/{reference}", summary="申请方查看回执核对结果")
def get_application(reference: str) -> dict[str, Any]:
    return application_view(reference)


@router.get("/applications/{reference}", include_in_schema=False)
def get_application_alias(reference: str) -> dict[str, Any]:
    return application_view(reference)


@router.get("/results/{reference}", summary="重新查询审核结果（申请方口径）")
def get_review_result(reference: str) -> dict[str, Any]:
    """只暴露独立岗位已生效的意见、逐份材料和仍可处理的异议。"""
    view = application_view(reference)
    return {
        "reference": view["reference"],
        "status": view["status"],
        "closed": view["closed"],
        "effective_opinion": view["effective_opinion"],
        "reviewed_evidence": view["reviewed_evidence"],
        "evidence": view["evidence"],
        "actionable_disputes": view["actionable_disputes"],
        "credential": view["credential"],
    }


@router.get("/receipts/{reference}/evidence", summary="逐份查看旧签收与补交材料")
def list_evidence(reference: str) -> dict[str, Any]:
    reference = resolve_reference(reference) or reference
    with _connect() as conn:
        if _receipt(conn, reference) is None:
            raise ReviewError(404, "receipt_not_found", f"回执 {reference} 不在核对范围")
        items = [
            _evidence_public(row)
            for row in conn.execute(
                "SELECT * FROM evidence WHERE reference=? ORDER BY id", (reference,)
            )
        ]
        return {
            "reference": reference,
            "items": items,
            "old_acknowledgements": [item for item in items if item["kind"] == "签收"],
            "supplements": [item for item in items if item["kind"] == "补交"],
        }


@router.post("/receipts/{reference}/evidence", status_code=201,
             summary="登记补交/异议材料（与旧签收分开保存）")
def add_evidence(reference: str, payload: EvidenceIn) -> dict[str, Any]:
    reference = resolve_reference(reference) or reference
    with _write() as conn:
        if _receipt(conn, reference) is None:
            conn.execute(
                "INSERT INTO review_receipts"
                "(reference,title,status,submitted_by,submitted_post,created_at,closed_at,credential_id)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (reference, f"{reference} 完成回执", "争议中", payload.submitted_by,
                 payload.submitted_post, _now(), None, None),
            )
        identity = None
        if payload.submitted_by:
            try:
                identity = _resolve_identity(conn, payload.submitted_by)
            except ReviewError:
                identity = None
        received_at = payload.received_at or _now()
        summary = payload.summary or payload.content or f"{payload.kind}材料"
        digest = hashlib.sha256(
            _json([reference, payload.kind, summary, payload.content,
                   payload.submitted_by, received_at]).encode()
        ).hexdigest()
        cursor = conn.execute(
            "INSERT INTO evidence"
            "(reference,kind,summary,content,submitted_by,submitted_post,received_at,digest,reviewed,case_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (reference, payload.kind, summary, payload.content,
             identity["subject"] if identity else payload.submitted_by,
             payload.submitted_post
             or (_list(identity["posts"])[0] if identity and _list(identity["posts"]) else None),
             received_at, digest, 0, None),
        )
        evidence_id = int(cursor.lastrowid)
        # 迟到材料自动进入所有仍在核对/待重核的案件，并案或确认时不会漏看。
        # 已结案的案件若又收到材料，凭证立即失效并退回待重核，结案不能自说自话。
        open_cases = conn.execute(
            "SELECT * FROM cases WHERE reference=? AND state IN"
            " ('核对中','待确认','需补充','待重核','已结案')",
            (reference,),
        ).fetchall()
        invalidated = []
        for case in open_cases:
            conn.execute(
                "INSERT OR IGNORE INTO case_evidence(case_id,evidence_id) VALUES (?,?)",
                (case["id"], evidence_id),
            )
            conn.execute(
                "UPDATE evidence SET case_id=? WHERE id=? AND case_id IS NULL",
                (case["id"], evidence_id),
            )
            conn.execute(
                "UPDATE cases SET version=version+1, updated_at=? WHERE id=?",
                (_now(), case["id"]),
            )
            # 新材料使既有生效意见与凭证不再代表最新核对结论。
            conn.execute(
                "UPDATE opinions SET effective=0 WHERE case_id=? AND effective=1",
                (case["id"],),
            )
            if case["state"] in ("已结案", "已驳回", "需补充"):
                conn.execute(
                    "UPDATE cases SET state='待重核', credential_id=NULL WHERE id=?",
                    (case["id"],),
                )
                # 已办过的异议因新材料回到待处理，但处分记录保持不动。
                conn.execute(
                    "UPDATE disputes SET state='处理中' WHERE case_id=?"
                    " AND state IN ('已处理','已驳回')",
                    (case["id"],),
                )
            credential = conn.execute(
                "SELECT * FROM credentials WHERE case_id=? AND status='有效'",
                (case["id"],),
            ).fetchone()
            if credential:
                conn.execute(
                    "UPDATE credentials SET status='已失效', invalidated_at=?, reason=?"
                    " WHERE token=?",
                    (_now(), "核对后又收到补交材料，凭证失效，需重新核对",
                     credential["token"]),
                )
                conn.execute(
                    "UPDATE cases SET state='待重核', credential_id=NULL WHERE id=?",
                    (case["id"],),
                )
                conn.execute(
                    "UPDATE review_receipts SET status='争议中', credential_id=NULL"
                    " WHERE reference=? AND status='已结案'",
                    (reference,),
                )
                invalidated.append(credential["token"])
        _log(conn, reference, None, "evidence_added",
             {"evidence_id": evidence_id, "kind": payload.kind,
              "invalidated_credentials": invalidated})
        return {
            "evidence": _evidence_public(
                conn.execute("SELECT * FROM evidence WHERE id=?", (evidence_id,)).fetchone()
            ),
            "invalidated_credentials": invalidated,
        }


def _next_dispute_code(conn, reference: str) -> str:
    count = conn.execute(
        "SELECT COUNT(*) FROM disputes WHERE reference=?", (reference,)
    ).fetchone()[0]
    return f"{reference}-D{count + 1}"


@router.post("/receipts/{reference}/disputes", status_code=201,
             summary="登记异议（可后续并案或处理）")
def add_dispute(reference: str, payload: DisputeIn) -> dict[str, Any]:
    reference = resolve_reference(reference) or reference
    with _write() as conn:
        if _receipt(conn, reference) is None:
            conn.execute(
                "INSERT INTO review_receipts"
                "(reference,title,status,submitted_by,submitted_post,created_at,closed_at,credential_id)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (reference, f"{reference} 完成回执", "争议中", None, None,
                 _now(), None, None),
            )
        reason = payload.reason or payload.description or "未说明异议"
        code = payload.code or _next_dispute_code(conn, reference)
        if conn.execute("SELECT 1 FROM disputes WHERE code=?", (code,)).fetchone():
            raise ReviewError(409, "dispute_exists", f"异议编号 {code} 已存在")
        cursor = conn.execute(
            "INSERT INTO disputes(reference,code,reason,state,raised_by,case_id,created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (reference, code, reason, "待处理", payload.raised_by, payload.case_id, _now()),
        )
        dispute_id = int(cursor.lastrowid)
        if payload.case_id:
            case = _case(conn, payload.case_id)
            conn.execute(
                "UPDATE disputes SET case_id=? WHERE id=?", (case["id"], dispute_id)
            )
            conn.execute(
                "INSERT OR IGNORE INTO case_disputes(case_id,dispute_id) VALUES (?,?)",
                (case["id"], dispute_id),
            )
            conn.execute(
                "UPDATE cases SET version=version+1, updated_at=? WHERE id=?",
                (_now(), case["id"]),
            )
        _log(conn, reference, payload.case_id, "dispute_added",
             {"dispute_id": dispute_id, "code": code})
        return _dispute_public(
            conn, conn.execute("SELECT * FROM disputes WHERE id=?", (dispute_id,)).fetchone()
        )


@router.get("/receipts/{reference}/disputes", summary="查看异议及后续可处理项")
def list_disputes(reference: str) -> dict[str, Any]:
    reference = resolve_reference(reference) or reference
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM disputes WHERE reference=? ORDER BY id", (reference,)
        ).fetchall()
        items = [_dispute_public(conn, row) for row in rows]
        return {
            "reference": reference,
            "items": items,
            "actionable": [item for item in items if item["actionable"]],
        }


@router.post("/disputes/{dispute_id}/sanctions", status_code=201,
             summary="对异议作出处分（并案后仍保留）")
def add_sanction(dispute_id: int, payload: SanctionIn) -> dict[str, Any]:
    with _write() as conn:
        dispute = conn.execute(
            "SELECT * FROM disputes WHERE id=?", (dispute_id,)
        ).fetchone()
        if dispute is None:
            raise ReviewError(404, "dispute_not_found", f"异议 {dispute_id} 不存在")
        actor = None
        if payload.decided_by:
            actor = _resolve_identity(conn, payload.decided_by)
        cursor = conn.execute(
            "INSERT INTO sanctions(dispute_id,kind,detail,decided_by,decided_at,active)"
            " VALUES (?,?,?,?,?,1)",
            (dispute_id, payload.kind, payload.detail,
             actor["subject"] if actor else payload.decided_by, _now()),
        )
        _log(conn, dispute["reference"], dispute["case_id"], "sanction_added",
             {"dispute_id": dispute_id, "sanction_id": int(cursor.lastrowid)})
        return dict(
            conn.execute("SELECT * FROM sanctions WHERE id=?", (cursor.lastrowid,)).fetchone()
        )


@router.post("/disputes/{dispute_id}/resolve", summary="处理单项异议")
def resolve_dispute(dispute_id: int, payload: ResolveIn) -> dict[str, Any]:
    with _write() as conn:
        dispute = conn.execute(
            "SELECT * FROM disputes WHERE id=?", (dispute_id,)
        ).fetchone()
        if dispute is None:
            raise ReviewError(404, "dispute_not_found", f"异议 {dispute_id} 不存在")
        if payload.actor_name():
            _authorize(
                conn, payload.actor_name(), payload.post, reference=dispute["reference"]
            )
        outcome = payload.outcome if payload.outcome in ("已处理", "已驳回", "已撤回") else "已处理"
        conn.execute("UPDATE disputes SET state=? WHERE id=?", (outcome, dispute_id))
        _log(conn, dispute["reference"], dispute["case_id"], "dispute_resolved",
             {"dispute_id": dispute_id, "outcome": outcome, "note": payload.note})
        return _dispute_public(
            conn, conn.execute("SELECT * FROM disputes WHERE id=?", (dispute_id,)).fetchone()
        )


# ---------------------------------------------------------------------------
# 案件、并案
# ---------------------------------------------------------------------------
@router.post("/cases", status_code=201, summary="开立核对案件")
def create_case(payload: CaseIn) -> dict[str, Any]:
    with _write() as conn:
        if _receipt(conn, payload.reference) is None:
            conn.execute(
                "INSERT INTO review_receipts"
                "(reference,title,status,submitted_by,submitted_post,created_at,closed_at,credential_id)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (payload.reference, payload.title or f"{payload.reference} 完成回执",
                 "争议中", None, None, _now(), None, None),
            )
        cursor = conn.execute(
            "INSERT INTO cases(reference,state,version,created_at,updated_at,credential_id,merged_into)"
            " VALUES (?,?,?,?,?,?,?)",
            (payload.reference, "核对中", 1, _now(), _now(), None, None),
        )
        case_id = int(cursor.lastrowid)
        for dispute_id in payload.dispute_ids or []:
            dispute = conn.execute(
                "SELECT * FROM disputes WHERE id=?", (dispute_id,)
            ).fetchone()
            if dispute is None:
                raise ReviewError(404, "dispute_not_found", f"异议 {dispute_id} 不存在")
            conn.execute(
                "INSERT OR IGNORE INTO case_disputes(case_id,dispute_id) VALUES (?,?)",
                (case_id, dispute_id),
            )
            conn.execute(
                "UPDATE disputes SET case_id=? WHERE id=?", (case_id, dispute_id)
            )
        for evidence_id in payload.evidence_ids or []:
            conn.execute(
                "INSERT OR IGNORE INTO case_evidence(case_id,evidence_id) VALUES (?,?)",
                (case_id, evidence_id),
            )
        _log(conn, payload.reference, case_id, "case_created", {})
        return _case_public(conn, _case(conn, case_id))


@router.get("/cases/{case_id}", summary="查看核对案件")
def get_case(case_id: int, history: bool = False) -> dict[str, Any]:
    with _connect() as conn:
        row = _case(conn, case_id)
        data = _case_public(conn, row)
        data["evidence"] = [
            _evidence_public(item)
            for item in conn.execute(
                "SELECT * FROM evidence WHERE id IN (SELECT evidence_id FROM case_evidence"
                " WHERE case_id=?) ORDER BY id", (case_id,)
            )
        ]
        data["disputes"] = [
            _dispute_public(conn, item)
            for item in conn.execute(
                "SELECT * FROM disputes WHERE id IN (SELECT dispute_id FROM case_disputes"
                " WHERE case_id=?) ORDER BY id", (case_id,)
            )
        ]
        if history:
            data["attempts"] = [
                dict(item)
                for item in conn.execute(
                    "SELECT id,subject,person,post,conclusion,effective,rejected_code,"
                    "rejected_reason,created_at FROM opinions WHERE case_id=? ORDER BY id",
                    (case_id,),
                )
            ]
        return data


@router.post("/cases/{case_id}/consolidate", summary="并案（保留已办处分与全部材料）")
def consolidate_case(case_id: int, payload: ConsolidateIn) -> dict[str, Any]:
    with _write() as conn:
        target = _case(conn, case_id)
        if target["state"] in ("已并入", "已撤销"):
            raise ReviewError(409, "case_closed", f"核对案件 {case_id} 不能作为并案目标")
        actor = payload.actor or payload.reviewer
        if actor:
            _authorize(conn, actor, payload.post, reference=target["reference"])
        merged_cases = []
        for source_id in payload.case_ids or []:
            if int(source_id) == case_id:
                continue
            source = _case(conn, int(source_id))
            if source["reference"] != target["reference"]:
                raise ReviewError(409, "different_receipt", "只能合并同一回执下的异议")
            for dispute_id in _case_dispute_ids(conn, int(source_id)):
                conn.execute(
                    "INSERT OR IGNORE INTO case_disputes(case_id,dispute_id) VALUES (?,?)",
                    (case_id, dispute_id),
                )
                conn.execute(
                    "UPDATE disputes SET case_id=? WHERE id=?", (case_id, dispute_id)
                )
            for evidence_id in _case_evidence_ids(conn, int(source_id)):
                conn.execute(
                    "INSERT OR IGNORE INTO case_evidence(case_id,evidence_id) VALUES (?,?)",
                    (case_id, evidence_id),
                )
            conn.execute(
                "UPDATE cases SET state='已并入', merged_into=?, updated_at=? WHERE id=?",
                (case_id, _now(), source_id),
            )
            # 来源案件的有效意见/凭证失效，但历史与处分都保留。
            conn.execute("UPDATE opinions SET effective=0 WHERE case_id=?", (source_id,))
            conn.execute(
                "UPDATE credentials SET status='已失效', invalidated_at=?, reason=?"
                " WHERE case_id=? AND status='有效'",
                (_now(), f"案件并入 {case_id}", source_id),
            )
            merged_cases.append(int(source_id))
        for dispute_id in payload.dispute_ids or []:
            dispute = conn.execute(
                "SELECT * FROM disputes WHERE id=?", (int(dispute_id),)
            ).fetchone()
            if dispute is None:
                raise ReviewError(404, "dispute_not_found", f"异议 {dispute_id} 不存在")
            if dispute["reference"] != target["reference"]:
                raise ReviewError(409, "different_receipt", "只能合并同一回执下的异议")
            conn.execute(
                "INSERT OR IGNORE INTO case_disputes(case_id,dispute_id) VALUES (?,?)",
                (case_id, dispute_id),
            )
            conn.execute("UPDATE disputes SET case_id=? WHERE id=?", (case_id, dispute_id))
        # 迟到但尚未挂案的材料一并归入并案，旧签收和补交仍分别保存。
        for item in conn.execute(
            "SELECT * FROM evidence WHERE reference=? ORDER BY id", (target["reference"],)
        ).fetchall():
            conn.execute(
                "INSERT OR IGNORE INTO case_evidence(case_id,evidence_id) VALUES (?,?)",
                (case_id, item["id"]),
            )
        conn.execute(
            "UPDATE cases SET version=version+1, updated_at=? WHERE id=?",
            (_now(), case_id),
        )
        _log(conn, target["reference"], case_id, "case_consolidated",
             {"cases": merged_cases, "disputes": payload.dispute_ids or []})
        data = _case_public(conn, _case(conn, case_id))
        data["merged_cases"] = merged_cases
        data["evidence"] = [
            _evidence_public(item)
            for item in conn.execute(
                "SELECT * FROM evidence WHERE id IN (SELECT evidence_id FROM case_evidence"
                " WHERE case_id=?) ORDER BY id", (case_id,)
            )
        ]
        data["disputes"] = [
            _dispute_public(conn, item)
            for item in conn.execute(
                "SELECT * FROM disputes WHERE id IN (SELECT dispute_id FROM case_disputes"
                " WHERE case_id=?) ORDER BY id", (case_id,)
            )
        ]
        # 显式确认处分没有任何一条被并案抹掉。
        data["sanctions"] = [
            dict(row)
            for row in conn.execute(
                "SELECT s.* FROM sanctions s JOIN case_disputes cd ON cd.dispute_id=s.dispute_id"
                " WHERE cd.case_id=? ORDER BY s.id", (case_id,)
            )
        ]
        return data


# ---------------------------------------------------------------------------
# 核对开始 / 核对意见 / 凭证
# ---------------------------------------------------------------------------
@router.post("/cases/{case_id}/confirmations", status_code=201,
             summary="独立核对员开始确认（带材料快照）")
def start_confirmation(case_id: int, payload: ConfirmationIn) -> dict[str, Any]:
    with _write() as conn:
        case = _case(conn, case_id)
        row, post = _authorize(
            conn, payload.actor(), payload.post_label(), reference=case["reference"]
        )
        evidence_ids = _case_evidence_ids(conn, case_id)
        digest = _digest(conn, evidence_ids)
        token = uuid4().hex
        conn.execute(
            "INSERT INTO confirmations(token,case_id,subject,person,post,case_version,"
            "evidence_digest,status,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (token, case_id, row["subject"], row["person"], post,
             case["version"], digest, "已开始", _now()),
        )
        _log(conn, case["reference"], case_id, "confirmation_started",
             {"token": token, "version": case["version"]})
        return {
            "token": token,
            "case_id": case_id,
            "subject": row["subject"],
            "post": post,
            "case_version": case["version"],
            "evidence_ids": evidence_ids,
            "evidence_digest": digest,
        }


def _normalize_verdict(value: str) -> str:
    key = (value or "").strip().lower()
    mapping = {
        "通过": "通过", "同意": "通过", "approve": "通过", "approved": "通过",
        "confirm": "通过", "confirmed": "通过", "pass": "通过", "ok": "通过",
        "驳回": "驳回", "不通过": "驳回", "reject": "驳回", "rejected": "驳回",
        "deny": "驳回",
        "需补充": "需补充", "待补充": "需补充", "supplement": "需补充",
        "need_more": "需补充", "more": "需补充",
    }
    return mapping.get(key, (value or "").strip())


def _auto_merge_open_disputes(conn, case: sqlite3.Row) -> list[int]:
    """确认时把同一回执下所有未结异议并入本案，保持处分与材料不丢。"""
    merged = []
    for dispute in conn.execute(
        "SELECT * FROM disputes WHERE reference=? AND state IN ('待处理','处理中')"
        " ORDER BY id",
        (case["reference"],),
    ).fetchall():
        if int(dispute["id"]) in _case_dispute_ids(conn, int(case["id"])):
            continue
        conn.execute(
            "INSERT OR IGNORE INTO case_disputes(case_id,dispute_id) VALUES (?,?)",
            (case["id"], dispute["id"]),
        )
        conn.execute(
            "UPDATE disputes SET case_id=? WHERE id=?", (case["id"], dispute["id"])
        )
        # 异议原挂案件的证据一并归入，核对依据才完整。
        if dispute["case_id"]:
            for evidence_id in _case_evidence_ids(conn, int(dispute["case_id"])):
                conn.execute(
                    "INSERT OR IGNORE INTO case_evidence(case_id,evidence_id) VALUES (?,?)",
                    (case["id"], evidence_id),
                )
        merged.append(int(dispute["id"]))
    # 同一回执下尚未挂案的材料（例如刚到达的补交）也一并归入。
    for item in conn.execute(
        "SELECT id FROM evidence WHERE reference=?", (case["reference"],)
    ).fetchall():
        conn.execute(
            "INSERT OR IGNORE INTO case_evidence(case_id,evidence_id) VALUES (?,?)",
            (case["id"], item["id"]),
        )
    if merged:
        conn.execute(
            "UPDATE cases SET version=version+1, updated_at=? WHERE id=?",
            (_now(), case["id"]),
        )
    return merged


def _allocate_case(conn, payload: OpinionIn) -> sqlite3.Row:
    if payload.case_id is not None:
        return _case(conn, int(payload.case_id))
    reference = (payload.reference or "").strip()
    if not reference:
        raise ReviewError(422, "case_or_reference_required", "必须提供 case_id 或 reference")
    reference = resolve_reference(reference) or reference
    try:
        return _case_by_reference(conn, reference)
    except ReviewError:
        # 回执已在核对范围但尚无案件：核对入口直接开立案件，材料按回执归入。
        if _receipt(conn, reference) is None:
            raise
        cursor = conn.execute(
            "INSERT INTO cases(reference,state,version,created_at,updated_at,credential_id,merged_into)"
            " VALUES (?,?,?,?,?,?,?)",
            (reference, "核对中", 1, _now(), _now(), None, None),
        )
        case_id = int(cursor.lastrowid)
        for item in conn.execute(
            "SELECT id FROM evidence WHERE reference=? ORDER BY id", (reference,)
        ).fetchall():
            conn.execute(
                "INSERT OR IGNORE INTO case_evidence(case_id,evidence_id) VALUES (?,?)",
                (case_id, item["id"]),
            )
        for item in conn.execute(
            "SELECT id FROM disputes WHERE reference=? AND state IN ('待处理','处理中')"
            " ORDER BY id", (reference,)
        ).fetchall():
            conn.execute(
                "INSERT OR IGNORE INTO case_disputes(case_id,dispute_id) VALUES (?,?)",
                (case_id, item["id"]),
            )
            conn.execute("UPDATE disputes SET case_id=? WHERE id=?", (case_id, item["id"]))
        _log(conn, reference, case_id, "case_opened_by_entry", {})
        return _case(conn, case_id)


@router.post("/entries", status_code=201, summary="核对入口：提交独立核对意见")
@router.post("/cases/{case_id}/opinions", status_code=201, include_in_schema=False)
def submit_opinion(payload: OpinionIn, case_id: int | None = None) -> dict[str, Any]:
    return _submit_opinion(payload, case_id)


def _submit_opinion(payload: OpinionIn, path_case_id: int | None = None) -> dict[str, Any]:
    with _write() as conn:
        if path_case_id is not None:
            payload.case_id = path_case_id
        case = _allocate_case(conn, payload)
        reference = case["reference"]
        try:
            row, post = _authorize(
                conn, payload.actor(), payload.post_label(), reference=reference
            )
        except ReviewError as error:
            # 越权尝试留痕，但不写入任何生效意见；能解析出身份时记录主体。
            subject = (payload.actor() or "").strip() or "未知"
            try:
                subject = _resolve_identity(conn, payload.actor())["subject"]
            except ReviewError:
                pass
            evidence_ids = _case_evidence_ids(conn, int(case["id"]))
            conn.execute(
                "INSERT INTO opinions(case_id,subject,person,post,conclusion,content,"
                "effective,rejected_code,rejected_reason,evidence_ids,evidence_digest,"
                "case_version,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (case["id"], subject, "", (payload.post_label() or ""),
                 _normalize_verdict(payload.verdict()), payload.note(), 0,
                 error.detail.get("code"), error.detail.get("message"),
                 _json(evidence_ids), _digest(conn, evidence_ids), case["version"], _now()),
            )
            _log(conn, reference, case["id"], "opinion_rejected",
                 {"subject": subject, "code": error.detail.get("code")})
            conn.commit()
            raise
        if payload.expected_version is not None and int(payload.expected_version) != case["version"]:
            raise ReviewError(
                409, "case_changed",
                "核对期间案件已变化（可能收到迟到补交或并案），请重新查询后确认",
                expected_version=int(payload.expected_version),
                current_version=case["version"],
                evidence_ids=_case_evidence_ids(conn, int(case["id"])),
                dispute_ids=_case_dispute_ids(conn, int(case["id"])),
            )
        if payload.confirmation:
            confirmation = conn.execute(
                "SELECT * FROM confirmations WHERE token=?", (payload.confirmation,)
            ).fetchone()
            if confirmation is None or int(confirmation["case_id"]) != int(case["id"]):
                raise ReviewError(409, "confirmation_invalid", "确认凭据无效或不属于本案")
            if confirmation["status"] != "已开始":
                raise ReviewError(409, "confirmation_used", "确认凭据已使用或已失效")
            current_ids = _case_evidence_ids(conn, int(case["id"]))
            current_digest = _digest(conn, current_ids)
            if (int(confirmation["case_version"]) != case["version"]
                    or confirmation["evidence_digest"] != current_digest):
                conn.execute(
                    "UPDATE confirmations SET status='已失效' WHERE token=?",
                    (payload.confirmation,),
                )
                raise ReviewError(
                    409, "late_evidence",
                    "确认开始后收到迟到补交，材料快照已变化，请重新核对后再确认",
                    confirmation_version=int(confirmation["case_version"]),
                    current_version=case["version"],
                    evidence_ids=current_ids,
                )
        # 同一回执下的未结异议自动并案；已作出的处分原样保留。
        merged = _auto_merge_open_disputes(conn, case) if payload.consolidate else []
        case = _case(conn, int(case["id"]))
        selected = payload.evidence_ids
        if selected is not None:
            for evidence_id in selected:
                if evidence_id not in _case_evidence_ids(conn, int(case["id"])):
                    raise ReviewError(
                        409, "evidence_not_in_case",
                        f"材料 {evidence_id} 不在本案，不能作为核对依据",
                    )
            evidence_ids = sorted(set(int(item) for item in selected))
        else:
            evidence_ids = _case_evidence_ids(conn, int(case["id"]))
        if not evidence_ids:
            raise ReviewError(409, "no_evidence", "没有可核对的材料，不能形成核对意见")
        digest = _digest(conn, evidence_ids)
        verdict = _normalize_verdict(payload.verdict())
        if verdict not in ("通过", "驳回", "需补充"):
            raise ReviewError(
                422, "invalid_conclusion",
                "处理结论必须是 通过 / 驳回 / 需补充 之一",
            )
        # 之前生效的意见让位，保证同一案件只暴露一份独立生效意见。
        conn.execute("UPDATE opinions SET effective=0 WHERE case_id=?", (case["id"],))
        cursor = conn.execute(
            "INSERT INTO opinions(case_id,subject,person,post,conclusion,content,effective,"
            "rejected_code,rejected_reason,evidence_ids,evidence_digest,case_version,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (case["id"], row["subject"], row["person"], post, verdict, payload.note(), 1,
             None, None, _json(evidence_ids), digest, case["version"], _now()),
        )
        opinion_id = int(cursor.lastrowid)
        credential = None
        dispute_ids = _case_dispute_ids(conn, int(case["id"]))
        if verdict == "需补充":
            conn.execute(
                "UPDATE cases SET state='需补充', version=version+1, updated_at=?"
                " WHERE id=?", (_now(), case["id"]),
            )
            for dispute_id in dispute_ids:
                conn.execute(
                    "UPDATE disputes SET state='处理中' WHERE id=? AND state IN ('待处理','处理中')",
                    (dispute_id,),
                )
        else:
            outcome = "已处理" if verdict == "通过" else "已驳回"
            for dispute_id in dispute_ids:
                conn.execute(
                    "UPDATE disputes SET state=? WHERE id=? AND state IN ('待处理','处理中')",
                    (outcome, dispute_id),
                )
            conn.execute(
                "UPDATE evidence SET reviewed=1 WHERE id IN (%s)"
                % ",".join("?" for _ in evidence_ids), evidence_ids)
            if verdict == "通过":
                token = uuid4().hex
                conn.execute(
                    "INSERT INTO credentials(token,case_id,reference,opinion_id,subject,person,"
                    "post,evidence_ids,evidence_digest,status,issued_at,invalidated_at,reason)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (token, case["id"], reference, opinion_id, row["subject"],
                     row["person"], post, _json(evidence_ids), digest, "有效", _now(),
                     None, None),
                )
                conn.execute(
                    "UPDATE cases SET state='已结案', credential_id=?, version=version+1,"
                    " updated_at=? WHERE id=?",
                    (token, _now(), case["id"]),
                )
                conn.execute(
                    "UPDATE review_receipts SET status='已结案', credential_id=?, closed_at=?"
                    " WHERE reference=?",
                    (token, _now(), reference),
                )
                credential = conn.execute(
                    "SELECT * FROM credentials WHERE token=?", (token,)
                ).fetchone()
            else:
                conn.execute(
                    "UPDATE cases SET state='已驳回', version=version+1, updated_at=?"
                    " WHERE id=?", (_now(), case["id"]),
                )
                conn.execute(
                    "UPDATE review_receipts SET status='已驳回' WHERE reference=?",
                    (reference,),
                )
        if payload.confirmation:
            conn.execute(
                "UPDATE confirmations SET status='已提交' WHERE token=?",
                (payload.confirmation,),
            )
        _log(conn, reference, case["id"], "opinion_submitted",
             {"opinion_id": opinion_id, "subject": row["subject"], "verdict": verdict,
              "auto_merged_disputes": merged, "evidence_ids": evidence_ids})
        data = _case_public(conn, _case(conn, int(case["id"])))
        data["opinion"] = _opinion_public(
            conn.execute("SELECT * FROM opinions WHERE id=?", (opinion_id,)).fetchone()
        )
        data["auto_merged_disputes"] = merged
        data["credential"] = _credential_public(conn, credential) if credential else None
        data["receipt_status"] = _receipt(conn, reference)["status"]
        return data


@router.get("/cases/{case_id}/opinions", summary="查看案件生效意见")
def list_opinions(case_id: int) -> dict[str, Any]:
    with _connect() as conn:
        _case(conn, case_id)
        items = [
            _opinion_public(row)
            for row in conn.execute(
                "SELECT * FROM opinions WHERE case_id=? AND effective=1 ORDER BY id",
                (case_id,),
            )
        ]
        return {"case_id": case_id, "items": items}


@router.get("/credentials/{token}", summary="独立核对凭证核验 / 回查")
def get_credential(token: str) -> dict[str, Any]:
    with _connect() as conn:
        row = _credential(conn, token)
        data = _credential_public(conn, row, with_evidence=True)
        case = _case(conn, int(row["case_id"]))
        data["case"] = _case_public(conn, case)
        data["reference_status"] = _receipt(conn, row["reference"])["status"]
        return data


@router.get("/credentials/{token}/verify", summary="核对凭证是否仍可作结案依据")
def verify_credential(token: str) -> dict[str, Any]:
    with _connect() as conn:
        row = _credential(conn, token)
        valid = row["status"] == "有效"
        return {
            "token": token,
            "valid": valid,
            "status": row["status"],
            "reference": row["reference"],
            "case_id": row["case_id"],
            "evidence_digest": row["evidence_digest"],
            "reason": row["reason"],
        }


@router.post("/receipts/{reference}/close", summary="凭独立核对凭证结案")
def close_receipt(reference: str, payload: CloseIn) -> dict[str, Any]:
    reference = resolve_reference(reference) or reference
    with _write() as conn:
        receipt = _receipt(conn, reference)
        if receipt is None:
            raise ReviewError(404, "receipt_not_found", f"回执 {reference} 不在核对范围")
        token = payload.value()
        if not token:
            raise ReviewError(
                409, "credential_required",
                "完成回执的结案必须以独立核对凭证为办理依据",
            )
        row = conn.execute("SELECT * FROM credentials WHERE token=?", (token,)).fetchone()
        if row is None:
            raise ReviewError(404, "credential_not_found", "独立核对凭证不存在")
        if row["reference"] != reference:
            raise ReviewError(409, "credential_mismatch", "核对凭证不属于该回执")
        if row["status"] != "有效":
            raise ReviewError(
                409, "credential_invalid",
                f"核对凭证已失效：{row['reason'] or row['status']}",
            )
        # 凭证必须覆盖当前全部材料且案件未被后续变化推进过，否则不能代表最新核对结论。
        case = _case(conn, int(row["case_id"]))
        current_evidence = _case_evidence_ids(conn, int(row["case_id"]))
        if row["evidence_digest"] != _digest(conn, current_evidence):
            raise ReviewError(
                409, "credential_stale",
                "核对凭证签发后材料已变化，需重新核对",
                evidence_ids=current_evidence,
            )
        if case["credential_id"] not in (None, token):
            raise ReviewError(409, "credential_superseded", "案件已有更新的核对凭证")
        conn.execute(
            "UPDATE review_receipts SET status='已结案', credential_id=?, closed_at=?"
            " WHERE reference=?",
            (token, _now(), reference),
        )
        _log(conn, reference, row["case_id"], "receipt_closed", {"token": token})
    return application_view(reference)


# ---------------------------------------------------------------------------
# 供回执 / 投递模块调用的结案判定
# ---------------------------------------------------------------------------
def closure_state(reference: str, credential: str | None = None) -> dict[str, Any]:
    """返回回执能否结案。没有核对记录时视为不适用（known=False）。"""
    if not reference:
        return {"known": False, "closed": True, "credential_required": False}
    try:
        with _connect() as conn:
            receipt = _receipt(conn, reference)
            if receipt is None:
                return {"known": False, "closed": True, "credential_required": False}
            credential_row = None
            if credential:
                credential_row = conn.execute(
                    "SELECT * FROM credentials WHERE token=?", (credential,)
                ).fetchone()
            valid_credential = bool(
                credential_row
                and credential_row["reference"] == reference
                and credential_row["status"] == "有效"
            )
            closed = receipt["status"] == "已结案" and (
                not receipt["credential_id"]
                or bool(
                    conn.execute(
                        "SELECT 1 FROM credentials WHERE token=? AND status='有效'",
                        (receipt["credential_id"],),
                    ).fetchone()
                )
            )
            return {
                "known": True,
                "reference": reference,
                "status": receipt["status"],
                "closed": closed,
                "credential_required": True,
                "credential_valid": valid_credential,
                "credential": dict(credential_row) if credential_row else None,
                "disputes": [
                    _dispute_public(conn, row)
                    for row in conn.execute(
                        "SELECT * FROM disputes WHERE reference=? AND state IN ('待处理','处理中')"
                        " ORDER BY id", (reference,)
                    )
                ],
            }
    except sqlite3.Error:
        return {"known": False, "closed": True, "credential_required": False}


def validate_credential(reference: str, credential: str | None) -> tuple[bool, str]:
    state = closure_state(reference, credential)
    if not state.get("known"):
        return True, ""
    if state.get("closed"):
        return True, ""
    if state.get("credential_valid"):
        return True, ""
    return False, state.get("status", "争议中")


def apply_credential_gate(reference: str, credential: str | None) -> None:
    """供资源路由调用：回执有核对记录却未结清时，拒绝无凭证推进。"""
    valid, reason = validate_credential(reference, credential)
    if valid:
        return
    raise ReviewError(
        409,
        "review_pending",
        "完成回执存在未结清的争议，后续签收不能自行推进结案，请先取得独立核对凭证",
        reference=reference,
        review_status=reason,
        open_disputes=closure_state(reference).get("disputes", []),
    )
