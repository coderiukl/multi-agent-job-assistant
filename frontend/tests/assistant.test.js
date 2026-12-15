import assert from "node:assert/strict";
import test from "node:test";

import {
  AGENTS,
  agentExchanges,
  agentName,
  critiqueExchange,
  formatElapsed,
  isRunActive,
  orchestratorPlan,
  pipelineSteps,
  progressLine,
  reviewerLoops,
  threadTitle,
} from "../src/features/assistant/agents.js";
import { renderMarkdownLite } from "../src/features/assistant/markdown.js";
import {
  renderAgentLog,
  renderAssistantMessage,
  renderKey,
  renderUserMessage,
} from "../src/features/assistant/message-renderer.js";

const feedback = {
  seq: 9,
  sender: "reviewer_agent",
  receiver: "job_search_agent",
  kind: "feedback",
  content: "JD thiếu dữ liệu: chỉ 1/4 JD đủ dữ liệu.",
  data: { round: 1 },
};

const inform = {
  seq: 2,
  sender: "orchestrator_agent",
  receiver: "user",
  kind: "inform",
  content: "Yêu cầu: gợi ý việc. Kế hoạch: CV Agent → Job Search → Matching → Reviewer.",
  data: {
    goals: ["recommend_jobs"],
    plan: ["cv_agent", "job_search_agent", "matching_agent", "reviewer_agent"],
    missing_inputs: [],
    source: "llm",
  },
};

// Matching asks the CV Agent whether the CV shows a missing requirement.
const query = {
  seq: 12,
  sender: "matching_agent",
  receiver: "cv_agent",
  kind: "query",
  content: "CV có thể hiện Kubernetes không? (J1)",
};
const answer = {
  seq: 13,
  sender: "cv_agent",
  receiver: "matching_agent",
  kind: "answer",
  reply_to: 12,
  status: "ok",
  content: "Có: dự án triển khai Kubernetes trên GKE.",
  data: { found: true },
};

// Matching asks Job Search for a new search; the Orchestrator decides.
const request = {
  seq: 15,
  sender: "matching_agent",
  receiver: "job_search_agent",
  kind: "feedback",
  content: "Các việc tìm được đều dưới 50 điểm, cần tìm lại theo kỹ năng chính.",
};
const honoured = {
  seq: 16,
  sender: "orchestrator_agent",
  receiver: "job_search_agent",
  kind: "task",
  content: "Tìm lại theo đề nghị của Matching.",
  data: { feedback_seq: 15 },
};
const declined = {
  seq: 16,
  sender: "orchestrator_agent",
  receiver: "matching_agent",
  kind: "inform",
  reply_to: 15,
  content: "Không tìm lại.",
  data: { declined: true, reason: "đã đủ việc phù hợp" },
};

// The user disputes a score; Matching answers with a verdict.
const critique = {
  seq: 3,
  sender: "user",
  receiver: "matching_agent",
  kind: "critique",
  content: "Tôi có Kubernetes, sao J1 chỉ 60 điểm?",
  data: { claimed_skills: ["Kubernetes"] },
};
const critiqueAnswer = {
  seq: 20,
  sender: "matching_agent",
  receiver: "user",
  kind: "answer",
  reply_to: 3,
  content: "CV Agent xác nhận Kubernetes, điểm J1 tăng từ 60 lên 82.",
  data: { verdict: "accepted" },
};

test("pipelineSteps lists the seven agents until the plan is known", () => {
  const steps = pipelineSteps({ steps: [] });

  assert.equal(AGENTS.length, 7);
  assert.equal(steps.length, 7);
  assert.equal(steps[0].id, "orchestrator_agent");
  assert.equal(steps.at(-1).id, "reviewer_agent");
});

test("pipelineSteps keeps the planned agents and the agents another agent consulted", () => {
  const steps = pipelineSteps({
    goals: ["recommend_jobs"],
    plan: ["job_search_agent", "matching_agent", "reviewer_agent"],
    steps: [
      { agent: "job_search_agent", status: "running", runs: 2 },
      // Not planned, but Matching asked it a question.
      { agent: "cv_agent", status: "done", runs: 1 },
      { agent: "career_advisor_agent", status: "skipped", runs: 0 },
    ],
  });

  assert.deepEqual(
    steps.map((step) => step.id),
    ["orchestrator_agent", "cv_agent", "job_search_agent", "matching_agent", "reviewer_agent"],
  );
  assert.equal(steps[2].status, "running");
  assert.equal(steps[2].runs, 2);
});

test("run helpers", () => {
  assert.equal(isRunActive({ status: "queued" }), true);
  assert.equal(isRunActive({ status: "completed" }), false);
  assert.equal(agentName("user"), "Bạn");
  assert.equal(agentName("cover_letter_agent"), "Cover Letter Writer");
  assert.match(progressLine({ status: "running" }), /phân tích yêu cầu/);
  assert.equal(
    progressLine({ status: "running", goals: ["review_cv"], current_agent: "cv_agent" }),
    "CV Agent đang làm việc…",
  );
  assert.match(
    progressLine({ status: "running", goals: ["review_cv"], current_agent: null }),
    /tổng hợp câu trả lời/,
  );
  assert.match(
    progressLine({ status: "running", goals: ["review_cv"], current_agent: "orchestrator_agent" }),
    /điều phối/,
  );
  assert.equal(threadTitle({ title: "  " }), "Cuộc trò chuyện mới");
  assert.equal(formatElapsed("2026-12-15T10:00:00Z", "2026-12-15T10:02:05Z"), "2 phút 05 giây");
  assert.equal(formatElapsed(null), "");

  const loops = reviewerLoops([inform, feedback]);
  assert.equal(loops.length, 1);
  assert.equal(loops[0].targetName, "Job Search");

  const plan = orchestratorPlan({ messages: [inform] });
  assert.deepEqual(plan.goals, ["recommend_jobs"]);
  assert.equal(plan.source, "llm");
  assert.equal(plan.critiqueAspect, null);
});

test("agentExchanges pairs a question with its answer", () => {
  const exchanges = agentExchanges([inform, query, answer, feedback]);

  assert.equal(exchanges.length, 1);
  assert.deepEqual(
    {
      type: exchanges[0].type,
      fromName: exchanges[0].fromName,
      toName: exchanges[0].toName,
      found: exchanges[0].found,
    },
    { type: "question", fromName: "Matching", toName: "CV Agent", found: true },
  );
  assert.match(exchanges[0].answer, /GKE/);
});

test("agentExchanges shows whether the Orchestrator passed a worker's request on", () => {
  const [passed] = agentExchanges([request, honoured]);
  assert.equal(passed.type, "request");
  assert.equal(passed.found, true);
  assert.match(passed.answer, /đã chuyển/);

  const [refused] = agentExchanges([request, declined]);
  assert.equal(refused.found, false);
  assert.match(refused.answer, /không chuyển: đã đủ việc phù hợp/);
});

test("agentExchanges leaves out the Reviewer's feedback and answers to the user", () => {
  assert.deepEqual(agentExchanges([feedback, critique, critiqueAnswer]), []);
});

test("critiqueExchange collects the agent's verdict on the user's critique", () => {
  assert.equal(critiqueExchange([inform]), null);

  const exchange = critiqueExchange([inform, critique, query, answer, critiqueAnswer]);
  assert.equal(exchange.toName, "Matching");
  assert.deepEqual(exchange.claimedSkills, ["Kubernetes"]);
  assert.deepEqual(exchange.answers.map((item) => item.verdict), ["accepted"]);
});

test("renderMarkdownLite escapes HTML and supports bold, bullets and numbers", () => {
  const html = renderMarkdownLite(
    "Xin chào **bạn** <script>x</script>\n\n- Một\n- Hai\n\n1. Bước một\n2. Bước hai",
  );

  assert.match(html, /<p>Xin chào <strong>bạn<\/strong> &lt;script&gt;x&lt;\/script&gt;<\/p>/);
  assert.match(html, /<ul><li>Một<\/li><li>Hai<\/li><\/ul>/);
  assert.match(html, /<ol><li>Bước một<\/li><li>Bước hai<\/li><\/ol>/);
  assert.doesNotMatch(html, /<script>/);
});

test("renderUserMessage shows the attachment and escapes the text", () => {
  const html = renderUserMessage(
    { message: "<b>Gợi ý việc</b>" },
    { attachmentName: "cv.pdf" },
  );

  assert.match(html, /cv\.pdf/);
  assert.match(html, /&lt;b&gt;Gợi ý việc&lt;\/b&gt;/);
});

test("an active run shows the plan, the working agent and the agents' exchanges", () => {
  const html = renderAssistantMessage({
    run_id: "r1",
    status: "running",
    current_agent: "matching_agent",
    goals: ["recommend_jobs"],
    plan: ["job_search_agent", "matching_agent", "reviewer_agent"],
    steps: [
      { agent: "job_search_agent", status: "done", runs: 2 },
      { agent: "matching_agent", status: "running", runs: 1 },
    ],
    messages: [inform, feedback, query, answer],
  });

  assert.match(html, /Matching đang làm việc/);
  assert.match(html, /Đề xuất việc làm/);
  assert.match(html, /chat-step is-running" data-agent="matching_agent"/);
  assert.match(html, /Gửi lại Job Search/);
  assert.match(html, /agent-exchange is-question is-found/);
  assert.match(html, /Matching → CV Agent/);
});

test("an active critique run shows who checks the objection, then the verdict", () => {
  const run = {
    run_id: "r4",
    status: "running",
    current_agent: "matching_agent",
    goals: ["critique"],
    plan: ["cv_agent", "matching_agent"],
    steps: [],
    messages: [inform, critique],
  };

  const waiting = renderAssistantMessage(run);
  assert.match(waiting, /Bạn → Matching/);
  assert.match(waiting, /Đang kiểm tra ý kiến của bạn/);

  const answered = renderAssistantMessage({ ...run, messages: [inform, critique, critiqueAnswer] });
  assert.match(answered, /agent-exchange is-critique is-found/);
  assert.match(answered, /Đồng ý: CV Agent xác nhận Kubernetes/);
});

function completedRun(result, messages = [inform]) {
  return {
    run_id: "r2",
    status: "completed",
    cv_id: "cv-1",
    goals: result.goals,
    plan: ["cv_agent", "matching_agent", "reviewer_agent"],
    steps: [],
    messages,
    created_at: "2026-12-15T10:00:00Z",
    completed_at: "2026-12-15T10:01:00Z",
    result: {
      headline: "h",
      answer: "Phù hợp nhất là **J1**.",
      missing_inputs: [],
      recommended_jobs: [],
      job_listings: [],
      skill_gaps: [],
      cv_improvements: [],
      next_steps: [],
      review: { rounds: 1, revisions: [], remaining_issues: [] },
      stats: {},
      generated_by: "llm",
      ...result,
    },
  };
}

const job = {
  rank: 1,
  job_id: "job-1",
  title: "Python Backend Intern",
  company: "Acme",
  source_url: "javascript:alert(1)",
  overall_score: 78.4,
  verdict: "apply_now",
  reason: "Khớp Python.",
  next_action: "Gửi CV.",
  matched_requirements: 4,
  partial_requirements: 1,
  missing_requirements: 1,
  match_attempts: 1,
};

test("a finished answer renders jobs with refs and safe links", () => {
  const html = renderAssistantMessage(
    completedRun({
      goals: ["recommend_jobs"],
      recommended_jobs: [job],
      skill_gaps: [
        { skill: "Docker", priority: "low", reason: "r1", action: "a1" },
        { skill: "SQL", priority: "high", reason: "r2", action: "a2" },
      ],
    }),
  );

  assert.match(html, /Phù hợp nhất là <strong>J1<\/strong>/);
  assert.match(html, /class="job-ref">J1</);
  assert.match(html, /style="--score:78"/);
  assert.match(html, /Đáp ứng 4\/6 yêu cầu/);
  assert.doesNotMatch(html, /data-prompt/);
  assert.doesNotMatch(html, /result-job-loop/);
  assert.match(html, /Cách hệ thống xử lý/);
  assert.doesNotMatch(html, /javascript:/);
  assert.ok(html.indexOf("SQL") < html.indexOf("Docker</strong>"));
});

test("a re-scored job shows the old score and the CV Agent's evidence", () => {
  const html = renderAssistantMessage(
    completedRun(
      {
        goals: ["recommend_jobs"],
        recommended_jobs: [
          {
            ...job,
            overall_score: 82,
            previous_score: 60,
            match_attempts: 2,
            verified_evidence: ["Dự án triển khai Kubernetes trên GKE"],
          },
        ],
      },
      [inform, query, answer],
    ),
  );

  assert.match(html, /Điểm 60 → 82 với bằng chứng CV Agent xác nhận: Dự án triển khai Kubernetes/);
  assert.match(html, /1 trao đổi giữa agent/);
  assert.match(html, /Matching → CV Agent/);
});

test("the agents' answers to a critique come before the answer text", () => {
  const html = renderAssistantMessage(
    completedRun(
      {
        goals: ["critique"],
        answer: "Điểm J1 đã được chấm lại.",
        critique_responses: [
          {
            agent: "matching_agent",
            aspect: "job_fit",
            verdict: "accepted",
            reply: "CV Agent xác nhận Kubernetes.",
            evidence: ["Dự án triển khai Kubernetes trên GKE"],
          },
          {
            agent: "cv_agent",
            aspect: "cv_review",
            verdict: "rejected",
            reply: "CV không ghi <AWS>.",
            evidence: [],
          },
        ],
      },
      [inform, critique, critiqueAnswer],
    ),
  );

  assert.match(html, /Phản hồi ý kiến của bạn/);
  assert.match(html, /critique-card is-accepted/);
  assert.match(html, /badge tone-good">Đồng ý</);
  assert.match(html, /badge tone-low">Chưa đồng ý</);
  assert.match(html, /Bằng chứng đã kiểm tra/);
  assert.match(html, /CV không ghi &lt;AWS&gt;/);
  assert.ok(html.indexOf("Phản hồi ý kiến của bạn") < html.indexOf("Điểm J1 đã được chấm lại"));
});

test("listings, CV review, career plan with market demand and cover letter have their own cards", () => {
  const html = renderAssistantMessage(
    completedRun({
      goals: ["search_jobs", "review_cv", "career_plan", "cover_letter"],
      job_listings: [
        { rank: 1, job_id: "a", title: "Data Engineer", company: "Beta", skills: ["SQL"] },
      ],
      cv_review: {
        overall_score: 76,
        quality_level: "good",
        summary: "CV khá tốt.",
        strengths: [{ finding: "Dự án rõ ràng" }],
        weaknesses: [],
        improvements: [
          { section: "skills", priority: "high", issue: "Thiếu số liệu", suggestion: "Thêm số liệu" },
        ],
      },
      career_plan: {
        career_goal: "Data Engineer",
        summary: "s",
        roadmap: [{ phase: 1, title: "SQL nâng cao", timeframe: "1 tháng", objective: "o", actions: [] }],
        skill_gaps: [],
        recommended_roles: [],
        portfolio_projects: [],
      },
      market_demand: [
        { skill: "AWS", jobs: 3, query: "AWS" },
        { skill: "Kubernetes", jobs: 12, query: "Kubernetes" },
      ],
      cover_letter: { subject: "Ứng tuyển", full_text: "Kính gửi <HR>", grounding_warnings: [] },
    }),
  );

  assert.match(html, /Tin tuyển dụng tìm được/);
  assert.match(html, /Data Engineer/);
  assert.match(html, /Nhận xét CV/);
  assert.match(html, /--score:76/);
  assert.match(html, /SQL nâng cao/);
  assert.match(html, /Nhu cầu thị trường/);
  assert.match(html, /12 tin/);
  assert.ok(html.indexOf("Kubernetes</span>") < html.indexOf("AWS</span>"));
  assert.match(html, /data-copy-letter="r2"/);
  assert.match(html, /data-approve-letter="r2"/);
  assert.doesNotMatch(html, /Đã duyệt/);
  assert.match(html, /Kính gửi &lt;HR&gt;/);
});

test("an approved cover letter shows the badge instead of the approve button", () => {
  const run = {
    ...completedRun({
      goals: ["cover_letter"],
      cover_letter: { subject: "Ứng tuyển", full_text: "Kính gửi", grounding_warnings: [] },
    }),
    cover_letter_approved_at: "2026-12-15T10:00:00Z",
  };
  const html = renderAssistantMessage(run);

  assert.match(html, /Đã duyệt/);
  assert.doesNotMatch(html, /data-approve-letter/);
  assert.match(html, /data-copy-letter="r2"/);
  assert.notEqual(renderKey(run), renderKey({ ...run, cover_letter_approved_at: null }));
});

const outlook = {
  role: "Data Engineer",
  terms: ["data engineer"],
  jobs: 113,
  unknown_level: 51,
  levels: [
    { level: "middle", jobs: 20, share: 0.3226, top_skills: ["Python", "SQL"] },
    { level: "senior", jobs: 40, share: 0.6452, top_skills: ["Python", "Spark", "Airflow"] },
  ],
  salaries: [
    { level: "all", currency: "USD", period: "annual", jobs: 18, p25: 130000, median: 144050, p75: 162000 },
  ],
  trend: [
    { month: "2026-08", jobs: 40, total: 4000, share: 0.01 },
    { month: "2026-09", jobs: 0, total: 1000, share: 0 },
    { month: "2026-12", jobs: 14, total: 900, share: 0.01556 },
  ],
  trend_direction: "up",
  window: ["2026-08", "2026-12"],
  checked: ["trend", "levels", "salary"],
  caveats: ["Dữ liệu chỉ gồm 5 tháng (2026-08 đến 2026-12): thấy được xu hướng ngắn hạn."],
};

test("the market outlook shows the tools' numbers, the trend and the caveats", () => {
  const html = renderAssistantMessage(
    completedRun({
      goals: ["career_plan"],
      career_plan: {
        career_goal: "Data Engineer",
        summary: "s",
        roadmap: [],
        skill_gaps: [],
        recommended_roles: [],
        portfolio_projects: [],
      },
      market_outlook: [outlook],
    }),
  );

  assert.match(html, /Thị trường: Data Engineer/);
  assert.match(html, /113 tin · tin đăng 2026-08 – 2026-12/);
  assert.match(html, /Đang tăng/);
  // Monthly share: the peak month is the full column, a month at zero draws nothing.
  assert.match(html, /style="height:100%"/);
  assert.match(html, /style="height:0%"/);
  assert.match(html, /1,6%/);
  assert.match(html, /T12/);
  // Jobs per level, with the share printed beside the bar.
  assert.match(html, /40 tin · 64,5%/);
  assert.match(html, /Python, Spark, Airflow/);
  assert.match(html, /51 tin không ghi cấp bậc/);
  // Salary stays in its currency and pay period.
  assert.match(html, /USD\/năm/);
  assert.match(html, /144\.050/);
  assert.match(html, /130\.000–162\.000 · 18 tin/);
  assert.match(html, /Giới hạn của số liệu/);
  assert.match(html, /xu hướng ngắn hạn/);
});

test("the market outlook is shown even when no plan was written", () => {
  const html = renderAssistantMessage(
    completedRun({ goals: ["career_plan"], career_plan: null, market_outlook: [outlook] }),
  );
  assert.match(html, /Lộ trình nghề nghiệp/);
  assert.match(html, /Thị trường: Data Engineer/);
});

test("a missing CV offers the attach button; a failure offers a retry", () => {
  const missing = renderAssistantMessage(
    completedRun({ goals: ["review_cv"], missing_inputs: ["cv"], answer: "Bạn hãy đính kèm CV." }),
  );
  assert.match(missing, /data-action="attach"/);

  const failed = renderAssistantMessage({
    run_id: "r3",
    status: "failed",
    error_message: "Hết thời gian",
    messages: [],
  });
  assert.match(failed, /Hết thời gian/);
  assert.match(failed, /data-retry="r3"/);
});

test("renderAgentLog labels each kind of message", () => {
  const html = renderAgentLog([inform, critique, query, answer, feedback]);

  assert.match(html, /Orchestrator → Bạn/);
  assert.match(html, /Kế hoạch/);
  assert.match(html, /agent-log-item is-critique/);
  assert.match(html, /Phản biện/);
  assert.match(html, /Matching → CV Agent/);
  assert.match(html, /agent-log-kind">Hỏi</);
  assert.match(html, /agent-log-kind">Trả lời</);
  assert.match(html, /Reviewer → Job Search/);
  assert.match(html, /Yêu cầu làm lại/);
});

test("renderKey changes when progress changes", () => {
  const run = { status: "running", steps: [{ status: "running", runs: 1 }], messages: [] };
  const next = { ...run, messages: [inform] };

  assert.notEqual(renderKey(run), renderKey(next));
  assert.equal(renderKey(run), renderKey({ ...run }));
});
