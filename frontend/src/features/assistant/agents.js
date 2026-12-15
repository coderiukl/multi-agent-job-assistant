/**
 * Agents of the assistant workflow and pure helpers over a run.
 * No DOM access, so everything here can be unit-tested with node --test.
 */

export const AGENTS = [
  {
    id: "orchestrator_agent",
    name: "Orchestrator",
    role: "Hiểu yêu cầu, lập kế hoạch, điều phối và tổng hợp câu trả lời",
    icon: "route",
  },
  {
    id: "cv_agent",
    name: "CV Agent",
    role: "Nắm hồ sơ CV, trả lời câu hỏi của agent khác bằng bằng chứng trong CV",
    icon: "scan",
  },
  {
    id: "job_search_agent",
    name: "Job Search",
    role: "Tìm tin tuyển dụng, cho biết nhu cầu thị trường theo kỹ năng",
    icon: "search",
  },
  {
    id: "matching_agent",
    name: "Matching",
    role: "Chấm điểm CV với từng việc, kiểm chứng yêu cầu thiếu với CV Agent",
    icon: "target",
  },
  {
    id: "career_advisor_agent",
    name: "Career Advisor",
    role: "Lập lộ trình kỹ năng theo nhu cầu thị trường",
    icon: "trend",
  },
  {
    id: "cover_letter_agent",
    name: "Cover Letter Writer",
    role: "Viết thư ứng tuyển, chỉ dùng chi tiết CV Agent xác nhận",
    icon: "mail",
  },
  {
    id: "reviewer_agent",
    name: "Reviewer",
    role: "Kiểm duyệt chất lượng, gửi lại việc khi chưa đạt",
    icon: "check",
  },
];

const AGENT_BY_ID = new Map(AGENTS.map((agent) => [agent.id, agent]));
const ALWAYS_SHOWN = new Set(["orchestrator_agent"]);

export function agentName(id) {
  if (id === "user") {
    return "Bạn";
  }
  return AGENT_BY_ID.get(id)?.name ?? id ?? "";
}

export const GOAL_LABELS = {
  recommend_jobs: "Đề xuất việc làm",
  search_jobs: "Tìm việc",
  match_job: "So khớp CV với JD",
  review_cv: "Nhận xét CV",
  career_plan: "Lộ trình nghề nghiệp",
  cover_letter: "Thư ứng tuyển",
  critique: "Phản biện kết quả",
  general: "Hỏi đáp",
};

export const MESSAGE_KIND_LABELS = {
  task: "Giao việc",
  result: "Báo cáo",
  feedback: "Yêu cầu làm lại",
  query: "Hỏi",
  answer: "Trả lời",
  critique: "Phản biện",
  inform: "Thông báo",
  final: "Kết quả",
};

/** How an agent answered the user's objection. */
export const CRITIQUE_VERDICT_LABELS = {
  accepted: "Đồng ý",
  partial: "Đồng ý một phần",
  rejected: "Chưa đồng ý",
};

export const CRITIQUE_VERDICT_TONES = {
  accepted: "tone-good",
  partial: "tone-partial",
  rejected: "tone-low",
};

export const RUN_STATUS_LABELS = {
  queued: "Đang chờ",
  running: "Đang xử lý",
  completed: "Hoàn tất",
  failed: "Thất bại",
};

export const VERDICT_LABELS = {
  apply_now: "Nên ứng tuyển ngay",
  apply_after_upskilling: "Ứng tuyển sau khi bổ sung",
  stretch: "Thử thách lớn",
  not_recommended: "Chưa phù hợp",
};

export const VERDICT_TONES = {
  apply_now: "tone-strong",
  apply_after_upskilling: "tone-good",
  stretch: "tone-partial",
  not_recommended: "tone-low",
};

export const SENIORITY_LABELS = {
  intern: "Thực tập sinh",
  fresher: "Fresher",
  junior: "Junior",
  middle: "Middle",
  senior: "Senior",
  lead: "Lead",
  manager: "Manager",
  director: "Director",
  unknown: "Chưa xác định",
};

export const PRIORITY_LABELS = {
  high: "Ưu tiên cao",
  medium: "Ưu tiên vừa",
  low: "Ưu tiên thấp",
};

export const WORK_MODE_LABELS = {
  onsite: "Tại văn phòng",
  remote: "Từ xa",
  hybrid: "Linh hoạt",
};

export const BREAKDOWN_LABELS = {
  technical_skills: "Kỹ năng",
  experience: "Kinh nghiệm",
  projects: "Dự án",
  education: "Học vấn",
  language_and_certifications: "Ngoại ngữ & chứng chỉ",
};

export const CV_QUALITY_LABELS = {
  excellent: "Rất tốt",
  good: "Tốt",
  needs_improvement: "Cần cải thiện",
  weak: "Còn yếu",
};

export const READINESS_LABELS = {
  ready: "Sẵn sàng",
  nearly_ready: "Gần sẵn sàng",
  developing: "Đang phát triển",
  exploring: "Đang tìm hiểu",
};

export const CV_SECTION_LABELS = {
  personal_information: "Thông tin cá nhân",
  professional_summary: "Tóm tắt",
  skills: "Kỹ năng",
  work_experience: "Kinh nghiệm",
  education: "Học vấn",
  projects: "Dự án",
  certifications: "Chứng chỉ",
  languages: "Ngoại ngữ",
  general: "Chung",
};

export function isRunActive(run) {
  return run?.status === "queued" || run?.status === "running";
}

/** True once the Orchestrator has analysed the request. */
export function isPlanned(run) {
  return Array.isArray(run?.goals) && run.goals.length > 0;
}

/**
 * The agents of a run, in workflow order. Before the plan is known every
 * agent is listed; afterwards the Orchestrator, the planned agents and any
 * agent another agent consulted (skipped agents are left out).
 */
export function pipelineSteps(run) {
  const byAgent = new Map(
    (Array.isArray(run?.steps) ? run.steps : []).map((step) => [step.agent, step]),
  );
  const planned = isPlanned(run) ? new Set(run.plan ?? []) : null;
  const consulted = (id) => (byAgent.get(id)?.runs ?? 0) > 0;
  return AGENTS.filter(
    (agent) =>
      !planned || ALWAYS_SHOWN.has(agent.id) || planned.has(agent.id) || consulted(agent.id),
  )
    .map((agent) => ({
      ...agent,
      status: byAgent.get(agent.id)?.status ?? "pending",
      runs: byAgent.get(agent.id)?.runs ?? 0,
      lastReport: byAgent.get(agent.id)?.last_report ?? null,
      lastStatus: byAgent.get(agent.id)?.last_status ?? null,
    }))
    .filter((step) => step.status !== "skipped");
}

/** The Reviewer's feedback messages: each one is a loop back to an agent. */
export function reviewerLoops(messages) {
  return (Array.isArray(messages) ? messages : [])
    .filter(
      (message) =>
        message?.kind === "feedback" && message?.sender === "reviewer_agent",
    )
    .map((message) => ({
      seq: message.seq,
      target: message.receiver,
      targetName: agentName(message.receiver),
      reason: message.content,
      round: message.data?.round ?? null,
    }));
}

const WORKERS = new Set(AGENTS.map((agent) => agent.id).filter((id) => id !== "orchestrator_agent"));

/**
 * Exchanges between agents, for the trace: a question and its answer
 * (Matching -> CV Agent, Career Advisor -> Job Search...), a request from one
 * agent to another and whether the Orchestrator passed it on.
 */
export function agentExchanges(messages) {
  const items = Array.isArray(messages) ? messages : [];
  const bySeq = new Map(items.map((message) => [message?.seq, message]));
  const exchanges = [];
  for (const message of items) {
    if (message?.kind === "answer" && message.receiver !== "user") {
      const question = bySeq.get(message.reply_to);
      if (question?.kind !== "query") {
        continue;
      }
      exchanges.push({
        type: "question",
        seq: question.seq,
        from: question.sender,
        to: question.receiver,
        fromName: agentName(question.sender),
        toName: agentName(question.receiver),
        question: question.content,
        answer: message.content,
        found: message.data?.found ?? message.status === "ok",
      });
    } else if (
      message?.kind === "feedback" &&
      WORKERS.has(message.sender) &&
      WORKERS.has(message.receiver) &&
      message.sender !== "reviewer_agent"
    ) {
      const declined = items.find(
        (item) => item?.kind === "inform" && item.reply_to === message.seq && item.data?.declined,
      );
      const honoured = items.find(
        (item) => item?.kind === "task" && item.data?.feedback_seq === message.seq,
      );
      exchanges.push({
        type: "request",
        seq: message.seq,
        from: message.sender,
        to: message.receiver,
        fromName: agentName(message.sender),
        toName: agentName(message.receiver),
        question: message.content,
        answer: declined
          ? `Orchestrator không chuyển: ${declined.data?.reason ?? declined.content}`
          : honoured
            ? "Orchestrator đã chuyển đề nghị"
            : "",
        found: Boolean(honoured),
      });
    }
  }
  return exchanges;
}

/** The user's critique and the answers of the agents it went to. */
export function critiqueExchange(messages) {
  const items = Array.isArray(messages) ? messages : [];
  const critique = items.find((message) => message?.kind === "critique");
  if (!critique) {
    return null;
  }
  return {
    to: critique.receiver,
    toName: agentName(critique.receiver),
    content: critique.content,
    claimedSkills: critique.data?.claimed_skills ?? [],
    answers: items
      .filter((message) => message?.kind === "answer" && message.reply_to === critique.seq)
      .map((message) => ({
        agent: message.sender,
        verdict: message.data?.verdict ?? null,
        reply: message.content,
      })),
  };
}

/** What the Orchestrator understood and planned (its "inform" message). */
export function orchestratorPlan(run) {
  const inform = (Array.isArray(run?.messages) ? run.messages : []).find(
    (message) => message?.kind === "inform" && message?.sender === "orchestrator_agent",
  );
  return inform
    ? {
        content: inform.content,
        goals: inform.data?.goals ?? run?.goals ?? [],
        plan: inform.data?.plan ?? run?.plan ?? [],
        missingInputs: inform.data?.missing_inputs ?? [],
        critiqueAspect: inform.data?.critique_aspect ?? null,
        source: inform.data?.source ?? null,
      }
    : null;
}

/** One line on what is happening now, for the progress indicator. */
export function progressLine(run) {
  if (!isPlanned(run)) {
    return "Orchestrator đang phân tích yêu cầu của bạn…";
  }
  const agent = run?.current_agent;
  if (!agent) {
    // The Orchestrator finished dispatching and composes the answer.
    return "Orchestrator đang tổng hợp câu trả lời…";
  }
  if (agent === "orchestrator_agent") {
    return "Orchestrator đang điều phối bước tiếp theo…";
  }
  return `${agentName(agent)} đang làm việc…`;
}

export function threadTitle(thread) {
  const title = String(thread?.title ?? "").trim();
  return title || "Cuộc trò chuyện mới";
}

/** "2 phút 05 giây" between two ISO timestamps (end defaults to now). */
export function formatElapsed(startIso, endIso = null, now = Date.now()) {
  const start = Date.parse(startIso ?? "");
  const end = endIso ? Date.parse(endIso) : now;
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) {
    return "";
  }
  const seconds = Math.round((end - start) / 1000);
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  if (!minutes) {
    return `${rest} giây`;
  }
  return `${minutes} phút ${String(rest).padStart(2, "0")} giây`;
}

/** Relative day label for the conversation list. */
export function formatThreadDate(iso, now = Date.now()) {
  const value = Date.parse(iso ?? "");
  if (!Number.isFinite(value)) {
    return "";
  }
  const date = new Date(value);
  const today = new Date(now);
  const sameDay = date.toDateString() === today.toDateString();
  return new Intl.DateTimeFormat(
    "vi-VN",
    sameDay ? { timeStyle: "short" } : { dateStyle: "short" },
  ).format(date);
}
