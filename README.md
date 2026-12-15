<div align="center">

# Multi-Agent Job Assistant

Chatbot hướng nghiệp chạy trên **hệ multi-agent điều phối bằng LangGraph**. Người dùng nhắn tin tự nhiên, có thể đính kèm CV, dán JD, hoặc **phản biện câu trả lời trước**. Bảy agent (Orchestrator, CV Agent, Job Search, Matching, Career Advisor, Cover Letter Writer, Reviewer) tự quyết định hành động bằng LLM, hỏi nhau khi thiếu bằng chứng, đề nghị nhau làm lại và kiểm duyệt chéo trước khi trả lời.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-API-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/Orchestration-LangGraph-1C3C3C)
![PostgreSQL](https://img.shields.io/badge/Database-PostgreSQL-4169E1?logo=postgresql&logoColor=white)
![Qdrant](https://img.shields.io/badge/Vector_DB-Qdrant-DC244C)
![Airflow](https://img.shields.io/badge/Pipeline-Airflow-017CEE?logo=apacheairflow&logoColor=white)
![Docker](https://img.shields.io/badge/Container-Docker-2496ED?logo=docker&logoColor=white)

[**Hệ thống làm gì**](#1-hệ-thống-làm-gì) · [**Kiến trúc**](#2-kiến-trúc-tổng-thể) · [**Multi-agent**](#3-hệ-multi-agent-trên-langgraph) · [**Use case**](#37-các-use-case-trao-đổi-giữa-agent) · [**Phản biện**](#38-phản-biện-từ-người-dùng) · [**API**](#4-api) · [**Cài đặt**](#9-cài-đặt-và-chạy) · [**Kiểm thử**](#10-kiểm-thử)

</div>

---

## 1. Hệ thống làm gì

Giao diện là một khung chat bình thường, **không có nút chọn chức năng**. Người dùng chỉ cần nhắn; Orchestrator Agent quyết định cần agent nào. Một số ví dụ:

| Người dùng nhắn | Hệ thống làm |
| --- | --- |
| *(đính kèm CV, không nhắn gì)* | Nhận xét CV và gợi ý các công việc phù hợp, có điểm so khớp |
| "Tìm việc Python Backend ở Hà Nội" | Tìm việc bằng hybrid search; nếu đã có CV thì chấm điểm phù hợp từng việc |
| "CV của mình có hợp JD này không?" + JD dán vào | Phân tích JD, so khớp với CV, chỉ ra kỹ năng còn thiếu |
| "Lộ trình để trở thành Data Engineer" | Hỏi Job Search số tin tuyển dụng theo từng kỹ năng, xếp ưu tiên kỹ năng theo nhu cầu thị trường |
| "Nếu theo ngành này thì 5 năm nữa sẽ thế nào?" | Career Advisor dùng tool thị trường: xu hướng tỷ lệ tin theo tháng, phân bổ cấp bậc, lương. Trả lời bằng số liệu kèm giới hạn dữ liệu; phần về nhiều năm tới ghi rõ là nhận định |
| "Viết thư ứng tuyển cho việc thứ hai" | Lấy công việc J2 từ câu trả lời trước, viết thư, nhờ CV Agent kiểm chứng mọi chi tiết trong thư. Người dùng đọc, sao chép và bấm **Duyệt** để chốt bản thư |
| "Viết thư cho việc J2" (khi thư cho J2 đã được duyệt) | Orchestrator giữ nguyên bản đã duyệt và hỏi lại; chỉ viết bản mới khi người dùng nói rõ ("viết lại thư…") |
| "Tôi có làm Kubernetes mà, sao J1 chỉ 60 điểm?" | **Phản biện**: Matching nhờ CV Agent tìm bằng chứng; có thì chấm lại và đồng ý, không có thì giải thích vì sao chưa đồng ý |
| "Tôi chỉ muốn việc remote, mấy việc này không hợp" | **Phản biện**: Job Search tìm lại theo ý người dùng, bỏ các việc vừa bị phản đối |
| "Bạn làm được gì?" | Trả lời trực tiếp, không gọi agent nào |

Nếu yêu cầu thiếu đầu vào (muốn viết thư nhưng chưa có CV, muốn so khớp nhưng chưa có JD), hệ thống hỏi lại thay vì chạy agent vô ích. Nếu kết quả còn yếu mà các agent không tự cải thiện được nữa (việc phù hợp nhất dưới 50 điểm, không đủ tin tuyển dụng dùng được, CV thiếu một phần), hoặc lượt chạy dừng vì chạm giới hạn số bước, câu trả lời vẫn hiện kết quả hiện có, nói rõ giới hạn và kết thúc bằng **một câu hỏi** để người dùng định hướng lượt sau (mở rộng địa điểm, đổi vị trí, bổ sung CV…). Một cuộc trò chuyện có nhiều lượt; lượt sau thừa hưởng CV, lịch sử, danh sách công việc, câu trả lời của lượt trước (để người dùng có thể phản biện) và các thư ứng tuyển đã được duyệt.

Phía sau chatbot là một **pipeline dữ liệu tuyển dụng** (Airflow + dbt) thu thập việc làm từ 6 nguồn mỗi ngày, chuẩn hóa, loại trùng và đánh chỉ mục vector vào Qdrant để Job Search Agent truy vấn.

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
        WORKER["cv-worker<br/>PyMuPDF / PaddleOCR → CV Extractor (LLM)"]
        TASK --> WORKER
    end

    subgraph L4["④ Multi-agent · LangGraph"]
        SVC["RecommendationRunService<br/>chạy graph trong asyncio task nền"]
        subgraph G["Recommendation graph"]
            ORC{{"Orchestrator"}}
            WK["5 agent chuyên môn<br/>CV Agent · Job Search · Matching<br/>Career Advisor · Cover Letter Writer"]
            REV["Reviewer"]
            ORC <-->|"TASK / RESULT"| WK
            WK -.->|"QUERY / ANSWER"| WK
            ORC --> REV
            REV -. FEEDBACK .-> WK
            REV -.->|"QUERY / ANSWER"| WK
            REV --> ORC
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

1. **Frontend** ([frontend/src/features/assistant/](frontend/src/features/assistant/)): khung chat, tải CV, hiển thị tiến trình từng agent, các cuộc trao đổi giữa agent (ai hỏi ai, trả lời gì), phản hồi của agent với ý kiến phản biện, và kết quả dạng thẻ (việc làm, nhận xét CV, lộ trình kèm nhu cầu thị trường, thư ứng tuyển kèm nút **Sao chép** và **Duyệt**). Phần "Cách hệ thống xử lý" dưới mỗi câu trả lời cho xem toàn bộ nhật ký tin nhắn giữa các agent.
2. **Backend API** ([backend/app/api/v1/](backend/app/api/v1/)): FastAPI, xác thực JWT, kiểm tra quyền sở hữu CV và cuộc trò chuyện.
3. **Xử lý CV bất đồng bộ**: CV được đọc ngay khi người dùng đính kèm, bởi container `cv-worker` (trích text gốc của PDF, OCR khi cần, rồi LLM chuyển thành CV profile có cấu trúc). Frontend chờ xong mới cho gửi tin nhắn, nên workflow chỉ cần nạp profile đã lưu.
4. **Multi-agent LangGraph** ([backend/app/graphs/recommendation/](backend/app/graphs/recommendation/), [backend/app/agents/](backend/app/agents/)): trái tim của hệ thống, mô tả chi tiết ở [mục 3](#3-hệ-multi-agent-trên-langgraph).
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
    S->>ST: nạp lịch sử thread · CV · J1..Jn và câu trả lời của lượt trước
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

## 3. Hệ multi-agent trên LangGraph

### 3.1 Thế nào mới được gọi là agent

Một thành phần chỉ gọi LLM một lần (trích CV, chấm điểm một cặp CV–JD, viết nháp thư) **chưa được coi là agent**. Trong hệ thống, những thành phần đó là *tool* ([backend/app/tools/](backend/app/tools/)) và agent gọi chúng. Một thành phần chỉ được gọi là agent khi đạt đủ bốn tiêu chí dưới đây. Tiêu chí 2–4 được cài đặt chung trong vòng lặp `run_tool_loop` ([base.py](backend/app/agents/base.py)) và kiểm tra bằng test. Riêng Job Search có vòng lặp riêng theo cùng nguyên tắc ([job_search_agent.py](backend/app/agents/job_search_agent.py)): lần tìm đầu chạy đúng theo yêu cầu, sau đó LLM chọn `SearchJobs` (tìm lại với truy vấn hoặc bộ lọc khác) hay `FinishSearch` (chọn lần tìm sẽ dùng), tối đa `job_search_agent_max_searches` lần; LLM lỗi thì dùng kết quả lần tìm đầu.

| # | Tiêu chí | Cài đặt | Test |
| --- | --- | --- | --- |
| 1 | **Mục tiêu**: sở hữu một mục tiêu và tự đánh giá đã đạt hay chưa | Mỗi agent báo RESULT với trạng thái `OK`, `LOW_QUALITY`, `NO_RESULTS`, `NEEDS_INPUT` hoặc `FAILED` | `rw_01`, `agent_01` |
| 2 | **Quyết định**: LLM chọn hành động tiếp theo bằng tool call mỗi khi có từ hai lựa chọn trở lên | `run_tool_loop` gắn (`bind_tools`) các hành động *đang hợp lệ* cho LLM. Chỉ còn một lựa chọn thì luật quyết định, không tốn lời gọi LLM | `loop_01`–`loop_03`, `orch_03` |
| 3 | **Hành động**: hành động là tool hoặc tin nhắn tới agent khác | `ToolSpec`: hành động có hàm `run` được thực hiện rồi trả về observation; hành động không có `run` kết thúc lượt. `AskCVAgent` (của Matching, Cover Letter Writer và Reviewer), `RequestNewSearch`, `CheckMarketDemand`, `RequestRevision`, `AskUserToClarify` là tin nhắn tới agent khác hoặc tới người dùng; `SearchCV`, `CheckDemandTrend`, `CheckRoleLadder`, `CheckSalary`, `InspectMatch`, `InspectJob` là tool | `agent_01`–`agent_09`, `test_market_insights` |
| 4 | **Vòng lặp**: quan sát kết quả của từng hành động rồi quyết định lại, trong giới hạn số bước | Observation quay về LLM dưới dạng `ToolMessage`. Ở bước cuối chỉ còn hành động kết thúc lượt, nên vòng lặp luôn dừng | `loop_01`, `loop_06`–`loop_08` |

Khi không có LLM, hoặc LLM lỗi, trả lời không có tool call hợp lệ, hay chọn hành động không nằm trong danh sách, thì luật của agent (`policy`) quyết định từ đó trở đi (`loop_04`). Một hành động đúng cú pháp nhưng không thực hiện được (mã việc không tồn tại, hết lượt hỏi) bị từ chối bằng `ActionRejected`, và lời từ chối trở thành observation để LLM chọn lại (`loop_05`, `agent_02`). Hành động kết thúc lượt cũng có thể được kiểm tra trước khi chấp nhận (`ToolSpec.check`), ví dụ Reviewer chọn gửi lại một agent không còn lượt sửa: LLM thấy lý do bị từ chối và chọn lại; nếu đã ở bước cuối thì luật kết thúc lượt (`loop_07`, `loop_08`, `agent_07`). Mỗi bước ghi **nguồn quyết định** vào nhật ký: `llm` (LLM chọn), `policy` (chỉ một lựa chọn hoặc không cấu hình LLM) hay `fallback` (LLM hỏng, luật thay thế). Nhờ vậy có thể kiểm chứng LLM thực sự đã quyết định ở bước nào.

| Thành phần | Loại | Vì sao |
| --- | --- | --- |
| Orchestrator, CV Agent, Job Search, Matching, Career Advisor, Cover Letter Writer, Reviewer | **Agent** | Đạt đủ 4 tiêu chí |
| CV Extractor, Candidate Profiler, CV Quality Assessor, CV Search, JD Parser, Match Scorer, Career Plan Writer, Cover Letter Drafter, Market Insights, Answer Composer | **Tool** | Làm một việc (một lời gọi LLM hoặc theo luật), không tự quyết định bước tiếp theo |

### 3.2 Bảy agent

| Agent | Mục tiêu | Hành động LLM chọn (tool call) | Tool sử dụng |
| --- | --- | --- | --- |
| **Orchestrator** ([orchestrator_agent.py](backend/app/agents/orchestrator_agent.py)) | Trả lời đúng yêu cầu, chỉ dùng các agent cần thiết | Phân tích tin nhắn thành mục tiêu (structured output). Tại điểm rẽ nhánh: `HandoffToAgent(agent)` hoặc `FinishWorkflow` | Answer Composer |
| **CV Agent** ([cv_agent.py](backend/app/agents/cv_agent.py)) | Hồ sơ CV đáng tin cho các agent khác, trả lời câu hỏi về CV bằng trích dẫn | Khi nhận việc: `RereadCV(focus)` / `AcceptProfile`. Khi bị hỏi: `SearchCV(terms)` / `RereadCV` / `AnswerQuestion` | CV Extractor, CV Search, Candidate Profiler, CV Quality Assessor |
| **Job Search** ([job_search_agent.py](backend/app/agents/job_search_agent.py)) | Tin tuyển dụng phục vụ yêu cầu (và CV, nếu có) | `SearchJobs(query, filters)` / `FinishSearch(attempt)`, tối đa 3 lần tìm. Trả lời câu hỏi nhu cầu thị trường của Career Advisor | Hybrid search, JD Parser |
| **Matching** ([matching_agent.py](backend/app/agents/matching_agent.py)) | Điểm phù hợp đáng tin: điểm thấp không phải do bỏ sót bằng chứng hay do tìm sai việc | `AskCVAgent(job, requirement)` / `RequestNewSearch(query)` / `FinishMatching` | Match Scorer, JD Parser |
| **Career Advisor** ([career_advisor_agent.py](backend/app/agents/career_advisor_agent.py)) | Lộ trình kỹ năng và triển vọng nghề nghiệp dựa trên CV và số liệu thị trường | `CheckMarketDemand(skills)` (hỏi Job Search) / `CheckDemandTrend(role)` / `CheckRoleLadder(role)` / `CheckSalary(role)` / `WritePlan(priority_skills)`, tối đa 2 vai trò mỗi lượt | Market Insights, Career Plan Writer |
| **Cover Letter Writer** ([cover_letter_writer_agent.py](backend/app/agents/cover_letter_writer_agent.py)) | Thư ứng tuyển chỉ nêu những gì CV chứng minh được | `AskCVAgent(claim, terms)` / `ReviseLetter(instructions)` / `FinishLetter` | Cover Letter Drafter |
| **Reviewer** ([reviewer_agent.py](backend/app/agents/reviewer_agent.py)) | Không kết quả nào đến người dùng khi còn lỗi sửa được, và không kết quả yếu nào đến người dùng mà không kèm cách cải thiện | Xem trước khi quyết: `InspectMatch(job)` / `InspectJob(job)` / `CheckRequestFit` / `InspectCoverLetter` / `AskCVAgent(question, terms)`. Kết thúc lượt: `RequestRevision(target, …)` / `AskUserToClarify(question)` / `ApproveRecommendation`, tối đa 4 bước | 7 kiểm tra tự động ([mục 3.9](#39-reviewer-và-vòng-phản-hồi)) |

LLM của CV Agent chỉ thấy *dàn ý* CV (danh sách kỹ năng, chức danh, tên dự án), nên muốn trả lời câu hỏi nó phải gọi `SearchCV`, và câu trả lời chỉ được trích những đoạn mà lần tìm thực sự trả về (`agent_03`). Kỹ năng tìm thấy trong nội dung CV nhưng thiếu trong danh sách kỹ năng được bổ sung vào hồ sơ (`uc1c`).

### 3.3 Graph thực tế

Sơ đồ lấy đúng các node và cạnh trong [builder.py](backend/app/graphs/recommendation/builder.py). Cạnh nét đứt là cạnh có điều kiện (`add_conditional_edges`).

```mermaid
graph TD
    START([START]) --> orchestrator
    orchestrator -.-> cv_agent & job_search & matching & career_advisor & cover_letter
    orchestrator -.-> reviewer
    orchestrator -.-> compose_answer
    cv_agent & job_search & matching & career_advisor & cover_letter --> orchestrator
    reviewer -.-> cv_agent & job_search & matching & cover_letter
    reviewer -.-> orchestrator
    compose_answer --> END([END])
```

| Cạnh | Loại | Hàm quyết định |
| --- | --- | --- |
| `START → orchestrator` | cố định | |
| `orchestrator → {5 agent chuyên môn, reviewer, compose_answer}` | có điều kiện | `route_from_orchestrator` đọc `state["next_agent"]` |
| `agent chuyên môn → orchestrator` | cố định | mọi agent luôn báo về Orchestrator |
| `reviewer → {cv_agent, job_search, matching, cover_letter, orchestrator}` | có điều kiện | `route_after_review` đọc `state["next_agent"]` |
| `compose_answer → END` | cố định | Orchestrator tổng hợp câu trả lời bằng tool Answer Composer |

Hai hàm routing ([routing.py](backend/app/graphs/recommendation/routing.py)) không tự suy luận; chúng chỉ ánh xạ `next_agent` (do Orchestrator hoặc Reviewer quyết định) sang tên node. Mọi quyết định nằm trong các agent.

Có hai kiểu trao đổi trực tiếp giữa agent **không đi qua cạnh của graph**. Câu hỏi (QUERY) như Matching hỏi CV Agent, Cover Letter Writer hỏi CV Agent, Reviewer hỏi CV Agent, Career Advisor hỏi Job Search được trả lời ngay bên trong node của agent hỏi, vì agent hỏi cần câu trả lời để quyết định bước tiếp. Đề nghị làm lại (FEEDBACK) giữa hai agent, như Matching đề nghị Job Search tìm lại, thì được ghi vào nhật ký và chờ Orchestrator quyết định chuyển hay không. Cả hai kiểu đều được ghi vào nhật ký tin nhắn và hiển thị trên giao diện.

### 3.4 State dùng chung

`RecommendationState` ([state.py](backend/app/graphs/recommendation/state.py)) là một `TypedDict`, đóng vai trò *blackboard*: mỗi node đọc phần nó cần và trả về phần nó cập nhật.

| Nhóm | Trường | Ai ghi |
| --- | --- | --- |
| Đầu vào | `run_id`, `request`, `cv_id`, `history` (4 lượt gần nhất), `previous_jobs` (J1..Jn lượt trước), `previous_result` (câu trả lời trước), `approved_letters` (thư người dùng đã duyệt) | RunService |
| Kế hoạch | `analysis` (mục tiêu, truy vấn, job được nhắc tới, phần bị phản biện, kỹ năng người dùng khẳng định, có yêu cầu viết lại thư đã duyệt không, phần thiếu), `plan`, `target_jobs` | Orchestrator |
| Điều phối | `messages` (nhật ký), `next_agent`, `completed_steps`, `steps_taken`, `revision_counts`, `handled_requests`, `request_counts`, `retry_counts`, `finish_reason`, `stop_reason` (`completed` / `early` / `step_budget`) | Orchestrator, Reviewer, mọi agent |
| Kết quả agent | `cv_profile`, `cv_completeness`, `candidate_profile`, `cv_review` · `search_rounds`, `found_jobs`, `parsed_jobs` · `match_outcomes` · `career_plan`, `market_demand`, `market_outlook` · `cover_letter`, `cover_letter_job` · `agent_errors` | agent tương ứng |
| Phản biện | `critique_responses` (phán quyết của agent với ý kiến người dùng) | agent bị phản biện |
| Kiểm duyệt | `reviews` | Reviewer |
| Đầu ra | `final_recommendation` | Orchestrator (Answer Composer) |

### 3.5 Orchestrator: từ tin nhắn đến kế hoạch

LLM của Orchestrator trả về 1–3 mục tiêu kèm truy vấn, địa điểm, vị trí mong muốn và các mã J được nhắc tới ("việc thứ hai" → J2). Với phản biện, nó trả thêm phần bị phản biện, nội dung phản biện và các kỹ năng người dùng khẳng định. LLM lỗi thì luật từ khóa phân tích thay. Mỗi mục tiêu cần một tập agent:

| Mục tiêu | Cần có | Agent trong kế hoạch | Thêm khi có CV |
| --- | --- | --- | --- |
| `recommend_jobs` | CV | CV Agent, Job Search, Matching | |
| `search_jobs` | CV hoặc chủ đề | Job Search | CV Agent, Matching |
| `match_job` | CV + JD | CV Agent, Matching | |
| `review_cv` | CV | CV Agent | |
| `career_plan` | CV hoặc chủ đề | Job Search, Career Advisor | CV Agent, Matching |
| `cover_letter` | CV + JD | CV Agent, Cover Letter Writer | |
| `critique` | câu trả lời trước | agent đã tạo ra kết quả bị phản biện ([mục 3.8](#38-phản-biện-từ-người-dùng)) | |
| `general` | | không có, trả lời trực tiếp | |

Mục tiêu thiếu đầu vào bị bỏ khỏi kế hoạch và phần thiếu được ghi vào `missing_inputs`. `cover_letter` cho một việc mà người dùng đã duyệt thư cũng bị bỏ, với `missing_inputs = [letter_rewrite]`, trừ khi tin nhắn nói rõ muốn bản mới ([mục 3.11.1](#3111-duyệt-thư-ứng-tuyển)). Không có CV thì CV Agent và Matching bị bỏ. Với nhiều mục tiêu, kế hoạch là **hợp các tập agent**, sắp theo thứ tự CV Agent → Job Search → Matching → Career Advisor → Cover Letter Writer, và luôn kết thúc bằng Reviewer. Ví dụ "nhận xét CV và viết thư cho J2" cho kế hoạch:

```text
CV Agent → Cover Letter Writer → Reviewer → (Orchestrator tổng hợp câu trả lời)
```

### 3.6 Điều phối: kế hoạch và các điểm rẽ nhánh

Sau mỗi báo cáo, Orchestrator lập danh sách **lựa chọn hợp lệ** (`build_options`):

| Lựa chọn | Có khi |
| --- | --- |
| `request` | Một agent vừa đề nghị agent khác làm lại (FEEDBACK giữa hai agent), agent nhận nằm trong kế hoạch và cặp agent này chưa dùng hết `agent_max_peer_requests` |
| `step` | Còn bước trong kế hoạch có đủ dữ liệu đầu vào (bảng phụ thuộc bên dưới) |
| `retry` | Agent vừa báo `FAILED` và còn lượt thử lại (`agent_max_retries`) |
| `finish` | Hết kế hoạch, hoặc kết quả vừa báo `NO_RESULTS` / `FAILED`. Khi đã dùng hết `orchestrator_max_steps`, đây là lựa chọn duy nhất |

Chỉ khi có **từ hai lựa chọn trở lên**, LLM của Orchestrator mới được hỏi, bằng tool `HandoffToAgent(agent)` hoặc `FinishWorkflow`, kèm lý do của từng lựa chọn. Khi chỉ có một lựa chọn (đi tiếp theo kế hoạch), luật quyết định và không tốn lời gọi LLM. Lựa chọn nằm ngoài danh sách bị bỏ và luật quyết định thay (`uc7c`). Khi từ chối một đề nghị, Orchestrator gửi INFORM cho agent đề nghị kèm lý do. Đặt `orchestrator_mode = "rules"` để tắt LLM ở bước này (`uc7d`).

Mỗi bước chỉ chạy khi các bước nó phụ thuộc (trong kế hoạch) đã xong:

| Bước | Phụ thuộc |
| --- | --- |
| CV Agent | |
| Job Search | CV Agent |
| Matching | CV Agent, Job Search |
| Career Advisor | CV Agent, Job Search, Matching |
| Cover Letter Writer | CV Agent |
| Reviewer | mọi bước khác |

Khi một bước phải làm lại (theo Reviewer hoặc theo đề nghị của agent khác), mọi bước phụ thuộc vào nó bị coi là **cũ** và chạy lại. Ví dụ Job Search tìm thêm việc thì Matching chỉ chấm các việc mới; việc đã chấm không tốn thêm lời gọi LLM.

### 3.7 Các use case trao đổi giữa agent

Các use case dưới đây đều chạy trên graph thật với LLM giả lập theo kịch bản. Mỗi use case có test riêng trong [test_agent_interactions.py](backend/tests/graph/test_agent_interactions.py).

| UC | Trao đổi | Khi nào xảy ra | Kết quả | Test |
| --- | --- | --- | --- | --- |
| **UC1** | Matching ⇄ CV Agent | Một việc bị chấm thiếu yêu cầu, LLM của Matching chọn `AskCVAgent` | CV Agent tìm trong CV (nhiều cách viết, có thể đọc lại tệp). Có bằng chứng thì Matching chấm lại việc đó với bằng chứng; không có thì giữ điểm | `uc1`, `uc1b`, `uc1c` |
| **UC2** | Matching → Job Search, qua Orchestrator | Điểm cao nhất dưới `matching_low_fit_threshold` (60), Matching chọn `RequestNewSearch` | Orchestrator chuyển đề nghị (Job Search tìm theo truy vấn gợi ý, chỉ giữ việc mới, Matching chấm việc mới) hoặc từ chối kèm lý do | `uc2`, `uc2b`, `uc2c` |
| **UC3** | Career Advisor ⇄ Job Search | Trước khi viết lộ trình, Career Advisor chọn `CheckMarketDemand` | Job Search đếm số tin yêu cầu từng kỹ năng; lộ trình ưu tiên kỹ năng thị trường cần nhiều hơn | `uc3`, `agent_04` |
| **UC3b** | Career Advisor dùng tool thị trường | Người dùng hỏi triển vọng ("5 năm nữa thế nào", "có nên theo", lương, thăng tiến) | LLM của Career Advisor chọn tool cần thiết: xu hướng theo tháng, phân bổ cấp bậc, lương. Lộ trình và câu trả lời chỉ trích số liệu của tool, kèm giới hạn dữ liệu, và ghi rõ phần nói về nhiều năm tới là nhận định ([mục 3.7.1](#371-tool-thị-trường-của-career-advisor)) | `uc3b`, `test_market_insights` |
| **UC4** | Cover Letter Writer ⇄ CV Agent | Bản nháp có chi tiết không tìm thấy trong CV | Writer hỏi CV Agent về chi tiết đó, rồi viết lại thư: bỏ chi tiết không có bằng chứng, dùng bằng chứng CV Agent xác nhận | `uc4`, `uc4b`, `agent_05` |
| **UC5** | Người dùng → agent bị phản biện | Người dùng không đồng ý với câu trả lời trước | Agent kiểm chứng và trả lời đồng ý / đồng ý một phần / chưa đồng ý, kèm bằng chứng ([mục 3.8](#38-phản-biện-từ-người-dùng)) | `uc5a`–`uc5h`, `rw_15` |
| **UC6** | Reviewer → agent | Kết quả chưa đạt một trong 7 kiểm tra, hoặc LLM của Reviewer xem chi tiết (`InspectMatch`, `CheckRequestFit`…) và thấy cần làm lại | Agent làm lại theo phản hồi, các bước sau chạy lại, Reviewer kiểm tra lần nữa ([mục 3.9](#39-reviewer-và-vòng-phản-hồi)) | `rw_07`–`rw_10`, `agent_06`, `agent_07` |
| **UC6b** | Reviewer ⇄ CV Agent | Trong lượt kiểm duyệt, LLM của Reviewer nghi một yêu cầu bị chấm thiếu hoặc một chi tiết trong thư, chọn `AskCVAgent` | CV Agent tìm trong CV và trả lời kèm trích dẫn; Reviewer dựa vào đó để duyệt hoặc gửi lại | `uc6b`, `agent_08` |
| **UC6c** | Reviewer → người dùng | Kết quả còn yếu và không agent nào cải thiện được nữa (hết lượt sửa, hoặc kho việc không có việc hợp hơn) | Reviewer chọn `AskUserToClarify`: kết quả vẫn được hiện, kèm một câu hỏi cho người dùng ([mục 3.9.1](#391-kết-quả-yếu-và-khi-chạm-giới-hạn)) | `rw_10`, `rw_10b`, `agent_09` |
| **UC7** | Orchestrator ⇄ agent thất bại | Một agent báo `FAILED` | LLM của Orchestrator chọn thử lại, bỏ qua để đi tiếp, hay dừng và trả lời | `uc7`–`uc7d` |

Ví dụ UC1 và UC2 trong cùng một lượt (các con số là giả định):

```mermaid
sequenceDiagram
    autonumber
    participant O as Orchestrator
    participant CV as CV Agent
    participant S as Job Search
    participant M as Matching
    participant R as Reviewer
    O->>M: TASK · chấm các việc vừa tìm được
    Note over M: Match Scorer: J1 = 55, thiếu Kubernetes<br/>LLM chọn AskCVAgent(J1, Kubernetes)
    M->>CV: QUERY · CV có thể hiện Kubernetes không? (J1)
    Note over CV: SearchCV(Kubernetes), tool thử cả alias k8s<br/>không thấy · LLM chọn AnswerQuestion
    CV-->>M: ANSWER · CV không có bằng chứng
    Note over M: giữ 55 · điểm cao nhất dưới 60<br/>LLM chọn RequestNewSearch
    M-->>O: RESULT · LOW_QUALITY
    M->>S: FEEDBACK · đề nghị tìm theo Backend Python
    Note over O: lựa chọn: chuyển đề nghị hoặc sang Reviewer<br/>LLM chọn HandoffToAgent(job_search)
    O->>S: TASK · theo đề nghị của Matching
    S-->>O: RESULT · 4 việc mới
    O->>M: TASK · chấm 4 việc mới
    M-->>O: RESULT · OK
    O->>R: TASK
    R-->>O: RESULT · đạt
```

Ví dụ UC3, Career Advisor hỏi nhu cầu thị trường trước khi xếp ưu tiên:

```mermaid
sequenceDiagram
    autonumber
    participant O as Orchestrator
    participant S as Job Search
    participant C as Career Advisor
    O->>C: TASK · lập lộ trình Data Engineer
    Note over C: kỹ năng còn thiếu: AWS, Kubernetes<br/>LLM chọn CheckMarketDemand
    C->>S: QUERY · có bao nhiêu tin yêu cầu AWS, Kubernetes?
    S-->>C: ANSWER · Kubernetes 12 việc, AWS 3 việc
    Note over C: LLM chọn WritePlan(Kubernetes, AWS)
    C-->>O: RESULT · lộ trình ưu tiên Kubernetes, AWS
```

#### 3.7.1 Tool thị trường của Career Advisor

Câu hỏi kiểu "nếu tôi theo ngành này thì 5 năm nữa sẽ như thế nào" là câu hỏi nghiên cứu thị trường. Career Advisor có ba tool chỉ đọc trên bảng `jobs` ([market_insights.py](backend/app/tools/market_insights.py), SQL ở [postgres_market_stats.py](backend/app/repositories/postgres_market_stats.py)). Một tin thuộc một vai trò khi tiêu đề khớp tên vai trò. Tên vai trò bỏ chữ chỉ cấp bậc, tên tiếng Việt được đổi sang cách viết của tin (ví dụ "kỹ sư dữ liệu" thành "data engineer"), và developer/engineer được coi là một.

| Tool | Đọc gì | Cách tính |
| --- | --- | --- |
| `CheckDemandTrend(role)` | Tỷ lệ tin của vai trò trên tổng tin đăng mỗi tháng | Dùng tỷ lệ thay cho số tin vì lượng tin crawl mỗi tháng chênh nhau nhiều. Bỏ các tháng có dưới 100 tin trong toàn kho. So tỷ lệ gộp của nửa sau với nửa đầu: gấp từ 1,25 lần trở lên là tăng, giảm còn 1/1,25 trở xuống là giảm, còn lại là đi ngang. Dưới 3 tháng hoặc dưới 20 tin thì chưa kết luận |
| `CheckRoleLadder(role)` | Số tin theo cấp bậc (intern → director) và kỹ năng hay gặp ở mỗi cấp | Tỷ lệ tính trên các tin có ghi cấp bậc; số tin không ghi cấp bậc được nêu riêng |
| `CheckSalary(role)` | Lương ghi trong tin theo cấp bậc | Trung vị và p25–p75 của điểm giữa khoảng lương, tách theo tiền tệ và kỳ trả, không quy đổi, mỗi nhóm cần từ 3 tin |

Ví dụ với vai trò data engineer trên dữ liệu dev, tính đến 2026-12-15:

- Có 111 tin.
- Tỷ lệ tin tăng từ 1,0% (2026-08) lên 1,5% (2026-12), nên xu hướng là "tăng".
- 57% số tin ghi cấp bậc là senior, và tin senior hay đòi hỏi Python, SQL, ETL, Spark.
- Lương trung vị là 144.050 USD/năm, tính từ 18 tin có ghi lương.

Mỗi tool tự ghi lại **giới hạn của số liệu** để agent và người dùng cùng thấy:

- dữ liệu chỉ gồm khoảng 5 tháng;
- chỉ khoảng 1/4 số tin có ghi lương, và phần lớn là lương quốc tế, không phải VND;
- khoảng 1/3 số tin không ghi cấp bậc;
- rất ít tin cho intern, fresher và junior.

Tool chỉ đếm, không dự đoán. Prompt của Career Advisor, của Career Plan Writer và của bước tổng hợp câu trả lời đều yêu cầu chỉ trích con số của tool và ghi rõ mọi điều nói về nhiều năm tới là nhận định.

```mermaid
sequenceDiagram
    autonumber
    participant O as Orchestrator
    participant C as Career Advisor
    participant T as Tool thị trường (bảng jobs)
    participant W as Career Plan Writer
    O->>C: TASK · "nếu theo data engineer thì 5 năm nữa thế nào?"
    Note over C: LLM chọn CheckDemandTrend(data engineer)
    C->>T: tỷ lệ tin mỗi tháng
    T-->>C: 1,0% → 1,5%, xu hướng tăng · chỉ 5 tháng dữ liệu
    Note over C: LLM chọn CheckRoleLadder(data engineer)
    C->>T: tin theo cấp bậc
    T-->>C: senior 57%, kỹ năng Python, SQL, ETL, Spark
    Note over C: LLM chọn WritePlan(Spark, Airflow)
    C->>W: số liệu + giới hạn + "chỉ trích số liệu, dự đoán là nhận định"
    C-->>O: RESULT · lộ trình, Số liệu thị trường: data engineer (111 tin)
```

Không có LLM thì luật quyết định: câu hỏi có "năm nữa", "tương lai", "triển vọng" chạy tool xu hướng và cấp bậc; có "lương", "thu nhập" chạy tool lương. Vai trò lấy theo tên người dùng nêu, nếu không có thì theo vị trí CV phù hợp nhất. Giao diện hiển thị cột tỷ lệ theo tháng, thanh tỷ lệ theo cấp bậc, bảng lương và các giới hạn ngay trong phần lộ trình.

Mỗi agent chỉ hỏi CV Agent tối đa `agent_max_cv_questions` lần một lượt (Reviewer một lần), và mỗi cặp agent chỉ được Orchestrator chuyển tối đa `agent_max_peer_requests` đề nghị, nên các cuộc trao đổi luôn kết thúc.

### 3.8 Phản biện từ người dùng

Sau một câu trả lời, người dùng có thể không đồng ý: "tôi có Kubernetes mà", "tôi chỉ muốn làm remote", "tôi muốn theo data chứ không học Java". Orchestrator nhận ra đây là phản biện (mục tiêu `critique`), xác định phần bị phản biện, rồi gửi tin nhắn CRITIQUE tới **agent đã tạo ra kết quả đó**. Agent nhận không mặc nhiên đồng ý. Nó kiểm chứng ý kiến bằng bằng chứng, rồi trả lời bằng tin ANSWER (`reply_to` trỏ về tin CRITIQUE) với một trong ba phán quyết: **đồng ý** (`accepted`), **đồng ý một phần** (`partial`) hoặc **chưa đồng ý** (`rejected`), kèm lý do và bằng chứng đã kiểm tra.

| Phần bị phản biện | Agent trả lời | Cách kiểm chứng | Đồng ý khi | Không đồng ý (hoặc chỉ một phần) khi |
| --- | --- | --- | --- | --- |
| `job_fit` (điểm, yêu cầu thiếu) | Matching | Hỏi CV Agent về từng kỹ năng người dùng nêu, chấm lại việc với bằng chứng tìm được | CV Agent tìm thấy bằng chứng và điểm tăng | CV không có bằng chứng: giữ điểm, nêu rõ kỹ năng chưa thấy trong CV |
| `job_preference` (loại việc) | Job Search | Tìm lại theo ý người dùng (không dùng truy vấn suy ra từ CV), bỏ các việc vừa bị phản đối | Tìm được việc mới | Kho việc làm chưa có tin phù hợp hơn: đồng ý một phần, gợi ý nới điều kiện |
| `cv_review` (nhận xét CV) | CV Agent | Đánh giá lại CV có tính đến ý kiến, tìm các kỹ năng người dùng nêu trong CV | Điểm mới cao hơn điểm cũ ít nhất 3 | Điểm không đổi: nêu điểm yếu chính, cho biết CV có ghi kỹ năng được nêu hay không |
| `career_plan` (lộ trình) | Career Advisor | Hỏi Job Search số tin tuyển dụng của hướng người dùng chọn | Mọi kỹ năng người dùng chọn có từ 3 tin trở lên | Có kỹ năng dưới 3 tin: đồng ý một phần, giữ thêm kỹ năng thị trường cần |
| `cover_letter` (thư) | Cover Letter Writer | Hỏi CV Agent về từng chi tiết người dùng muốn thêm vào thư | Mọi chi tiết có bằng chứng, thư được viết lại | Chi tiết không có trong CV bị từ chối, đề nghị bổ sung vào CV trước |

Orchestrator chỉ coi một tin nhắn là phản biện khi cuộc trò chuyện đã có câu trả lời để phản biện. Một câu như "còn việc nào ở Sài Gòn không?" là yêu cầu tìm việc mới, không phải phản biện (`uc5h`, `orch_04`). Khi một vòng sau trong cùng lượt (ví dụ Reviewer gửi Job Search tìm lại) tìm ra kết quả tốt hơn, agent trả lời lại phản biện với phán quyết mới. Trên giao diện, phần **"Phản hồi ý kiến của bạn"** đứng trước nội dung trả lời, mỗi thẻ có phán quyết và bằng chứng đã kiểm tra; khi đang chạy, khung tiến trình cho biết ý kiến đã được chuyển tới agent nào.

```mermaid
sequenceDiagram
    autonumber
    actor U as Người dùng
    participant O as Orchestrator
    participant CV as CV Agent
    participant M as Matching
    participant R as Reviewer
    Note over U,R: Lượt trước: J1 được 60 điểm, thiếu Kubernetes
    U->>O: TASK · Tôi có làm Kubernetes mà, sao J1 chỉ 60 điểm?
    O-->>U: INFORM · critique (job_fit) · CV Agent → Matching → Reviewer
    U-)M: CRITIQUE · khẳng định có Kubernetes (J1)
    O->>CV: TASK · chuẩn bị hồ sơ CV
    CV-->>O: RESULT · OK
    O->>M: TASK · chấm J1
    M->>CV: QUERY · CV có thể hiện Kubernetes không? (J1)
    Note over CV: SearchCV(Kubernetes) · thấy trong mô tả dự án
    CV-->>M: ANSWER · có, kèm trích dẫn CV
    Note over M: chấm lại J1 với bằng chứng: 60 → 82
    M-->>O: RESULT · OK
    M-->>U: ANSWER · đồng ý, điểm J1 tăng từ 60 lên 82
    O->>R: TASK
    R-->>O: RESULT · đạt
    O->>U: FINAL · phản hồi ý kiến + câu trả lời
```

### 3.9 Reviewer và vòng phản hồi

Reviewer chỉ kiểm tra kết quả của các agent có trong kế hoạch:

| Mã kiểm tra | Điều kiện | Gửi lại |
| --- | --- | --- |
| `cv_missing_sections` | CV thiếu kỹ năng, hoặc thiếu cả kinh nghiệm lẫn dự án, hoặc thiếu học vấn | CV Agent (đọc lại tệp) |
| `no_jobs_found` | Không tìm được việc nào | Job Search |
| `too_few_usable_jds` | Ít hơn 3 JD đủ dữ liệu | Job Search |
| `match_failed` | Có lần so khớp lỗi hoặc quá thời gian | Matching |
| `score_evidence_mismatch` | Độ tin cậy < 0,35; hoặc điểm ≥ 70 mà độ phủ yêu cầu < 0,4; hoặc điểm < 40 mà độ phủ ≥ 0,75 | Matching |
| `cover_letter_failed` | Không viết được thư (trừ lỗi cố định) | Cover Letter Writer |
| `cover_letter_ungrounded` | Thư có chi tiết không tìm thấy trong CV | Cover Letter Writer |

Kết quả các kiểm tra chỉ là điểm xuất phát. Reviewer chạy cùng vòng lặp `run_tool_loop` như các agent khác, tối đa `reviewer_max_steps` bước (mặc định 4): LLM xem những gì nó nghi ngờ, quan sát kết quả rồi mới quyết định.

| Tool | Reviewer thấy gì | Dùng khi |
| --- | --- | --- |
| `InspectMatch(job)` | Từng yêu cầu của một việc đã chấm: đáp ứng / một phần / thiếu, có bắt buộc không, bằng chứng trong CV, kết quả kiểm tra nhất quán | Điểm có vẻ quá cao hoặc quá thấp so với bằng chứng, hoặc trước khi gửi Matching chấm lại |
| `InspectJob(job)` | Kỹ năng, các yêu cầu đã tách, vấn đề dữ liệu, đoạn đầu mô tả của một tin | Nghi một việc không hợp yêu cầu |
| `CheckRequestFit` | Bao nhiêu tin đã tìm có cùng vị trí hoặc ít nhất hai kỹ năng chính của ứng viên | Nghi Job Search tìm lệch yêu cầu |
| `InspectCoverLetter` | Nội dung thư, bằng chứng CV được trích, các cảnh báo | Có viết thư |
| `AskCVAgent(question, terms)` | Câu trả lời của CV Agent kèm trích dẫn (một câu hỏi mỗi lượt) | Nghi một yêu cầu bị chấm thiếu hoặc một chi tiết trong thư |

Rồi LLM kết thúc lượt bằng một trong ba tool: `RequestRevision(target, …)` gửi lại một agent, `AskUserToClarify(question)` hỏi người dùng ([mục 3.9.1](#391-kết-quả-yếu-và-khi-chạm-giới-hạn)), hoặc `ApproveRecommendation`. Chỉ những hành động hợp lệ mới được đưa cho LLM: `RequestRevision` chỉ có khi còn agent được gửi lại (agent có trong kế hoạch và còn lượt sửa; Job Search và Matching có thể bị gửi lại dù 7 kiểm tra đều đạt, nếu LLM thấy cần sau khi xem chi tiết, còn CV Agent và Cover Letter Writer chỉ bị gửi lại khi kiểm tra của chúng không đạt), `AskUserToClarify` chỉ có khi kết quả yếu. `RequestRevision` được kiểm tra trước khi chấp nhận (agent nằm trong kế hoạch, còn lượt sửa, mã J ánh xạ được về việc đã chấm); sai thì LLM nhận lý do và chọn lại (`agent_07`). Không có LLM, hoặc LLM lỗi, thì Reviewer dùng quyết định theo luật (ưu tiên lỗi ở phía trước: CV, rồi tìm việc, rồi so khớp, rồi thư). Mỗi bước và những gì Reviewer đã xem được ghi vào RESULT/FEEDBACK của nó (`decisions`, `checks`).

Agent nhận FEEDBACK dùng nội dung phản hồi để làm khác đi: CV Agent đọc lại tệp với trọng tâm được chỉ ra, Job Search dùng truy vấn gợi ý và chỉ giữ việc mới, Matching chấm lại, Cover Letter Writer viết lại thư. Mỗi agent chỉ bị gửi lại tối đa `recommendation_max_revisions` lần (mặc định 1).

#### 3.9.1 Kết quả yếu và khi chạm giới hạn

Hết lượt sửa không có nghĩa là kết quả đã tốt. Reviewer coi kết quả là **yếu** khi còn một lỗi trong 7 kiểm tra, hoặc khi việc phù hợp nhất chỉ đạt dưới 50 điểm (điểm thấp mà khớp với bằng chứng là điểm đúng, nhưng vẫn là kết quả kém với người dùng). Khi đó vòng lặp không quay thêm vòng nữa mà Reviewer hỏi người dùng: LLM viết câu hỏi qua `AskUserToClarify`, hoặc luật viết theo vấn đề quan trọng nhất:

| Vấn đề còn lại | Câu hỏi theo luật (rút gọn) |
| --- | --- |
| CV thiếu một phần | Bổ sung phần đó rồi gửi lại CV, hoặc kể ngắn gọn trong tin nhắn |
| Không có hoặc quá ít tin dùng được | Mở rộng tiêu chí: địa điểm khác, việc remote, vị trí gần hơn |
| Việc phù hợp nhất dưới 50 điểm | Tìm vị trí sát kinh nghiệm hiện có hơn, hay giữ hướng này và bổ sung kỹ năng còn thiếu |
| Thư có chi tiết không có trong CV | Xác nhận chi tiết đó đúng, hay bỏ khỏi thư |
| So khớp lỗi hoặc đáng ngờ | Có muốn chấm lại các việc đó không |

Câu hỏi được ghi thành tin `QUERY` từ Reviewer tới người dùng, RESULT của Reviewer có trạng thái `NEEDS_INPUT`, và câu hỏi được gắn vào cuối câu trả lời dưới dạng chữ thường ("**Để kết quả tốt hơn:** …"), không phải nút bấm. Phần này do code gắn vào sau khi LLM viết câu trả lời, nên không bị LLM bỏ sót. Tin nhắn trả lời của người dùng là một lượt mới, hiểu được nhờ lịch sử hội thoại.

Orchestrator cũng ghi lại vì sao lượt chạy dừng (`stop_reason`): `completed` khi mọi bước trong kế hoạch đã xong, `early` khi dừng sớm vì một bước báo không có kết quả dùng được, `step_budget` khi dùng hết `orchestrator_max_steps`. Với `early` và `step_budget`, câu trả lời có thêm một lưu ý về phần chưa xong (và nếu Reviewer chưa kịp chạy thì nói rõ kết quả chưa được kiểm tra chất lượng lần cuối). Câu hỏi khi đó do chính luật của Reviewer viết dựa trên kết quả hiện có (`rw_10c`). Kết quả là `FinalRecommendation` có thêm hai trường `limitations` và `follow_up_question`.

### 3.10 Nhật ký tin nhắn giữa các agent

Mỗi tin nhắn trong `messages` gồm số thứ tự, người gửi, người nhận, loại, nội dung, trạng thái, `reply_to` (tin được trả lời) và dữ liệu kèm theo (quyết định của agent và nguồn quyết định, bằng chứng, phán quyết…).

| Loại | Từ → đến | Ý nghĩa |
| --- | --- | --- |
| `TASK` | Người dùng → Orchestrator, Orchestrator → agent | Giao việc. Việc chuyển theo đề nghị của agent khác có `feedback_seq` |
| `RESULT` | Agent → Orchestrator | Báo kết quả, trạng thái `OK`, `LOW_QUALITY`, `NO_RESULTS`, `NEEDS_INPUT` hoặc `FAILED` |
| `QUERY` | Agent → agent, Reviewer → người dùng | Hỏi agent khác: Matching, Cover Letter Writer và Reviewer hỏi CV Agent, Career Advisor hỏi Job Search. Reviewer hỏi người dùng khi kết quả yếu (câu hỏi được gắn vào câu trả lời) |
| `ANSWER` | Agent → agent, agent → người dùng | Trả lời một QUERY hoặc một CRITIQUE (`reply_to`). Trả lời phản biện có `verdict` |
| `FEEDBACK` | Reviewer → agent, agent → agent | Yêu cầu làm lại của Reviewer, hoặc đề nghị làm lại giữa hai agent (Matching → Job Search) |
| `CRITIQUE` | Người dùng → agent | Ý kiến phản biện, gửi tới agent đã tạo ra kết quả bị phản biện |
| `INFORM` | Orchestrator → người dùng, Orchestrator → agent | Kế hoạch (mục tiêu, agent sẽ chạy, phần thiếu); hoặc báo từ chối một đề nghị (`declined`, kèm lý do) |
| `FINAL` | Orchestrator → người dùng | Câu trả lời cuối |

### 3.11 Hội thoại nhiều lượt

Mỗi tin nhắn tạo một **lượt chạy (run)** độc lập của graph; các lượt cùng `thread_id` là một cuộc trò chuyện. Graph không dùng checkpointer; ngữ cảnh được RunService dựng lại từ các lượt đã lưu:

- **Lịch sử**: 4 cặp hỏi–đáp gần nhất, để hiểu câu như "còn việc nào ở Đà Nẵng không?".
- **Công việc trước đó**: danh sách J1..Jn của câu trả lời gần nhất, để Orchestrator ánh xạ "việc thứ hai" về đúng tin tuyển dụng.
- **Câu trả lời trước**: điểm từng việc, nhận xét CV, lộ trình, thư ứng tuyển, để Orchestrator biết người dùng đang phản biện phần nào và agent bị phản biện so sánh với kết quả cũ.
- **CV**: nếu tin nhắn mới không kèm CV, lượt mới dùng CV đã gửi trước đó trong cuộc trò chuyện.
- **Thư đã duyệt**: các thư ứng tuyển người dùng đã bấm Duyệt trong cuộc trò chuyện (việc nào, tiêu đề thư), để Orchestrator biết bản nào đã được chốt ([mục 3.11.1](#3111-duyệt-thư-ứng-tuyển)).

#### 3.11.1 Duyệt thư ứng tuyển

Thư ứng tuyển là kết quả người dùng sẽ gửi đi bằng tên mình, nên hệ thống để **người dùng duyệt** (human-in-the-loop). Workflow không dừng giữa chừng để chờ; việc duyệt diễn ra sau khi lượt chạy xong:

1. Thẻ thư có nút **Sao chép** và **Duyệt**. Nếu thư còn mục "Cần kiểm tra lại" (chi tiết chưa đối chiếu được với CV), giao diện hỏi xác nhận trước khi duyệt.
2. `POST /api/v1/assistant/runs/{run_id}/cover-letter/approve` ghi thời điểm duyệt vào trường `cover_letter_approved_at` của lượt chạy và lưu lại ([recommendation.py](backend/app/services/recommendation.py)). Duyệt lần nữa giữ thời điểm đầu tiên. Lượt chưa xong hoặc không có thư trả `409 COVER_LETTER_NOT_AVAILABLE`; lượt của người khác trả `404`.
3. Nút đổi thành nhãn **Đã duyệt**, giữ nguyên khi tải lại trang hay mở lại cuộc trò chuyện.

Trạng thái duyệt được đưa vào ngữ cảnh của các lượt sau (`approved_letters` trong state, `<APPROVED_LETTERS>` trong prompt của Orchestrator), nên Orchestrator xử lý khác nhau tùy tin nhắn:

| Người dùng nhắn (thư cho J2 đã duyệt) | Orchestrator | Kết quả |
| --- | --- | --- |
| "Viết thư ứng tuyển cho việc J2" | `rewrite_approved_letter = false` → bỏ `cover_letter` khỏi kế hoạch, `missing_inputs = [letter_rewrite]` | Không gọi Cover Letter Writer; trả lời rằng thư đã được duyệt và giữ nguyên, muốn bản mới thì nhắn "viết lại thư" kèm điều cần đổi |
| "Viết lại thư cho J2, nhấn mạnh Python" hoặc phản biện thư | `rewrite_approved_letter = true` (hoặc mục tiêu `critique`) → chạy như bình thường | Thư mới, ở trạng thái chưa duyệt; câu trả lời có **Lưu ý** rằng bản đã duyệt vẫn giữ ở tin nhắn trước |

LLM của Orchestrator quyết định `rewrite_approved_letter`; khi không có LLM thì luật từ khóa ("viết lại", "bản mới", "sửa thư"…) thay thế. Việc so khớp thư đã duyệt với công việc đang được nhắc tới dùng `job_id`. Test: `rw_17`, `rw_18`, `rw_18b`, `api_06`.

### 3.12 Bảo đảm workflow luôn dừng

| Lớp giới hạn | Giá trị |
| --- | --- |
| Số bước trong vòng lặp của mỗi agent | 4 (`agent_max_steps`); Reviewer 4 (`reviewer_max_steps`) |
| Số câu hỏi một agent gửi CV Agent trong một lượt | 2 (`agent_max_cv_questions`) |
| Số đề nghị Orchestrator chuyển cho mỗi cặp agent | 1 (`agent_max_peer_requests`) |
| Số lần thử lại một agent thất bại | 1 (`agent_max_retries`) |
| Số lần Reviewer gửi lại mỗi agent | 1 (`recommendation_max_revisions`) |
| Số lần tìm của Job Search | 3 (`job_search_agent_max_searches`) |
| Số bước điều phối của Orchestrator | 30 (`orchestrator_max_steps`) |
| `recursion_limit` của LangGraph | 150 |
| Timeout một lô Matching | 180 giây (`job_matching_workflow_timeout_seconds`) |
| Timeout mỗi lượt chạy | 900 giây (`recommendation_run_timeout_seconds`) |

Chạm giới hạn số bước của Orchestrator hoặc hết lượt sửa không làm lượt chạy thất bại: câu trả lời dùng kết quả đã có, nêu giới hạn đã chạm và hỏi người dùng muốn đi tiếp thế nào ([mục 3.9.1](#391-kết-quả-yếu-và-khi-chạm-giới-hạn)).

### 3.13 Đọc code ở đâu

```text
backend/app/
├── agents/
│   ├── base.py                       # 4 tiêu chí agent, run_tool_loop, ToolSpec, ActionRejected
│   ├── orchestrator_agent.py         # phân tích yêu cầu, lập kế hoạch, quyết định ở điểm rẽ nhánh
│   ├── cv_agent.py                   # hồ sơ CV, trả lời câu hỏi bằng trích dẫn, phản biện cv_review
│   ├── job_search_agent.py           # vòng lặp tìm việc, đếm nhu cầu thị trường (skill_demand)
│   ├── matching_agent.py             # chấm điểm, hỏi CV Agent, đề nghị tìm lại
│   ├── career_advisor_agent.py       # lộ trình theo nhu cầu thị trường, tool thị trường (xu hướng, cấp bậc, lương)
│   ├── cover_letter_writer_agent.py  # thư ứng tuyển có kiểm chứng
│   └── reviewer_agent.py             # 7 kiểm tra, tool xem xét, hỏi CV Agent, duyệt / gửi lại / hỏi người dùng
├── tools/            # tool một việc: cv_extractor, cv_search, match_scorer, market_insights, answer_composer…
├── graphs/recommendation/
│   ├── state.py      # RecommendationState
│   ├── builder.py    # khai báo node, cạnh, compile graph
│   ├── routing.py    # route_from_orchestrator, route_after_review
│   └── nodes.py      # node của từng agent: gọi agent, nối các cuộc hỏi đáp, ghi state và nhật ký
├── prompts/          # prompt của agent và tool
├── schemas/agent_protocol.py   # MessageKind, ReportStatus, DecisionSource
├── schemas/recommendation.py   # PipelineAgent, mục tiêu, phản biện, tin nhắn, kết quả
└── services/recommendation.py  # RecommendationRunService: chạy nền, lưu lượt, dựng ngữ cảnh
```

---

## 4. API

Tài liệu đầy đủ ở Swagger UI (`/docs`). Các endpoint chính của chatbot:

| Endpoint | Mô tả |
| --- | --- |
| `POST /api/v1/assistant/messages` `{message, cv_id?, thread_id?}` | Tạo lượt chạy, trả **202** ngay. Không có `thread_id` thì mở cuộc trò chuyện mới |
| `GET /api/v1/assistant/runs/{run_id}` | Trạng thái (`queued` / `running` / `completed` / `failed`), kế hoạch, tiến trình từng agent, nhật ký tin nhắn, câu trả lời, thời điểm duyệt thư (`cover_letter_approved_at`) |
| `POST /api/v1/assistant/runs/{run_id}/cover-letter/approve` | Người dùng duyệt thư ứng tuyển của một câu trả lời ([mục 3.11.1](#3111-duyệt-thư-ứng-tuyển)) |
| `GET /api/v1/assistant/threads` | Danh sách cuộc trò chuyện gần nhất |
| `GET /api/v1/assistant/threads/{thread_id}` | Toàn bộ các lượt của một cuộc trò chuyện |
| `DELETE /api/v1/assistant/threads/{thread_id}` | Xóa cuộc trò chuyện |
| `POST /api/v1/cvs` · `GET /api/v1/cvs/processing-tasks/{task_id}` | Tải CV (trả **202** + `task_id`) và theo dõi tác vụ đọc CV |
| `GET` · `PATCH` · `DELETE /api/v1/cvs/{cv_id}` | Xem, sửa CV profile đã trích; xóa CV (kèm các cuộc trò chuyện đã dùng CV đó) |
| `POST /api/v1/jobs/search` | Tìm việc trực tiếp bằng hybrid search, có giới hạn tần suất (`429`) |
| `POST /api/v1/auth/register` · `POST /api/v1/auth/login` · `GET /api/v1/auth/me` | Đăng ký, đăng nhập (JWT), thông tin tài khoản |
| `GET /health` | Kiểm tra dịch vụ |

Lỗi đáng chú ý: `422 EMPTY_MESSAGE` (không có tin nhắn lẫn CV), `409 CV_NOT_READY` (CV đang xử lý), `409 ASSISTANT_BUSY` (mỗi người dùng chỉ có một lượt chạy cùng lúc), `409 COVER_LETTER_NOT_AVAILABLE` (duyệt thư ở câu trả lời không có thư hoặc chưa xong). Lượt thất bại có mã `RUN_TIMEOUT`, `RUN_FAILED`, `RUN_CANCELLED` hoặc `RUN_INTERRUPTED`. Người dùng khác truy cập lượt chạy, cuộc trò chuyện hay CV không phải của mình nhận `404`.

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

Tiêu chí không áp dụng được loại ra và trọng số được chuẩn hóa lại. Câu trả lời đưa ra nhận định cho từng việc: **nên ứng tuyển ngay** (≥ 70 và không thiếu yêu cầu bắt buộc), **ứng tuyển sau khi bổ sung** (≥ 50), **thử thách lớn** (≥ 35), **chưa phù hợp** (< 35). Việc được chấm lại nhờ bằng chứng CV Agent xác nhận hiển thị cả điểm cũ, điểm mới và bằng chứng.

---

## 6. Xử lý CV

```mermaid
flowchart LR
    Upload["PDF / 1–5 ảnh"] --> Validate["Kiểm tra định dạng, dung lượng"]
    Validate --> Queue["HTTP 202 + task_id"]
    Queue --> Worker["cv-worker"]
    Worker --> Extract["Text gốc PDF / OCR PaddleOCR"]
    Extract --> Parse["CV Extractor (LLM)"]
    Parse --> Profile["CV profile có cấu trúc"]
```

- Nhận **một PDF** hoặc **1–5 ảnh PNG/JPG**, không trộn; tối đa 10 MB mỗi file, 50 MB tổng cộng.
- Worker lưu trạng thái, số lần thử lại và processing lease trong PostgreSQL.
- Các agent phân tích không gửi thông tin liên hệ cá nhân sang LLM; Cover Letter Writer chỉ gửi họ tên để ký thư.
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
| LLM & điều phối | LangGraph, LangChain (tool calling, structured output), LangSmith; OpenAI-compatible API (model khuyến nghị `cx/gpt-5.6-luna` qua cổng 9router) |
| Lưu trữ & tìm kiếm | PostgreSQL, Qdrant, BAAI/bge-m3 |
| Xử lý tài liệu | PyMuPDF, PaddleOCR |
| Data engineering | Apache Airflow, dbt-postgres |
| Frontend | HTML, CSS, Vanilla JavaScript, Vite |
| Phát triển | Docker Compose, pytest, node:test, GitHub Actions |

### Cấu trúc dự án

```text
multi-agent-job-assistant/
├── backend/
│   ├── alembic/              # migration
│   ├── tests/                # unit, api, graph, integration, live
│   └── app/
│       ├── agents/           # 7 agent + vòng lặp chung (base.py)
│       ├── tools/            # tool một việc mà agent gọi
│       ├── api/v1/           # REST endpoints (assistant, cvs, jobs, auth)
│       ├── graphs/recommendation/  # graph multi-agent
│       ├── prompts/          # prompt của agent và tool
│       ├── schemas/          # Pydantic schemas
│       ├── services/         # nghiệp vụ: run service, job search, matching, CV…
│       ├── cli/              # lệnh vận hành: cv-worker, index-jobs, purge-expired-cvs…
│       ├── crawlers/ normalizers/ embeddings/ vectorstores/  # dữ liệu việc làm
│       ├── data/             # skill_taxonomy.json
│       └── core/ database/ repositories/ llm/ middleware/ utils/
├── airflow/                  # DAG + compose cho Postgres, Qdrant, Airflow
├── dbt/job_analytics/        # tầng phân tích
├── frontend/                 # chatbot Vite (src/, tests/)
├── .github/workflows/ci.yml  # CI
└── docker-compose.yaml       # migrate, ocr-model-init, backend, cv-worker, frontend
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

Trong [config.py](backend/app/core/config.py) (đặt qua biến môi trường cùng tên, viết hoa):

| Tham số | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `llm_provider`, `llm_model` | `openai`, `gpt-5-mini` | Nhà cung cấp và model LLM. Cấu hình đang dùng: `LLM_PROVIDER=9router`, `LLM_MODEL=cx/gpt-5.6-luna` (xem [.env.example](backend/.env.example)) |
| `orchestrator_mode` | `llm` | `llm`: LLM quyết định ở các điểm rẽ nhánh; `rules`: luôn theo kế hoạch và luật |
| `orchestrator_max_steps` | 30 | Số bước điều phối tối đa của Orchestrator |
| `agent_max_steps` | 4 | Số bước trong vòng lặp quan sát → quyết định → hành động của mỗi agent |
| `agent_max_cv_questions` | 2 | Số câu hỏi một agent được gửi CV Agent trong một lượt |
| `agent_max_peer_requests` | 1 | Số đề nghị làm lại Orchestrator chuyển cho mỗi cặp agent |
| `agent_max_retries` | 1 | Số lần thử lại một agent thất bại |
| `matching_low_fit_threshold` | 60 | Điểm cao nhất dưới ngưỡng này thì Matching có thể đề nghị tìm lại |
| `recommendation_reviewer_mode` | `llm_always` | `llm_always`, `llm_on_issue` (chỉ gọi LLM khi có lỗi hoặc kết quả yếu) hoặc `rules` |
| `reviewer_max_steps` | 4 | Số bước trong vòng lặp của Reviewer (các lần xem xét cộng quyết định cuối) |
| `recommendation_max_revisions` | 1 | Số lần Reviewer có thể gửi lại mỗi agent |
| `recommendation_max_matches` | 5 | Số việc tìm được tối đa đem so khớp |
| `recommendation_min_usable_jds` | 3 | Số JD đủ dữ liệu tối thiểu |
| `recommendation_run_timeout_seconds` | 900 | Thời gian tối đa một lượt |
| `job_search_agent_max_searches` | 3 | Số lần tìm tối đa của Job Search |

---

## 10. Kiểm thử

```bash
# Backend (trong backend/, hoặc trong container: docker compose exec backend ...)
pytest -m "not integration"                    # unit, API, graph (LLM giả lập)
pytest -m integration                          # cần PostgreSQL thật
pytest tests/unit/test_agent_criteria.py       # 4 tiêu chí agent
pytest tests/graph/test_agent_interactions.py  # UC1–UC7 (và UC3b, UC6b): trao đổi giữa agent, phản biện
LIVE_BACKEND_URL=http://127.0.0.1:8001 pytest tests/live -m live  # smoke test chỉ đọc trên stack đang chạy

# Frontend
cd frontend && npm test
```

| Bộ test | Kiểm tra |
| --- | --- |
| [test_agent_criteria.py](backend/tests/unit/test_agent_criteria.py) | Vòng lặp chung: LLM chọn hành động và thấy observation, chỉ hỏi LLM khi có lựa chọn, fallback khi LLM lỗi hoặc chọn sai, hành động bị từ chối (kể cả hành động kết thúc lượt), bước cuối luôn kết thúc. Từng agent quyết định theo những gì nó quan sát; Reviewer xem chi tiết trước khi gửi lại, không gửi lại được agent ngoài danh sách, hỏi CV Agent rồi hỏi người dùng, và khi không có LLM thì luật viết câu hỏi cho kết quả yếu; Orchestrator lập kế hoạch theo mục tiêu và đầu vào sẵn có, xếp đề nghị của agent lên trước, chỉ hỏi LLM ở điểm rẽ nhánh thật và chỉ nhận ra phản biện khi đã có câu trả lời trước |
| [test_market_insights.py](backend/tests/unit/test_market_insights.py) | Tool thị trường: đổi tên vai trò thành từ khóa tiêu đề, xu hướng theo tỷ lệ (không theo số tin), phân bổ cấp bậc, lương tách tiền tệ, các giới hạn dữ liệu. Career Advisor chọn tool bằng LLM, được báo khi vai trò không có tin, tối đa 2 vai trò, luật thay LLM, lỗi kho dữ liệu |
| [test_agent_interactions.py](backend/tests/graph/test_agent_interactions.py) | Các use case UC1–UC7 (và UC3b, UC6b) ở [mục 3.7](#37-các-use-case-trao-đổi-giữa-agent), gồm 7 kịch bản phản biện phủ cả 5 phần bị phản biện (có đồng ý, đồng ý một phần và chưa đồng ý) và một kịch bản tên địa điểm không bị nhầm là phản biện |
| [test_recommendation_workflow.py](backend/tests/graph/test_recommendation_workflow.py) | Thứ tự kế hoạch, hỏi lại khi thiếu đầu vào, vòng phản hồi của Reviewer và giới hạn số lần sửa, kết quả yếu kết thúc bằng câu hỏi cho người dùng, lượt chạy chạm giới hạn số bước, hội thoại nhiều lượt với mã J, phản biện trong cùng cuộc trò chuyện, RunService chạy nền, lượt đang chạy mà mất process được báo `RUN_INTERRUPTED`, duyệt thư (một lần, chỉ thư của mình, có lưu) và Orchestrator giữ thư đã duyệt trừ khi được yêu cầu viết lại |
| [test_api_security.py](backend/tests/api/test_api_security.py) | Assistant API: 202 và poll kết quả, kiểm tra đầu vào, người khác không xem, xóa hay duyệt thư được lượt chạy, cuộc trò chuyện, CV |
| [frontend/tests/](frontend/tests/) | Danh sách agent, ghép câu hỏi với câu trả lời giữa agent, hiển thị phản biện, chấm lại điểm, nhu cầu thị trường, số liệu thị trường (xu hướng, cấp bậc, lương, giới hạn), nút Duyệt và nhãn Đã duyệt của thư; kiểm tra tệp CV (tối đa 5 ảnh, không trộn PDF với ảnh); màu điểm và nhóm bằng chứng |

Toàn bộ test dùng LLM giả lập theo kịch bản nên không tốn chi phí gọi API. CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) chạy trên mỗi lần push lên `main` và mỗi pull request: test backend (`-m "not integration"`), test với PostgreSQL thật kèm `dbt build`, test và build frontend.

## 11. Giới hạn hiện tại

- Chưa có đánh giá end-to-end với LLM thật cho workflow mới; độ chính xác khi Orchestrator phân loại yêu cầu tiếng Việt (kể cả nhận ra phản biện) chưa được đo. Bộ đánh giá thực nghiệm (`backend/evals/`, không nằm trong repo) viết cho kiến trúc trước, cần chuyển sang workflow Orchestrator.
- Phán quyết với phản biện dựa trên bằng chứng các agent thu được và các ngưỡng cố định (điểm chênh ít nhất 3, nhu cầu dưới 3 tin), chưa được hiệu chỉnh bằng phản hồi của người dùng thật.
- Tool thị trường chỉ thấy khoảng 5 tháng tin đăng, khớp vai trò theo tiêu đề tin (bỏ sót tin đặt tên khác), và lương chủ yếu từ tin quốc tế. Số liệu đủ cho xu hướng ngắn hạn, không đủ để dự báo dài hạn; câu trả lời về nhiều năm tới chỉ là nhận định.
- Agent chỉ trao đổi theo các kênh đã thiết kế (Matching, Cover Letter Writer và Reviewer hỏi CV Agent, Career Advisor hỏi Job Search, Matching đề nghị Job Search tìm lại qua Orchestrator); chưa có giao tiếp tự do giữa mọi cặp agent.
- Câu hỏi cho người dùng khi kết quả yếu chỉ là một câu trong câu trả lời. Lượt sau hiểu câu trả lời của người dùng qua lịch sử hội thoại; chưa có trạng thái "đang chờ người dùng trả lời" riêng, và workflow không tạm dừng giữa chừng để chờ. Ngưỡng 50 điểm để coi kết quả là yếu là ngưỡng cố định, chưa được hiệu chỉnh.
- Duyệt thư chỉ ghi nhận lựa chọn của người dùng: chưa có nút gửi thư hay tải tệp, và chưa bỏ duyệt được. Viết lại thư cho một việc đã duyệt tạo bản mới chưa duyệt; bản cũ vẫn giữ trạng thái đã duyệt.
- Reviewer kiểm tra chất lượng kết quả, không kiểm tra kế hoạch có đúng ý người dùng hay không. Orchestrator hiểu nhầm thì người dùng phải nhắn lại (hoặc phản biện).
- Không có streaming; câu trả lời hiện khi Orchestrator tổng hợp xong, trước đó chỉ thấy tiến trình và các cuộc trao đổi giữa agent.
- Trạng thái lượt đang chạy nằm trong bộ nhớ một process (uvicorn 1 worker); khởi động lại server giữa chừng thì lượt đó thành `RUN_INTERRUPTED`.
- Lọc địa điểm có dấu (ví dụ "Đà Nẵng") còn lỗi, nên địa điểm hiện được nối vào truy vấn thay vì dùng bộ lọc thành phố.
- Matching dễ chạm timeout khi chấm nhiều việc song song.
- CV lưu trên filesystem/volume, chưa có object storage và mã hóa ở tầng ứng dụng; lịch purge cần scheduler bên ngoài.
- Trọng số xếp hạng và matching cần hiệu chỉnh bằng dữ liệu có nhãn.

---

<div align="center">

**Multi-Agent Job Assistant** · AI Engineering × Data Engineering

</div>
