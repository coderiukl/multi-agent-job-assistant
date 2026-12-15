import {
  approveCoverLetter,
  deleteAssistantThread,
  getAssistantRun,
  getAssistantThread,
  listAssistantThreads,
  sendAssistantMessage,
} from "../../api/assistant-api.js";
import { getCvProcessingTask, uploadCv } from "../../api/cv-api.js";
import { confirmAction } from "../../shared/confirm-dialog.js";
import { escapeHtml } from "../../shared/html.js";
import { icon } from "../../shared/icons.js";
import { showToast } from "../../shared/toast.js";
import { getClipboardImageFiles, validateCvFiles } from "../cv/cv-validator.js";
import { formatThreadDate, isRunActive, threadTitle } from "./agents.js";
import {
  renderAssistantMessage,
  renderKey,
  renderUserMessage,
} from "./message-renderer.js";

const THREAD_KEY_PREFIX = "multi-agent-job-assistant-thread";
const CV_NAMES_KEY_PREFIX = "multi-agent-job-assistant-cv-names";
const RUN_POLL_MS = 1500;
const RUN_POLL_HIDDEN_MS = 5000;
const MAX_POLL_FAILURES = 6;
const MAX_MESSAGE_CHARS = 6000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function threadKey(userId) {
  return `${THREAD_KEY_PREFIX}:${userId || "anonymous"}`;
}

function cvNamesKey(userId) {
  return `${CV_NAMES_KEY_PREFIX}:${userId || "anonymous"}`;
}

export function forgetAssistantSession(userId) {
  try {
    sessionStorage.removeItem(threadKey(userId));
    sessionStorage.removeItem(cvNamesKey(userId));
  } catch {}
}

export function createChatController({ getUserId }) {
  const $ = (id) => document.getElementById(id);
  const el = {
    sidebar: $("chat-sidebar"),
    sidebarToggle: $("sidebar-toggle"),
    scrim: $("sidebar-scrim"),
    newChat: $("new-chat-button"),
    threadList: $("thread-list"),
    threadEmpty: $("thread-empty"),
    scroll: $("chat-scroll"),
    welcome: $("chat-welcome"),
    messages: $("chat-messages"),
    form: $("chat-composer"),
    input: $("composer-input"),
    send: $("send-button"),
    attach: $("attach-button"),
    fileInput: $("cv-file-input"),
    attachment: $("composer-attachment"),
    error: $("composer-error"),
    context: $("composer-context"),
  };

  let threads = [];
  let activeThreadId = null;
  let runs = [];
  // Incremented whenever the conversation shown changes; stale async work
  // compares its ticket and stops.
  let generation = 0;
  let sending = false;
  let attachment = null; // { name, status, cvId, error, ticket }
  let attachTicket = 0;
  const renderKeys = new Map();

  /* ----------------------------- CV names ----------------------------- */

  function loadCvNames() {
    try {
      return JSON.parse(sessionStorage.getItem(cvNamesKey(getUserId())) ?? "{}") ?? {};
    } catch {
      return {};
    }
  }

  function rememberCvName(cvId, name) {
    const names = loadCvNames();
    names[cvId] = name;
    try {
      sessionStorage.setItem(cvNamesKey(getUserId()), JSON.stringify(names));
    } catch {}
  }

  /* ------------------------------ threads ----------------------------- */

  async function loadThreads() {
    try {
      threads = await listAssistantThreads(50);
    } catch {
      threads = [];
    }
    renderThreads();
  }

  function renderThreads() {
    el.threadEmpty.hidden = threads.length > 0;
    el.threadList.innerHTML = threads
      .map((thread) => {
        const active = thread.thread_id === activeThreadId;
        const busy = thread.last_status === "queued" || thread.last_status === "running";
        return `
          <li class="thread-item${active ? " is-active" : ""}">
            <button class="thread-open" type="button" data-thread-id="${escapeHtml(thread.thread_id)}"
              ${active ? 'aria-current="true"' : ""}>
              <span class="thread-title">${escapeHtml(threadTitle(thread))}</span>
              <span class="thread-meta">
                ${busy ? `<span class="spinner spinner-xs" aria-hidden="true"></span>` : ""}
                ${thread.cv_id ? `${icon("paperclip", "icon-xs")}` : ""}
                <span>${escapeHtml(formatThreadDate(thread.updated_at))}</span>
              </span>
            </button>
            <button class="icon-button thread-delete" type="button" data-delete-thread="${escapeHtml(thread.thread_id)}"
              aria-label="Xóa cuộc trò chuyện" title="Xóa cuộc trò chuyện">${icon("trash", "icon-sm")}</button>
          </li>
        `;
      })
      .join("");
  }

  function rememberThread(threadId) {
    try {
      if (threadId) {
        sessionStorage.setItem(threadKey(getUserId()), threadId);
      } else {
        sessionStorage.removeItem(threadKey(getUserId()));
      }
    } catch {}
  }

  async function openThread(threadId) {
    const ticket = ++generation;
    activeThreadId = threadId;
    rememberThread(threadId);
    renderThreads();
    closeSidebar();
    runs = [];
    renderKeys.clear();
    el.messages.innerHTML = `<li class="chat-loading"><span class="spinner" aria-hidden="true"></span>Đang tải cuộc trò chuyện…</li>`;
    el.welcome.hidden = true;
    try {
      const thread = await getAssistantThread(threadId);
      if (ticket !== generation) {
        return;
      }
      runs = Array.isArray(thread?.runs) ? thread.runs : [];
      renderConversation();
      scrollToBottom();
      const active = runs.find(isRunActive);
      if (active) {
        void followRun(active.run_id, ticket);
      }
    } catch (error) {
      if (ticket !== generation) {
        return;
      }
      if (error?.status === 404) {
        rememberThread(null);
        startNewChat();
        void loadThreads();
        return;
      }
      el.messages.innerHTML = "";
      showError(error?.message || "Không thể tải cuộc trò chuyện.");
    }
  }

  function startNewChat() {
    generation += 1;
    activeThreadId = null;
    rememberThread(null);
    runs = [];
    renderKeys.clear();
    el.messages.innerHTML = "";
    el.welcome.hidden = false;
    renderThreads();
    renderContext();
    closeSidebar();
    showError(null);
    el.input.focus();
  }

  async function removeThread(threadId) {
    const thread = threads.find((item) => item.thread_id === threadId);
    const confirmed = await confirmAction({
      title: "Xóa cuộc trò chuyện?",
      message: `"${threadTitle(thread)}" và mọi câu trả lời trong đó sẽ bị xóa vĩnh viễn.`,
      confirmLabel: "Xóa",
    });
    if (!confirmed) {
      return;
    }
    try {
      await deleteAssistantThread(threadId);
      threads = threads.filter((item) => item.thread_id !== threadId);
      if (threadId === activeThreadId) {
        startNewChat();
      }
      renderThreads();
      showToast("Đã xóa cuộc trò chuyện.");
    } catch (error) {
      showToast(error?.message || "Không thể xóa cuộc trò chuyện.", { tone: "danger" });
    }
  }

  /* ---------------------------- conversation -------------------------- */

  function attachmentNameFor(run, index) {
    if (!run.cv_id) {
      return null;
    }
    const previous = index > 0 ? runs[index - 1]?.cv_id : null;
    if (run.cv_id === previous) {
      return null;
    }
    return loadCvNames()[run.cv_id] ?? "CV";
  }

  function renderConversation() {
    el.welcome.hidden = runs.length > 0;
    el.messages.innerHTML = runs
      .map(
        (run, index) => `
          <li class="chat-turn" data-run-id="${escapeHtml(run.run_id)}">
            <div class="chat-row is-user">${renderUserMessage(run, { attachmentName: attachmentNameFor(run, index) })}</div>
            <div class="chat-row is-assistant" data-assistant-for="${escapeHtml(run.run_id)}">${renderAssistantMessage(run)}</div>
          </li>
        `,
      )
      .join("");
    renderKeys.clear();
    for (const run of runs) {
      renderKeys.set(run.run_id, renderKey(run));
    }
    renderContext();
  }

  function appendRun(run) {
    runs.push(run);
    el.welcome.hidden = true;
    const index = runs.length - 1;
    el.messages.insertAdjacentHTML(
      "beforeend",
      `
        <li class="chat-turn" data-run-id="${escapeHtml(run.run_id)}">
          <div class="chat-row is-user">${renderUserMessage(run, { attachmentName: attachmentNameFor(run, index) })}</div>
          <div class="chat-row is-assistant" data-assistant-for="${escapeHtml(run.run_id)}">${renderAssistantMessage(run)}</div>
        </li>
      `,
    );
    renderKeys.set(run.run_id, renderKey(run));
    renderContext();
  }

  function updateRun(run) {
    const index = runs.findIndex((item) => item.run_id === run.run_id);
    if (index < 0) {
      return;
    }
    runs[index] = run;
    const key = renderKey(run);
    if (renderKeys.get(run.run_id) === key) {
      return;
    }
    renderKeys.set(run.run_id, key);
    const row = el.messages.querySelector(`[data-assistant-for="${CSS.escape(run.run_id)}"]`);
    if (!row) {
      return;
    }
    // Keep the trace and job details the user opened while it updates.
    const nearBottom = isNearBottom();
    row.innerHTML = renderAssistantMessage(run);
    if (nearBottom) {
      scrollToBottom();
    }
  }

  async function followRun(runId, ticket) {
    let failures = 0;
    let run = runs.find((item) => item.run_id === runId);
    while (ticket === generation && isRunActive(run)) {
      await sleep(document.hidden ? RUN_POLL_HIDDEN_MS : RUN_POLL_MS);
      if (ticket !== generation) {
        return;
      }
      try {
        run = await getAssistantRun(runId);
        failures = 0;
      } catch (error) {
        if (error?.status === 401 || error?.status === 404 || ++failures >= MAX_POLL_FAILURES) {
          showError(
            error?.status === 404
              ? "Không tìm thấy tin nhắn này nữa."
              : "Mất kết nối khi chờ câu trả lời. Hãy tải lại trang để xem tiếp.",
          );
          return;
        }
        continue;
      }
      if (ticket !== generation || !run) {
        return;
      }
      updateRun(run);
    }
    if (ticket === generation) {
      updateComposer();
      void loadThreads();
    }
  }

  /* ------------------------------ sending ----------------------------- */

  function threadCvId() {
    return [...runs].reverse().find((run) => run.cv_id)?.cv_id ?? null;
  }

  function activeRun() {
    return runs.find(isRunActive) ?? null;
  }

  async function send(text = el.input.value, { retryOf = null } = {}) {
    const message = String(text ?? "").trim().slice(0, MAX_MESSAGE_CHARS);
    const cvId = retryOf ? retryOf.cv_id : attachment?.status === "ready" ? attachment.cvId : null;
    if (sending || activeRun() || (!message && !cvId)) {
      return;
    }
    if (attachment && attachment.status !== "ready" && !retryOf) {
      showError(
        attachment.status === "error"
          ? "CV chưa đọc được. Hãy bỏ tệp này hoặc chọn tệp khác."
          : "Đợi CV đọc xong rồi gửi nhé.",
      );
      return;
    }

    const ticket = generation;
    sending = true;
    showError(null);
    updateComposer();
    try {
      const run = await sendAssistantMessage({
        message,
        cvId: retryOf ? null : cvId,
        threadId: activeThreadId,
      });
      if (!run) {
        throw new Error("Máy chủ không trả về tin nhắn.");
      }
      if (ticket !== generation) {
        return;
      }
      if (!retryOf) {
        el.input.value = "";
        autoResize();
        clearAttachment();
      }
      const isNew = !activeThreadId;
      activeThreadId = run.thread_id ?? run.run_id;
      rememberThread(activeThreadId);
      appendRun(run);
      scrollToBottom();
      if (isNew) {
        void loadThreads();
      }
      sending = false;
      updateComposer();
      await followRun(run.run_id, ticket);
    } catch (error) {
      if (ticket === generation) {
        showError(error?.message || "Không thể gửi tin nhắn.");
      }
    } finally {
      sending = false;
      updateComposer();
    }
  }

  /* ---------------------------- attachment ---------------------------- */

  async function attachFiles(fileList) {
    const files = Array.from(fileList ?? []);
    if (!files.length) {
      return;
    }
    const invalid = validateCvFiles(files);
    if (invalid) {
      showError(invalid);
      return;
    }
    showError(null);
    const ticket = ++attachTicket;
    const name = files.length === 1 ? files[0].name : `CV (${files.length} ảnh)`;
    attachment = { name, status: "uploading", cvId: null, error: null };
    renderAttachment();
    updateComposer();
    try {
      const uploaded = await uploadCv(files);
      if (ticket !== attachTicket) {
        return;
      }
      if (!uploaded.fileId || !uploaded.taskId) {
        throw new Error("Máy chủ chưa trả về mã CV.");
      }
      attachment = { ...attachment, status: "parsing", cvId: uploaded.fileId };
      renderAttachment();
      await waitForCv(uploaded.taskId, ticket);
      if (ticket !== attachTicket) {
        return;
      }
      rememberCvName(uploaded.fileId, name);
      attachment = { ...attachment, status: "ready" };
    } catch (error) {
      if (ticket !== attachTicket) {
        return;
      }
      attachment = { ...attachment, status: "error", error: error?.message || "Không đọc được CV." };
    }
    renderAttachment();
    updateComposer();
  }

  async function waitForCv(taskId, ticket) {
    let delay = 750;
    let failures = 0;
    while (ticket === attachTicket) {
      let task = null;
      try {
        task = await getCvProcessingTask(taskId);
        failures = 0;
      } catch (error) {
        if (error?.status === 401 || error?.status === 404 || ++failures > 4) {
          throw error;
        }
      }
      if (task?.status === "completed") {
        return task;
      }
      if (task?.status === "failed") {
        throw new Error(task.errorMessage || "Không đọc được CV. Hãy thử một file rõ hơn.");
      }
      await sleep(delay);
      delay = Math.min(Math.round(delay * 1.6), 5000);
    }
    return null;
  }

  function clearAttachment() {
    attachTicket += 1;
    attachment = null;
    el.fileInput.value = "";
    renderAttachment();
    updateComposer();
  }

  function renderAttachment() {
    if (!attachment) {
      el.attachment.hidden = true;
      el.attachment.innerHTML = "";
      return;
    }
    const states = {
      uploading: ["Đang tải CV lên…", true],
      parsing: ["CV Parser đang đọc CV…", true],
      ready: ["Sẵn sàng gửi cùng tin nhắn", false],
      error: [attachment.error, false],
    };
    const [label, spinning] = states[attachment.status] ?? ["", false];
    el.attachment.hidden = false;
    el.attachment.innerHTML = `
      <span class="composer-chip is-${escapeHtml(attachment.status)}">
        ${spinning ? `<span class="spinner spinner-xs" aria-hidden="true"></span>` : icon(attachment.status === "error" ? "alert" : "file", "icon-sm")}
        <span class="composer-chip-name">${escapeHtml(attachment.name)}</span>
        <span class="composer-chip-status">${escapeHtml(label)}</span>
        <button class="icon-button" type="button" data-action="remove-attachment" aria-label="Bỏ CV đính kèm">${icon("x", "icon-sm")}</button>
      </span>
    `;
  }

  /* ------------------------------ composer ---------------------------- */

  function renderContext() {
    const cvId = threadCvId();
    el.context.hidden = !cvId || Boolean(attachment);
    el.context.innerHTML = cvId
      ? `${icon("paperclip", "icon-xs")}<span>Đang dùng ${escapeHtml(loadCvNames()[cvId] ?? "CV")} đã gửi trong cuộc trò chuyện này</span>`
      : "";
  }

  function updateComposer() {
    const busy = sending || Boolean(activeRun());
    const waitingCv = attachment && (attachment.status === "uploading" || attachment.status === "parsing");
    const hasContent = el.input.value.trim() || attachment?.status === "ready";
    el.send.disabled = busy || waitingCv || !hasContent;
    el.send.setAttribute("aria-busy", String(busy));
    el.send.title = busy
      ? "Trợ lý đang trả lời"
      : waitingCv
        ? "Đang đọc CV"
        : "Gửi (Enter)";
    el.attach.disabled = Boolean(waitingCv);
    renderContext();
  }

  function autoResize() {
    el.input.style.height = "auto";
    el.input.style.height = `${Math.min(el.input.scrollHeight, 240)}px`;
  }

  function showError(message) {
    el.error.textContent = message ?? "";
    el.error.hidden = !message;
  }

  function isNearBottom() {
    const scroll = el.scroll;
    return scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 160;
  }

  function scrollToBottom() {
    requestAnimationFrame(() => {
      el.scroll.scrollTo({ top: el.scroll.scrollHeight, behavior: "smooth" });
    });
  }

  /* ------------------------------ sidebar ----------------------------- */

  function openSidebar() {
    el.sidebar.classList.add("is-open");
    el.scrim.hidden = false;
  }

  function closeSidebar() {
    el.sidebar.classList.remove("is-open");
    el.scrim.hidden = true;
  }

  /* ------------------------------- events ----------------------------- */

  async function copyLetter(runId) {
    const run = runs.find((item) => item.run_id === runId);
    const text = run?.result?.cover_letter?.full_text;
    if (!text) {
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      showToast("Đã sao chép thư ứng tuyển.");
    } catch {
      showToast("Không sao chép được, hãy chọn và sao chép thủ công.", { tone: "danger" });
    }
  }

  async function approveLetter(runId, button) {
    const run = runs.find((item) => item.run_id === runId);
    const letter = run?.result?.cover_letter;
    if (!letter || run.cover_letter_approved_at) {
      return;
    }
    const warnings = letter.grounding_warnings?.length ?? 0;
    if (warnings) {
      const confirmed = await confirmAction({
        title: "Duyệt thư ứng tuyển?",
        message: `Thư còn ${warnings} điểm chưa đối chiếu được với CV (mục "Cần kiểm tra lại"). Bạn vẫn muốn duyệt?`,
        confirmLabel: "Vẫn duyệt",
        tone: "primary",
      });
      if (!confirmed) {
        return;
      }
    }
    const ticket = generation;
    button.disabled = true;
    try {
      const approved = await approveCoverLetter(runId);
      if (ticket !== generation) {
        return;
      }
      if (approved) {
        updateRun(approved);
      }
      showToast("Đã duyệt thư ứng tuyển.");
    } catch (error) {
      button.disabled = false;
      showToast(error?.message || "Không thể duyệt thư ứng tuyển.", { tone: "danger" });
    }
  }

  function bindEvents() {
    el.form.addEventListener("submit", (event) => {
      event.preventDefault();
      void send();
    });
    el.input.addEventListener("input", () => {
      autoResize();
      updateComposer();
    });
    el.input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        void send();
      }
    });
    el.input.addEventListener("paste", (event) => {
      const images = getClipboardImageFiles(event.clipboardData);
      if (images.length) {
        event.preventDefault();
        void attachFiles(images);
      }
    });
    el.attach.addEventListener("click", () => el.fileInput.click());
    el.fileInput.addEventListener("change", () => void attachFiles(el.fileInput.files));
    el.attachment.addEventListener("click", (event) => {
      if (event.target.closest('[data-action="remove-attachment"]')) {
        clearAttachment();
      }
    });

    for (const type of ["dragenter", "dragover"]) {
      el.form.addEventListener(type, (event) => {
        event.preventDefault();
        el.form.classList.add("is-dragging");
      });
    }
    for (const type of ["dragleave", "drop"]) {
      el.form.addEventListener(type, () => el.form.classList.remove("is-dragging"));
    }
    el.form.addEventListener("drop", (event) => {
      event.preventDefault();
      if (event.dataTransfer?.files?.length) {
        void attachFiles(event.dataTransfer.files);
      }
    });

    el.newChat.addEventListener("click", () => startNewChat());
    el.sidebarToggle?.addEventListener("click", () => {
      if (el.sidebar.classList.contains("is-open")) {
        closeSidebar();
      } else {
        openSidebar();
      }
    });
    el.scrim.addEventListener("click", () => closeSidebar());
    el.threadList.addEventListener("click", (event) => {
      const remove = event.target.closest("[data-delete-thread]");
      if (remove) {
        void removeThread(remove.dataset.deleteThread);
        return;
      }
      const open = event.target.closest("[data-thread-id]");
      if (open && open.dataset.threadId !== activeThreadId) {
        void openThread(open.dataset.threadId);
      } else if (open) {
        closeSidebar();
      }
    });

    // Buttons inside answers: attach a CV, copy or approve a letter, retry.
    document.addEventListener("click", (event) => {
      if (event.target.closest('[data-action="attach"]')) {
        el.fileInput.click();
        return;
      }
      const copy = event.target.closest("[data-copy-letter]");
      if (copy) {
        void copyLetter(copy.dataset.copyLetter);
        return;
      }
      const approve = event.target.closest("[data-approve-letter]");
      if (approve) {
        void approveLetter(approve.dataset.approveLetter, approve);
        return;
      }
      const retry = event.target.closest("[data-retry]");
      if (retry) {
        const run = runs.find((item) => item.run_id === retry.dataset.retry);
        if (run) {
          void send(run.message, { retryOf: run });
        }
      }
    });
  }

  async function start() {
    bindEvents();
    updateComposer();
    await loadThreads();
    let saved = null;
    try {
      saved = sessionStorage.getItem(threadKey(getUserId()));
    } catch {
      saved = null;
    }
    if (saved && threads.some((thread) => thread.thread_id === saved)) {
      await openThread(saved);
      return;
    }
    startNewChat();
  }

  return { start };
}
