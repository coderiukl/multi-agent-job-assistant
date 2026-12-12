<div align="center">

# Multi-Agent Job Assistant

Hệ thống trợ lý hướng nghiệp sử dụng kiến trúc Multi-Agent để phân tích CV, tìm kiếm việc làm, đánh giá độ phù hợp với vị trí tuyển dụng và hỗ trợ ứng viên chuẩn bị hồ sơ ứng tuyển.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-API-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/Orchestration-LangGraph-1C3C3C)
![PostgreSQL](https://img.shields.io/badge/Database-PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![Qdrant](https://img.shields.io/badge/Vector_DB-Qdrant-DC244C)
![Docker](https://img.shields.io/badge/Container-Docker-2496ED?logo=docker&logoColor=white)

[**Tính năng**](#-tính-năng-nổi-bật) · [**Kiến trúc**](#-kiến-trúc-hệ-thống) · [**Cài đặt**](#-bắt-đầu) · [**Kiểm thử**](#-kiểm-thử) · [**Roadmap**](#-lộ-trình-phát-triển)

</div>

---

## Tổng quan

**Multi-Agent Job Assistant** kết hợp LLM với dữ liệu tuyển dụng được thu thập và chuẩn hóa, phục vụ các tác vụ từ đọc CV đến đề xuất công việc và tư vấn nghề nghiệp. **LangGraph** đảm nhiệm điều phối quy trình hội thoại; **PostgreSQL** lưu dữ liệu nghiệp vụ; **Qdrant** hỗ trợ truy xuất ngữ nghĩa; **Apache Airflow** tự động hóa pipeline dữ liệu việc làm.

> [!NOTE]
> Đây là dự án đang phát triển. Các điểm đánh giá CV và Job Matching là kết quả theo rubric/heuristic của hệ thống, **không phải xác suất trúng tuyển**. Việc đánh giá thực nghiệm và triển khai production vẫn đang được hoàn thiện.

## ✨ Tính năng nổi bật

| Nhóm | Khả năng |
| --- | --- |
| **CV Processing** | Nhận một PDF hoặc 1–5 ảnh theo thứ tự trang; trích xuất native text và OCR bằng PaddleOCR; tạo CV profile có cấu trúc và cho phép người dùng kiểm tra/chỉnh sửa. |
| **CV Analysis** | Phân tích chất lượng CV, điểm mạnh, điểm yếu và gợi ý cải thiện. |
| **Hybrid Job Search** | Kết hợp PostgreSQL và Qdrant; lọc theo địa điểm, seniority, kỹ năng, hình thức làm việc, mức lương và các trường khác. |
| **Job Matching** | So khớp CV với JD, phân tích bằng chứng, kỹ năng còn thiếu và đưa ra mức độ phù hợp. |
| **Career Advice** | Đề xuất định hướng, kỹ năng và lộ trình phát triển nghề nghiệp. |
| **Cover Letter** | Hỗ trợ soạn thư ứng tuyển dựa trên CV và vị trí công việc. |
| **Data Pipeline** | Thu thập, chuẩn hóa, loại trùng, cập nhật dữ liệu tuyển dụng; tạo embedding và index; tổng hợp metrics hàng ngày. |
| **Conversation Memory** | Lưu hội thoại và trạng thái xử lý bằng LangGraph Checkpoint. |

## 🏗 Kiến trúc hệ thống
![Multi-Agent Job Assistant Architecture](images/Sodokientruc.png)

```mermaid
   
flowchart TB
    U["Users"] --> FE["Vite / HTML / CSS / JavaScript"]
    FE --> API["FastAPI REST API"]

    subgraph CV["Async CV Processing"]
        TASK["PostgreSQL Processing Tasks"]
        WORKER["CV Worker"]
        PDF["PDF Validation / Native Extraction"]
        OCR["PaddleOCR Fallback"]
        PARSER["CV Parser Agent"]
        FILES["Local CV File Storage"]
        TASK --> WORKER
        WORKER --> PDF
        PDF --> OCR
        OCR --> PARSER
    end

    subgraph GRAPH["LangGraph Conversation Workflow"]
        PREP["Prepare Turn & Resolve Context<br/>(checkpoint restore)"]
        INTENT["Intent Analysis<br/>(primary + secondary intents)"]
        GATE{"Primary intent =<br/>clarification?"}
        PLAN["Workflow Planner<br/>(check required inputs)"]
        ROUTER{"Missing inputs?<br/>Workflow type"}
        SINGLE["Single-agent nodes<br/>CV Analysis / Job Matching / Career Advice<br/>General Question / Small Talk / Out of Scope"]
        MULTI["Multi-step workflow<br/>Job Discovery / Job Recommendation / Full Career"]
        CLARIFY["Clarification"]
        HITL{{"Human Review 1<br/>(confirm target job)"}}
        COVER["Cover Letter Agent"]
        DRAFT{{"Human Review 2<br/>(approve draft)"}}
        RESP["Build Response<br/>Record Message & Checkpoint"]
        PREP --> INTENT --> GATE
        GATE -->|Yes| CLARIFY
        GATE -->|No| PLAN --> ROUTER
        ROUTER -->|Missing CV / job target| CLARIFY
        ROUTER -->|Single intent| SINGLE
        ROUTER -->|Composite intents| MULTI
        SINGLE -->|Cover letter| HITL
        MULTI -->|Cover letter step| HITL
        HITL -->|Approved| COVER --> DRAFT
        HITL -->|Rejected / no target| RESP
        DRAFT -->|Approved / rejected| RESP
        SINGLE --> RESP
        MULTI --> RESP
        CLARIFY --> RESP
    end

    subgraph SEARCH["Hybrid Job Search"]
        JSAGENT["Job Search Agent (ReAct)<br/>accept / rewrite query / relax filters<br/>max 3 searches, safe fallback"]
        QA["Job Query Analyzer (LLM)<br/>request → search plan"]
        FILTER["Structured Filters"]
        VECTOR["Semantic Retrieval<br/>dense + sparse (BGE-M3)"]
        RANK["Merge / Ranking / Dedup / Fallback"]
        JSAGENT --> QA
        QA --> FILTER
        QA --> VECTOR
        FILTER --> RANK
        VECTOR --> RANK
        RANK -->|Observe results| JSAGENT
    end

    subgraph INGEST["Airflow Data Engineering"]
        SOURCE["6 Job Sources"]
        RAW["Raw JSONL / Metrics"]
        NORM["Normalize / Validate / Deduplicate"]
        INDEX["BAAI/bge-m3 Embeddings & Indexing"]
        SOURCE --> RAW --> NORM
        NORM --> INDEX
    end

    PG[("PostgreSQL")]
    QD[("Qdrant")]
    LLM["LLM Gateway / 9router"]
    LS["LangSmith Tracing & Evaluation"]

    API --> TASK
    API --> PREP
    API --> SEARCH
    API --> FILES
    WORKER --> FILES
    PARSER --> PG
    SINGLE --> LLM
    MULTI --> LLM
    MULTI --> JSAGENT
    QA --> LLM
    JSAGENT --> LLM
    INTENT --> LLM
    PREP <--> PG
    FILTER --> PG
    VECTOR --> QD
    NORM --> PG
    INDEX --> QD
    GRAPH -.-> LS
    API -.-> LS
```

Chi tiết thiết kế: [Architecture — As Is](docs/architecture-as-is.md).

### Multi-Agent workflow

1. **Prepare & Resolve Context:** tiếp nhận tin nhắn, `cv_id`, JD và khôi phục trạng thái hội thoại.
2. **Intent Analysis:** xác định ý định, kiểm tra thông tin cần thiết và yêu cầu bổ sung nếu thiếu.
3. **Workflow Planning & Routing:** lựa chọn một agent hoặc chuỗi agent tương ứng với yêu cầu.
4. **Agent Execution:** thực thi tác vụ, sử dụng dữ liệu CV, JD và job search phù hợp. Với Job Search, agent kiểu ReAct xem kết quả và có thể tìm lại (viết lại truy vấn hoặc nới lỏng bộ lọc) tối đa 3 lần.
5. **Human Review (Cover Letter):** người dùng xác nhận job mục tiêu trước khi viết và duyệt bản nháp sau khi viết.
6. **Response & Checkpoint:** trả kết quả và lưu trạng thái cho các lượt tiếp theo.

Các agent chính sử dụng input/output có cấu trúc qua **Pydantic**:

| Agent | Vai trò |
| --- | --- |
| CV Parser | Chuyển văn bản CV thành profile có cấu trúc. |
| CV Analysis | Đánh giá chất lượng và đề xuất cải thiện CV. |
| Job Search | Phân tích yêu cầu và lập kế hoạch tìm kiếm. |
| Job Matching | Đánh giá CV so với yêu cầu của JD. |
| Career Advice | Gợi ý kỹ năng và lộ trình nghề nghiệp. |
| Cover Letter | Tạo bản nháp thư ứng tuyển phù hợp. |

## 🔎 Tìm kiếm và đánh giá độ phù hợp

### Hybrid Search

Hệ thống lọc và truy xuất ứng viên công việc từ **PostgreSQL** và **Qdrant**, hợp nhất theo `job_id`, khử trùng lặp và xếp hạng kết quả. Khi Qdrant không khả dụng, hệ thống có cơ chế fallback về PostgreSQL.

Trong Qdrant, mỗi job có **hai vector sinh từ cùng một lần forward của BGE-M3**: vector `dense` (ngữ nghĩa, cosine) và vector `sparse` (trọng số từ vựng – lexical weights, mạnh với từ khóa hiếm như "Golang", "K8s", "NestJS"). Hai danh sách kết quả được hợp nhất bằng `VECTOR_FUSION_MODE`, mọi chế độ đều trả điểm trong [0, 1] để thay cho điểm Semantic bên dưới:

| `VECTOR_FUSION_MODE` | Điểm Semantic |
| --- | --- |
| `dense` | Cosine của vector dense (hành vi trước đây). |
| `sparse` | Điểm sparse chia cho điểm sparse cao nhất của truy vấn. |
| `linear` (mặc định) | `w × cosine + (1 − w) × sparse_tương_đối`, `w = VECTOR_FUSION_DENSE_WEIGHT` (0,7). Giữ thang cosine. Job chỉ lọt top-K của một vector được truy vấn bổ sung điểm thật ở vector còn lại, nên điểm không phụ thuộc `limit`. |
| `rrf` | Reciprocal Rank Fusion (k = 60), chuẩn hóa về 1 cho job đứng đầu cả hai danh sách. |

Đổi chế độ không cần index lại, nên có thể chạy ablation trên cùng một collection.

Điểm xếp hạng baseline:

```text
Final Score = 0.60 × Semantic Score
            + 0.30 × Keyword Score
            + 0.10 × Freshness Score
```

| Thành phần | Ý nghĩa |
| --- | --- |
| Semantic (60%) | Mức tương đồng ngữ nghĩa giữa truy vấn và tin tuyển dụng. |
| Keyword (30%) | Mức độ khớp từ khóa ở tiêu đề, kỹ năng và mô tả. |
| Freshness (10%) | Độ mới của tin đăng. |

Các trọng số là **baseline**, cần kiểm chứng trên tập truy vấn được gán nhãn bằng `Recall@K`, `nDCG@K` và tỷ lệ vi phạm filter. `total` chỉ phản ánh số kết quả đã khử trùng lặp trong cửa sổ truy xuất, **không phải** tổng số bản ghi toàn cơ sở dữ liệu.

### Job Matching

| Tiêu chí | Trọng số |
| --- | ---: |
| Technical Skills | 40% |
| Experience | 25% |
| Projects | 15% |
| Education | 10% |
| Languages & Certifications | 10% |

Nếu một tiêu chí không áp dụng, hệ thống loại tiêu chí đó và chuẩn hóa lại trọng số.

| Điểm | Phân loại |
| --- | --- |
| ≥ 85 | Strong Match |
| 70–<85 | Good Match |
| 50–<70 | Partial Match |
| < 50 | Low Match |

## 📄 Xử lý CV

```mermaid
flowchart LR
    Upload["PDF / 1–5 Images"] --> Validate["Validate format & size"]
    Validate --> Queue["HTTP 202 + Task ID"]
    Queue --> Worker["CV Worker"]
    Worker --> Extract["Native text / OCR fallback"]
    Extract --> Parse["CV Parser"]
    Parse --> Profile["Editable CV Profile"]
```

**Quy tắc upload:** nhận **một PDF** hoặc **1–5 ảnh PNG/JPG/JPEG**, không trộn hai loại trong một lần upload; tối đa **10 MB mỗi file**, **50 MB tổng cộng**. Với CV nhiều ảnh, hệ thống ghép theo thứ tự đã chọn trước khi xử lý. API trả **HTTP 202** và `task_id`; frontend theo dõi trạng thái qua `GET /api/v1/cvs/processing-tasks/{task_id}`. Worker lưu trạng thái, số lần thử lại và processing lease trong PostgreSQL.

### Bảo vệ và vòng đời dữ liệu CV

- CV mới có thời hạn lưu giữ cấu hình bằng `CV_RETENTION_DAYS` (mặc định 90 ngày). Hết hạn nghĩa là CV đủ điều kiện để purge; cần chạy lệnh purge theo lịch vận hành.
- CV Analysis, Career Advice và Job Matching không gửi khối thông tin cá nhân sang LLM. Cover Letter chỉ gửi họ tên để tạo chữ ký, không gửi email, số điện thoại, địa chỉ hoặc URL hồ sơ.
- Profile đầy đủ được gỡ khỏi trạng thái cuối của hội thoại và được nạp lại từ kho CV có kiểm tra ownership khi cần.
- Xóa CV đồng thời xóa file gốc, profile JSON, task/ownership, checkpoint hội thoại và dữ liệu replay của các hội thoại đã dùng CV đó. API trả danh sách hội thoại đã purge để frontend xóa cache IndexedDB/localStorage tương ứng.
- Lệnh dưới đây mặc định chỉ xem trước. Chỉ `--execute` mới xóa vĩnh viễn:

```bash
python -m app.cli purge-expired-cvs --limit 100
python -m app.cli purge-expired-cvs --limit 100 --execute
```

Mã nguồn không tự tuyên bố mã hóa at-rest. Môi trường production phải mã hóa volume/object storage và quản lý khóa bên ngoài ứng dụng; không lưu khóa mã hóa cạnh dữ liệu CV.

## 🗃 Pipeline dữ liệu tuyển dụng

Nguồn thu thập hiện được cấu hình gồm **Himalayas, Arbeitnow, TopDev, Remotive, Jobicy và ITViec**.

```mermaid
flowchart LR
    Sources["6 Job Sources"] --> Crawl["Airflow Crawling"]
    Crawl --> RawFile["Raw JSONL archive"]
    Crawl --> RawDB[("raw.job_records")]
    RawDB --> Normalize["Map, Normalize & Validate"]
    Normalize --> Skills["Skill taxonomy"]
    Skills --> Dedup["Content Hash & Dedup"]
    Dedup --> DB[("public.jobs")]
    DB --> Embed["BGE-M3 dense + sparse"]
    Embed --> Qdrant[("Qdrant")]
    DB --> DBT["dbt staging → marts + tests"]
    RawDB --> DBT
    Dedup --> Metrics["Daily Crawl Metrics"]
```

Pipeline ghi nhận `fetched`, `normalized`, `failed`, `inserted`, `updated`, `unchanged` và kiểm tra độ mới của dữ liệu. **150–200 job/ngày** là mục tiêu giám sát, không phải cam kết dữ liệu thực tế. Mỗi bản ghi nguồn có một point (vector `dense` + `sparse`) trong collection `jobs_bge_m3_v3`; thay đổi mô hình hoặc định dạng văn bản embedding cần cập nhật version tương ứng (`EMBEDDING_MODEL_VERSION`, `JOB_EMBEDDING_TEXT_VERSION`).

**Lớp raw (`raw.job_records`).** Mỗi payload gốc khác nhau của một job được lưu đúng một lần (append-only, unique theo `source, source_job_id, payload_hash`), song song với file JSONL. Nhờ đó có thể sửa mapper, normalizer hay taxonomy rồi xử lý lại toàn bộ dữ liệu **mà không phải crawl lại**.

**Skill taxonomy (`backend/app/data/skill_taxonomy.json`).** Nhãn "skills" từ nguồn được phân loại thành:
- *skill*: chuẩn hóa về tên chính thức, ví dụ `ReactJS` → `React`, `PostgreSql` → `PostgreSQL`;
- *category*: danh mục hoặc ngành như `Sales`, `Developer`, được chuyển sang `source_metadata.job_categories`;
- *ignored*: nhãn nhiễu như `Remote`, `Berlin`, `Fresher Accepted`;
- *unmapped*: giữ nguyên và liệt kê trong `mart_unmapped_skills` để bổ sung taxonomy.

Kỹ năng cũng được trích từ tiêu đề và mô tả bằng mẫu bảo thủ: `Go` chỉ khớp qua "golang"; `Excel`, `Agile`, `Spark` phân biệt hoa thường. Phiên bản taxonomy nằm trong `content_hash`, nên tăng `version` sẽ khiến lần chạy `reprocess-raw-jobs` tiếp theo cập nhật và index lại các job bị ảnh hưởng.

**dbt (`dbt/job_analytics`).** Python đảm nhận phần chuẩn hóa vận hành; dbt đảm nhận tầng phân tích trên `public.jobs` và `raw.job_records`:
- Staging views: `stg_jobs`, `stg_job_skills`, `stg_raw_job_records`.
- Marts: `mart_skill_demand`, `mart_salary_by_seniority`, `mart_source_quality`, `mart_daily_ingestion`, `mart_unmapped_skills`.
- Data tests: unique, not_null, accepted_values, relationships, khoảng lương hợp lệ, kiểm tra lineage raw → jobs.
- DAG `job_analytics_dbt` chạy `dbt source freshness` rồi `dbt build` lúc 01:15 mỗi ngày.

Các lệnh chạy từ thư mục `backend/`:

```bash
# Nạp lại job hiện có vào chỉ mục vector
python -m app.cli index-jobs --batch-size 100

# Nạp kho raw JSONL vào raw.job_records (idempotent)
python -m app.cli backfill-raw-jobs

# Xử lý lại raw → jobs sau khi sửa mapper/normalizer/taxonomy
python -m app.cli reprocess-raw-jobs --dry-run      # chỉ xem số job sẽ thay đổi
python -m app.cli reprocess-raw-jobs                # ghi và index lại job thay đổi
```

Chạy dbt trên máy (cần `pip install dbt-core dbt-postgres`, Postgres của jobs ở `localhost:5433`):

```bash
cd dbt/job_analytics
DBT_PASSWORD=... dbt build --project-dir . --profiles-dir .
DBT_PASSWORD=... dbt docs generate --project-dir . --profiles-dir .   # lineage graph
```

## 🧰 Công nghệ

| Thành phần | Stack |
| --- | --- |
| Backend & API | Python 3.12, FastAPI, Pydantic, SQLAlchemy, Alembic |
| LLM & Orchestration | LangChain, LangGraph, LangSmith |
| Persistence & Search | PostgreSQL, Qdrant, BAAI/bge-m3 |
| Document Processing | PyMuPDF, PaddleOCR |
| Data Engineering | Apache Airflow, dbt (dbt-postgres), JSONL + PostgreSQL raw layer |
| Frontend | HTML, CSS, Vanilla JavaScript, Fetch API, Vite |
| Development | Docker, Docker Compose, pytest |

## 📁 Cấu trúc dự án

```text
multi-agent-job-assistant/
├── backend/
│   ├── alembic/              # Database migrations
│   └── app/
│       ├── agents/           # Specialized agents
│       ├── api/              # REST endpoints
│       ├── core/             # Configuration / core utilities
│       ├── crawlers/         # Job ingestion
│       ├── database/         # Database integrations
│       ├── embeddings/       # Embedding pipeline
│       ├── graphs/           # LangGraph workflows
│       ├── llm/              # LLM integrations
│       ├── memory/           # Conversation state
│       ├── data/             # Skill taxonomy (skill_taxonomy.json)
│       ├── normalizers/      # Job + skill normalization
│       ├── prompts/          # Agent prompts
│       ├── repositories/     # Data access
│       ├── schemas/          # Pydantic schemas
│       ├── services/         # Business logic
│       └── vectorstores/     # Qdrant integration
├── airflow/
│   ├── dags/
│   └── docker-compose.yaml
├── dbt/
│   └── job_analytics/        # Analytics layer: staging, marts, data tests
├── frontend/
│   ├── src/
│   └── index.html
├── images/
└── README.md
```

## 🚀 Bắt đầu

### Yêu cầu

- **Docker + Docker Compose** nếu chạy bằng container.
- Hoặc **Python 3.12**, **Node.js/npm** và các dịch vụ phụ thuộc (như PostgreSQL, Qdrant) nếu chạy thủ công.
- Cấu hình API key và biến môi trường thích hợp. Không commit `.env` hoặc khóa truy cập.

### Cách 1 — Docker Compose (khuyến nghị cho môi trường development)

Tại thư mục gốc dự án, tạo `backend/.env.docker` theo cấu hình của môi trường rồi chạy:

```bash
docker compose up --build
```

Compose sử dụng các service hỗ trợ như `migrate`, `ocr-model-init`, `cv-worker` và volume chung `backend_storage`. Địa chỉ development theo cấu hình hiện tại:

| Dịch vụ | URL |
| --- | --- |
| Frontend | http://127.0.0.1:5173 |
| Backend API | http://127.0.0.1:8001 |
| Swagger UI | http://127.0.0.1:8001/docs |

Sau khi sửa cấu hình runtime, có thể khởi động lại các service ứng dụng:

```bash
docker compose restart backend cv-worker frontend
```

### Cách 2 — Chạy thủ công (Windows PowerShell)

**1. Backend**

```powershell
cd backend
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Chỉnh sửa backend/.env trước khi chạy
alembic upgrade head
uvicorn app.main:app --reload
```

Backend mặc định: `http://127.0.0.1:8000` · API docs: `http://127.0.0.1:8000/docs`.

**2. CV Worker** — mở terminal riêng trong `backend/` và kích hoạt môi trường Python:

```powershell
python -m app.cli cv-worker
# Hoặc xử lý một task rồi thoát:
python -m app.cli cv-worker --once
```

**3. Frontend** — mở terminal mới từ thư mục gốc:

```powershell
cd frontend
npm install
npm run dev
```

Frontend mặc định: `http://127.0.0.1:5173`.

> [!IMPORTANT]
> Với chế độ chạy thủ công, cần bảo đảm PostgreSQL, Qdrant và các cấu hình kết nối được thiết lập đúng trước khi khởi chạy. Mẫu `.env.example` trong repository là điểm tham chiếu cho các biến môi trường thực tế.

## Giới hạn hiện tại

- Giới hạn upload là một PDF hoặc tối đa năm ảnh, chưa hỗ trợ upload trộn.
- CV được lưu trên filesystem/volume backend; chưa chuyển sang object storage production.
- Purge theo thời hạn cần được scheduler của môi trường vận hành gọi định kỳ; repository chưa tự chạy lịch purge.
- Chưa có KMS/envelope encryption ở tầng ứng dụng; cần kết hợp mã hóa volume/object storage của hạ tầng production.
- Điểm matching và ranking cần được hiệu chỉnh bằng dữ liệu được gán nhãn.
- Kết quả tìm kiếm phụ thuộc chất lượng, metadata và độ mới của job đã thu thập/index.
- Snapshot cũ không tự cập nhật sau khi thuật toán thay đổi; cần tìm kiếm mới.
- Chưa có bộ kiểm thử và hệ thống đánh giá LLM tự động đầy đủ.

---

<div align="center">

**Multi-Agent Job Assistant** · AI Engineering × Data Engineering

</div>
