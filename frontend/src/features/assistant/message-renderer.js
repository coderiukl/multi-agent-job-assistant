import { escapeHtml, safeExternalUrl } from "../../shared/html.js";
import { icon } from "../../shared/icons.js";
import { getScoreTone, sortByPriority } from "../matching/score-tones.js";
import {
  BREAKDOWN_LABELS,
  CRITIQUE_VERDICT_LABELS,
  CRITIQUE_VERDICT_TONES,
  CV_QUALITY_LABELS,
  CV_SECTION_LABELS,
  GOAL_LABELS,
  MESSAGE_KIND_LABELS,
  PRIORITY_LABELS,
  READINESS_LABELS,
  VERDICT_LABELS,
  VERDICT_TONES,
  WORK_MODE_LABELS,
  agentExchanges,
  agentName,
  critiqueExchange,
  formatElapsed,
  isPlanned,
  orchestratorPlan,
  pipelineSteps,
  progressLine,
  reviewerLoops,
} from "./agents.js";
import { renderMarkdownLite } from "./markdown.js";

const WARNING_STATUSES = new Set(["low_quality", "no_results", "failed"]);

/* -------------------------------- helpers ------------------------------- */

function list(items, className = "answer-list") {
  const values = (Array.isArray(items) ? items : []).filter(Boolean);
  if (!values.length) {
    return "";
  }
  return `<ul class="${className}">${values
    .map((item) => `<li>${escapeHtml(item)}</li>`)
    .join("")}</ul>`;
}

function chips(items, className = "chip") {
  const values = (Array.isArray(items) ? items : []).filter(Boolean);
  if (!values.length) {
    return "";
  }
  return `<span class="chip-list">${values
    .map((item) => `<span class="${className}">${escapeHtml(item)}</span>`)
    .join("")}</span>`;
}

function section(title, body, { iconName, count } = {}) {
  if (!body) {
    return "";
  }
  return `
    <section class="answer-section">
      <h3 class="answer-section-title">
        ${iconName ? icon(iconName, "icon-sm") : ""}
        <span>${escapeHtml(title)}</span>
        ${count ? `<span class="count-badge">${escapeHtml(count)}</span>` : ""}
      </h3>
      ${body}
    </section>
  `;
}

function priorityBadge(priority) {
  const tone =
    priority === "high" ? "tone-low" : priority === "medium" ? "tone-partial" : "tone-good";
  return `<span class="badge ${tone}">${escapeHtml(PRIORITY_LABELS[priority] ?? priority)}</span>`;
}

function jobLink(url) {
  const safe = safeExternalUrl(url);
  return safe
    ? `<a class="btn btn-ghost btn-xs" href="${escapeHtml(safe)}" target="_blank" rel="noopener noreferrer">${icon("external", "icon-sm")}Xem tin tuyển dụng</a>`
    : "";
}

/* ---------------------------------- jobs -------------------------------- */

function renderBreakdown(breakdown) {
  const entries = Object.entries(BREAKDOWN_LABELS)
    .map(([key, label]) => [label, Number(breakdown?.[key] ?? 0)])
    .filter(([, value]) => value > 0);
  if (!entries.length) {
    return "";
  }
  return `
    <ul class="result-breakdown">
      ${entries
        .map(
          ([label, value]) => `
            <li>
              <span>${escapeHtml(label)}</span>
              <span class="result-bar ${getScoreTone(value)}"><span style="width:${Math.max(0, Math.min(100, value))}%"></span></span>
              <span class="tabular">${Math.round(value)}</span>
            </li>
          `,
        )
        .join("")}
    </ul>
  `;
}

function renderRescore(job) {
  const previous = Number(job.previous_score);
  const evidence = (job.verified_evidence ?? []).filter(Boolean);
  if (!Number.isFinite(previous) && !evidence.length && !(job.match_attempts > 1)) {
    return "";
  }
  const score = Math.round(Number(job.overall_score) || 0);
  const change =
    Number.isFinite(previous) && Math.round(previous) !== score
      ? `Điểm ${Math.round(previous)} → ${score}`
      : "Đã chấm lại";
  const why = evidence.length
    ? ` với bằng chứng CV Agent xác nhận: ${evidence.slice(0, 2).join("; ")}`
    : "";
  return `<span class="result-job-loop">${icon("loop", "icon-sm")}${escapeHtml(change + why)}</span>`;
}

function renderMatchedJob(job) {
  const score = Math.round(Number(job.overall_score) || 0);
  const place = [job.company, job.location, WORK_MODE_LABELS[job.work_mode]].filter(Boolean);
  const total =
    (job.matched_requirements ?? 0) +
    (job.partial_requirements ?? 0) +
    (job.missing_requirements ?? 0);
  const facts = total
    ? `Đáp ứng ${job.matched_requirements}/${total} yêu cầu` +
      (job.partial_requirements ? ` · ${job.partial_requirements} một phần` : "") +
      (job.missing_requirements ? ` · thiếu ${job.missing_requirements}` : "")
    : "";
  const details = [
    renderBreakdown(job.breakdown),
    job.strengths?.length ? `<div><h5>Điểm mạnh</h5>${list(job.strengths)}</div>` : "",
    job.gaps?.length ? `<div><h5>Còn thiếu</h5>${list(job.gaps)}</div>` : "",
  ].join("");

  return `
    <li class="result-job">
      <div class="result-score ${getScoreTone(score)}" style="--score:${score}" aria-label="Điểm phù hợp ${score} trên 100">
        <span class="tabular">${score}</span>
      </div>
      <div class="result-job-main">
        <div class="result-job-head">
          <span class="job-ref">J${escapeHtml(job.rank)}</span>
          <h4>${escapeHtml(job.title)}</h4>
          <span class="badge ${VERDICT_TONES[job.verdict] ?? "tone-partial"}">${escapeHtml(VERDICT_LABELS[job.verdict] ?? job.verdict)}</span>
        </div>
        ${place.length ? `<p class="result-job-place">${escapeHtml(place.join(" · "))}</p>` : ""}
        <p class="result-job-reason">${escapeHtml(job.reason)}</p>
        <p class="result-job-action">${icon("arrow-right", "icon-sm")}<span>${escapeHtml(job.next_action)}</span></p>
        <div class="result-job-meta">
          ${facts ? `<span>${escapeHtml(facts)}</span>` : ""}
          ${renderRescore(job)}
        </div>
        ${
          job.missing_mandatory?.length
            ? `<p class="result-job-warning">${icon("alert", "icon-sm")}<span>Thiếu yêu cầu bắt buộc: ${escapeHtml(job.missing_mandatory.join("; "))}</span></p>`
            : ""
        }
        <div class="result-job-footer">
          ${details ? `<details class="result-job-details"><summary>Chi tiết so khớp</summary><div class="result-job-details-body">${details}</div></details>` : ""}
          ${jobLink(job.source_url)}
        </div>
      </div>
    </li>
  `;
}

function renderListing(item) {
  const place = [item.company, item.location, WORK_MODE_LABELS[item.work_mode]].filter(Boolean);
  return `
    <li class="answer-listing">
      <div class="answer-listing-head">
        <span class="job-ref">J${escapeHtml(item.rank)}</span>
        <h4>${escapeHtml(item.title)}</h4>
      </div>
      ${place.length ? `<p class="result-job-place">${escapeHtml(place.join(" · "))}</p>` : ""}
      ${chips(item.skills?.slice(0, 8))}
      <div class="result-job-footer">
        ${jobLink(item.source_url)}
      </div>
    </li>
  `;
}

/* ------------------------------ specialists ----------------------------- */

function renderCvReview(review) {
  if (!review) {
    return "";
  }
  const score = Math.round(Number(review.overall_score) || 0);
  const findings = (items) =>
    (items ?? [])
      .slice(0, 5)
      .map((item) => item.finding)
      .filter(Boolean);
  const improvements = sortByPriority(review.improvements ?? [])
    .slice(0, 6)
    .map(
      (item) => `
        <li class="answer-card">
          <div class="answer-card-head">
            <strong>${escapeHtml(CV_SECTION_LABELS[item.section] ?? item.section)}</strong>
            ${priorityBadge(item.priority)}
          </div>
          <p>${escapeHtml(item.issue)}</p>
          <p class="result-gap-action">${icon("arrow-right", "icon-sm")}<span>${escapeHtml(item.suggestion)}</span></p>
          ${item.example ? `<p class="answer-example">Ví dụ: ${escapeHtml(item.example)}</p>` : ""}
        </li>
      `,
    )
    .join("");
  const strengths = list(findings(review.strengths));
  const weaknesses = list(findings(review.weaknesses));
  return `
    <div class="answer-card answer-score-card">
      <div class="result-score ${getScoreTone(score)}" style="--score:${score}" aria-label="Điểm CV ${score} trên 100">
        <span class="tabular">${score}</span>
      </div>
      <div>
        <strong>${escapeHtml(CV_QUALITY_LABELS[review.quality_level] ?? review.quality_level)}</strong>
        <p>${escapeHtml(review.summary)}</p>
      </div>
    </div>
    ${
      strengths || weaknesses
        ? `<div class="result-columns">
            ${strengths ? `<div><h4>Điểm mạnh</h4>${strengths}</div>` : ""}
            ${weaknesses ? `<div><h4>Điểm yếu</h4>${weaknesses}</div>` : ""}
          </div>`
        : ""
    }
    ${improvements ? `<h4 class="answer-subtitle">Nên sửa</h4><ul class="result-gaps">${improvements}</ul>` : ""}
  `;
}

function renderMarketDemand(demand) {
  const items = (Array.isArray(demand) ? demand : [])
    .filter((item) => item?.skill)
    .sort((a, b) => (b.jobs ?? 0) - (a.jobs ?? 0));
  if (!items.length) {
    return "";
  }
  return `
    <h4 class="answer-subtitle">Nhu cầu thị trường <span class="muted">(Job Search Agent đếm cho Career Advisor)</span></h4>
    <ul class="demand-list">
      ${items
        .map(
          (item) => `<li><span>${escapeHtml(item.skill)}</span><span class="tabular">${escapeHtml(item.jobs)} tin</span></li>`,
        )
        .join("")}
    </ul>
  `;
}

/* Market outlook: what the Career Advisor's market tools read from the job
   store for a role (monthly share, jobs per level, stated salaries). One
   series, one hue; every value is also printed as text. */

const TREND_LABELS = {
  up: "\u2197 Đang tăng",
  down: "\u2198 Đang giảm",
  flat: "\u2192 Đi ngang",
  unknown: "Chưa đủ dữ liệu để kết luận",
};
const OUTLOOK_LEVEL_NAMES = { all: "Mọi cấp bậc", unknown: "Không ghi cấp bậc" };
const PAY_PERIODS = { annual: "năm", monthly: "tháng", hourly: "giờ" };

function formatShare(share) {
  return `${(Number(share ?? 0) * 100).toFixed(1).replace(".", ",")}%`;
}

function formatMoney(value) {
  return String(Math.round(Number(value ?? 0))).replace(/\B(?=(\d{3})+(?!\d))/g, ".");
}

function monthLabel(month) {
  const [, mm] = String(month).split("-");
  return mm ? `T${Number(mm)}` : String(month);
}

function renderOutlookTrend(outlook) {
  const months = (outlook.trend ?? []).filter((item) => item?.month);
  if (!months.length) {
    return "";
  }
  const peak = Math.max(...months.map((item) => Number(item.share) || 0)) || 1;
  const columns = months
    .map((item) => {
      const share = Number(item.share) || 0;
      // A month at zero draws nothing; any other month stays visible.
      const height = share > 0 ? Math.max(4, Math.round((share / peak) * 100)) : 0;
      const label = `${item.month}: ${formatShare(share)} (${item.jobs}/${item.total} tin)`;
      return `
        <li class="outlook-month" title="${escapeHtml(label)}">
          <span class="outlook-column" aria-hidden="true"><span style="height:${height}%"></span></span>
          <span class="tabular">${formatShare(share)}</span>
          <span class="muted">${escapeHtml(monthLabel(item.month))}</span>
          <span class="visually-hidden">${escapeHtml(label)}</span>
        </li>
      `;
    })
    .join("");
  const direction = outlook.trend_direction ?? "unknown";
  return `
    <div class="outlook-block">
      <div class="outlook-block-head">
        <h5>Tỷ lệ tin trên tổng tin đăng mỗi tháng</h5>
        <span class="badge badge-accent">${escapeHtml(TREND_LABELS[direction] ?? direction)}</span>
      </div>
      <ol class="outlook-trend" style="--months:${months.length}">${columns}</ol>
    </div>
  `;
}

function renderOutlookLevels(outlook) {
  const levels = (outlook.levels ?? []).filter((item) => item?.level);
  if (!levels.length) {
    return "";
  }
  const rows = levels
    .map((item) => {
      const width = Math.max(0, Math.min(100, (Number(item.share) || 0) * 100));
      const skills = (item.top_skills ?? []).slice(0, 5).join(", ");
      return `
        <li>
          <span>${escapeHtml(item.level)}</span>
          <span class="result-bar" title="${escapeHtml(`${item.level}: ${item.jobs} tin, ${formatShare(item.share)}`)}"><span style="width:${width}%"></span></span>
          <span class="tabular">${escapeHtml(item.jobs)} tin · ${formatShare(item.share)}</span>
          ${skills ? `<span class="outlook-skills muted">${escapeHtml(skills)}</span>` : ""}
        </li>
      `;
    })
    .join("");
  return `
    <div class="outlook-block">
      <div class="outlook-block-head"><h5>Theo cấp bậc và kỹ năng hay gặp</h5></div>
      <ul class="outlook-levels">${rows}</ul>
      ${
        outlook.unknown_level
          ? `<p class="outlook-footnote muted">${escapeHtml(outlook.unknown_level)} tin không ghi cấp bậc, không tính vào tỷ lệ.</p>`
          : ""
      }
    </div>
  `;
}

function renderOutlookSalary(outlook) {
  const bands = (outlook.salaries ?? []).filter((item) => item?.currency);
  if (!bands.length) {
    return "";
  }
  const rows = bands
    .map(
      (band) => `
        <li>
          <span>${escapeHtml(OUTLOOK_LEVEL_NAMES[band.level] ?? band.level)}</span>
          <span>${escapeHtml(`${band.currency}/${PAY_PERIODS[band.period] ?? band.period}`)}</span>
          <span class="tabular"><strong>${formatMoney(band.median)}</strong></span>
          <span class="muted tabular">${formatMoney(band.p25)}–${formatMoney(band.p75)} · ${escapeHtml(band.jobs)} tin</span>
        </li>
      `,
    )
    .join("");
  return `
    <div class="outlook-block">
      <div class="outlook-block-head"><h5>Lương ghi trong tin <span class="muted">(trung vị, khoảng giữa 50%)</span></h5></div>
      <ul class="outlook-salary">${rows}</ul>
    </div>
  `;
}

function renderMarketOutlook(outlooks) {
  const items = (Array.isArray(outlooks) ? outlooks : []).filter((item) => item?.role);
  return items
    .map((outlook) => {
      const months = (outlook.window ?? []).length === 2 ? ` · tin đăng ${outlook.window[0]} – ${outlook.window[1]}` : "";
      const caveats = list(outlook.caveats);
      return `
        <div class="outlook">
          <div>
            <h4 class="answer-subtitle">Thị trường: ${escapeHtml(outlook.role)}</h4>
            <p class="outlook-footnote muted">${escapeHtml(outlook.jobs)} tin${escapeHtml(months)} · Career Advisor đọc từ kho tin tuyển dụng</p>
          </div>
          ${renderOutlookTrend(outlook)}
          ${renderOutlookLevels(outlook)}
          ${renderOutlookSalary(outlook)}
          ${caveats ? `<div class="outlook-caveats"><h5>${icon("info", "icon-sm")}<span>Giới hạn của số liệu</span></h5>${caveats}</div>` : ""}
        </div>
      `;
    })
    .join("");
}

function renderCareerPlan(plan, demand, outlook) {
  if (!plan) {
    return renderMarketOutlook(outlook);
  }
  const roles = (plan.recommended_roles ?? [])
    .map(
      (role) => `
        <li class="answer-card">
          <div class="answer-card-head">
            <strong>${escapeHtml(role.role_title)}</strong>
            <span class="badge tone-good">${escapeHtml(READINESS_LABELS[role.readiness_level] ?? role.readiness_level)}</span>
          </div>
          <p>${escapeHtml(role.rationale)}</p>
        </li>
      `,
    )
    .join("");
  const gaps = sortByPriority(plan.skill_gaps ?? [])
    .slice(0, 6)
    .map(
      (gap) => `
        <li class="answer-card">
          <div class="answer-card-head"><strong>${escapeHtml(gap.skill)}</strong>${priorityBadge(gap.priority)}</div>
          <p>${escapeHtml(gap.reason)}</p>
          <p class="result-gap-action">${icon("arrow-right", "icon-sm")}<span>${escapeHtml(gap.recommended_action)}</span></p>
        </li>
      `,
    )
    .join("");
  const roadmap = (plan.roadmap ?? [])
    .map(
      (step) => `
        <li>
          <div class="roadmap-head">
            <strong>${escapeHtml(step.title)}</strong>
            <span class="muted">${escapeHtml(step.timeframe)}</span>
          </div>
          <p>${escapeHtml(step.objective)}</p>
          ${list(step.actions)}
        </li>
      `,
    )
    .join("");
  const projects = (plan.portfolio_projects ?? [])
    .map(
      (project) => `
        <li class="answer-card">
          <strong>${escapeHtml(project.title)}</strong>
          <p>${escapeHtml(project.purpose)}</p>
          ${chips(project.skills_practiced)}
        </li>
      `,
    )
    .join("");
  return `
    <p class="answer-lead"><strong>Mục tiêu:</strong> ${escapeHtml(plan.career_goal)}</p>
    ${renderMarketDemand(demand)}
    ${renderMarketOutlook(outlook)}
    ${roadmap ? `<h4 class="answer-subtitle">Lộ trình</h4><ol class="roadmap">${roadmap}</ol>` : ""}
    ${gaps ? `<h4 class="answer-subtitle">Kỹ năng cần bổ sung</h4><ul class="result-gaps">${gaps}</ul>` : ""}
    ${roles ? `<h4 class="answer-subtitle">Vị trí phù hợp</h4><ul class="result-gaps">${roles}</ul>` : ""}
    ${projects ? `<h4 class="answer-subtitle">Dự án nên làm</h4><ul class="result-gaps">${projects}</ul>` : ""}
  `;
}

function renderCoverLetter(letter, run) {
  if (!letter) {
    return "";
  }
  const runId = escapeHtml(run.run_id);
  const warnings = list(letter.grounding_warnings, "answer-list is-warning");
  const approval = run.cover_letter_approved_at
    ? `<span class="badge tone-good">${icon("check", "icon-sm")}Đã duyệt</span>`
    : `<button class="btn btn-primary btn-xs" type="button" data-approve-letter="${runId}">${icon("check", "icon-sm")}Duyệt</button>`;
  return `
    <div class="answer-card answer-letter${run.cover_letter_approved_at ? " is-approved" : ""}">
      <div class="answer-card-head">
        <strong>${escapeHtml(letter.subject)}</strong>
        <div class="answer-letter-actions">
          <button class="btn btn-secondary btn-xs" type="button" data-copy-letter="${runId}">${icon("copy", "icon-sm")}Sao chép</button>
          ${approval}
        </div>
      </div>
      <pre class="answer-letter-text">${escapeHtml(letter.full_text)}</pre>
      ${warnings ? `<h4 class="answer-subtitle">Cần kiểm tra lại</h4>${warnings}` : ""}
    </div>
  `;
}

function renderCritiqueResponses(responses) {
  const items = Array.isArray(responses) ? responses : [];
  if (!items.length) {
    return "";
  }
  return `
    <ul class="critique-list">
      ${items
        .map(
          (item) => `
            <li class="answer-card critique-card is-${escapeHtml(item.verdict)}">
              <div class="answer-card-head">
                <strong>${escapeHtml(agentName(item.agent))}</strong>
                <span class="badge ${CRITIQUE_VERDICT_TONES[item.verdict] ?? "tone-partial"}">${escapeHtml(CRITIQUE_VERDICT_LABELS[item.verdict] ?? item.verdict)}</span>
              </div>
              <p>${escapeHtml(item.reply)}</p>
              ${
                (item.evidence ?? []).length
                  ? `<div class="critique-evidence"><h5>Bằng chứng đã kiểm tra</h5>${list(item.evidence)}</div>`
                  : ""
              }
            </li>
          `,
        )
        .join("")}
    </ul>
  `;
}

function renderSkillGaps(gaps) {
  const sorted = sortByPriority(gaps ?? []);
  if (!sorted.length) {
    return "";
  }
  return `
    <ul class="result-gaps">
      ${sorted
        .map(
          (gap) => `
            <li class="answer-card">
              <div class="answer-card-head"><strong>${escapeHtml(gap.skill)}</strong>${priorityBadge(gap.priority)}</div>
              <p>${escapeHtml(gap.reason)}</p>
              <p class="result-gap-action">${icon("arrow-right", "icon-sm")}<span>${escapeHtml(gap.action)}</span></p>
            </li>
          `,
        )
        .join("")}
    </ul>
  `;
}

/* --------------------------------- trace -------------------------------- */

function renderMarker(step) {
  if (step.status === "running") {
    return `<span class="pipeline-marker is-running" aria-hidden="true"><span class="spinner"></span></span>`;
  }
  if (step.status === "done") {
    const warn = WARNING_STATUSES.has(step.lastStatus);
    return `<span class="pipeline-marker is-done${warn ? " is-warning" : ""}" aria-hidden="true">${icon(warn ? "alert" : "check", "icon-sm")}</span>`;
  }
  // Waiting: an empty circle (an agent icon such as a check would read as done).
  return `<span class="pipeline-marker is-pending" aria-hidden="true"></span>`;
}

/** The planned agents with their status and last report. */
export function renderSteps(run) {
  const steps = pipelineSteps(run);
  return `
    <ol class="chat-steps">
      ${steps
        .map(
          (step) => `
            <li class="chat-step is-${escapeHtml(step.status)}" data-agent="${escapeHtml(step.id)}">
              ${renderMarker(step)}
              <div class="chat-step-body">
                <div class="chat-step-title">
                  <strong>${escapeHtml(step.name)}</strong>
                  ${step.id !== "orchestrator_agent" && step.runs > 1 ? `<span class="pipeline-badge is-loop" title="Agent đã làm lại theo phản hồi">${icon("loop", "icon-sm")}×${step.runs}</span>` : ""}
                </div>
                ${step.lastReport && step.id !== "orchestrator_agent" ? `<p>${escapeHtml(step.lastReport)}</p>` : ""}
              </div>
            </li>
          `,
        )
        .join("")}
    </ol>
  `;
}

function renderGoals(goals) {
  return chips((goals ?? []).map((goal) => GOAL_LABELS[goal] ?? goal), "chip chip-accent");
}

export function renderAgentLog(messages) {
  const items = Array.isArray(messages) ? messages : [];
  if (!items.length) {
    return "";
  }
  return `
    <ol class="agent-log-list">
      ${items
        .map(
          (message) => `
            <li class="agent-log-item is-${escapeHtml(message.kind)}">
              <div class="agent-log-head">
                <span class="agent-log-seq tabular">#${escapeHtml(message.seq)}</span>
                <span class="agent-log-route">${escapeHtml(agentName(message.sender))} → ${escapeHtml(agentName(message.receiver))}</span>
                <span class="agent-log-kind">${escapeHtml(MESSAGE_KIND_LABELS[message.kind] ?? message.kind)}</span>
              </div>
              <p>${escapeHtml(message.content)}</p>
            </li>
          `,
        )
        .join("")}
    </ol>
  `;
}

function renderExchanges(messages) {
  const exchanges = agentExchanges(messages);
  if (!exchanges.length) {
    return "";
  }
  return `
    <ul class="agent-exchanges" aria-label="Trao đổi giữa các agent">
      ${exchanges
        .map(
          (item) => `
            <li class="agent-exchange is-${escapeHtml(item.type)}${item.found ? " is-found" : ""}">
              ${icon(item.type === "request" ? "loop" : "arrow-right", "icon-sm")}
              <div>
                <strong>${escapeHtml(item.fromName)} → ${escapeHtml(item.toName)}</strong>
                <p>${escapeHtml(item.question)}</p>
                ${item.answer ? `<p class="agent-exchange-answer">${escapeHtml(item.answer)}</p>` : ""}
              </div>
            </li>
          `,
        )
        .join("")}
    </ul>
  `;
}

/** While the run is going: which agent got the user's critique and its verdict. */
function renderCritiqueProgress(messages) {
  const critique = critiqueExchange(messages);
  if (!critique) {
    return "";
  }
  const answer = critique.answers.at(-1);
  const reply = answer
    ? `${CRITIQUE_VERDICT_LABELS[answer.verdict] ?? answer.verdict ?? ""}: ${answer.reply}`
    : "Đang kiểm tra ý kiến của bạn với bằng chứng…";
  return `
    <div class="agent-exchange is-critique${answer ? " is-found" : ""}">
      ${icon("flag", "icon-sm")}
      <div>
        <strong>Bạn → ${escapeHtml(critique.toName)}</strong>
        <p>${escapeHtml(critique.content)}</p>
        <p class="agent-exchange-answer">${escapeHtml(reply)}</p>
      </div>
    </div>
  `;
}

function renderLoops(messages) {
  const loops = reviewerLoops(messages);
  if (!loops.length) {
    return "";
  }
  return `
    <ul class="pipeline-branches is-live" aria-label="Các lần Reviewer gửi lại việc">
      ${loops
        .map(
          (loop) => `
            <li>${icon("loop", "icon-sm")}<span><strong>Gửi lại ${escapeHtml(loop.targetName)}</strong>${escapeHtml(loop.reason)}</span></li>
          `,
        )
        .join("")}
    </ul>
  `;
}

/** How the answer was produced: goals, plan, review loops, message log. */
export function renderTrace(run) {
  const plan = orchestratorPlan(run);
  const result = run?.result;
  const agents = (run?.plan ?? []).length;
  const rounds = result?.review?.rounds ?? 0;
  const exchanges = agentExchanges(run?.messages).length;
  const elapsed = formatElapsed(run?.created_at, run?.completed_at);
  const summary = [
    agents ? `${agents} agent` : "Trả lời trực tiếp",
    exchanges ? `${exchanges} trao đổi giữa agent` : "",
    rounds ? `${rounds} vòng kiểm duyệt` : "",
    elapsed,
  ]
    .filter(Boolean)
    .join(" · ");
  return `
    <details class="answer-trace">
      <summary>${icon("route", "icon-sm")}<span>Cách hệ thống xử lý</span><span class="muted">${escapeHtml(summary)}</span></summary>
      <div class="answer-trace-body">
        ${plan ? `<p class="answer-trace-plan">${escapeHtml(plan.content)}</p>` : ""}
        ${agents ? renderSteps(run) : ""}
        ${renderExchanges(run?.messages)}
        ${renderLoops(run?.messages)}
        ${result?.review?.approved_reason ? `<p class="result-review-approved">${icon("check", "icon-sm")}<span>${escapeHtml(result.review.approved_reason)}</span></p>` : ""}
        ${list(result?.review?.remaining_issues, "answer-list is-warning")}
        <details class="agent-log">
          <summary><span>Nhật ký trao đổi giữa các agent</span><span class="count-badge">${escapeHtml((run?.messages ?? []).length)}</span></summary>
          ${renderAgentLog(run?.messages)}
        </details>
      </div>
    </details>
  `;
}

/* -------------------------------- answer -------------------------------- */

export function renderAnswer(run) {
  const result = run?.result;
  if (!result) {
    return "";
  }
  const nextSteps = (result.next_steps ?? []).length
    ? `<ol class="result-steps">${result.next_steps
        .map((step) => `<li>${escapeHtml(step)}</li>`)
        .join("")}</ol>`
    : "";
  const attach = (result.missing_inputs ?? []).includes("cv")
    ? `<button class="btn btn-secondary btn-sm" type="button" data-action="attach">${icon("paperclip", "icon-sm")}Đính kèm CV</button>`
    : "";
  const jobs = result.recommended_jobs ?? [];
  const listings = result.job_listings ?? [];

  return `
    ${section("Phản hồi ý kiến của bạn", renderCritiqueResponses(result.critique_responses), { iconName: "check" })}
    <div class="answer-text">${renderMarkdownLite(result.answer)}</div>
    ${attach ? `<div class="answer-actions">${attach}</div>` : ""}
    ${section(
      "Công việc phù hợp",
      jobs.length
        ? `<ol class="result-jobs">${jobs.map(renderMatchedJob).join("")}</ol>`
        : "",
      { iconName: "briefcase", count: jobs.length },
    )}
    ${section(
      "Tin tuyển dụng tìm được",
      listings.length
        ? `<ul class="answer-listings">${listings.map(renderListing).join("")}</ul>`
        : "",
      { iconName: "search", count: listings.length },
    )}
    ${section("Nhận xét CV", renderCvReview(result.cv_review), { iconName: "pen" })}
    ${section("Lộ trình nghề nghiệp", renderCareerPlan(result.career_plan, result.market_demand, result.market_outlook), { iconName: "trend" })}
    ${section("Thư ứng tuyển", renderCoverLetter(result.cover_letter, run), { iconName: "mail" })}
    ${section("Kỹ năng cần bổ sung", renderSkillGaps(result.skill_gaps), { iconName: "layers" })}
    ${section("Cải thiện CV", list(result.cv_improvements), { iconName: "pen" })}
    ${section("Bước tiếp theo", nextSteps, { iconName: "list-check" })}
    ${renderTrace(run)}
  `;
}

/* ------------------------------- messages ------------------------------- */

export function renderUserMessage(run, { attachmentName = null } = {}) {
  const text = String(run?.message ?? "").trim();
  return `
    <div class="chat-bubble is-user">
      ${attachmentName ? `<span class="chat-attachment">${icon("paperclip", "icon-sm")}${escapeHtml(attachmentName)}</span>` : ""}
      ${text ? `<div class="chat-user-text">${escapeHtml(text)}</div>` : `<div class="chat-user-text muted">Đã gửi CV</div>`}
    </div>
  `;
}

function renderProgress(run) {
  const plan = orchestratorPlan(run);
  return `
    <div class="chat-progress" role="status">
      <div class="chat-progress-head">
        <span class="spinner" aria-hidden="true"></span>
        <strong>${escapeHtml(progressLine(run))}</strong>
      </div>
      ${isPlanned(run) ? `<div class="chat-progress-goals">${renderGoals(run.goals)}</div>` : ""}
      ${plan ? `<p class="chat-progress-plan">${escapeHtml(plan.content)}</p>` : ""}
      ${isPlanned(run) && (run.plan ?? []).length ? renderSteps(run) : ""}
      ${renderCritiqueProgress(run?.messages)}
      ${renderExchanges(run?.messages)}
      ${renderLoops(run?.messages)}
    </div>
  `;
}

function renderFailure(run) {
  return `
    <div class="alert alert-danger" role="alert">
      ${escapeHtml(run?.error_message || "Không thể trả lời tin nhắn này.")}
    </div>
    <div class="answer-actions">
      <button class="btn btn-secondary btn-sm" type="button" data-retry="${escapeHtml(run?.run_id ?? "")}">${icon("refresh", "icon-sm")}Gửi lại</button>
    </div>
    ${(run?.messages ?? []).length ? renderTrace(run) : ""}
  `;
}

export function renderAssistantMessage(run) {
  let body;
  if (run?.status === "failed") {
    body = renderFailure(run);
  } else if (run?.status === "completed" && run.result) {
    body = renderAnswer(run);
  } else {
    body = renderProgress(run);
  }
  return `
    <div class="chat-avatar" aria-hidden="true"><svg class="brand-mark"><use href="#brand-mark" /></svg></div>
    <div class="chat-bubble is-assistant">${body}</div>
  `;
}

/** A key that changes whenever the assistant message needs re-rendering. */
export function renderKey(run) {
  return JSON.stringify([
    run?.status,
    run?.current_agent,
    run?.goals,
    run?.steps?.map((step) => [step.status, step.runs]),
    (run?.messages ?? []).length,
    Boolean(run?.result),
    run?.cover_letter_approved_at ?? null,
  ]);
}
