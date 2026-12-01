from __future__ import annotations

import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from app import service
from app.db import connect, init_db
from app.main import create_app


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / "test.db")
    init_db(path)
    return path


@pytest.fixture()
def client(db_path):
    with TestClient(create_app(db_path)) as c:
        yield c


def submit(client, lab_id, rows):
    return client.post(
        "/reports",
        json={
            "lab_id": lab_id,
            "items": [
                {"sample_id": sample_id, "strength_28d_mpa": value}
                for sample_id, value in rows
            ],
        },
    )


def results(client, lab_id) -> dict:
    response = client.get(f"/labs/{lab_id}/results")
    assert response.status_code == 200, response.text
    return response.json()


def by_sample(payload) -> dict:
    return {item["sample_id"]: item for item in payload["results"]}


def test_health_and_preset_tolerances(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["sample_count"] == 5
    assert body["preset_tolerances"] == {
        "C-28-001": 2.0,
        "C-28-002": 2.0,
        "C-28-003": 2.5,
        "C-28-004": 2.5,
        "C-28-005": 3.0,
    }
    samples = client.get("/samples").json()["samples"]
    assert [s["sample_id"] for s in samples] == list(body["preset_tolerances"])


def test_lone_lab_is_supplement_until_three_peers(client):
    assert submit(client, "LAB-A", [("C-28-001", 42.0)]).status_code == 201
    row = by_sample(results(client, "LAB-A"))["C-28-001"]
    assert row["peer_lab_count"] == 0
    assert row["reference_strength_28d_mpa"] is None
    assert row["deviation_mpa"] is None
    assert row["verdict"] == "待补"

    submit(client, "LAB-B", [("C-28-001", 42.2)])
    submit(client, "LAB-C", [("C-28-001", 41.8)])
    # 其他实验室只有 2 家，仍然待补
    row = by_sample(results(client, "LAB-A"))["C-28-001"]
    assert row["peer_lab_count"] == 2
    assert row["verdict"] == "待补"

    submit(client, "LAB-D", [("C-28-001", 42.1)])
    rows = by_sample(results(client, "LAB-A"))["C-28-001"]
    # 其他三家 42.2 / 41.8 / 42.1 的中位数是 42.1
    assert rows["peer_lab_count"] == 3
    assert rows["reference_strength_28d_mpa"] == 42.1
    assert rows["deviation_mpa"] == 0.1
    assert rows["verdict"] == "正常"

    # 每家只用自己的报数，不把自己的报数算进参考值
    d_row = by_sample(results(client, "LAB-D"))["C-28-001"]
    assert d_row["reference_strength_28d_mpa"] == 42.0  # median(42.0, 42.2, 41.8)
    assert d_row["verdict"] == "正常"


def test_reference_is_median_of_peer_reports(client):
    values = {"LAB-A": 42.0, "LAB-B": 42.2, "LAB-C": 41.8, "LAB-D": 42.1}
    for lab_id, value in values.items():
        assert submit(client, lab_id, [("C-28-001", value)]).status_code == 201

    expected_reference = {
        lab_id: sorted(v for other, v in values.items() if other != lab_id)[1]
        for lab_id in values
    }
    for lab_id, reference in expected_reference.items():
        row = by_sample(results(client, lab_id))["C-28-001"]
        assert row["reference_strength_28d_mpa"] == pytest.approx(reference)
        assert row["own_strength_28d_mpa"] == values[lab_id]
        assert row["tolerance_mpa"] == 2.0
        assert row["verdict"] == "正常"


def test_deviation_beyond_tolerance_is_review(client):
    submit(client, "LAB-A", [("C-28-003", 40.0)])
    submit(client, "LAB-B", [("C-28-003", 43.0)])
    submit(client, "LAB-C", [("C-28-003", 43.2)])
    submit(client, "LAB-D", [("C-28-003", 43.4)])
    row = by_sample(results(client, "LAB-A"))["C-28-003"]
    assert row["reference_strength_28d_mpa"] == 43.2
    assert row["deviation_mpa"] == 3.2
    assert row["tolerance_mpa"] == 2.5
    assert row["verdict"] == "待复核"
    assert row["verdict_code"] == "review"
    review = client.get("/reviews").json()
    assert review["total"] == 1
    assert review["items"][0]["lab_id"] == "LAB-A"


def test_deviation_equal_to_tolerance_is_ok(client):
    for lab_id, value in {"LAB-A": 42.0, "LAB-B": 40.0, "LAB-C": 40.0, "LAB-D": 40.0}.items():
        submit(client, lab_id, [("C-28-002", value)])
    row = by_sample(results(client, "LAB-A"))["C-28-002"]
    assert row["deviation_mpa"] == 2.0
    assert row["verdict"] == "正常"


def test_full_table_replacement_removes_absent_samples(client):
    submit(client, "LAB-A", [("C-28-001", 42.0), ("C-28-002", 39.0)])
    assert results(client, "LAB-A")["result_count"] == 2
    response = submit(client, "LAB-A", [("C-28-002", 39.0)])
    body = response.json()
    assert response.status_code == 201
    assert body["changes"] == {"added": [], "changed": [], "removed": ["C-28-001"]}
    assert body["refreshed_samples"] == ["C-28-001"]
    data = results(client, "LAB-A")
    assert data["result_count"] == 1
    assert [r["sample_id"] for r in data["results"]] == ["C-28-002"]


def test_empty_table_clears_report(client):
    submit(client, "LAB-A", [("C-28-001", 42.0)])
    assert submit(client, "LAB-A", []).status_code == 201
    data = results(client, "LAB-A")
    assert data["result_count"] == 0
    assert data["summary"]["total"] == 0
    assert client.get("/reviews").json()["total"] == 0


def test_unchanged_resubmission_refreshes_nothing(client):
    submit(client, "LAB-A", [("C-28-001", 42.0), ("C-28-002", 38.0)])
    revision_before = client.get("/health").json()["revision"]
    response = submit(client, "LAB-A", [("C-28-002", 38.0), ("C-28-001", 42.0)])
    body = response.json()
    assert response.status_code == 200
    assert body["changed_count"] == 0
    assert body["refreshed_samples"] == []
    assert body["revision"] == revision_before
    assert client.get("/health").json()["revision"] == revision_before
    data = results(client, "LAB-A")
    assert [r["comparison_revision"] for r in data["results"]] == [revision_before] * 2


def test_only_changed_samples_are_recomputed(client):
    submit(client, "LAB-A", [("C-28-001", 42.0), ("C-28-002", 39.0)])
    submit(client, "LAB-B", [("C-28-001", 41.8), ("C-28-002", 39.2)])
    submit(client, "LAB-C", [("C-28-001", 42.2), ("C-28-002", 38.8)])
    submit(client, "LAB-D", [("C-28-001", 42.1), ("C-28-002", 39.1)])
    rev_before = client.get("/health").json()["revision"]

    # 只改 C-28-001，C-28-002 的比对数据不应被重算
    submit(client, "LAB-A", [("C-28-001", 45.0), ("C-28-002", 39.0)])
    body = client.get("/health").json()
    assert body["revision"] == rev_before + 1

    for lab_id in ("LAB-A", "LAB-B", "LAB-C", "LAB-D"):
        rows = by_sample(results(client, lab_id))
        assert rows["C-28-001"]["comparison_revision"] == rev_before + 1
        assert rows["C-28-002"]["comparison_revision"] == rev_before
    # C-28-002 的旧判定仍然有效
    assert by_sample(results(client, "LAB-A"))["C-28-002"]["verdict"] == "正常"


def test_new_report_updates_all_related_labs_together(client):
    for lab_id, value in {"LAB-B": 42.2, "LAB-C": 41.8, "LAB-D": 42.1}.items():
        submit(client, lab_id, [("C-28-001", value)])
    submit(client, "LAB-A", [("C-28-001", 42.0)])

    # LAB-A 把报数改到 48，参考值/判定要同步影响其他三家
    response = submit(client, "LAB-A", [("C-28-001", 48.0)])
    assert response.json()["refreshed_samples"] == ["C-28-001"]
    a_row = by_sample(results(client, "LAB-A"))["C-28-001"]
    assert a_row["peer_lab_count"] == 3
    assert a_row["reference_strength_28d_mpa"] == 42.1
    assert a_row["verdict"] == "待复核"

    b_row = by_sample(results(client, "LAB-B"))["C-28-001"]
    # LAB-B 的其他实验室：48.0, 41.8, 42.1 -> 42.1
    assert b_row["reference_strength_28d_mpa"] == 42.1
    assert b_row["verdict"] == "正常"
    c_row = by_sample(results(client, "LAB-C"))["C-28-001"]
    # LAB-C 的其他实验室：48.0, 42.2, 42.1 -> 42.2，偏差 0.4
    assert c_row["reference_strength_28d_mpa"] == 42.2
    assert c_row["verdict"] == "正常"

    listing = client.get("/reviews", params={"verdict": "review"}).json()
    assert listing["total"] == 1 and listing["items"][0]["lab_id"] == "LAB-A"


def test_validation_rejects_bad_submissions_without_writing(client, db_path):
    assert submit(client, "LAB-A", [("C-28-001", 42.0)]).status_code == 201
    before = results(client, "LAB-A")

    cases = [
        ("LAB-A", [("C-28-001", 42.0), ("C-28-001", 43.0)], "重复"),
        ("LAB-A", [("C-28-999", 42.0)], "未知"),
        ("", [("C-28-001", 42.0)], "lab_id"),
    ]
    for lab_id, rows, marker in cases:
        response = submit(client, lab_id, rows)
        assert response.status_code == 400, response.text
        assert marker in response.json()["detail"]

    # 非正数在入参模型层就被拒绝
    negative = submit(client, "LAB-A", [("C-28-001", -1.0)])
    assert negative.status_code == 422

    assert results(client, "LAB-A") == before
    assert client.get("/health").json()["revision"] == 1


def test_failed_refresh_keeps_old_results(client, db_path, monkeypatch):
    for lab_id, value in {"LAB-A": 42.0, "LAB-B": 42.1, "LAB-C": 41.9, "LAB-D": 42.2}.items():
        submit(client, lab_id, [("C-28-001", value)])
    old_a = results(client, "LAB-A")
    old_d = results(client, "LAB-D")
    old_review = client.get("/reviews").json()
    assert old_a["summary"]["ok"] == 1
    rev_before = client.get("/health").json()["revision"]

    original = service._refresh_sample_comparisons
    calls = {"n": 0}

    def flaky(conn, sample_id, revision, submission_id, computed_at):
        calls["n"] += 1
        if sample_id == "C-28-002":
            raise sqlite3.OperationalError("磁盘写入失败（模拟）")
        return original(conn, sample_id, revision, submission_id, computed_at)

    monkeypatch.setattr(service, "_refresh_sample_comparisons", flaky)

    response = submit(client, "LAB-A", [("C-28-001", 41.0), ("C-28-002", 39.0)])
    assert response.status_code == 503
    assert "上一版" in response.json()["detail"]

    # 旧结果完整可用；已写入 C-28-001 的部分与新增的 C-28-002 都被回滚
    assert results(client, "LAB-A") == old_a
    assert results(client, "LAB-D") == old_d
    assert client.get("/reviews").json() == old_review
    assert client.get("/health").json()["revision"] == rev_before
    assert "C-28-002" not in by_sample(results(client, "LAB-A"))

    # 失败不影响后续正常换报
    monkeypatch.setattr(service, "_refresh_sample_comparisons", original)
    response = submit(client, "LAB-A", [("C-28-001", 45.0)])
    assert response.status_code == 201
    row = by_sample(results(client, "LAB-A"))["C-28-001"]
    assert row["reference_strength_28d_mpa"] == 42.1
    assert row["verdict"] == "待复核"


def test_readers_see_old_snapshot_during_refresh(client, db_path, monkeypatch):
    for lab_id, value in {"LAB-A": 42.0, "LAB-B": 42.1, "LAB-C": 41.9, "LAB-D": 42.2}.items():
        submit(client, lab_id, [("C-28-001", value)])
    expected_old = results(client, "LAB-A")

    original = service._refresh_sample_comparisons
    paused = threading.Event()
    resume = threading.Event()

    def pausing(conn, sample_id, revision, submission_id, computed_at):
        paused.set()
        assert resume.wait(timeout=10)
        return original(conn, sample_id, revision, submission_id, computed_at)

    monkeypatch.setattr(service, "_refresh_sample_comparisons", pausing)

    outcome: dict = {}

    def writer():
        outcome["result"] = service.submit_report(db_path, "LAB-A", [("C-28-001", 48.0)])

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert paused.wait(timeout=10)
        during = service.get_lab_results(db_path, "LAB-A")
        assert during == expected_old
        assert during["summary"]["ok"] == 1
        assert service.get_reviews(db_path)["total"] == 0
    finally:
        resume.set()
        thread.join(timeout=10)

    assert thread.is_alive() is False
    after = results(client, "LAB-A")
    assert after != expected_old
    assert by_sample(after)["C-28-001"]["verdict"] == "待复核"
    assert outcome["result"]["changed_count"] == 1


def test_withdrawing_report_moves_peers_back_to_supplement(client):
    for lab_id, value in {"LAB-A": 42.0, "LAB-B": 42.1, "LAB-C": 41.9, "LAB-D": 42.2}.items():
        submit(client, lab_id, [("C-28-001", value)])
    assert by_sample(results(client, "LAB-A"))["C-28-001"]["verdict"] == "正常"

    # LAB-D 撤回报数：改用整表提交且不含 C-28-001
    response = submit(client, "LAB-D", [])
    body = response.json()
    assert body["changes"]["removed"] == ["C-28-001"]
    assert body["refreshed_samples"] == ["C-28-001"]

    for lab_id in ("LAB-A", "LAB-B", "LAB-C"):
        row = by_sample(results(client, lab_id))["C-28-001"]
        assert row["peer_lab_count"] == 2
        assert row["reference_strength_28d_mpa"] is None
        assert row["verdict"] == "待补"
    assert client.get("/labs/LAB-D/results").json()["result_count"] == 0
    assert client.get("/reviews").json()["total"] == 3


def test_invalid_full_table_rejected_atomically(client):
    for lab_id, value in {"LAB-A": 42.0, "LAB-B": 42.1, "LAB-C": 41.9}.items():
        submit(client, lab_id, [("C-28-001", value)])
    before = results(client, "LAB-A")

    # 整表中一条合法、一条未知：整批拒绝，合法的那条也不能生效
    response = submit(client, "LAB-A", [("C-28-001", 40.0), ("C-28-999", 42.0)])
    assert response.status_code == 400
    assert results(client, "LAB-A") == before
    assert client.get("/health").json()["revision"] == 3


def test_queries_read_precomputed_comparisons_only(client, db_path):
    submit(client, "LAB-A", [("C-28-001", 42.0)])
    submit(client, "LAB-B", [("C-28-001", 42.2)])
    submit(client, "LAB-C", [("C-28-001", 41.8)])
    submit(client, "LAB-D", [("C-28-001", 42.1)])

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM comparisons WHERE lab_id = 'LAB-A' AND sample_id = 'C-28-001'"
        ).fetchone()
        assert row["own_strength_28d_mpa"] == 42.0
        assert row["reference_strength_28d_mpa"] == 42.1
        assert row["peer_lab_count"] == 3
        assert row["verdict_code"] == "ok"
    finally:
        conn.close()


def test_reviews_filters(client):
    for lab_id, value in {"LAB-A": 42.0, "LAB-B": 42.2, "LAB-C": 41.8}.items():
        submit(client, lab_id, [("C-28-001", value)])
    submission = client.get("/reviews", params={"verdict": "supplement"}).json()
    assert submission["total"] == 3
    assert client.get("/reviews", params={"verdict": "review"}).json()["total"] == 0
    only_a = client.get("/reviews", params={"lab_id": "LAB-A"}).json()
    assert only_a["total"] == 1 and only_a["items"][0]["sample_id"] == "C-28-001"
    unknown = client.get("/reviews", params={"verdict": "bogus"})
    assert unknown.status_code == 400


def test_unknown_lab_lookup_is_404(client):
    assert client.get("/labs/NOPE/results").status_code == 404
    assert client.get("/samples/C-28-999/tolerance").status_code == 404
