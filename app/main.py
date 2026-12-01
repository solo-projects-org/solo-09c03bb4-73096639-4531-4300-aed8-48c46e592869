"""FastAPI 应用：水泥试样跨实验室抗压强度比对接口。"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Response
from pydantic import BaseModel, Field

from . import service
from .catalog import TOLERANCE_MPA
from .db import db_path_from_env, init_db


class SubmitItem(BaseModel):
    sample_id: str = Field(..., description="预置试样编号")
    strength_28d_mpa: float = Field(..., gt=0, description="28 天抗压强度 (MPa)")


class ReportSubmission(BaseModel):
    lab_id: str = Field(..., description="实验室标识，本次提交即该实验室的整张报表")
    items: list[SubmitItem] = Field(..., description="已测试样，每个试样一条")


def create_app(database_path: str | None = None) -> FastAPI:
    db_path = database_path or db_path_from_env()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        init_db(db_path)
        yield

    app = FastAPI(
        title="水泥试样跨实验室比对服务",
        description=(
            "实验室整表提交 28 天抗压强度；按实验室查询本家报数、参考值与判定。"
            "参考值为同一试样至少三家其他实验室报数的中位数。"
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.get("/health")
    def health() -> dict:
        return service.get_health(db_path)

    @app.get("/samples")
    def samples() -> dict:
        return {"samples": service.list_samples(db_path)}

    @app.get("/labs")
    def labs() -> dict:
        return {"labs": service.list_labs(db_path)}

    @app.post("/reports", status_code=201)
    def submit_report(submission: ReportSubmission, response: Response) -> dict:
        try:
            result = service.submit_report(
                db_path,
                submission.lab_id,
                [(item.sample_id, item.strength_28d_mpa) for item in submission.items],
            )
        except service.SubmissionValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except service.RefreshFailedError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if result["changed_count"] == 0:
            response.status_code = 200
        return result

    @app.get("/labs/{lab_id}/results")
    def lab_results(lab_id: str) -> dict:
        try:
            data = service.get_lab_results(db_path, lab_id)
        except service.SubmissionValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if data is None:
            raise HTTPException(status_code=404, detail=f"实验室 {lab_id} 尚无提交记录")
        return data

    @app.get("/reviews")
    def reviews(
        verdict: str | None = Query(
            default=None,
            description="review / supplement / ok / all；缺省为 review+supplement",
        ),
        lab_id: str | None = None,
        sample_id: str | None = None,
    ) -> dict:
        try:
            return service.get_reviews(db_path, verdict, lab_id, sample_id)
        except service.SubmissionValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/samples/{sample_id}/tolerance")
    def sample_tolerance(sample_id: str) -> dict:
        if sample_id not in TOLERANCE_MPA:
            raise HTTPException(status_code=404, detail=f"未知试样编号：{sample_id}")
        return {"sample_id": sample_id, "tolerance_mpa": TOLERANCE_MPA[sample_id]}

    @app.get("/meta")
    def meta() -> dict:
        return {
            "min_peer_labs": service.MIN_PEER_LABS,
            "verdicts": {
                "ok": service.VERDICT_OK,
                "review": service.VERDICT_REVIEW,
                "supplement": service.VERDICT_SUPPLEMENT,
            },
            "rules": {
                "reference": "同一试样其他实验室报数的中位数，其他实验室少于 3 家时不做参考",
                "review": "与参考值绝对偏差超过该试样容差",
                "supplement": "同一试样其他实验室报数少于 3 家",
            },
            "database_path": os.path.abspath(db_path),
        }

    return app


app = create_app()
