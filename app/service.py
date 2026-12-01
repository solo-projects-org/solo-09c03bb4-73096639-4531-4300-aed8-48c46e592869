"""比对业务逻辑：整表换报、参考值/判定预计算、按实验室读取结果。

关键口径：
- 参考值 = 同一试样上其他实验室报数的中位数，其他实验室不足 3 家时不出参考值；
- 绝对偏差 > 容差 -> 待复核；其他实验室不足 3 家 -> 待补；否则正常；
- 换报只在同一事务内刷新“报数有变化”的试样，以及这些试样上所有实验室的判定；
- 查询只读 comparisons 中的预计算数据。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import statistics
from datetime import datetime, timezone
from typing import Iterable

from .catalog import TOLERANCE_MPA
from .db import connect

logger = logging.getLogger(__name__)

MIN_PEER_LABS = 3
FLOAT_EPSILON = 1e-9

VERDICT_OK = "正常"
VERDICT_REVIEW = "待复核"
VERDICT_SUPPLEMENT = "待补"

VERDICT_CODE = {
    VERDICT_OK: "ok",
    VERDICT_REVIEW: "review",
    VERDICT_SUPPLEMENT: "supplement",
}
VERDICT_BY_CODE = {code: label for label, code in VERDICT_CODE.items()}
ACTIONABLE_CODES = ("review", "supplement")


class SubmissionValidationError(Exception):
    """提交内容不合法，整次换报被拒绝，不产生任何写入。"""


class RefreshFailedError(Exception):
    """换报在事务中失败；事务已回滚，查询继续使用上一版完整结果。"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def _round(value: float) -> float:
    return round(value, 6)


def _rollback(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            logger.exception("rollback failed")


def _verdict_for(
    own: float, peers: list[float], tolerance: float
) -> tuple[float | None, float | None, int, str, str]:
    peer_count = len(peers)
    if peer_count < MIN_PEER_LABS:
        return (
            None,
            None,
            peer_count,
            VERDICT_SUPPLEMENT,
            VERDICT_CODE[VERDICT_SUPPLEMENT],
        )
    reference = float(statistics.median(peers))
    deviation = abs(own - reference)
    if deviation > tolerance + FLOAT_EPSILON:
        return (
            _round(reference),
            _round(deviation),
            peer_count,
            VERDICT_REVIEW,
            VERDICT_CODE[VERDICT_REVIEW],
        )
    return (
        _round(reference),
        _round(deviation),
        peer_count,
        VERDICT_OK,
        VERDICT_CODE[VERDICT_OK],
    )


def _normalise_lab_id(lab_id: str) -> str:
    value = lab_id.strip()
    if not value:
        raise SubmissionValidationError("lab_id 不能为空")
    if len(value) > 64:
        raise SubmissionValidationError("lab_id 长度不能超过 64")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise SubmissionValidationError("lab_id 不能包含控制字符")
    return value


def _normalise_items(
    items: Iterable[tuple[str, float]], known_samples: set[str]
) -> list[tuple[str, float]]:
    result: list[tuple[str, float]] = []
    seen: set[str] = set()
    for raw_sample_id, raw_strength in items:
        sample_id = str(raw_sample_id).strip()
        if not sample_id:
            raise SubmissionValidationError("sample_id 不能为空")
        if sample_id in seen:
            raise SubmissionValidationError(f"试样 {sample_id} 重复提交，每个试样只能一条")
        seen.add(sample_id)
        try:
            strength = float(raw_strength)
        except (TypeError, ValueError):
            raise SubmissionValidationError(
                f"试样 {sample_id} 的抗压强度不是有效数字"
            ) from None
        if strength != strength or strength in (float("inf"), float("-inf")):
            raise SubmissionValidationError(f"试样 {sample_id} 的抗压强度必须是有限数值")
        if strength <= 0:
            raise SubmissionValidationError(f"试样 {sample_id} 的抗压强度必须大于 0")
        if sample_id not in known_samples:
            raise SubmissionValidationError(f"未知试样编号：{sample_id}")
        result.append((sample_id, strength))
    return result


def _refresh_sample_comparisons(
    conn: sqlite3.Connection,
    sample_id: str,
    revision: int,
    submission_id: int,
    computed_at: str,
) -> None:
    """重算一个试样上所有报数实验室的参考值和判定（调用方负责事务）。"""
    row = conn.execute(
        "SELECT tolerance_mpa FROM samples WHERE sample_id = ?", (sample_id,)
    ).fetchone()
    if row is None:
        raise sqlite3.IntegrityError(f"试样不存在：{sample_id}")
    tolerance = float(row["tolerance_mpa"])

    reporting = conn.execute(
        "SELECT lab_id, strength_28d_mpa FROM reports "
        "WHERE sample_id = ? ORDER BY lab_id",
        (sample_id,),
    ).fetchall()
    values = [(r["lab_id"], float(r["strength_28d_mpa"])) for r in reporting]

    conn.execute("DELETE FROM comparisons WHERE sample_id = ?", (sample_id,))
    for lab_id, own in values:
        peers = [peer_value for peer_lab, peer_value in values if peer_lab != lab_id]
        reference, deviation, peer_count, verdict, code = _verdict_for(
            own, peers, tolerance
        )
        conn.execute(
            """
            INSERT INTO comparisons (
                sample_id, lab_id, own_strength_28d_mpa,
                reference_strength_28d_mpa, peer_lab_count, deviation_mpa,
                verdict, verdict_code, comparison_revision, submission_id,
                computed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sample_id,
                lab_id,
                own,
                reference,
                peer_count,
                deviation,
                verdict,
                code,
                revision,
                submission_id,
                computed_at,
            ),
        )


def submit_report(
    db_path: str, lab_id: str, items: Iterable[tuple[str, float]]
) -> dict:
    """整表提交换报。成功时整批生效；任何异常都回滚，旧结果原样保留。"""
    lab_id = _normalise_lab_id(lab_id)
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        known_samples = {
            r["sample_id"]
            for r in conn.execute("SELECT sample_id FROM samples").fetchall()
        }
        normalised = _normalise_items(items, known_samples)
        submitted = {sample_id: strength for sample_id, strength in normalised}

        old_rows = conn.execute(
            "SELECT sample_id, strength_28d_mpa FROM reports WHERE lab_id = ?",
            (lab_id,),
        ).fetchall()
        old = {r["sample_id"]: float(r["strength_28d_mpa"]) for r in old_rows}

        added = sorted(set(submitted) - set(old))
        removed = sorted(set(old) - set(submitted))
        changed = sorted(
            sample_id
            for sample_id, strength in submitted.items()
            if sample_id in old and strength != old[sample_id]
        )
        refreshed = sorted(set(added) | set(changed) | set(removed))

        now = _utc_now()
        conn.execute(
            """
            INSERT INTO labs (lab_id, created_at, updated_at, last_revision)
            VALUES (?, ?, ?, 0)
            ON CONFLICT (lab_id) DO UPDATE SET updated_at = excluded.updated_at
            """,
            (lab_id, now, now),
        )

        if refreshed:
            current = conn.execute(
                "SELECT value FROM state WHERE key = 'revision'"
            ).fetchone()
            revision = int(current["value"]) + 1
            conn.execute(
                "UPDATE state SET value = ? WHERE key = 'revision'", (revision,)
            )
            conn.execute(
                "UPDATE labs SET last_revision = ? WHERE lab_id = ?",
                (revision, lab_id),
            )
        else:
            revision = int(
                conn.execute(
                    "SELECT value FROM state WHERE key = 'revision'"
                ).fetchone()["value"]
            )

        for sample_id in added + changed:
            conn.execute(
                """
                INSERT INTO reports (
                    lab_id, sample_id, strength_28d_mpa, updated_at, revision
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (lab_id, sample_id) DO UPDATE SET
                    strength_28d_mpa = excluded.strength_28d_mpa,
                    updated_at = excluded.updated_at,
                    revision = excluded.revision
                """,
                (lab_id, sample_id, submitted[sample_id], now, revision),
            )
        for sample_id in removed:
            conn.execute(
                "DELETE FROM reports WHERE lab_id = ? AND sample_id = ?",
                (lab_id, sample_id),
            )

        changes = {"added": added, "changed": changed, "removed": removed}
        cur = conn.execute(
            """
            INSERT INTO submissions (
                lab_id, submitted_at, item_count, changed_count,
                revision, changes_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                lab_id,
                now,
                len(normalised),
                len(refreshed),
                revision,
                json.dumps(changes, ensure_ascii=False, separators=(",", ":")),
            ),
        )
        submission_id = int(cur.lastrowid)

        for sample_id in refreshed:
            _refresh_sample_comparisons(
                conn, sample_id, revision, submission_id, now
            )

        conn.execute("COMMIT")
        return {
            "lab_id": lab_id,
            "submission_id": submission_id,
            "revision": revision,
            "submitted_count": len(normalised),
            "changed_count": len(refreshed),
            "refreshed_samples": refreshed,
            "changes": changes,
            "submitted_at": now,
        }
    except SubmissionValidationError:
        _rollback(conn)
        raise
    except Exception as exc:  # 数据库/计算失败：回滚后沿用旧结果
        _rollback(conn)
        logger.exception("submission refresh failed for lab %s", lab_id)
        raise RefreshFailedError(
            "换报失败，本次提交已回滚，查询继续使用上一版完整结果"
        ) from exc
    finally:
        conn.close()


def _row_to_result(row: sqlite3.Row) -> dict:
    return {
        "sample_id": row["sample_id"],
        "own_strength_28d_mpa": row["own_strength_28d_mpa"],
        "reference_strength_28d_mpa": row["reference_strength_28d_mpa"],
        "peer_lab_count": row["peer_lab_count"],
        "deviation_mpa": row["deviation_mpa"],
        "tolerance_mpa": row["tolerance_mpa"],
        "verdict": row["verdict"],
        "verdict_code": row["verdict_code"],
        "comparison_revision": row["comparison_revision"],
        "submission_id": row["submission_id"],
        "computed_at": row["computed_at"],
    }


def get_lab_results(db_path: str, lab_id: str) -> dict | None:
    """按实验室读取；整次读取在一个读事务内完成，只使用预计算的 comparisons。"""
    lab_id = _normalise_lab_id(lab_id)
    conn = connect(db_path)
    try:
        conn.execute("BEGIN")
        lab = conn.execute(
            "SELECT lab_id, created_at, updated_at, last_revision FROM labs WHERE lab_id = ?",
            (lab_id,),
        ).fetchone()
        if lab is None:
            conn.execute("COMMIT")
            return None
        rows = conn.execute(
            """
            SELECT c.*, s.tolerance_mpa
            FROM comparisons c
            JOIN samples s ON s.sample_id = c.sample_id
            WHERE c.lab_id = ?
            ORDER BY c.sample_id
            """,
            (lab_id,),
        ).fetchall()
        conn.execute("COMMIT")
    except Exception:
        _rollback(conn)
        raise
    finally:
        conn.close()

    results = [_row_to_result(r) for r in rows]
    summary = {"total": len(results), "ok": 0, "review": 0, "supplement": 0}
    for item in results:
        summary[item["verdict_code"]] += 1
    revision = max((r["comparison_revision"] for r in rows), default=0)
    return {
        "lab_id": lab["lab_id"],
        "created_at": lab["created_at"],
        "updated_at": lab["updated_at"],
        "last_submitted_revision": lab["last_revision"],
        "revision": revision,
        "result_count": len(results),
        "summary": summary,
        "results": results,
    }


def get_reviews(
    db_path: str,
    verdict: str | None = None,
    lab_id: str | None = None,
    sample_id: str | None = None,
) -> dict:
    """列出待复核/待补报告；可按实验室、试样、判定过滤。"""
    if verdict is None or verdict == "actionable":
        codes: tuple[str, ...] = ACTIONABLE_CODES
    elif verdict == "all":
        codes = ("ok",) + ACTIONABLE_CODES
    elif verdict in VERDICT_BY_CODE:
        codes = (verdict,)
    elif verdict in VERDICT_CODE:
        codes = (VERDICT_CODE[verdict],)
    else:
        raise SubmissionValidationError(f"未知判定过滤值：{verdict}")

    conn = connect(db_path)
    try:
        conn.execute("BEGIN")
        sql = """
            SELECT c.sample_id, c.lab_id, c.own_strength_28d_mpa,
                   c.reference_strength_28d_mpa, c.peer_lab_count,
                   c.deviation_mpa, c.verdict, c.verdict_code,
                   c.comparison_revision, c.submission_id, c.computed_at,
                   s.tolerance_mpa
            FROM comparisons c
            JOIN samples s ON s.sample_id = c.sample_id
            WHERE c.verdict_code IN ({})
        """.format(",".join("?" for _ in codes))
        params: list[object] = list(codes)
        if lab_id is not None:
            sql += " AND c.lab_id = ?"
            params.append(_normalise_lab_id(lab_id))
        if sample_id is not None:
            sql += " AND c.sample_id = ?"
            params.append(sample_id)
        sql += " ORDER BY c.sample_id, c.lab_id"
        rows = conn.execute(sql, params).fetchall()
        conn.execute("COMMIT")
    except Exception:
        _rollback(conn)
        raise
    finally:
        conn.close()

    items = []
    for row in rows:
        item = _row_to_result(row)
        item["lab_id"] = row["lab_id"]
        items.append(item)
    return {"total": len(items), "items": items}


def list_samples(db_path: str) -> list[dict]:
    conn = connect(db_path)
    try:
        conn.execute("BEGIN")
        rows = conn.execute(
            """
            SELECT s.sample_id, s.tolerance_mpa,
                   COUNT(r.lab_id) AS reporting_lab_count
            FROM samples s
            LEFT JOIN reports r ON r.sample_id = s.sample_id
            GROUP BY s.sample_id, s.tolerance_mpa
            ORDER BY s.sample_id
            """
        ).fetchall()
        conn.execute("COMMIT")
    except Exception:
        _rollback(conn)
        raise
    finally:
        conn.close()
    return [
        {
            "sample_id": r["sample_id"],
            "tolerance_mpa": r["tolerance_mpa"],
            "reporting_lab_count": r["reporting_lab_count"],
        }
        for r in rows
    ]


def list_labs(db_path: str) -> list[dict]:
    conn = connect(db_path)
    try:
        conn.execute("BEGIN")
        rows = conn.execute(
            """
            SELECT l.lab_id, l.created_at, l.updated_at, l.last_revision,
                   COUNT(r.sample_id) AS report_count
            FROM labs l
            LEFT JOIN reports r ON r.lab_id = l.lab_id
            GROUP BY l.lab_id, l.created_at, l.updated_at, l.last_revision
            ORDER BY l.lab_id
            """
        ).fetchall()
        conn.execute("COMMIT")
    except Exception:
        _rollback(conn)
        raise
    finally:
        conn.close()
    return [dict(r) for r in rows]


def get_health(db_path: str) -> dict:
    conn = connect(db_path)
    try:
        conn.execute("BEGIN")
        revision = int(
            conn.execute(
                "SELECT value FROM state WHERE key = 'revision'"
            ).fetchone()["value"]
        )
        sample_count = int(
            conn.execute("SELECT COUNT(*) AS n FROM samples").fetchone()["n"]
        )
        comparison_count = int(
            conn.execute("SELECT COUNT(*) AS n FROM comparisons").fetchone()["n"]
        )
        conn.execute("COMMIT")
    except Exception:
        _rollback(conn)
        raise
    finally:
        conn.close()
    return {
        "status": "ok",
        "revision": revision,
        "sample_count": sample_count,
        "comparison_count": comparison_count,
        "preset_tolerances": TOLERANCE_MPA,
    }
