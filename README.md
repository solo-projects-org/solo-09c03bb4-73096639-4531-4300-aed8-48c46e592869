# 水泥试样跨实验室比对服务

FastAPI + SQLite 的比对接口。实验室整表提交已测试样编号与 28 天抗压强度，主办方按实验室查询
本家报数、参考值和判定，并可列出需要复核 / 待补的报告。

## 规则口径

| 项 | 口径 |
| --- | --- |
| 预置试样 | `C-28-001` 2.0 MPa、`C-28-002` 2.0、`C-28-003` 2.5、`C-28-004` 2.5、`C-28-005` 3.0（见 `app/catalog.py`） |
| 整表提交 | 每次 POST 即该实验室的整张报表；未出现的原试样视为撤回，**换报替换原表** |
| 参考值 | 同一试样上**其他**实验室报数的中位数；其他实验室 **少于 3 家**时不出参考值 |
| 待复核 | 本家报数与参考值的**绝对偏差超过**该试样容差（等于容差算正常） |
| 待补 | 同一试样其他实验室报数不足 3 家（没有参考值，无法判定） |
| 查询 | `/labs/{lab_id}/results` 只返回本家报数 + `comparisons` 表中的预计算数据，不在请求时重算 |
| 换报刷新 | 只重算“报数有变化”的试样（新增 / 改值 / 撤回），并刷新这些试样上**所有**实验室的判定；未变化试样的旧判定不动 |
| 一致性 | 整个换报在一个 `BEGIN IMMEDIATE` 事务内完成；提交前读者只看到旧版完整结果；任何异常回滚，查询继续用上一版 |

写侧用 `BEGIN IMMEDIATE` 串行化，读侧每个请求一个读事务，因此查询不会看到“一半新一半旧”
或空窗。返回中的 `revision` 是比对数据版本号，抽取样本期间可用它核对读到的是哪一版。

判定同时返回中文 `verdict`（`正常` / `待复核` / `待补`）和机器码 `verdict_code`
（`ok` / `review` / `supplement`）。

## 启动（Docker Compose）

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health | jq
```

SQLite 文件在命名卷 `lab-data` 的 `/app/data/lab_compare.db`，重建容器数据仍在。
停止并清空数据：`docker compose down -v`。

## 可试跑的 API 请求

服务起来后直接运行：

```bash
./examples/run_examples.sh                      # 默认 http://127.0.0.1:8000
BASE_URL=http://127.0.0.1:8000 ./examples/run_examples.sh
```

脚本依次演示：健康检查 → 四家实验室整表提交 → 按实验室查询 → 列出待复核/待补 →
一次换报并观察相关各家判定刷新 → 一次非法提交被拒且旧结果不变。

手工最小示例：

```bash
# 整表提交（LAB-A 报两个试样）
curl -s -X POST http://127.0.0.1:8000/reports \
  -H 'Content-Type: application/json' \
  -d '{"lab_id":"LAB-A","items":[
        {"sample_id":"C-28-001","strength_28d_mpa":42.0},
        {"sample_id":"C-28-002","strength_28d_mpa":38.9}]}' | jq

# 按实验室查询
curl -s http://127.0.0.1:8000/labs/LAB-A/results | jq

# 待复核 / 待补
curl -s 'http://127.0.0.1:8000/reviews?verdict=review' | jq
```

接口清单一览：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查、当前比对版本号 |
| GET | `/samples` | 预置试样、容差、当前报数实验室数 |
| GET | `/samples/{sample_id}/tolerance` | 单个试样容差 |
| GET | `/labs` | 已提交实验室及其报数条数 |
| POST | `/reports` | 整表提交换报；有变化返回 201，无变化返回 200，校验失败 400，刷新失败 503 |
| GET | `/labs/{lab_id}/results` | 按实验室查报数、参考值、偏差、判定 |
| GET | `/reviews` | 列出待复核/待补；`verdict`、`lab_id`、`sample_id` 可过滤 |
| GET | `/meta` | 规则与判定码说明 |

## 本地开发与测试（不依赖 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt httpx pytest
uvicorn app.main:app --reload
pytest -q
```

测试覆盖：三分头/中位数口径、偏差等于与超过容差、整表替换与撤回、只刷新变化试样、
新增报告同步刷新其他各家、校验失败整批不落库、事务失败回滚后查询旧结果、以及刷新进行中
读者仍拿到完整旧快照（双线程并发用例）。
