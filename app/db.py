"""SQLite schema、连接与初始化。

所有报告与比对结果都存放在 SQLite 中；数据库使用 WAL 模式，使一次换报事务
在提交前对读取连接不可见，读者始终看到一份完整的旧快照。
"""

from __future__ import annotations

import os
import sqlite3

from .catalog import TOLERANCE_MPA

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    sample_id      TEXT PRIMARY KEY,
    tolerance_mpa  REAL NOT NULL CHECK (tolerance_mpa > 0)
);

CREATE TABLE IF NOT EXISTS labs (
    lab_id         TEXT PRIMARY KEY,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    last_revision  INTEGER NOT NULL DEFAULT 0
);

-- 每家实验室当前生效的整张报表；换报只对差异行做增删改。
CREATE TABLE IF NOT EXISTS reports (
    lab_id             TEXT NOT NULL,
    sample_id          TEXT NOT NULL,
    strength_28d_mpa   REAL NOT NULL CHECK (strength_28d_mpa > 0),
    updated_at         TEXT NOT NULL,
    revision           INTEGER NOT NULL,
    PRIMARY KEY (lab_id, sample_id),
    FOREIGN KEY (lab_id) REFERENCES labs (lab_id),
    FOREIGN KEY (sample_id) REFERENCES samples (sample_id)
);

-- 预先算好的比对数据。查询接口只读本表，不在请求时重新计算。
CREATE TABLE IF NOT EXISTS comparisons (
    sample_id              TEXT NOT NULL,
    lab_id                 TEXT NOT NULL,
    own_strength_28d_mpa   REAL NOT NULL,
    reference_strength_28d_mpa REAL,
    peer_lab_count         INTEGER NOT NULL,
    deviation_mpa          REAL,
    verdict                TEXT NOT NULL,
    verdict_code           TEXT NOT NULL,
    comparison_revision    INTEGER NOT NULL,
    submission_id          INTEGER NOT NULL,
    computed_at            TEXT NOT NULL,
    PRIMARY KEY (sample_id, lab_id)
);

CREATE INDEX IF NOT EXISTS idx_comparisons_lab
    ON comparisons (lab_id, sample_id);
CREATE INDEX IF NOT EXISTS idx_comparisons_verdict
    ON comparisons (verdict, sample_id, lab_id);

CREATE TABLE IF NOT EXISTS submissions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    lab_id         TEXT NOT NULL,
    submitted_at   TEXT NOT NULL,
    item_count     INTEGER NOT NULL,
    changed_count  INTEGER NOT NULL,
    revision       INTEGER NOT NULL,
    changes_json   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS state (
    key    TEXT PRIMARY KEY,
    value  INTEGER NOT NULL
);
"""


def db_path_from_env() -> str:
    return os.environ.get("DATABASE_PATH", os.path.join("data", "lab_compare.db"))


def connect(db_path: str) -> sqlite3.Connection:
    """打开一个自动提交关闭的连接；写事务由调用方显式 BEGIN IMMEDIATE。"""
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        # 注意：executescript 会先隐式提交，显式事务必须在其之后单独开启。
        conn.execute("BEGIN IMMEDIATE")
        for sample_id, tolerance in TOLERANCE_MPA.items():
            conn.execute(
                "INSERT OR IGNORE INTO samples (sample_id, tolerance_mpa) VALUES (?, ?)",
                (sample_id, tolerance),
            )
        conn.execute(
            "INSERT OR IGNORE INTO state (key, value) VALUES ('revision', 0)"
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
