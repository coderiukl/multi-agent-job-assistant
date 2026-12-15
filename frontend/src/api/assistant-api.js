import { requestJson } from "./http-client.js";

const ENDPOINT = "/api/v1/assistant";

/**
 * Sends one chat message. The Orchestrator analyses it and starts the
 * agents it needs; the returned run is polled with getAssistantRun.
 */
export async function sendAssistantMessage({ message = "", cvId = null, threadId = null }) {
  const payload = { message };
  if (cvId) {
    payload.cv_id = cvId;
  }
  if (threadId) {
    payload.thread_id = threadId;
  }
  const body = await requestJson(
    `${ENDPOINT}/messages`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
    "Không thể gửi tin nhắn.",
  );
  return body?.data ?? null;
}

/** Plan, agent progress, message log and (when finished) the answer. */
export async function getAssistantRun(runId) {
  const body = await requestJson(
    `${ENDPOINT}/runs/${encodeURIComponent(runId)}`,
    {},
    "Không thể tải câu trả lời.",
  );
  return body?.data ?? null;
}

/** Records that the user approved the cover letter of one answer. */
export async function approveCoverLetter(runId) {
  const body = await requestJson(
    `${ENDPOINT}/runs/${encodeURIComponent(runId)}/cover-letter/approve`,
    { method: "POST" },
    "Không thể duyệt thư ứng tuyển.",
  );
  return body?.data ?? null;
}

export async function listAssistantThreads(limit = 30) {
  const body = await requestJson(
    `${ENDPOINT}/threads?limit=${encodeURIComponent(limit)}`,
    {},
    "Không thể tải danh sách cuộc trò chuyện.",
  );
  return Array.isArray(body?.data) ? body.data : [];
}

export async function getAssistantThread(threadId) {
  const body = await requestJson(
    `${ENDPOINT}/threads/${encodeURIComponent(threadId)}`,
    {},
    "Không thể tải cuộc trò chuyện.",
  );
  return body?.data ?? null;
}

export async function deleteAssistantThread(threadId) {
  await requestJson(
    `${ENDPOINT}/threads/${encodeURIComponent(threadId)}`,
    { method: "DELETE" },
    "Không thể xóa cuộc trò chuyện.",
  );
}
