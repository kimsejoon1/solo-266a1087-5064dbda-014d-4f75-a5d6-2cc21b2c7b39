"""The ledger: initialization, batch upload, sealing and snapshot reads.

Two intake modes share the same bottom table
--------------------------------------------
``net`` (the original table) books a net weight directly.  ``gross_tare``
books from weighbridge records: the gross (entry) weight and the tare (exit)
weight arrive separately, may arrive out of order, and are paired by ticket
number and 复称号 (the revision).

Rules implemented here
----------------------
* The current pending month is the only month that can be sealed.  All
  bookings land in it: rows whose collection month equals it count as
  current-month weight, older collection months count as old-month
  adjustment.  That is how late tickets and corrections to sealed months
  roll into the following report.
* A ticket number has one immutable collection month and one immutable
  intake mode, both fixed by the first accepted row.
* For gross/tare tickets every revision pairs one gross row with one tare
  row.  A complete pair with gross >= tare yields net = gross - tare.  The
  version booked is the highest 复称号 among pairings that are complete,
  valid and higher than what is already booked.  A version missing one side,
  or one whose gross is below its tare, keeps the existing net.  A middle
  revision that only becomes complete later may still book when it is valid
  and beats the booked net.
* Re-sending the same side of the same 复称号 with identical content is a
  no-op; changing that content rejects the whole batch.  Re-uploads never
  book twice.
* Sealing freezes a snapshot and waiting (unpaired) weighings do not block
  it.  Downloads and repeated seals always return that stored snapshot.
* Every mutation is one ``BEGIN IMMEDIATE`` transaction, so uploads and
  seals are serialised by commit order.  A failed batch leaves tickets,
  weighings, bookings and bottom tables exactly as they were.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3

from .csvio import REQUIRED, REQUIRED_GROSS, REQUIRED_TARE, parse_upload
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

KINDS = {"net": "净重表", "gross": "毛重表", "tare": "皮重表"}
MODE_OF_KIND = {"net": "net", "gross": "gross_tare", "tare": "gross_tare"}
MODE_LABELS = {"net": "净重表", "gross_tare": "毛重/皮重表"}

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
        "kind": row["kind"] if "kind" in row.keys() else "net",
        "target_month": row["pending_month"],
        "uploaded_at": row["uploaded_at"],
        "row_count": row["row_count"],
        "new_count": row["new_count"],
        "corrected_count": row["corrected_count"],
        "noop_count": row["noop_count"],
        "waiting_count": (
            row["waiting_count"] if "waiting_count" in row.keys() else 0
        ),
        "digest": row["digest"],
    }


def _chunks(values: list, size: int = 500):
    for start in range(0, len(values), size):
        yield values[start : start + size]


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
    kind: str = "net",
) -> dict:
    if kind not in KINDS:
        raise ValidationError(f"未知的上传类型：{kind}")
    label = KINDS[kind]
    required = {
        "net": REQUIRED,
        "gross": REQUIRED_GROSS,
        "tare": REQUIRED_TARE,
    }[kind]

    # Cheap precondition check so "not initialised" wins over CSV errors.
    with read_tx(db_path) as conn:
        _require_state(conn)

    try:
        rows = parse_upload(data, filename, kind=kind, required=required, label=label)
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
            sealed = {row["month"] for row in _sealed_months(conn)}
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

        ticket_numbers = list(seen)
        existing: dict[str, sqlite3.Row] = {}
        for chunk in _chunks(ticket_numbers):
            placeholders = ",".join("?" for _ in chunk)
            for record in conn.execute(
                f"SELECT * FROM tickets WHERE ticket_no IN ({placeholders})", chunk
            ):
                existing[record["ticket_no"]] = record

        # The batch row exists from the start so every booking can point at
        # it directly; counts are filled in before commit.
        batch_cursor = conn.execute(
            """
            INSERT INTO batches (filename, pending_month, uploaded_at, kind,
                                 row_count, new_count, corrected_count,
                                 noop_count, waiting_count, digest)
            VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, ?)
            """,
            (_safe_filename(filename), pending, stamp, kind, len(rows), digest),
        )
        batch_id = int(batch_cursor.lastrowid)

        if kind == "net":
            summary = _apply_net_rows(
                conn,
                rows,
                existing,
                batch_id=batch_id,
                pending=pending,
                stamp=stamp,
            )
        else:
            summary = _apply_weighing_rows(
                conn,
                rows,
                kind=kind,
                existing=existing,
                batch_id=batch_id,
                pending=pending,
                stamp=stamp,
            )

        if summary["errors"]:
            # Nothing has been committed: the transaction is rolled back by
            # write_tx, preserving every ticket, weighing and bottom table.
            raise BatchRejected(
                "批次校验未通过，整批退回，未写入任何数据", summary["errors"]
            )

        conn.execute(
            """
            UPDATE batches
               SET new_count = ?, corrected_count = ?, noop_count = ?,
                   waiting_count = ?
             WHERE id = ?
            """,
            (
                summary["new"],
                summary["corrected"],
                summary["noop"],
                summary["waiting"],
                batch_id,
            ),
        )

        batch = _batch_dict(
            conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
        )
        payload = _payload(pending, None, _table_rows(conn, pending))

    return {
        "batch": batch,
        "pending_month": pending,
        "target_month": batch["target_month"],
        "kind": kind,
        "summary": {
            "rows": len(rows),
            "new": summary["new"],
            "corrected": summary["corrected"],
            "noop": summary["noop"],
            "waiting": summary["waiting"],
        },
        "table": payload,
    }


# ------------------------------------------------------- net-weight intake


def _apply_net_rows(
    conn: sqlite3.Connection,
    rows: list[dict],
    existing: dict[str, sqlite3.Row],
    *,
    batch_id: int,
    pending: str,
    stamp: str,
) -> dict:
    errors: list[dict] = []
    new_count = 0
    corrected_count = 0
    noop_count = 0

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
                INSERT INTO tickets (ticket_no, collection_month, mode,
                                     current_revision, street,
                                     weight_grams, created_at, updated_at)
                VALUES (?, ?, 'net', ?, ?, ?, ?, ?)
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

        if record["mode"] != "net":
            errors.append(
                {
                    "line": row["line"],
                    "ticket_no": row["ticket_no"],
                    "message": (
                        f"单号 {row['ticket_no']} 的录入方式以首次受理为准"
                        f"（{MODE_LABELS['gross_tare']}），不能再按净重表上传"
                    ),
                }
            )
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

    return {
        "errors": errors,
        "new": new_count,
        "corrected": corrected_count,
        "noop": noop_count,
        "waiting": 0,
    }


# ---------------------------------------------------- gross / tare intake


def _apply_weighing_rows(
    conn: sqlite3.Connection,
    rows: list[dict],
    *,
    kind: str,
    existing: dict[str, sqlite3.Row],
    batch_id: int,
    pending: str,
    stamp: str,
) -> dict:
    errors: list[dict] = []
    counts = {"new": 0, "corrected": 0, "noop": 0, "waiting": 0}
    side = kind  # "gross" or "tare"

    weighings: dict[str, list[dict]] = {}
    for chunk in _chunks(list(existing) or [row["ticket_no"] for row in rows]):
        placeholders = ",".join("?" for _ in chunk)
        for record in conn.execute(
            f"SELECT * FROM weighings WHERE ticket_no IN ({placeholders}) "
            "ORDER BY revision",
            chunk,
        ):
            weighings.setdefault(record["ticket_no"], []).append(dict(record))

    created: dict[str, dict] = {}

    for row in rows:
        ticket_no = row["ticket_no"]
        collection_month = row["collection_month"]
        ticket = created.get(ticket_no) or existing.get(ticket_no)

        if collection_month > pending:
            errors.append(
                {
                    "line": row["line"],
                    "ticket_no": ticket_no,
                    "message": (
                        f"清运月 {collection_month} 晚于当前待封月 {pending}，"
                        "不能提前入账"
                    ),
                }
            )
            continue

        if ticket is not None and ticket["mode"] != "gross_tare":
            errors.append(
                {
                    "line": row["line"],
                    "ticket_no": ticket_no,
                    "message": (
                        f"单号 {ticket_no} 的录入方式以首次受理为准"
                        f"（{MODE_LABELS['net']}），不能再按{KINDS[side]}上传"
                    ),
                }
            )
            continue

        if ticket is not None and ticket["collection_month"] != collection_month:
            errors.append(
                {
                    "line": row["line"],
                    "ticket_no": ticket_no,
                    "message": (
                        f"单号 {ticket_no} 的清运月固定为 "
                        f"{ticket['collection_month']}，不能改为 {collection_month}"
                    ),
                }
            )
            continue

        if ticket is None:
            conn.execute(
                """
                INSERT INTO tickets (ticket_no, collection_month, mode,
                                     current_revision, street,
                                     weight_grams, created_at, updated_at)
                VALUES (?, ?, 'gross_tare', 0, '', 0, ?, ?)
                """,
                (ticket_no, collection_month, stamp, stamp),
            )
            ticket = {
                "ticket_no": ticket_no,
                "collection_month": collection_month,
                "mode": "gross_tare",
                "current_revision": 0,
                "street": "",
                "weight_grams": 0,
            }
            created[ticket_no] = ticket

        versions = weighings.setdefault(ticket_no, [])
        record = next(
            (item for item in versions if int(item["revision"]) == row["revision"]),
            None,
        )

        if record is not None:
            held = record[f"{side}_grams"]
            if held is not None:
                if kind == "gross":
                    same = (
                        int(held) == row["grams"]
                        and record["street"] == row["street"]
                    )
                else:
                    same = int(held) == row["grams"]
                if not same:
                    errors.append(
                        {
                            "line": row["line"],
                            "ticket_no": ticket_no,
                            "message": (
                                f"单号 {ticket_no} 复称号 {row['revision']} 的"
                                f"{'毛重或街道' if kind == 'gross' else '皮重'}"
                                "与已受理内容不一致，整批退回"
                            ),
                        }
                    )
                    continue
                # Identical re-send: never book the same record twice.
                counts["noop"] += 1
                continue

            # The other side of this 复称号 already arrived; filling this
            # side may complete a pair and trigger a booking.
            if kind == "gross":
                conn.execute(
                    "UPDATE weighings SET gross_grams = ?, street = ?, "
                    "updated_at = ? WHERE id = ?",
                    (row["grams"], row["street"], stamp, record["id"]),
                )
                record["street"] = row["street"]
            else:
                conn.execute(
                    "UPDATE weighings SET tare_grams = ?, updated_at = ? "
                    "WHERE id = ?",
                    (row["grams"], stamp, record["id"]),
                )
            record[f"{side}_grams"] = row["grams"]
        else:
            conn.execute(
                """
                INSERT INTO weighings (ticket_no, revision, collection_month,
                                       street, gross_grams, tare_grams,
                                       booked_net_grams, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    ticket_no,
                    row["revision"],
                    collection_month,
                    row["street"] if kind == "gross" else "",
                    row["grams"] if kind == "gross" else None,
                    row["grams"] if kind == "tare" else None,
                    stamp,
                    stamp,
                ),
            )
            record = {
                "ticket_no": ticket_no,
                "revision": row["revision"],
                "collection_month": collection_month,
                "street": row["street"] if kind == "gross" else "",
                "gross_grams": row["grams"] if kind == "gross" else None,
                "tare_grams": row["grams"] if kind == "tare" else None,
                "booked_net_grams": None,
            }
            versions.append(record)

        complete = (
            record["gross_grams"] is not None and record["tare_grams"] is not None
        )
        valid = complete and int(record["gross_grams"]) >= int(record["tare_grams"])
        outcome = _evaluate_weighings(
            conn,
            ticket_no,
            batch_id=batch_id,
            pending=pending,
            stamp=stamp,
        )
        if outcome == "new":
            counts["new"] += 1
        elif outcome == "corrected":
            counts["corrected"] += 1
        else:
            counts["noop"] += 1
            if not valid:
                # The weighing is stored but has no complete, valid pairing
                # yet; the previously booked net stays in the ledger.
                counts["waiting"] += 1

    return {"errors": errors, **counts}


def _evaluate_weighings(
    conn: sqlite3.Connection,
    ticket_no: str,
    *,
    batch_id: int,
    pending: str,
    stamp: str,
) -> str:
    """Book the best qualified pairing for one ticket, if it beats the ledger.

    A version is qualified when both sides arrived and gross >= tare.  The
    highest 复称号 among qualified versions wins.  It only changes the ledger
    when its revision is above the one currently booked; otherwise the booked
    net stays put.  Later revisions can therefore be waiting on one side
    while a middle version, once paired, becomes the new booked version.
    """

    ticket = conn.execute(
        "SELECT * FROM tickets WHERE ticket_no = ?", (ticket_no,)
    ).fetchone()
    if ticket is None:
        return "noop"

    versions = conn.execute(
        "SELECT * FROM weighings WHERE ticket_no = ? ORDER BY revision",
        (ticket_no,),
    ).fetchall()
    if not versions:
        return "noop"

    booked = next((v for v in versions if v["booked_net_grams"] is not None), None)
    booked_revision = int(booked["revision"]) if booked is not None else 0

    chosen: sqlite3.Row | None = None
    for version in versions:  # ascending revision
        gross = version["gross_grams"]
        tare = version["tare_grams"]
        if gross is None or tare is None:
            continue
        if int(gross) < int(tare):
            continue
        if int(version["revision"]) <= booked_revision:
            continue
        chosen = version  # the highest qualified revision above the ledger

    if chosen is None:
        return "noop"

    revision = int(chosen["revision"])
    net = int(chosen["gross_grams"]) - int(chosen["tare_grams"])
    booking_row = {
        "ticket_no": ticket_no,
        "collection_month": ticket["collection_month"],
        "revision": revision,
    }

    if booked is not None:
        _insert_booking(
            conn,
            batch_id=batch_id,
            row=booking_row,
            target_month=pending,
            street=booked["street"],
            grams=-int(booked["booked_net_grams"]),
            kind="reverse",
            stamp=stamp,
            revision=int(booked["revision"]),
        )
        conn.execute(
            "UPDATE weighings SET booked_net_grams = NULL, updated_at = ? WHERE id = ?",
            (stamp, booked["id"]),
        )

    _insert_booking(
        conn,
        batch_id=batch_id,
        row=booking_row,
        target_month=pending,
        street=chosen["street"],
        grams=net,
        kind="book",
        stamp=stamp,
        revision=revision,
    )
    conn.execute(
        "UPDATE weighings SET booked_net_grams = ?, updated_at = ? WHERE id = ?",
        (net, stamp, chosen["id"]),
    )
    conn.execute(
        """
        UPDATE tickets
           SET current_revision = ?, street = ?, weight_grams = ?, updated_at = ?
         WHERE ticket_no = ?
        """,
        (revision, chosen["street"], net, stamp, ticket_no),
    )
    return "corrected" if booked is not None else "new"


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


# ------------------------------------------------------------ ticket lookup


def _like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _version_view(record: dict) -> dict:
    gross = record["gross_grams"]
    tare = record["tare_grams"]
    complete = gross is not None and tare is not None
    gross_below_tare = complete and int(gross) < int(tare)
    net = (
        int(gross) - int(tare)
        if complete and not gross_below_tare
        else None
    )
    if gross is None:
        status = "missing_gross"
    elif tare is None:
        status = "missing_tare"
    elif gross_below_tare:
        status = "gross_below_tare"
    elif record["booked_net_grams"] is not None:
        status = "booked"
    else:
        status = "paired"
    return {
        "revision": int(record["revision"]),
        "street": record["street"],
        "gross_grams": gross,
        "tare_grams": tare,
        "net_grams": net,
        "complete": complete,
        "gross_below_tare": gross_below_tare,
        "booked": record["booked_net_grams"] is not None,
        "booked_net_grams": record["booked_net_grams"],
        "missing": (
            "gross" if gross is None else ("tare" if tare is None else None)
        ),
        "status": status,
    }


def _ticket_view(conn: sqlite3.Connection, ticket: sqlite3.Row) -> dict:
    versions = [
        _version_view(dict(record))
        for record in conn.execute(
            "SELECT * FROM weighings WHERE ticket_no = ? ORDER BY revision",
            (ticket["ticket_no"],),
        ).fetchall()
    ]
    booked = next((item for item in versions if item["booked"]), None)
    current_revision = int(ticket["current_revision"]) or None
    net_grams = int(ticket["weight_grams"]) if current_revision else None
    return {
        "ticket_no": ticket["ticket_no"],
        "collection_month": ticket["collection_month"],
        "mode": ticket["mode"],
        "mode_label": MODE_LABELS.get(ticket["mode"], ticket["mode"]),
        "current_revision": current_revision,
        "street": ticket["street"],
        "net_grams": net_grams,
        "booked_net_grams": booked["booked_net_grams"] if booked else None,
        "versions": versions,
        "has_missing": any(item["missing"] for item in versions),
        "has_below": any(item["gross_below_tare"] for item in versions),
        "has_waiting": any(
            item["missing"] or item["gross_below_tare"] for item in versions
        ),
    }


def lookup_tickets(db_path: str, query: object, limit: int = 50) -> dict:
    text = str(query or "").strip()
    if not text:
        return {"query": "", "tickets": [], "truncated": False}
    if len(text) > 128:
        text = text[:128]
    with read_tx(db_path) as conn:
        _require_state(conn)
        exact = conn.execute(
            "SELECT * FROM tickets WHERE ticket_no = ?", (text,)
        ).fetchall()
        pattern = _like_pattern(text)
        matches = conn.execute(
            "SELECT * FROM tickets WHERE ticket_no LIKE ? ESCAPE '\\' "
            "ORDER BY ticket_no LIMIT ?",
            (pattern, limit + 1),
        ).fetchall()
        ordered: list[sqlite3.Row] = []
        seen: set[str] = set()
        for record in list(exact) + list(matches):
            if record["ticket_no"] in seen:
                continue
            seen.add(record["ticket_no"])
            ordered.append(record)
        truncated = len(ordered) > limit
        tickets = [_ticket_view(conn, record) for record in ordered[:limit]]
    return {"query": text, "tickets": tickets, "truncated": truncated}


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

        # Unpaired weighings simply do not contribute a booking; sealing
        # proceeds on the bookings that are already effective.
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
