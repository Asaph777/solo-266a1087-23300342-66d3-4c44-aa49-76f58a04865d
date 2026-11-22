"""The ledger: initialization, batch upload, sealing and snapshot reads.

Rules implemented here
----------------------
* The current pending month is the only month that can be sealed.  All
  bookings land in it: rows whose collection month equals it count as
  current-month weight, older collection months count as old-month
  adjustment.  That is how late tickets and corrections to sealed months
  roll into the following report.
* A ticket number has one immutable collection month.  Its revision only
  moves forward.
* Re-sending an older revision, or the current revision with identical
  content, is a no-op.  Re-sending the current revision with changed
  content rejects the whole batch.  A higher revision is a correction:
  the previously booked version is reversed on its old street and the new
  version is booked on its new street, atomically, into the current
  pending month.
* A combined weighbridge ticket (合称单) can be split (拆单) into several
  split tickets.  The split is previewed first: the caller names the
  combined ticket, its expected current revision, and a CSV of split
  tickets.  Confirmation re-checks that revision and every already-booked
  split ticket's revision/content; any drift rejects the whole split.
  The split reverses the combined ticket's booking in the pending month and
  books only the split tickets that were not already booked by an ordinary
  upload.  The combined ticket then becomes inactive: ordinary uploads
  carrying it are rejected, while split tickets stay ordinary, editable
  tickets.
* Sealing freezes a snapshot.  Downloads and repeated seals always return
  that stored snapshot; post-seal corrections never touch it.
* Every mutation is one ``BEGIN IMMEDIATE`` transaction, so uploads and
  seals are serialised by commit order and a failed batch leaves both the
  tickets and the bottom tables exactly as they were.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3

from .csvio import clean_ticket_no, parse_upload
from .errors import (
    AlreadyInitializedError,
    BatchRejected,
    ConflictError,
    NotInitializedError,
    NotFoundError,
    ValidationError,
)
from .storage import read_tx, write_tx
from .utils import InputError, next_month, now_iso, parse_month

# ---------------------------------------------------------------- helpers


def _state_row(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM state WHERE id = 1").fetchone()


def _require_state(conn: sqlite3.Connection) -> sqlite3.Row:
    row = _state_row(conn)
    if row is None:
        raise NotInitializedError("尚未选定首个待封月，请先完成初始化")
    return row


def _sealed_months(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT month, seq, sealed_at, total_grams FROM snapshots ORDER BY seq"
    ).fetchall()


def _table_rows(conn: sqlite3.Connection, month: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT street,
               COALESCE(SUM(CASE WHEN collection_month = :m THEN grams END), 0)
                   AS current_grams,
               COALESCE(SUM(CASE WHEN collection_month <> :m THEN grams END), 0)
                   AS adjustment_grams
          FROM bookings
         WHERE target_month = :m
         GROUP BY street
         ORDER BY street
        """,
        {"m": month},
    ).fetchall()
    # Every street with any booking in the target month is listed, even if
    # its net is zero: a row silently disappearing would look like a lost
    # ticket to the clerk.  Zero-net streets therefore stay visible.
    return [
        {
            "street": row["street"],
            "current_grams": int(row["current_grams"] or 0),
            "adjustment_grams": int(row["adjustment_grams"] or 0),
            "total_grams": int(row["current_grams"] or 0)
            + int(row["adjustment_grams"] or 0),
        }
        for row in rows
    ]


def _payload(month: str, sealed_at: str | None, rows: list[dict]) -> dict:
    totals = {
        "current_grams": sum(row["current_grams"] for row in rows),
        "adjustment_grams": sum(row["adjustment_grams"] for row in rows),
        "total_grams": sum(row["total_grams"] for row in rows),
    }
    return {
        "schema_version": 1,
        "month": month,
        "sealed_at": sealed_at,
        "rows": rows,
        "street_count": len(rows),
        "totals": totals,
    }


def _load_json(text: str) -> dict:
    return json.loads(text)


def _safe_filename(name: str) -> str:
    base = os.path.basename(name or "").strip() or "upload.csv"
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)
    return base[:200]


def _batch_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "target_month": row["pending_month"],
        "uploaded_at": row["uploaded_at"],
        "row_count": row["row_count"],
        "new_count": row["new_count"],
        "corrected_count": row["corrected_count"],
        "noop_count": row["noop_count"],
        "digest": row["digest"],
    }


# ------------------------------------------------------------ state / init


def state_view(db_path: str) -> dict:
    with read_tx(db_path) as conn:
        state = _state_row(conn)
        if state is None:
            return {
                "initialized": False,
                "first_pending_month": None,
                "current_pending_month": None,
                "sealed_months": [],
                "batches": [],
            }
        sealed = [
            {
                "month": row["month"],
                "seq": row["seq"],
                "sealed_at": row["sealed_at"],
                "total_grams": row["total_grams"],
            }
            for row in _sealed_months(conn)
        ]
        batches = [
            _batch_dict(row)
            for row in conn.execute(
                "SELECT * FROM batches ORDER BY id DESC LIMIT 20"
            ).fetchall()
        ]
        return {
            "initialized": True,
            "first_pending_month": state["first_pending_month"],
            "current_pending_month": state["current_pending_month"],
            "created_at": state["created_at"],
            "updated_at": state["updated_at"],
            "sealed_months": sealed,
            "batches": batches,
        }


def initialize(db_path: str, month: object) -> dict:
    try:
        first = parse_month(month)
    except InputError as exc:
        raise ValidationError(str(exc)) from None
    stamp = now_iso()
    with write_tx(db_path) as conn:
        if _state_row(conn) is not None:
            raise AlreadyInitializedError("已经选定过首个待封月，不能重复初始化")
        conn.execute(
            """
            INSERT INTO state (id, first_pending_month, current_pending_month,
                               created_at, updated_at)
            VALUES (1, ?, ?, ?, ?)
            """,
            (first, first, stamp, stamp),
        )
    return state_view(db_path)


# ------------------------------------------------------------------ upload


def upload_batch(
    db_path: str,
    filename: str,
    data: bytes,
    target_month: object | None = None,
) -> dict:
    # Cheap precondition check so "not initialised" wins over CSV errors.
    with read_tx(db_path) as conn:
        _require_state(conn)

    try:
        rows = parse_upload(data, filename)
        requested_target = parse_month(target_month) if target_month else None
    except InputError as exc:
        raise ValidationError(str(exc)) from None

    digest = hashlib.sha256(data).hexdigest()
    stamp = now_iso()

    with write_tx(db_path) as conn:
        state = _require_state(conn)
        pending = state["current_pending_month"]

        if requested_target is not None:
            if requested_target > pending:
                raise ConflictError(
                    f"批次月份 {requested_target} 尚未开启；当前待封月为 {pending}"
                )
            sealed = {
                row["month"] for row in _sealed_months(conn)
            }
            if requested_target != pending and requested_target not in sealed:
                raise ConflictError(
                    f"批次月份 {requested_target} 既不是当前待封月，也不是已封月"
                )

        seen: dict[str, int] = {}
        duplicates: list[dict] = []
        for row in rows:
            if row["ticket_no"] in seen:
                duplicates.append(
                    {
                        "line": row["line"],
                        "ticket_no": row["ticket_no"],
                        "message": (
                            f"单号 {row['ticket_no']} 在同一批次中重复"
                            f"（首次出现在第 {seen[row['ticket_no']]} 行）"
                        ),
                    }
                )
            else:
                seen[row["ticket_no"]] = row["line"]
        if duplicates:
            raise BatchRejected("批次内单号重复，整批退回", duplicates)

        # A combined ticket that has been split is deactivated for ordinary
        # uploads: any batch carrying it is rejected whole, even if that row
        # would otherwise be a no-op.  Its split tickets stay ordinary.
        deactivated: dict[str, str] = {}
        for start in range(0, len(seen), 500):
            chunk = list(seen)[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for split in conn.execute(
                f"SELECT combined_ticket_no FROM splits "
                f"WHERE combined_ticket_no IN ({placeholders})",
                chunk,
            ):
                deactivated[split["combined_ticket_no"]] = split["combined_ticket_no"]
        if deactivated:
            blocked = [
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": (
                        f"单号 {row['ticket_no']} 是已拆单的合称单，已停用，"
                        "不能再走普通上传；其分票请单独上传勘误"
                    ),
                }
                for row in rows
                if row["ticket_no"] in deactivated
            ]
            raise BatchRejected("批次含已停用的合称单，整批退回", blocked)

        existing = {}
        ticket_numbers = list(seen)
        # SQLite's default variable limit is high enough for 50k rows on
        # modern builds, but chunk to stay safely under older limits.
        for start in range(0, len(ticket_numbers), 500):
            chunk = ticket_numbers[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for record in conn.execute(
                f"SELECT * FROM tickets WHERE ticket_no IN ({placeholders})",
                chunk,
            ):
                existing[record["ticket_no"]] = record

        errors: list[dict] = []
        new_count = 0
        corrected_count = 0
        noop_count = 0

        # The batch row exists from the start so every booking can point at
        # it directly; counts are filled in before commit.
        batch_cursor = conn.execute(
            """
            INSERT INTO batches (filename, pending_month, uploaded_at,
                                 row_count, new_count, corrected_count,
                                 noop_count, digest)
            VALUES (?, ?, ?, ?, 0, 0, 0, ?)
            """,
            (_safe_filename(filename), pending, stamp, len(rows), digest),
        )
        batch_id = int(batch_cursor.lastrowid)

        for row in rows:
            collection_month = row["collection_month"]
            if collection_month > pending:
                errors.append(
                    {
                        "line": row["line"],
                        "ticket_no": row["ticket_no"],
                        "message": (
                            f"清运月 {collection_month} 晚于当前待封月 {pending}，"
                            "不能提前入账"
                        ),
                    }
                )
                continue

            record = existing.get(row["ticket_no"])
            if record is None:
                conn.execute(
                    """
                    INSERT INTO tickets (ticket_no, collection_month,
                                         current_revision, street,
                                         weight_grams, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["ticket_no"],
                        collection_month,
                        row["revision"],
                        row["street"],
                        row["grams"],
                        stamp,
                        stamp,
                    ),
                )
                _insert_booking(
                    conn,
                    batch_id=batch_id,
                    row=row,
                    target_month=pending,
                    street=row["street"],
                    grams=row["grams"],
                    kind="book",
                    stamp=stamp,
                )
                new_count += 1
                continue

            if record["collection_month"] != collection_month:
                errors.append(
                    {
                        "line": row["line"],
                        "ticket_no": row["ticket_no"],
                        "message": (
                            f"单号 {row['ticket_no']} 的清运月固定为 "
                            f"{record['collection_month']}，不能改为 {collection_month}"
                        ),
                    }
                )
                continue

            current_revision = int(record["current_revision"])
            if row["revision"] < current_revision:
                # An older version is superseded; keep the current values.
                noop_count += 1
                continue
            if row["revision"] == current_revision:
                if (
                    row["street"] == record["street"]
                    and row["grams"] == int(record["weight_grams"])
                ):
                    noop_count += 1
                else:
                    errors.append(
                        {
                            "line": row["line"],
                            "ticket_no": row["ticket_no"],
                            "message": (
                                f"单号 {row['ticket_no']} 提交的修订号 "
                                f"{current_revision} 已是当前版本，但街道或净重与已入账"
                                "内容不一致，整批退回"
                            ),
                        }
                    )
                continue

            # A genuinely newer revision.
            if (
                row["street"] == record["street"]
                and row["grams"] == int(record["weight_grams"])
            ):
                conn.execute(
                    "UPDATE tickets SET current_revision = ?, updated_at = ? "
                    "WHERE ticket_no = ?",
                    (row["revision"], stamp, row["ticket_no"]),
                )
                noop_count += 1
                continue

            _insert_booking(
                conn,
                batch_id=batch_id,
                row=row,
                target_month=pending,
                street=record["street"],
                grams=-int(record["weight_grams"]),
                kind="reverse",
                stamp=stamp,
                revision=current_revision,
            )
            _insert_booking(
                conn,
                batch_id=batch_id,
                row=row,
                target_month=pending,
                street=row["street"],
                grams=row["grams"],
                kind="book",
                stamp=stamp,
            )
            conn.execute(
                """
                UPDATE tickets
                   SET current_revision = ?, street = ?, weight_grams = ?,
                       updated_at = ?
                 WHERE ticket_no = ?
                """,
                (
                    row["revision"],
                    row["street"],
                    row["grams"],
                    stamp,
                    row["ticket_no"],
                ),
            )
            corrected_count += 1

        if errors:
            # Nothing has been committed: the transaction is rolled back by
            # write_tx, preserving every ticket and every bottom table.
            raise BatchRejected("批次校验未通过，整批退回，未写入任何数据", errors)

        conn.execute(
            """
            UPDATE batches
               SET new_count = ?, corrected_count = ?, noop_count = ?
             WHERE id = ?
            """,
            (new_count, corrected_count, noop_count, batch_id),
        )

        batch = _batch_dict(
            conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
        )
        payload = _payload(pending, None, _table_rows(conn, pending))

    return {
        "batch": batch,
        "pending_month": pending,
        "target_month": batch["target_month"],
        "summary": {
            "rows": len(rows),
            "new": new_count,
            "corrected": corrected_count,
            "noop": noop_count,
        },
        "table": payload,
    }


def _insert_booking(
    conn: sqlite3.Connection,
    *,
    batch_id: int | None,
    row: dict,
    target_month: str,
    street: str,
    grams: int,
    kind: str,
    stamp: str,
    revision: int | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO bookings (batch_id, ticket_no, revision, target_month,
                              collection_month, street, grams, kind, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            batch_id,
            row["ticket_no"],
            row["revision"] if revision is None else revision,
            target_month,
            row["collection_month"],
            street,
            grams,
            kind,
            stamp,
        ),
    )


# ------------------------------------------------------------------- split


def _ticket_dict(row: sqlite3.Row) -> dict:
    return {
        "ticket_no": row["ticket_no"],
        "collection_month": row["collection_month"],
        "current_revision": int(row["current_revision"]),
        "street": row["street"],
        "weight_grams": int(row["weight_grams"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _split_combined(conn: sqlite3.Connection, ticket_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM tickets WHERE ticket_no = ?", (ticket_no,)
    ).fetchone()
    if row is None:
        raise NotFoundError(f"合称单 {ticket_no} 未入账，无法拆单")
    return row


def _existing_split(
    conn: sqlite3.Connection, ticket_no: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM splits WHERE combined_ticket_no = ?", (ticket_no,)
    ).fetchone()


def _split_ticket_row(
    conn: sqlite3.Connection, ticket_no: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM split_tickets WHERE ticket_no = ?", (ticket_no,)
    ).fetchone()


def _split_structure_errors(
    combined: sqlite3.Row, rows: list[dict]
) -> list[dict]:
    """Checks that depend only on the submitted split rows."""

    errors: list[dict] = []
    if len(rows) < 2:
        errors.append(
            {
                "line": 0,
                "ticket_no": combined["ticket_no"],
                "message": "拆单至少需要两张不同单号的分票",
            }
        )
        return errors

    seen: dict[str, int] = {}
    for row in rows:
        if row["ticket_no"] in seen:
            errors.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": (
                        f"分票单号 {row['ticket_no']} 重复"
                        f"（首次出现在第 {seen[row['ticket_no']]} 行）"
                    ),
                }
            )
        else:
            seen[row["ticket_no"]] = row["line"]
        if row["ticket_no"] == combined["ticket_no"]:
            errors.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": "分票单号不能与合称单号相同",
                }
            )
        if row["collection_month"] != combined["collection_month"]:
            errors.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": (
                        f"分票清运月 {row['collection_month']} 与合称单 "
                        f"{combined['collection_month']} 不同"
                    ),
                }
            )

    total = sum(row["grams"] for row in rows)
    if total != int(combined["weight_grams"]):
        errors.append(
            {
                "line": 0,
                "ticket_no": combined["ticket_no"],
                "message": (
                    f"分票净重合计 {total} 克不等于合称单净重 "
                    f"{int(combined['weight_grams'])} 克"
                ),
            }
        )
    return errors


def _split_revision_conflict(
    combined: sqlite3.Row, expected_revision: int | None
) -> list[dict]:
    if expected_revision is None or expected_revision == int(
        combined["current_revision"]
    ):
        return []
    return [
        {
            "line": 0,
            "ticket_no": combined["ticket_no"],
            "message": (
                f"合称单 {combined['ticket_no']} 已换版：核对时为修订号 "
                f"{expected_revision}，当前为 {int(combined['current_revision'])}，"
                "整次退回"
            ),
        }
    ]


def _split_conflicts(
    conn: sqlite3.Connection,
    combined: sqlite3.Row,
    rows: list[dict],
    expected_revision: int | None,
) -> list[dict]:
    """State-dependent checks shared by preview and confirmation.

    These do not raise: the preview shows them, and confirmation turns any
    of them into a full rejection.
    """

    conflicts = _split_revision_conflict(combined, expected_revision)

    for row in rows:
        combined_elsewhere = _existing_split(conn, row["ticket_no"])
        if combined_elsewhere is not None:
            conflicts.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": f"单号 {row['ticket_no']} 已作为合称单参与拆单",
                }
            )
            continue
        member_elsewhere = _split_ticket_row(conn, row["ticket_no"])
        if member_elsewhere is not None:
            conflicts.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": f"单号 {row['ticket_no']} 已参与另一次拆单",
                }
            )
            continue

        booked = conn.execute(
            "SELECT * FROM tickets WHERE ticket_no = ?", (row["ticket_no"],)
        ).fetchone()
        if booked is None:
            continue
        if booked["collection_month"] != row["collection_month"]:
            conflicts.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": (
                        f"单号 {row['ticket_no']} 已入账清运月为 "
                        f"{booked['collection_month']}，与所交 "
                        f"{row['collection_month']} 不符"
                    ),
                }
            )
            continue
        if (
            int(booked["current_revision"]) != row["revision"]
            or booked["street"] != row["street"]
            or int(booked["weight_grams"]) != row["grams"]
        ):
            conflicts.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": (
                        f"单号 {row['ticket_no']} 已入账内容与所交不符："
                        f"已入账修订号 {int(booked['current_revision'])}、"
                        f"{booked['street']}、{int(booked['weight_grams'])} 克；"
                        f"所交修订号 {row['revision']}、{row['street']}、"
                        f"{row['grams']} 克"
                    ),
                }
            )
    return conflicts


def _split_rows_view(
    conn: sqlite3.Connection, split_id: int
) -> list[dict]:
    return [
        {
            "ticket_no": row["ticket_no"],
            "revision": int(row["revision"]),
            "street": row["street"],
            "weight_grams": int(row["weight_grams"]),
            "already_booked": bool(row["already_booked"]),
        }
        for row in conn.execute(
            "SELECT * FROM split_tickets WHERE split_id = ? "
            "ORDER BY weight_grams DESC, ticket_no",
            (split_id,),
        ).fetchall()
    ]


def _split_view(conn: sqlite3.Connection, split: sqlite3.Row) -> dict:
    return {
        "combined_ticket_no": split["combined_ticket_no"],
        "combined_revision": int(split["combined_revision"]),
        "collection_month": split["collection_month"],
        "total_grams": int(split["total_grams"]),
        "split_month": split["pending_month"],
        "created_at": split["created_at"],
        "digest": split["digest"],
        "tickets": _split_rows_view(conn, int(split["id"])),
    }


def _parse_expected_revision(value: object) -> int:
    from .utils import parse_revision

    try:
        return parse_revision(value)
    except InputError as exc:
        raise ValidationError(str(exc)) from None


def split_preview(
    db_path: str,
    combined_ticket_no: object,
    data: bytes | None = None,
    filename: str = "split.csv",
    expected_revision: object | None = None,
) -> dict:
    """Check the combined ticket and, when given, the proposed split rows.

    Nothing is written.  Uploads and seals may proceed while the clerk is
    looking at the preview; confirmation re-checks everything.
    """

    ticket_no = clean_ticket_no(combined_ticket_no)
    expected = (
        _parse_expected_revision(expected_revision)
        if expected_revision not in (None, "")
        else None
    )
    rows = parse_upload(data, filename) if data else []

    with read_tx(db_path) as conn:
        combined = _split_combined(conn, ticket_no)
        existing = _existing_split(conn, ticket_no)
        if existing is not None:
            raise ConflictError(f"合称单 {ticket_no} 已经拆单，不能重复拆单")
        if _split_ticket_row(conn, ticket_no) is not None:
            raise ConflictError(f"单号 {ticket_no} 是某次拆单的分票，不能作为合称单")

        conflicts: list[dict] = []
        if rows:
            conflicts = _split_structure_errors(combined, rows)
            if not conflicts:
                conflicts = _split_conflicts(conn, combined, rows, expected)

        return {
            "combined": _ticket_dict(combined),
            "expected_revision": expected,
            "pending_month": _require_state(conn)["current_pending_month"],
            "rows": [
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "collection_month": row["collection_month"],
                    "street": row["street"],
                    "grams": row["grams"],
                    "revision": row["revision"],
                }
                for row in rows
            ],
            "conflicts": conflicts,
            "can_confirm": bool(rows) and not conflicts,
        }


def split_confirm(
    db_path: str,
    combined_ticket_no: object,
    expected_revision: object,
    data: bytes,
    filename: str = "split.csv",
) -> dict:
    """Apply a split atomically: record, reversal, new bookings, bottom table."""

    ticket_no = clean_ticket_no(combined_ticket_no)
    expected = _parse_expected_revision(expected_revision)
    rows = parse_upload(data, filename)
    digest = hashlib.sha256(data).hexdigest()
    stamp = now_iso()

    with write_tx(db_path) as conn:
        pending = _require_state(conn)["current_pending_month"]
        combined = _split_combined(conn, ticket_no)

        if _existing_split(conn, ticket_no) is not None:
            raise ConflictError(f"合称单 {ticket_no} 已经拆单，不能重复拆单")
        if _split_ticket_row(conn, ticket_no) is not None:
            raise ConflictError(f"单号 {ticket_no} 是某次拆单的分票，不能作为合称单")

        # A changed combined revision is a state drift, not a malformed
        # submission, so it is reported before structural checks.
        drift = _split_revision_conflict(combined, expected)
        if drift:
            raise BatchRejected(
                "合称单已换版，整次退回，未写入任何数据", drift
            )
        structure = _split_structure_errors(combined, rows)
        if structure:
            raise ValidationError("分票不符合拆单条件，未写入任何数据", structure)
        conflicts = _split_conflicts(conn, combined, rows, expected)
        if conflicts:
            raise BatchRejected(
                "拆单核对未通过，整次退回，未写入任何数据", conflicts
            )
        # Anchor every booking to a batch row, mirroring ordinary uploads.
        batch_id = int(
            conn.execute(
                """
                INSERT INTO batches (filename, pending_month, uploaded_at,
                                     row_count, new_count, corrected_count,
                                     noop_count, digest)
                VALUES (?, ?, ?, ?, 0, 0, 0, ?)
                """,
                (
                    _safe_filename(f"拆单-{ticket_no}.csv"),
                    pending,
                    stamp,
                    len(rows),
                    digest,
                ),
            ).lastrowid
        )

        split_id = int(
            conn.execute(
                """
                INSERT INTO splits (combined_ticket_no, combined_revision,
                                    collection_month, total_grams,
                                    pending_month, digest, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket_no,
                    int(combined["current_revision"]),
                    combined["collection_month"],
                    int(combined["weight_grams"]),
                    pending,
                    digest,
                    stamp,
                ),
            ).lastrowid
        )

        # Reverse the combined ticket in the current pending month.  Its
        # original booking, possibly in an already sealed month, is never
        # touched; the difference appears as an old-month adjustment.
        _insert_booking(
            conn,
            batch_id=batch_id,
            row={
                "ticket_no": combined["ticket_no"],
                "collection_month": combined["collection_month"],
                "revision": int(combined["current_revision"]),
            },
            target_month=pending,
            street=combined["street"],
            grams=-int(combined["weight_grams"]),
            kind="reverse",
            stamp=stamp,
            revision=int(combined["current_revision"]),
        )

        new_count = 0
        kept_count = 0
        for row in rows:
            booked = conn.execute(
                "SELECT * FROM tickets WHERE ticket_no = ?", (row["ticket_no"],)
            ).fetchone()
            already_booked = booked is not None
            if already_booked:
                # Verified to match exactly above: keep the original entry.
                kept_count += 1
            else:
                conn.execute(
                    """
                    INSERT INTO tickets (ticket_no, collection_month,
                                         current_revision, street, weight_grams,
                                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["ticket_no"],
                        row["collection_month"],
                        row["revision"],
                        row["street"],
                        row["grams"],
                        stamp,
                        stamp,
                    ),
                )
                _insert_booking(
                    conn,
                    batch_id=batch_id,
                    row=row,
                    target_month=pending,
                    street=row["street"],
                    grams=row["grams"],
                    kind="book",
                    stamp=stamp,
                )
                new_count += 1
            conn.execute(
                """
                INSERT INTO split_tickets (ticket_no, split_id, revision,
                                           street, weight_grams,
                                           already_booked, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["ticket_no"],
                    split_id,
                    row["revision"],
                    row["street"],
                    row["grams"],
                    1 if already_booked else 0,
                    stamp,
                ),
            )

        conn.execute(
            """
            UPDATE batches
               SET new_count = ?, corrected_count = 0, noop_count = ?
             WHERE id = ?
            """,
            (new_count, kept_count, batch_id),
        )

        split = conn.execute(
            "SELECT * FROM splits WHERE id = ?", (split_id,)
        ).fetchone()
        result = _split_view(conn, split)
        payload = _payload(pending, None, _table_rows(conn, pending))

    return {
        "split": result,
        "pending_month": pending,
        "target_month": pending,
        "summary": {
            "rows": len(rows),
            "new": new_count,
            "kept": kept_count,
            "reversed_ticket": ticket_no,
        },
        "table": payload,
    }


def split_lookup(db_path: str, ticket_no: object) -> dict:
    """Find a split by its combined ticket (or by one of its split tickets)."""

    key = clean_ticket_no(ticket_no)
    with read_tx(db_path) as conn:
        split = _existing_split(conn, key)
        if split is None:
            member = _split_ticket_row(conn, key)
            if member is not None:
                split = conn.execute(
                    "SELECT * FROM splits WHERE id = ?", (member["split_id"],)
                ).fetchone()
        if split is None:
            ticket = conn.execute(
                "SELECT * FROM tickets WHERE ticket_no = ?", (key,)
            ).fetchone()
            return {
                "found": False,
                "ticket_no": key,
                "ticket": _ticket_dict(ticket) if ticket else None,
                "split": None,
            }
        return {
            "found": True,
            "ticket_no": key,
            "ticket": None,
            "split": _split_view(conn, split),
        }


# -------------------------------------------------------------------- seal


def seal_month(db_path: str, month: object) -> tuple[dict, bool]:
    try:
        target = parse_month(month)
    except InputError as exc:
        raise ValidationError(str(exc)) from None

    stamp = now_iso()
    with write_tx(db_path) as conn:
        state = _require_state(conn)
        pending = state["current_pending_month"]

        stored = conn.execute(
            "SELECT seq, sealed_at, payload_json FROM snapshots WHERE month = ?",
            (target,),
        ).fetchone()
        if stored is not None:
            # Re-sealing a sealed month returns the original table and does
            # not move the calendar again.
            return _load_json(stored["payload_json"]), False

        if target > pending:
            raise ConflictError(
                f"不能封存 {target}：当前待封月为 {pending}，只能封存当前待封月"
            )
        if target != pending:
            raise ConflictError(f"{target} 未处于待封状态，无法封存")

        payload = _payload(target, stamp, _table_rows(conn, pending))
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next FROM snapshots"
        ).fetchone()["next"]
        conn.execute(
            """
            INSERT INTO snapshots (month, seq, sealed_at, total_current_grams,
                                   total_adjustment_grams, total_grams,
                                   payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                target,
                seq,
                stamp,
                payload["totals"]["current_grams"],
                payload["totals"]["adjustment_grams"],
                payload["totals"]["total_grams"],
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
            ),
        )
        conn.execute(
            "UPDATE state SET current_pending_month = ?, updated_at = ? WHERE id = 1",
            (next_month(target), stamp),
        )
        return payload, True


# ------------------------------------------------------------------- reads


def get_snapshot(db_path: str, month: object) -> dict | None:
    try:
        target = parse_month(month)
    except InputError as exc:
        raise ValidationError(str(exc)) from None
    with read_tx(db_path) as conn:
        row = conn.execute(
            "SELECT payload_json FROM snapshots WHERE month = ?", (target,)
        ).fetchone()
        return _load_json(row["payload_json"]) if row else None


def month_view(db_path: str, month: object) -> dict:
    try:
        target = parse_month(month)
    except InputError as exc:
        raise ValidationError(str(exc)) from None
    with read_tx(db_path) as conn:
        state = _require_state(conn)
        row = conn.execute(
            "SELECT payload_json FROM snapshots WHERE month = ?", (target,)
        ).fetchone()
        if row is not None:
            payload = _load_json(row["payload_json"])
            return {"status": "sealed", "month": target, "table": payload}
        if target == state["current_pending_month"]:
            payload = _payload(target, None, _table_rows(conn, target))
            return {"status": "pending", "month": target, "table": payload}
        if target > state["current_pending_month"]:
            raise NotFoundError(f"{target} 尚未开启")
        raise NotFoundError(f"{target} 没有封存记录")


def snapshot_csv(db_path: str, month: object):
    from .csvio import snapshot_csv as render

    payload = get_snapshot(db_path, month)
    if payload is None:
        try:
            target = parse_month(month)
        except InputError as exc:
            raise ValidationError(str(exc)) from None
        raise ConflictError(f"{target} 尚未封存，暂无原表可下载")
    return render(payload)


def recent_batches(db_path: str, limit: int = 20) -> list[dict]:
    with read_tx(db_path) as conn:
        return [
            _batch_dict(row)
            for row in conn.execute(
                "SELECT * FROM batches ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        ]
