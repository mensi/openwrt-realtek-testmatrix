const reportCache = new Map();

async function requestJSON(url, opts = {}) {
  const resp = await fetch(url, {
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      "X-Requested-With": "rtm",
      ...(opts.headers || {}),
    },
    ...opts,
  });
  if (!resp.ok) {
    let msg = `${resp.status} ${resp.statusText}`;
    try {
      const err = await resp.json();
      if (err.detail) msg = err.detail;
    } catch {
      // ignore non-json error body
    }
    throw new Error(msg);
  }
  return resp.json();
}

export async function fetchMatrix({ limit = 20, cursor = null, includeMerged = true, q = "" } = {}) {
  if (!cursor) {
    reportCache.clear();
  }
  const params = new URLSearchParams();
  params.set("limit", String(limit));
  params.set("include_merged", includeMerged ? "true" : "false");
  if (cursor) params.set("cursor", cursor);
  if (q && q.trim()) params.set("q", q.trim());
  return requestJSON(`/api/matrix?${params.toString()}`);
}

export async function fetchTestHistory(
  testId,
  { device = "", includeCherrypicks = true, includeMerged = true, limit = 50, cursor = null } = {}
) {
  const params = new URLSearchParams();
  params.set("include_cherrypicks", includeCherrypicks ? "true" : "false");
  params.set("include_merged", includeMerged ? "true" : "false");
  params.set("limit", String(limit));
  if (device) params.set("device", device);
  if (cursor) params.set("cursor", cursor);
  return requestJSON(`/api/tests/${encodeURIComponent(testId)}/history?${params.toString()}`);
}

export async function fetchOverview({ includeCherrypicks = true } = {}) {
  const params = new URLSearchParams();
  params.set("include_cherrypicks", includeCherrypicks ? "true" : "false");
  return requestJSON(`/api/overview?${params.toString()}`);
}

export async function fetchReportDetail(reportId) {
  if (!reportId) return null;
  if (reportCache.has(reportId)) return reportCache.get(reportId);
  const data = await requestJSON(`/api/reports/${encodeURIComponent(reportId)}`);
  reportCache.set(reportId, data);
  return data;
}

export async function deleteReport(reportId) {
  reportCache.delete(reportId);
  return requestJSON(`/api/reports/${encodeURIComponent(reportId)}`, { method: "DELETE" });
}

export async function updateCherryPick(patchId, payload) {
  return requestJSON(`/api/cherrypicks/${encodeURIComponent(patchId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export async function fetchMe() {
  return requestJSON("/api/me");
}

export async function bootstrapLogin(token) {
  return requestJSON("/api/auth/bootstrap", {
    method: "POST",
    body: JSON.stringify({ token }),
  });
}

export async function logout() {
  return requestJSON("/api/auth/logout", { method: "POST" });
}

export async function fetchTokens() {
  return requestJSON("/api/tokens");
}

export async function createToken(name) {
  return requestJSON("/api/tokens", {
    method: "POST",
    body: JSON.stringify({ name }),
  });
}

export async function revokeToken(tokenId) {
  return requestJSON(`/api/tokens/${encodeURIComponent(tokenId)}`, { method: "DELETE" });
}

export async function fetchAdminUsers() {
  return requestJSON("/api/admin/users");
}

export async function updateAdminUser(userId, payload) {
  return requestJSON(`/api/admin/users/${encodeURIComponent(userId)}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}
