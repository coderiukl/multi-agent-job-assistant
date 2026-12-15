/**
 * Agents of the assistant workflow and pure helpers over a run.
 * No DOM access, so everything here can be unit-tested with node --test.
 */

export const AGENTS = [
  {
    id: "orchestrator_agent",
    name: "Orchestrator",
    role: "Phân tích yêu cầu, lập kế hoạch và điều phối các agent",
    icon: "route",
  },
  {
    id: "cv_parser_agent",
    name: "CV Parser",
    role: "Trích xuất thông tin CV và kiểm tra độ đầy đủ",
    icon: "scan",
  },
  {
    id: "candidate_profiler_agent",
    name: "Candidate Profiler",
    role: "Xác định vị trí phù hợp, cấp độ và kỹ năng cốt lõi",
    icon: "compass",
  },
  {
    id: "job_search_agent",
    name: "Job Search",
    role: "Tìm tin tuyển dụng phù hợp với yêu cầu",
    icon: "search",
  },
  {
    id: "jd_parser_agent",
    name: "JD Parser",
    role: "Tách yêu cầu từ JD, đánh dấu JD thiếu dữ liệu",
    icon: "list-check",
  },
  {
    id: "matching_agent",
    name: "Matching",
    role: "Chấm điểm CV với từng JD theo bằng chứng",
    icon: "target",
  },
  {
    id: "cv_analyst_agent",
    name: "CV Analyst",
    role: "Đánh giá CV: điểm mạnh, điểm yếu, cách sửa",
    icon: "pen",
  },
  {
    id: "career_advisor_agent",
    name: "Career Advisor",
    role: "Lập lộ trình kỹ năng và nghề nghiệp",
    icon: "trend",
  },
  {
    id: "cover_letter_agent",
    name: "Cover Letter Writer",
    role: "Viết thư ứng tuyển bám sát CV",
    icon: "mail",
  },
  {
    id: "reviewer_agent",
    name: "Reviewer",
    role: "Kiểm duyệt chất lượng, gửi lại việc khi chưa đạt",
    icon: "check",
  },
  {
    id: "final_recommendation_agent",
    name: "Final Answer",
    role: "Tổng hợp câu trả lời cuối cùng",
    icon: "flag",
  },
];

const AGENT_BY_ID = new Map(AGENTS.map((agent) => [agent.id, agent]));
const ALWAYS_SHOWN = new Set(["orchestrator_agent", "final_recommendation_agent"]);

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
  general: "Hỏi đáp",
};

export const MESSAGE_KIND_LABELS = {
  task: "Giao việc",
  result: "Báo cáo",
  feedback: "Phản hồi",
  inform: "Kế hoạch",
  final: "Kết quả",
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
 * agent is listed; afterwards only the Orchestrator, the planned agents and
 * the final answer (skipped agents are left out).
 */
export function pipelineSteps(run) {
  const byAgent = new Map(
    (Array.isArray(run?.steps) ? run.steps : []).map((step) => [step.agent, step]),
  );
  const planned = isPlanned(run) ? new Set(run.plan ?? []) : null;
  return AGENTS.filter(
    (agent) => !planned || ALWAYS_SHOWN.has(agent.id) || planned.has(agent.id),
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
  if (!agent || agent === "orchestrator_agent") {
    return "Orchestrator đang điều phối bước tiếp theo…";
  }
  if (agent === "final_recommendation_agent") {
    return "Đang tổng hợp câu trả lời…";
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
