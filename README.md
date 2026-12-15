<div align="center">

# Multi-Agent Job Assistant

Chatbot hướng nghiệp chạy trên kiến trúc **multi-agent điều phối bằng LangGraph**. Người dùng nhắn tin tự nhiên, có thể đính kèm CV hoặc dán JD. Hệ thống tự hiểu yêu cầu, gọi đúng những agent cần thiết (đọc CV, tìm việc, so khớp, nhận xét CV, tư vấn lộ trình, viết thư ứng tuyển), kiểm duyệt chất lượng rồi trả về một câu trả lời hoàn chỉnh.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-API-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/Orchestration-LangGraph-1C3C3C)
![PostgreSQL](https://img.shields.io/badge/Database-PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![Qdrant](https://img.shields.io/badge/Vector_DB-Qdrant-DC244C)
![Airflow](https://img.shields.io/badge/Pipeline-Airflow-017CEE?logo=apacheairflow&logoColor=white)
![Docker](https://img.shields.io/badge/Container-Docker-2496ED?logo=docker&logoColor=white)

[**Hệ thống làm gì**](#1-hệ-thống-làm-gì) · [**Kiến trúc tổng thể**](#2-kiến-trúc-tổng-thể) · [**LangGraph**](#3-workflow-langgraph) · [**API**](#4-api) · [**Cài đặt**](#9-cài-đặt-và-chạy)

</div>

---

## 1. Hệ thống làm gì

Giao diện là một khung chat bình thường, **không có nút chọn chức năng**. Người dùng chỉ cần nhắn, việc quyết định chạy agent nào là của Orchestrator Agent. Một số ví dụ:

| Người dùng nhắn | Hệ thống làm |
| --- | --- |
| *(đính kèm CV, không nhắn gì)* | Nhận xét CV và gợi ý các công việc phù hợp, có điểm so khớp |
| "Tìm việc Python Backend ở Hà Nội" | Tìm việc bằng hybrid search; nếu đã có CV thì chấm điểm phù hợp từng việc |
| "CV của mình có hợp JD này không?" + JD dán vào | Phân tích JD, so khớp với CV, chỉ ra kỹ năng còn thiếu |
| "Lộ trình để trở thành Data Engineer" | Tìm JD thị trường, đối chiếu với CV, đề xuất kỹ năng và dự án nên làm |
| "Viết thư ứng tuyển cho việc thứ hai" | Lấy công việc J2 từ câu trả lời trước, viết thư và kiểm tra thư không bịa chi tiết ngoài CV |
| "Bạn làm được gì?" | Trả lời trực tiếp, không gọi agent nào |

Nếu yêu cầu thiếu đầu vào (muốn viết thư nhưng chưa có CV, muốn so khớp nhưng chưa có JD), hệ thống hỏi lại thay vì chạy agent vô ích. Một cuộc trò chuyện có nhiều lượt; lượt sau thừa hưởng CV, lịch sử và danh sách công việc của lượt trước.

Phía sau chatbot là một **pipeline dữ liệu tuyển dụng** (Airflow + dbt) thu thập việc làm từ 6 nguồn mỗi ngày, chuẩn hóa, loại trùng và đánh chỉ mục vector vào Qdrant để agent Job Search truy vấn.

> [!NOTE]
> Đây là dự án khóa luận đang phát triển. Điểm so khớp là kết quả của rubric có trọng số, **không phải xác suất trúng tuyển**.

---

## 2. Kiến trúc tổng thể

```mermaid
flowchart TB
    U(["Người dùng"]) --> FE

    subgraph L1["① Trình bày"]
        FE["Frontend · Vite + Vanilla JS<br/>khung chat · danh sách cuộc trò chuyện"]
    end

    subgraph L2["② Backend · FastAPI /api/v1 (JWT, ownership, Pydantic)"]
        CVAPI["CV API<br/>POST /cvs"]
        AAPI["Assistant API<br/>POST /assistant/messages<br/>GET /assistant/runs/{id}"]
        JAPI["Jobs API<br/>tìm việc trực tiếp"]
    end

    subgraph L3["③ Xử lý CV bất đồng bộ"]
        TASK[("Hàng đợi task<br/>PostgreSQL")]
        WORKER["cv-worker<br/>PyMuPDF / PaddleOCR → CV Parser (LLM)"]
        TASK --> WORKER
    end

    subgraph L4["④ Multi-agent · LangGraph"]
        SVC["RecommendationRunService<br/>chạy graph trong asyncio task nền"]
        subgraph G["Recommendation graph"]
            ORC{{"Orchestrator"}}
            WK["8 agent xử lý<br/>CV Parser · Candidate Profiler · Job Search · JD Parser<br/>Matching · CV Analyst · Career Advisor · Cover Letter"]
            REV["Reviewer"]
            FIN["Final Recommendation"]
            ORC <--> WK
            ORC --> REV
            REV -. feedback .-> WK
            REV --> FIN
            ORC -. kế hoạch rỗng .-> FIN
        end
        SVC --> G
    end

    subgraph L5["⑤ Hybrid Job Search"]
        QA["Query Analyzer (LLM)"]
        SQL["Bộ lọc có cấu trúc"]
        VEC["Dense + Sparse (BGE-M3)"]
        RANK["Hợp nhất · xếp hạng · khử trùng"]
        QA --> SQL & VEC --> RANK
    end

    subgraph L6["⑥ Pipeline dữ liệu · Airflow + dbt"]
        SRC["6 nguồn việc làm"] --> RAW["raw.job_records + JSONL"] --> NORM["Chuẩn hóa · skill taxonomy · loại trùng"] --> EMB["Embedding BGE-M3"]
        NORM --> DBT["dbt marts + data tests"]
    end

    PG[("PostgreSQL<br/>users · jobs · tasks")]
    QD[("Qdrant<br/>jobs_bge_m3_v3")]
    FS[("Storage<br/>file CV · CV profile JSON<br/>lượt chạy JSON")]
    LLM[["LLM gateway<br/>OpenAI / 9router"]]

    FE -->|"đính kèm CV"| CVAPI --> TASK
    FE -->|"gửi tin nhắn · poll 1,5 s"| AAPI --> SVC
    FE --> JAPI --> L5
    WORKER --> FS
    SVC --> FS
    WK --> L5
    WK --> FS
    SQL --> PG
    VEC --> QD
    NORM --> PG
    EMB --> QD
    G --> LLM
    WORKER --> LLM
    QA --> LLM
```

Hệ thống chia làm sáu khối:

1. **Frontend** ([frontend/src/features/assistant/](frontend/src/features/assistant/)): khung chat, tải CV, hiển thị tiến trình từng agent và kết quả dạng thẻ (việc làm, nhận xét CV, lộ trình, thư ứng tuyển). Phần "Cách hệ thống xử lý" dưới mỗi câu trả lời cho xem nhật ký tin nhắn giữa các agent.
2. **Backend API** ([backend/app/api/v1/](backend/app/api/v1/)): FastAPI, xác thực JWT, kiểm tra quyền sở hữu CV và cuộc trò chuyện.
3. **Xử lý CV bất đồng bộ**: CV được đọc ngay khi người dùng đính kèm, bởi container `cv-worker` (trích text gốc của PDF, OCR khi cần, rồi LLM chuyển thành CV profile có cấu trúc). Frontend chờ xong mới cho gửi tin nhắn, nên workflow chỉ cần nạp profile đã lưu.
4. **Multi-agent LangGraph** ([backend/app/graphs/recommendation/](backend/app/graphs/recommendation/)): trái tim của hệ thống, mô tả chi tiết ở [mục 3](#3-workflow-langgraph).
5. **Hybrid Job Search** ([backend/app/services/job_search.py](backend/app/services/job_search.py)): kết hợp lọc SQL trên PostgreSQL và truy xuất vector trên Qdrant.
6. **Pipeline dữ liệu** ([airflow/dags/](airflow/dags/), [dbt/job_analytics/](dbt/job_analytics/)): cung cấp dữ liệu việc làm cho khối 5.

### Hành trình của một tin nhắn

```mermaid
sequenceDiagram
    autonumber
    actor U as Người dùng
    participant FE as Frontend
    participant API as Assistant API
    participant S as RunService
    participant G as LangGraph
    participant ST as Storage

    U->>FE: Nhắn tin (± CV đã đính kèm)
    FE->>API: POST /assistant/messages {message, cv_id?, thread_id?}
    API->>S: tạo lượt chạy (run)
    S->>ST: nạp lịch sử thread · CV · danh sách J1..Jn của lượt trước
    S-->>FE: 202 Accepted + run_id
    S->>G: ainvoke(RecommendationState) trong task nền
    loop mỗi 1,5 giây
        FE->>API: GET /assistant/runs/{run_id}
        API-->>FE: kế hoạch · agent đang chạy · nhật ký tin nhắn
    end
    G-->>S: final_recommendation
    S->>ST: lưu lượt chạy (JSON, nhóm theo thread_id)
    FE->>API: GET /assistant/runs/{run_id}
    API-->>FE: status = completed + câu trả lời
    FE-->>U: Câu trả lời + thẻ kết quả
```

---

## 3. Workflow LangGraph

### 3.1 Ý tưởng

Workflow là một `StateGraph` theo mô hình **hub-and-spoke có cổng kiểm duyệt**:

- **Orchestrator** là trung tâm. Ở đầu lượt, nó dùng LLM phân tích tin nhắn thành các *mục tiêu* rồi lập *kế hoạch* (danh sách agent cần chạy). Sau đó nó giao việc cho từng agent theo kế hoạch.
- **8 agent xử lý** làm việc chuyên môn. Agent nào làm xong cũng báo kết quả về Orchestrator.
- **Reviewer** là cổng chất lượng. Khi kết quả chưa đạt, nó gửi **phản hồi (feedback)** thẳng về đúng agent gây ra vấn đề để làm lại.
- **Final Recommendation** tổng hợp kết quả của các agent thành câu trả lời cho người dùng.

Các agent không gọi nhau trực tiếp. Chúng giao tiếp qua **state dùng chung** và một **nhật ký tin nhắn** (`messages`) mà agent nào cũng ghi vào.

```mermaid
flowchart LR
    U(["Tin nhắn người dùng<br/>± CV, JD"]) --> O{{"Orchestrator<br/>phân tích yêu cầu · lập kế hoạch"}}
    O <-->|"TASK / RESULT"| W
    subgraph W["Agent xử lý · chỉ chạy agent có trong kế hoạch"]
        CVP["CV Parser"]
        CPA["Candidate Profiler"]
        JS["Job Search"]
        JDP["JD Parser"]
        M["Matching"]
        CVA["CV Analyst"]
        CA["Career Advisor"]
        CL["Cover Letter Writer"]
    end
    O -->|"hết kế hoạch"| R["Reviewer"]
    R --> Q{"Chất lượng đạt?"}
    Q -->|"CV thiếu thông tin"| CVP
    Q -->|"JD thiếu / quá ít việc"| JS
    Q -->|"Matching lỗi hoặc điểm mâu thuẫn"| M
    Q -->|"Thư có chi tiết không có trong CV"| CL
    Q -->|"Đạt"| F["Final Recommendation"]
    O -.->|"kế hoạch rỗng: câu hỏi chung<br/>hoặc thiếu đầu vào"| F
    F --> A(["Câu trả lời"])
```

### 3.2 Graph thực tế

Sơ đồ dưới đây lấy đúng danh sách node và cạnh trong [builder.py](backend/app/graphs/recommendation/builder.py). Cạnh nét đứt là cạnh có điều kiện (`add_conditional_edges`).

```mermaid
graph TD
    START([START]) --> orchestrator
    orchestrator -.-> cv_parser & candidate_profiler & job_search & jd_parser
    orchestrator -.-> matching & cv_analyst & career_advisor & cover_letter
    orchestrator -.-> reviewer
    orchestrator -.-> final_recommendation
    cv_parser & candidate_profiler & job_search & jd_parser --> orchestrator
    matching & cv_analyst & career_advisor & cover_letter --> orchestrator
    reviewer -.-> cv_parser & job_search & matching & cover_letter
    reviewer -.-> final_recommendation
    final_recommendation --> END([END])
```

| Cạnh | Loại | Hàm quyết định |
| --- | --- | --- |
| `START → orchestrator` | cố định | |
| `orchestrator → {8 worker, reviewer, final_recommendation}` | có điều kiện | `route_from_orchestrator` đọc `state["next_agent"]` |
| `worker → orchestrator` | cố định | mọi worker luôn báo về Orchestrator |
| `reviewer → {cv_parser, job_search, matching, cover_letter, final_recommendation}` | có điều kiện | `route_after_review` đọc `state["next_agent"]` |
| `final_recommendation → END` | cố định | |

Hai hàm routing ([routing.py](backend/app/graphs/recommendation/routing.py)) không tự suy luận gì; chúng chỉ ánh xạ `next_agent` (do Orchestrator hoặc Reviewer ghi vào state) sang tên node, và rơi về `final_recommendation` nếu giá trị không hợp lệ. Mọi quyết định nằm trong các agent.

### 3.3 State dùng chung

`RecommendationState` ([state.py](backend/app/graphs/recommendation/state.py)) là một `TypedDict`. Mỗi node đọc phần nó cần và trả về phần nó cập nhật.

| Nhóm | Trường | Ai ghi |
| --- | --- | --- |
| Đầu vào | `request`, `cv_id`, `history` (4 lượt gần nhất), `previous_jobs` (J1..Jn lượt trước) | RunService |
| Kế hoạch | `analysis` (mục tiêu, truy vấn, địa điểm, job được nhắc tới, phần thiếu), `plan`, `target_jobs` | Orchestrator |
| Điều phối | `messages` (nhật ký), `next_agent`, `completed_steps`, `steps_taken`, `revision_counts` | Orchestrator, Reviewer, mọi agent |
| Kết quả agent | `cv_profile`, `cv_completeness` · `candidate_profile` · `search_rounds`, `found_jobs` · `parsed_jobs` · `match_outcomes` · `cv_review` · `career_plan` · `cover_letter` · `agent_errors` | agent tương ứng |
| Kiểm duyệt | `reviews` | Reviewer |
| Đầu ra | `final_recommendation` | Final Recommendation |

### 3.4 Vai trò từng agent

| Node | Agent | Làm gì | Dùng LLM |
| --- | --- | --- | --- |
| `orchestrator` | [orchestrator_agent.py](backend/app/agents/orchestrator_agent.py) | Phân tích tin nhắn → mục tiêu → kế hoạch; giao bước tiếp theo | Có khi phân tích (structured output), dự phòng bằng quy tắc từ khóa; điều phối theo quy tắc |
| `cv_parser` | [cv_parser_agent.py](backend/app/agents/cv_parser_agent.py) | Nạp CV profile, đánh giá CV đủ các phần chưa; đọc lại tệp gốc khi Reviewer yêu cầu | Chỉ khi đọc lại |
| `candidate_profiler` | [candidate_profiler_agent.py](backend/app/agents/candidate_profiler_agent.py) | Suy ra vị trí, cấp độ, kỹ năng cốt lõi và 1–3 truy vấn tìm việc | Có |
| `job_search` | [job_search_agent.py](backend/app/agents/job_search_agent.py) | Vòng lặp kiểu ReAct trên hybrid search: tìm → xem kết quả → chấp nhận, viết lại truy vấn hoặc nới bộ lọc (tối đa 3 lần) | Có |
| `jd_parser` | [jd_parser_agent.py](backend/app/agents/jd_parser_agent.py) | Trích yêu cầu từ JD, đánh dấu JD đủ dữ liệu hay không | Không |
| `matching` | [job_matching_agent.py](backend/app/agents/job_matching_agent.py) | Chấm điểm CV với từng JD theo rubric, chạy song song, có cache | Có, mỗi việc một lời gọi |
| `cv_analyst` | [cv_analysis_agent.py](backend/app/agents/cv_analysis_agent.py) | Nhận xét chất lượng CV, điểm mạnh, điểm yếu, gợi ý sửa | Có |
| `career_advisor` | [career_advice_agent.py](backend/app/agents/career_advice_agent.py) | Lộ trình, kỹ năng thiếu, vị trí phù hợp, dự án nên làm (dựa trên JD thị trường vừa tìm) | Có |
| `cover_letter` | [cover_letter_agent.py](backend/app/agents/cover_letter_agent.py) | Viết thư ứng tuyển, kiểm tra mọi chi tiết đều có trong CV | Có |
| `reviewer` | [reviewer_agent.py](backend/app/agents/reviewer_agent.py) | Chạy 7 kiểm tra tự động, rồi LLM quyết định chấp nhận hay gửi lại | Có (tool calling), dự phòng bằng quy tắc |
| `final_recommendation` | [final_recommendation_agent.py](backend/app/agents/final_recommendation_agent.py) | Viết câu trả lời từ kết quả các agent; không đổi điểm và thứ hạng | Có, bỏ qua khi chỉ cần hỏi lại |

Mọi agent dùng LLM đều có **phương án dự phòng** khi LLM lỗi hoặc quá thời gian, và mỗi quyết định ghi rõ nguồn (`llm`, `rules`, `policy`, `fallback`).

### 3.5 Orchestrator: từ tin nhắn đến kế hoạch

LLM trả về 1–3 mục tiêu kèm truy vấn, địa điểm, vị trí mong muốn và các mã J được nhắc tới ("việc thứ hai" → J2). Mỗi mục tiêu cần một tập agent:

| Mục tiêu | Cần có | Agent trong kế hoạch | Thêm khi có CV |
| --- | --- | --- | --- |
| `recommend_jobs` | CV | CV Parser, Profiler, Job Search, JD Parser, Matching | |
| `search_jobs` | CV hoặc chủ đề | Job Search, JD Parser | CV Parser, Profiler, Matching |
| `match_job` | CV + JD | CV Parser, JD Parser, Matching | |
| `review_cv` | CV | CV Parser, CV Analyst | |
| `career_plan` | CV hoặc chủ đề | Job Search, JD Parser, Career Advisor | CV Parser, Profiler, Matching |
| `cover_letter` | CV + JD | CV Parser, JD Parser, Cover Letter Writer | |
| `general` | | không có, trả lời trực tiếp | |

Mục tiêu thiếu đầu vào bị bỏ khỏi kế hoạch và phần thiếu được ghi vào `missing_inputs`. Với nhiều mục tiêu, kế hoạch là **hợp các tập agent**, sắp theo thứ tự pipeline cố định và luôn kết thúc bằng Reviewer. Ví dụ "nhận xét CV và viết thư cho J2" cho kế hoạch:

```text
CV Parser → JD Parser → CV Analyst → Cover Letter Writer → Reviewer → Final
```

### 3.6 Điều phối và phụ thuộc dữ liệu

Sau khi lập kế hoạch, Orchestrator chọn bước tiếp theo là **bước đầu tiên trong kế hoạch chưa nằm trong `completed_steps`**. Mỗi bước khai báo nó đọc kết quả của bước nào (`STEP_DEPENDENCIES`):

| Bước | Phụ thuộc |
| --- | --- |
| Candidate Profiler | CV Parser |
| Job Search | Candidate Profiler |
| JD Parser | Job Search |
| Matching | CV Parser, JD Parser |
| CV Analyst | CV Parser |
| Career Advisor | Candidate Profiler, Matching |
| Cover Letter Writer | CV Parser, JD Parser |
| Reviewer | mọi bước khác |

Khi một bước bị Reviewer gửi làm lại, mọi bước phụ thuộc vào nó (trực tiếp hoặc gián tiếp) bị coi là **cũ** và chạy lại. Ví dụ Job Search tìm thêm việc thì JD Parser chỉ phân tích JD mới, Matching chỉ chấm việc chưa chấm; những việc đã chấm không tốn thêm lời gọi LLM.

### 3.7 Reviewer và vòng phản hồi

Reviewer chỉ kiểm tra kết quả của các agent có trong kế hoạch:

| Mã kiểm tra | Điều kiện | Gửi lại |
| --- | --- | --- |
| `cv_missing_sections` | CV thiếu kỹ năng, hoặc thiếu cả kinh nghiệm lẫn dự án, hoặc thiếu học vấn | CV Parser |
| `no_jobs_found` | Không tìm được việc nào | Job Search |
| `too_few_usable_jds` | Ít hơn 3 JD đủ dữ liệu | Job Search |
| `match_failed` | Có lần so khớp lỗi hoặc quá thời gian | Matching |
| `score_evidence_mismatch` | Độ tin cậy < 0,35; hoặc điểm ≥ 70 mà độ phủ yêu cầu < 0,4; hoặc điểm < 40 mà độ phủ ≥ 0,75 | Matching |
| `cover_letter_failed` | Không viết được thư (trừ lỗi cố định) | Cover Letter Writer |
| `cover_letter_ungrounded` | Thư có chi tiết không tìm thấy trong CV | Cover Letter Writer |

Trên nền các kiểm tra này, LLM chọn một trong hai tool `ApproveRecommendation` hoặc `RequestRevision`. Quyết định của LLM chỉ được dùng khi hợp lệ (agent nằm trong kế hoạch, còn lượt sửa, mã J ánh xạ được về job thật); nếu không, Reviewer dùng quyết định theo quy tắc. Agent nhận FEEDBACK dùng nội dung phản hồi để làm khác đi: CV Parser đọc lại tệp với prompt bổ sung, Job Search dùng truy vấn gợi ý và chỉ giữ việc mới, Matching bỏ cache và chấm lại, Cover Letter Writer viết lại thư.

Mỗi agent chỉ được gửi lại tối đa `recommendation_max_revisions` lần (mặc định 1). Hết lượt sửa, Reviewer chấp nhận kết quả hiện có và ghi các vấn đề còn lại thành lưu ý trong câu trả lời.

### 3.8 Nhật ký tin nhắn giữa các agent

Mỗi tin nhắn trong `messages` gồm số thứ tự, người gửi, người nhận, loại, nội dung, trạng thái, `reply_to` và dữ liệu kèm theo.

| Loại | Từ → đến | Ý nghĩa |
| --- | --- | --- |
| `TASK` | Người dùng → Orchestrator, Orchestrator → agent | Giao việc |
| `INFORM` | Orchestrator → người dùng | Kế hoạch: mục tiêu, agent sẽ chạy, phần thiếu |
| `RESULT` | Agent → Orchestrator | Báo kết quả, trạng thái `OK`, `LOW_QUALITY`, `NO_RESULTS`, `NEEDS_INPUT` hoặc `FAILED` |
| `FEEDBACK` | Reviewer → agent | Yêu cầu làm lại, kèm lý do, danh sách job hoặc truy vấn gợi ý |
| `FINAL` | Final Recommendation → người dùng | Câu trả lời cuối |

Ví dụ minh họa một cuộc trò chuyện hai lượt (dựng từ logic mã nguồn, các con số là giả định):

```mermaid
sequenceDiagram
    autonumber
    actor U as Người dùng
    participant O as Orchestrator
    participant CV as CV Parser
    participant P as Profiler
    participant S as Job Search
    participant JD as JD Parser
    participant M as Matching
    participant L as Cover Letter
    participant R as Reviewer
    participant F as Final
    Note over U,F: Lượt 1 · "Gợi ý việc Data Engineer ở Hà Nội" + CV
    U->>O: TASK
    O-->>U: INFORM · recommend_jobs, 6 bước
    O->>CV: TASK
    CV-->>O: RESULT · CV đủ các phần
    O->>P: TASK
    P-->>O: RESULT · Data Engineer, fresher
    O->>S: TASK
    S-->>O: RESULT · 10 việc
    O->>JD: TASK
    JD-->>O: RESULT · 6/10 JD đủ dữ liệu
    O->>M: TASK
    M-->>O: RESULT · chấm 5 việc
    O->>R: TASK
    R-->>O: RESULT · đạt
    F->>U: FINAL · J1..J5 kèm điểm và nhận định
    Note over U,F: Lượt 2 · "Viết thư ứng tuyển cho việc thứ hai"
    U->>O: TASK · kèm lịch sử và J1..J5
    O-->>U: INFORM · cover_letter cho J2, 4 bước
    O->>CV: TASK
    CV-->>O: RESULT
    O->>JD: TASK · chỉ J2
    JD-->>O: RESULT
    O->>L: TASK
    L-->>O: RESULT · 1 chi tiết không có trong CV
    O->>R: TASK
    R->>L: FEEDBACK · bỏ chi tiết không có trong CV
    L-->>O: RESULT · thư mới
    O->>R: TASK
    R-->>O: RESULT · đạt
    F->>U: FINAL · thư ứng tuyển cho J2
```

### 3.9 Hội thoại nhiều lượt

Mỗi tin nhắn tạo một **lượt chạy (run)** độc lập của graph; các lượt cùng `thread_id` là một cuộc trò chuyện. Graph không dùng checkpointer; ngữ cảnh được RunService dựng lại từ các lượt đã lưu:

- **Lịch sử**: 4 cặp hỏi–đáp gần nhất, để hiểu câu như "còn việc nào ở Đà Nẵng không?".
- **Công việc trước đó**: danh sách J1..Jn của câu trả lời gần nhất, để Orchestrator ánh xạ "việc thứ hai" về đúng tin tuyển dụng.
- **CV**: nếu tin nhắn mới không kèm CV, lượt mới dùng CV đã gửi trước đó trong cuộc trò chuyện.

### 3.10 Bảo đảm workflow luôn dừng

| Lớp giới hạn | Giá trị |
| --- | --- |
| Số lần gửi lại mỗi agent | 1 (`recommendation_max_revisions`) |
| Số bước điều phối của Orchestrator | 30 |
| `recursion_limit` của LangGraph | 120 |
| Timeout mỗi lượt chạy | 900 giây (`recommendation_run_timeout_seconds`) |
| Timeout một lô Matching | 180 giây |
| Số lần tìm của Job Search | 3 |

### 3.11 Đọc code ở đâu

```text
backend/app/
├── graphs/recommendation/
│   ├── state.py      # RecommendationState
│   ├── builder.py    # khai báo node, cạnh, compile graph
│   ├── routing.py    # route_from_orchestrator, route_after_review
│   └── nodes.py      # hàm của từng node: gọi agent, ghi state và nhật ký
├── agents/           # logic từng agent (orchestrator, reviewer, worker, final)
├── prompts/          # prompt của từng agent
├── schemas/recommendation.py   # PipelineAgent, mục tiêu, tin nhắn, kết quả
└── services/recommendation.py  # RecommendationRunService: chạy nền, lưu lượt, dựng ngữ cảnh
```

> [!NOTE]
> Thư mục [backend/app/graphs/conversation/](backend/app/graphs/conversation/) chứa **graph hội thoại thế hệ trước** (Intent Analysis → Planner → Router, có Human Review cho cover letter, lưu checkpoint), cùng endpoint `/api/v1/conversation`. Graph này vẫn được giữ cho các script đánh giá thực nghiệm; giao diện chat hiện tại không dùng.

---

## 4. API

Tài liệu đầy đủ ở Swagger UI (`/docs`). Các endpoint chính của chatbot:

| Endpoint | Mô tả |
| --- | --- |
| `POST /api/v1/assistant/messages` `{message, cv_id?, thread_id?}` | Tạo lượt chạy, trả **202** ngay. Không có `thread_id` thì mở cuộc trò chuyện mới |
| `GET /api/v1/assistant/runs/{run_id}` | Trạng thái (`queued` / `running` / `completed` / `failed`), kế hoạch, tiến trình từng agent, nhật ký tin nhắn, câu trả lời |
| `GET /api/v1/assistant/threads` | Danh sách cuộc trò chuyện gần nhất |
| `GET /api/v1/assistant/threads/{thread_id}` | Toàn bộ các lượt của một cuộc trò chuyện |
| `DELETE /api/v1/assistant/threads/{thread_id}` | Xóa cuộc trò chuyện |
| `POST /api/v1/cvs` · `GET /api/v1/cvs/processing-tasks/{task_id}` | Tải CV và theo dõi tác vụ đọc CV |
| `/api/v1/jobs` | Tìm việc trực tiếp |
| `/api/v1/auth` | Đăng ký, đăng nhập (JWT) |

Lỗi đáng chú ý: `422 EMPTY_MESSAGE` (không có tin nhắn lẫn CV), `409 CV_NOT_READY` (CV đang xử lý), `409 ASSISTANT_BUSY` (mỗi người dùng chỉ có một lượt chạy cùng lúc). Lượt thất bại có mã `RUN_TIMEOUT`, `RUN_FAILED`, `RUN_CANCELLED` hoặc `RUN_INTERRUPTED`.

---

## 5. Tìm kiếm và chấm điểm phù hợp

### Hybrid Search

Job Search lọc theo trường có cấu trúc trên **PostgreSQL** (địa điểm, cấp độ, kỹ năng, hình thức làm việc, lương…) và truy xuất ngữ nghĩa trên **Qdrant**, hợp nhất theo `job_id`, khử trùng và xếp hạng. Khi Qdrant không khả dụng, hệ thống fallback về PostgreSQL.

Mỗi job trong Qdrant có hai vector sinh từ cùng một lần chạy **BGE-M3**: `dense` (ngữ nghĩa, cosine) và `sparse` (trọng số từ vựng, mạnh với từ khóa hiếm như "Golang", "K8s"). Cách hợp nhất chọn bằng `VECTOR_FUSION_MODE`: `dense`, `sparse`, `linear` (mặc định, `0,7 × cosine + 0,3 × sparse tương đối`) hoặc `rrf`. Đổi chế độ không cần index lại.

```text
Final Score = 0.60 × Semantic + 0.30 × Keyword + 0.10 × Freshness
```

Các trọng số là baseline, cần kiểm chứng bằng `Recall@K`, `nDCG@K` trên tập truy vấn có nhãn.

### Job Matching

| Tiêu chí | Trọng số |
| --- | ---: |
| Kỹ năng kỹ thuật | 40% |
| Kinh nghiệm | 25% |
| Dự án | 15% |
| Học vấn | 10% |
| Ngoại ngữ và chứng chỉ | 10% |

Tiêu chí không áp dụng được loại ra và trọng số được chuẩn hóa lại. Final Recommendation đưa ra nhận định cho từng việc: **nên ứng tuyển ngay** (≥ 70 và không thiếu yêu cầu bắt buộc), **ứng tuyển sau khi bổ sung** (≥ 50), **thử thách lớn** (≥ 35), **chưa phù hợp** (< 35).

---

## 6. Xử lý CV

```mermaid
flowchart LR
    Upload["PDF / 1–5 ảnh"] --> Validate["Kiểm tra định dạng, dung lượng"]
    Validate --> Queue["HTTP 202 + task_id"]
    Queue --> Worker["cv-worker"]
    Worker --> Extract["Text gốc PDF / OCR PaddleOCR"]
    Extract --> Parse["CV Parser (LLM)"]
    Parse --> Profile["CV profile có cấu trúc"]
```

- Nhận **một PDF** hoặc **1–5 ảnh PNG/JPG**, không trộn; tối đa 10 MB mỗi file, 50 MB tổng cộng.
- Worker lưu trạng thái, số lần thử lại và processing lease trong PostgreSQL.
- Các agent phân tích không gửi thông tin liên hệ cá nhân sang LLM; Cover Letter chỉ gửi họ tên để ký thư.
- CV có thời hạn lưu `CV_RETENTION_DAYS` (mặc định 90 ngày). Xóa CV đồng thời xóa file gốc, profile, task và các cuộc trò chuyện đã dùng CV đó. Lệnh purge mặc định chỉ xem trước:

```bash
python -m app.cli purge-expired-cvs --limit 100            # xem trước
python -m app.cli purge-expired-cvs --limit 100 --execute  # xóa thật
```

---

## 7. Pipeline dữ liệu tuyển dụng

Nguồn: **Himalayas, Arbeitnow, TopDev, Remotive, Jobicy, ITViec**.

```mermaid
flowchart LR
    Sources["6 nguồn"] --> Crawl["Airflow crawl"]
    Crawl --> RawFile["Raw JSONL"]
    Crawl --> RawDB[("raw.job_records")]
    RawDB --> Normalize["Map · chuẩn hóa · validate"]
    Normalize --> Skills["Skill taxonomy"]
    Skills --> Dedup["Content hash · loại trùng"]
    Dedup --> DB[("public.jobs")]
    DB --> Embed["BGE-M3 dense + sparse"]
    Embed --> Qdrant[("Qdrant")]
    DB --> DBT["dbt staging → marts + tests"]
    RawDB --> DBT
    Dedup --> Metrics["Metrics hằng ngày"]
```

- **Lớp raw** lưu mỗi payload gốc đúng một lần (append-only), nên có thể sửa mapper, normalizer hay taxonomy rồi xử lý lại toàn bộ **mà không phải crawl lại**.
- **Skill taxonomy** ([skill_taxonomy.json](backend/app/data/skill_taxonomy.json)) chuẩn hóa tên kỹ năng (`ReactJS` → `React`), tách nhãn danh mục, bỏ nhãn nhiễu và liệt kê nhãn chưa ánh xạ trong `mart_unmapped_skills`.
- **dbt** ([dbt/job_analytics/](dbt/job_analytics/)) dựng các mart `mart_skill_demand`, `mart_salary_by_seniority`, `mart_source_quality`, `mart_daily_ingestion` kèm data tests; DAG `job_analytics_dbt` chạy 01:15 mỗi ngày.
- Collection Qdrant hiện tại: `jobs_bge_m3_v3`.

Lệnh vận hành (chạy trong `backend/`):

```bash
python -m app.cli index-jobs --batch-size 100     # index lại job vào Qdrant
python -m app.cli backfill-raw-jobs               # nạp JSONL vào raw.job_records
python -m app.cli reprocess-raw-jobs --dry-run    # xem số job sẽ thay đổi
python -m app.cli reprocess-raw-jobs              # xử lý lại raw → jobs và index
```

---

## 8. Công nghệ

| Thành phần | Stack |
| --- | --- |
| Backend & API | Python 3.12, FastAPI, Pydantic, SQLAlchemy, Alembic |
| LLM & điều phối | LangGraph, LangChain, LangSmith; OpenAI-compatible API (mặc định `gpt-5-mini`) |
| Lưu trữ & tìm kiếm | PostgreSQL, Qdrant, BAAI/bge-m3 |
| Xử lý tài liệu | PyMuPDF, PaddleOCR |
| Data engineering | Apache Airflow, dbt-postgres |
| Frontend | HTML, CSS, Vanilla JavaScript, Vite |
| Phát triển | Docker Compose |

### Cấu trúc dự án

```text
multi-agent-job-assistant/
├── backend/
│   ├── alembic/              # migration
│   └── app/
│       ├── agents/           # 11 agent của workflow
│       ├── api/v1/           # REST endpoints (assistant, cvs, jobs, auth, conversation)
│       ├── graphs/
│       │   ├── recommendation/   # graph multi-agent hiện tại
│       │   └── conversation/     # graph hội thoại cũ
│       ├── prompts/          # prompt từng agent
│       ├── schemas/          # Pydantic schemas
│       ├── services/         # nghiệp vụ: run service, job search, matching, CV…
│       ├── crawlers/ normalizers/ embeddings/ vectorstores/  # dữ liệu việc làm
│       └── core/ database/ repositories/ llm/ memory/
├── airflow/                  # DAG + compose cho Postgres, Qdrant, Airflow
├── dbt/job_analytics/        # tầng phân tích
├── frontend/                 # chatbot Vite
└── docker-compose.yaml       # backend, cv-worker, frontend
```

---

## 9. Cài đặt và chạy

### Yêu cầu

- Docker + Docker Compose.
- API key của LLM (OpenAI hoặc gateway tương thích) đặt trong file env. **Không commit `.env`**.

### Bước 1. Hạ tầng dữ liệu (PostgreSQL, Qdrant, Airflow)

PostgreSQL chứa dữ liệu việc làm và Qdrant được khởi động từ compose của Airflow:

```bash
cd airflow
docker compose up -d
```

| Dịch vụ | Địa chỉ |
| --- | --- |
| PostgreSQL (jobs) | `localhost:5433` |
| Qdrant | http://localhost:6333 |
| Airflow UI | http://localhost:8080 |

### Bước 2. Ứng dụng (backend, cv-worker, frontend)

Tạo `backend/.env.docker` (tham khảo `backend/.env.example`), các container kết nối hạ tầng ở bước 1 qua `host.docker.internal`. Tại thư mục gốc:

```bash
docker compose up --build
```

Compose chạy thêm `migrate` (Alembic) và `ocr-model-init` (tải model OCR) trước khi bật ứng dụng.

| Dịch vụ | Địa chỉ |
| --- | --- |
| Frontend | http://127.0.0.1:5173 |
| Backend API | http://127.0.0.1:8001 |
| Swagger UI | http://127.0.0.1:8001/docs |

Sau khi sửa cấu hình runtime:

```bash
docker compose restart backend cv-worker frontend
```

### Chạy thủ công (Windows PowerShell)

```powershell
# Backend
cd backend
python -m venv venv; .\venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env      # rồi chỉnh sửa
alembic upgrade head
uvicorn app.main:app --reload     # http://127.0.0.1:8000

# CV worker (terminal khác, trong backend/)
python -m app.cli cv-worker

# Frontend (terminal khác)
cd frontend; npm install; npm run dev
```

### Cấu hình workflow chính

Trong [config.py](backend/app/core/config.py):

| Tham số | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `llm_provider`, `llm_model` | `openai`, `gpt-5-mini` | Nhà cung cấp và model LLM |
| `recommendation_reviewer_mode` | `llm_always` | `llm_always`, `llm_on_issue` (chỉ gọi LLM khi có lỗi) hoặc `rules` |
| `recommendation_max_revisions` | 1 | Số lần mỗi agent có thể bị gửi lại |
| `recommendation_max_matches` | 5 | Số việc tìm được tối đa đem so khớp |
| `recommendation_min_usable_jds` | 3 | Số JD đủ dữ liệu tối thiểu |
| `recommendation_run_timeout_seconds` | 900 | Thời gian tối đa một lượt |
| `job_search_agent_max_searches` | 3 | Số lần tìm tối đa của Job Search |

---

## 10. Giới hạn hiện tại

- Chưa có đánh giá end-to-end với LLM thật cho workflow chatbot; độ chính xác phân loại yêu cầu tiếng Việt của Orchestrator chưa được đo.
- Reviewer kiểm tra chất lượng kết quả, không kiểm tra kế hoạch có đúng ý người dùng hay không. Orchestrator hiểu nhầm thì người dùng phải nhắn lại.
- Không có streaming; câu trả lời hiện khi Final xong, trước đó chỉ thấy tiến trình agent.
- Trạng thái lượt đang chạy nằm trong bộ nhớ một process (uvicorn 1 worker); khởi động lại server giữa chừng thì lượt đó thành `RUN_INTERRUPTED`.
- Lọc địa điểm có dấu (ví dụ "Đà Nẵng") còn lỗi, nên địa điểm hiện được nối vào truy vấn thay vì dùng bộ lọc thành phố.
- Matching dễ chạm timeout khi chấm nhiều việc song song.
- CV lưu trên filesystem/volume, chưa có object storage và mã hóa ở tầng ứng dụng; lịch purge cần scheduler bên ngoài.
- Trọng số xếp hạng và matching cần hiệu chỉnh bằng dữ liệu có nhãn.

## Tài liệu thêm

- [docs/architecture-as-is.md](docs/architecture-as-is.md): kiến trúc của thiết kế trước (graph hội thoại cũ).

---

<div align="center">

**Multi-Agent Job Assistant** · AI Engineering × Data Engineering

</div>
