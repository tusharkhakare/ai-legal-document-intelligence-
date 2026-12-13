const API = "";
const STORAGE_KEY = "ai_legal_user";

const state = {
  user: null,
  documents: [],
  selectedDoc: null,
  threadId: null,
  analysisResult: null,
};

const $ = (id) => document.getElementById(id);

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function toast(msg, isError = false) {
  const el = document.createElement("div");
  el.className = "toast";
  el.style.borderColor = isError ? "rgba(239,68,68,0.6)" : "rgba(59,130,246,0.5)";
  el.textContent = msg;
  $("toast-container").appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

async function api(path, opts = {}) {
  const headers = new Headers(opts.headers || {});
  if (state.user?.email) {
    headers.set("X-User-Email", state.user.email);
  }
  const res = await fetch(`${API}${path}`, { ...opts, headers });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = Array.isArray(data.detail)
      ? data.detail.map((d) => `${d.loc?.slice(-1)[0] || "field"}: ${d.msg}`).join("; ")
      : data.detail || `Request failed (${res.status})`;
    throw new Error(msg);
  }
  return data;
}

/* ---------------- AUTH ---------------- */

function setAuthTab(tab) {
  const isSignin = tab === "signin";
  $("tab-btn-signin").classList.toggle("active", isSignin);
  $("tab-btn-signup").classList.toggle("active", !isSignin);
  $("signin-form").classList.toggle("hidden", !isSignin);
  $("signup-form").classList.toggle("hidden", isSignin);
}

function loginSuccess(user) {
  state.user = user;
  localStorage.setItem(STORAGE_KEY, JSON.stringify(user));
  renderApp();
}

function logout() {
  state.user = null;
  state.selectedDoc = null;
  state.analysisResult = null;
  localStorage.removeItem(STORAGE_KEY);
  $("app-view").classList.add("hidden");
  $("auth-view").classList.remove("hidden");
}

async function initAuth() {
  const params = new URLSearchParams(window.location.search);
  const code = params.get("code");
  if (code) {
    try {
      const user = await api("/auth/google/callback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code, redirect_uri: window.location.origin }),
      });
      window.history.replaceState({}, "", "/");
      loginSuccess(user);
      return;
    } catch (e) {
      toast(e.message, true);
      window.history.replaceState({}, "", "/");
    }
  }

  const saved = localStorage.getItem(STORAGE_KEY);
  if (saved) {
    try {
      state.user = JSON.parse(saved);
      renderApp();
      return;
    } catch {
      localStorage.removeItem(STORAGE_KEY);
    }
  }

  try {
    const g = await api(`/auth/google/url?redirect_uri=${encodeURIComponent(window.location.origin)}`);
    if (g.configured && g.auth_url) {
      $("google-oauth-btn").href = g.auth_url;
      $("google-oauth-wrap").classList.remove("hidden");
    }
  } catch { /* optional */ }
}

$("tab-btn-signin").onclick = () => setAuthTab("signin");
$("tab-btn-signup").onclick = () => setAuthTab("signup");
$("logout-btn").onclick = logout;

$("signin-form").onsubmit = async (e) => {
  e.preventDefault();
  try {
    const user = await api("/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        email: $("signin-email").value.trim(),
        password: $("signin-password").value,
      }),
    });
    toast(`Welcome back, ${user.full_name}`);
    loginSuccess(user);
  } catch (err) {
    toast(err.message, true);
  }
};

$("signup-form").onsubmit = async (e) => {
  e.preventDefault();
  const pw = $("signup-password").value;
  const pw2 = $("signup-password2").value;
  if (pw !== pw2) return toast("Passwords do not match.", true);
  try {
    const user = await api("/auth/signup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        full_name: $("signup-name").value.trim(),
        email: $("signup-email").value.trim(),
        password: pw,
      }),
    });
    toast("Account created!");
    loginSuccess(user);
  } catch (err) {
    toast(err.message, true);
  }
};

/* ---------------- APP RENDER & NAV ---------------- */

function renderApp() {
  $("auth-view").classList.add("hidden");
  $("app-view").classList.remove("hidden");

  const badge = state.user.role === "admin" ? "🛡️ " : "👤 ";
  $("user-display-name").textContent = badge + (state.user.full_name || state.user.email);
  $("user-display-email").textContent = state.user.email;

  if (state.user.role === "admin") {
    $("admin-panel").classList.remove("hidden");
    loadAdminUsers();
  } else {
    $("admin-panel").classList.add("hidden");
  }

  loadDocuments();
  loadLearnedRules();
}

document.querySelectorAll(".nav-tab").forEach((btn) => {
  btn.onclick = () => {
    document.querySelectorAll(".nav-tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const target = btn.dataset.tab;
    ["audit", "qa", "clause", "history"].forEach((t) => {
      $(`tab-${t}`).classList.toggle("hidden", t !== target);
    });
    if (target === "history") loadHistory();
  };
});

/* ---------------- ADMIN USERS ---------------- */

async function loadAdminUsers() {
  try {
    const users = await api("/auth/users");
    const box = $("admin-users-list");
    box.innerHTML = users
      .map(
        (u) => `
      <div class="doc-item" style="cursor:default;">
        <div style="overflow:hidden;">
          <div class="doc-item-name">${esc(u.email)}</div>
          <div style="font-size:0.7rem;color:var(--text-dim);">${esc(u.role)} • ${u.is_active ? "Active" : "Disabled"}</div>
        </div>
        ${
          u.email !== state.user.email
            ? `<button class="btn btn-sm ${u.is_active ? "btn-danger" : "btn-success"}" onclick="toggleUser(${u.id}, ${!u.is_active})">${u.is_active ? "Disable" : "Enable"}</button>`
            : ""
        }
      </div>`
      )
      .join("");
  } catch (e) {
    toast(e.message, true);
  }
}

window.toggleUser = async (id, active) => {
  try {
    await api(`/auth/users/${id}/status`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ is_active: active }),
    });
    loadAdminUsers();
    toast("User status updated");
  } catch (e) {
    toast(e.message, true);
  }
};

/* ---------------- DOCUMENTS ---------------- */

async function loadDocuments() {
  try {
    const docs = await api("/documents");
    state.documents = docs;
    const list = $("doc-list");
    if (!docs.length) {
      list.innerHTML = `<div style="font-size:0.8rem;color:var(--text-dim);padding:6px;">No documents uploaded yet.</div>`;
      return;
    }
    list.innerHTML = docs
      .map(
        (d) => `
      <div class="doc-item ${state.selectedDoc?.id === d.id ? "active" : ""}" onclick="selectDoc(${d.id})">
        <div style="overflow:hidden;">
          <div class="doc-item-name">📄 ${esc(d.file_name)}</div>
          <div style="font-size:0.7rem;color:var(--text-dim);">${esc(d.status || "uploaded")}</div>
        </div>
        <button class="btn btn-danger btn-sm" onclick="event.stopPropagation(); deleteDoc(${d.id})">✕</button>
      </div>`
      )
      .join("");

    if (!state.selectedDoc && docs.length) {
      selectDoc(docs[0].id);
    }
  } catch (e) {
    toast(e.message, true);
  }
}

window.selectDoc = (id) => {
  state.selectedDoc = state.documents.find((d) => d.id === id) || null;
  $("selected-doc-badge").textContent = state.selectedDoc ? `📄 ${state.selectedDoc.file_name}` : "No document selected";
  document.querySelectorAll("#doc-list .doc-item").forEach((el, idx) => {
    el.classList.toggle("active", state.documents[idx]?.id === id);
  });
};

window.deleteDoc = async (id) => {
  try {
    await api(`/documents/${id}`, { method: "DELETE" });
    if (state.selectedDoc?.id === id) state.selectedDoc = null;
    toast("Document deleted");
    loadDocuments();
  } catch (e) {
    toast(e.message, true);
  }
};

async function uploadFile(file) {
  if (!file) return;
  const fd = new FormData();
  fd.append("file", file);
  try {
    const doc = await api("/documents", { method: "POST", body: fd });
    toast(`Uploaded ${doc.file_name}`);
    await loadDocuments();
    selectDoc(doc.id);
  } catch (e) {
    toast(e.message, true);
  }
}

const dz = $("dropzone");
dz.onclick = () => $("file-input").click();
$("file-input").onchange = (e) => uploadFile(e.target.files[0]);
dz.ondragover = (e) => { e.preventDefault(); dz.classList.add("dragover"); };
dz.ondragleave = () => dz.classList.remove("dragover");
dz.ondrop = (e) => {
  e.preventDefault();
  dz.classList.remove("dragover");
  uploadFile(e.dataTransfer.files[0]);
};

/* ---------------- AUDIT & ANALYSIS ---------------- */

const STAGE_PROGRESS = {
  starting: 8,
  query_guardrail: 15,
  document_parsing: 28,
  clause_extraction: 45,
  sufficiency_check: 58,
  document_classification: 68,
  kb_retrieval: 78,
  agent_review: 88,
  risk_analysis: 95,
  completed: 100,
};

$("run-audit-btn").onclick = async () => {
  if (!state.selectedDoc) return toast("Please upload or select a document first.", true);
  const threadId = `doc_${state.selectedDoc.id}_${Date.now()}`;
  state.threadId = threadId;

  $("progress-wrap").classList.remove("hidden");
  $("progress-fill").style.width = "10%";
  $("progress-label").textContent = "Starting AI audit...";
  $("run-audit-btn").disabled = true;

  const poller = setInterval(async () => {
    try {
      const p = await api(`/analysis-progress/${threadId}`);
      const pct = STAGE_PROGRESS[p.stage] || 35;
      $("progress-fill").style.width = `${pct}%`;
      $("progress-label").textContent = `Stage: ${p.stage.replace(/_/g, " ")}...`;
    } catch { /* ignore */ }
  }, 1500);

  try {
    const res = await api("/run-analysis", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        document_id: state.selectedDoc.id,
        document_path: state.selectedDoc.file_path || `uploads/${state.selectedDoc.file_name}`,
        user_query: $("audit-query-input").value.trim() || "Analyze this document for legal risks and compliance.",
        thread_id: threadId,
        username: state.user.email,
      }),
    });
    $("progress-fill").style.width = "100%";
    $("progress-label").textContent = "Audit complete";
    state.analysisResult = res;
    renderAnalysisResult(res);
    loadDocuments();
  } catch (e) {
    $("progress-label").textContent = `Error: ${e.message}`;
    $("progress-fill").style.width = "0%";
    toast(e.message, true);
  } finally {
    clearInterval(poller);
    $("run-audit-btn").disabled = false;
  }
};

function renderAnalysisResult(res) {
  if (res.status === "rejected" || res.status === "failed") {
    toast(res.message || "Analysis could not complete.", true);
    return;
  }

  $("audit-kpis").classList.remove("hidden");
  $("download-report-btn").classList.remove("hidden");
  $("kpi-doctype").textContent = res.document_type || "Contract";
  const j = res.jurisdiction;
  const langSuffix = j?.source_language && j.source_language.toLowerCase() !== "english"
    ? ` • ${j.source_language} → EN`
    : "";
  $("kpi-jurisdiction").textContent = j
    ? `${j.country_flag || "🌐"} ${j.country || "Global"} (${j.currency_symbol || "$"})${langSuffix}`
    : "🌐 International";
  $("kpi-clauses").textContent = (res.clauses || []).length;
  $("kpi-risks").textContent = (res.risk_flags || []).length;
  $("kpi-status").textContent = res.human_review_status || "completed";

  if (res.human_review_status === "pending") {
    $("human-review-card").classList.remove("hidden");
    $("human-review-msg").textContent =
      res.human_review_request?.message || "High-impact legal findings detected. Please approve or flag for review.";
  } else {
    $("human-review-card").classList.add("hidden");
  }

  if (res.final_summary) {
    $("summary-card").classList.remove("hidden");
    $("summary-body").textContent = res.final_summary;
  } else {
    $("summary-card").classList.add("hidden");
  }

  const risks = res.risk_flags || [];
  const traps = risks.filter((r) => r.is_legal_trap || r.trap_warning);
  const trapCard = $("legal-traps-card");
  trapCard.classList.remove("hidden");
  if (traps.length) {
    trapCard.classList.add("trap-alert");
    trapCard.classList.remove("trap-clear");
    $("legal-traps-title").textContent = "🚨 Legal Trap & Loophole Warning";
    $("legal-traps-count").className = "badge badge-high";
    $("legal-traps-count").textContent = `${traps.length} Trap${traps.length > 1 ? "s" : ""} / Loophole${traps.length > 1 ? "s" : ""}`;
    $("legal-traps-list").innerHTML = traps
      .map((t) => {
        const title = t.affected_clause ? `${t.affected_clause}` : (t.risk_type || "Hidden Legal Trap");
        const warning = t.trap_warning || t.rationale || "Potentially unfair or risky clause detected.";
        const solution = t.proposed_solution || t.recommended_action || "Negotiate clearer limits or remove this clause before signing.";
        return `
        <div class="list-item" style="border-color: rgba(239,68,68,0.4);">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;">
            <strong>🚨 ${esc(title)}</strong>
            <span class="badge badge-high">${esc(t.severity || "HIGH")} TRAP</span>
          </div>
          <div style="font-size:0.86rem;color:#fca5a5;margin-bottom:6px;"><strong>Warning:</strong> ${esc(warning)}</div>
          <div class="trap-solution"><strong>✅ Suggested Solution:</strong> ${esc(solution)}</div>
        </div>`;
      })
      .join("");
    toast(`⚠️ Warning: ${traps.length} legal trap/loophole(s) detected in this document!`, true);
  } else {
    trapCard.classList.remove("trap-alert");
    trapCard.classList.add("trap-clear");
    $("legal-traps-title").textContent = "✅ Legal Trap & Loophole Check";
    $("legal-traps-count").className = "badge badge-low";
    $("legal-traps-count").textContent = "0 Traps Found";
    $("legal-traps-list").innerHTML = `<div style="font-size:0.86rem;color:#6ee7b7;">No major legal traps or exploitable loopholes were detected in this document. Review any general risk flags below.</div>`;
  }

  if (risks.length) {
    $("risks-card").classList.remove("hidden");
    $("risks-list").innerHTML = risks
      .map((r) => {
        const sev = (r.severity || "medium").toLowerCase();
        const cls = sev.includes("high") ? "badge-high" : sev.includes("low") ? "badge-low" : "badge-medium";
        const title = r.affected_clause ? `${r.risk_type || "Risk"} — ${r.affected_clause}` : (r.risk_type || r.title || "Legal Risk");
        const rationale = r.rationale || r.description || r.reasoning || "";
        const action = r.proposed_solution || r.recommended_action || "";
        const loc = r.source_location || "";
        const conf = r.confidence ? ` • ${r.confidence}%` : "";
        const trapBadge = r.is_legal_trap ? `<span class="badge badge-high" style="margin-right:6px;">🚨 LEGAL TRAP</span>` : "";
        return `
        <div class="list-item">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;">
            <strong>${esc(title)}</strong>
            <div>${trapBadge}<span class="badge ${cls}">${esc(r.severity || "MEDIUM")}${esc(conf)}</span></div>
          </div>
          ${r.trap_warning ? `<div style="font-size:0.85rem;color:#fca5a5;margin-bottom:6px;"><strong>⚠️ Trap Warning:</strong> ${esc(r.trap_warning)}</div>` : ""}
          ${rationale ? `<div style="font-size:0.86rem;color:var(--text-muted);margin-bottom:6px;">${esc(rationale)}</div>` : ""}
          ${action ? `<div style="font-size:0.82rem;color:#6ee7b7;"><strong>✅ Solution / Action:</strong> ${esc(action)}</div>` : ""}
          ${loc ? `<div style="font-size:0.75rem;color:var(--text-dim);margin-top:4px;">Source: ${esc(loc)}</div>` : ""}
        </div>`;
      })
      .join("");
  } else {
    $("risks-card").classList.add("hidden");
  }

  const clauses = res.clauses || [];
  if (clauses.length) {
    $("clauses-card").classList.remove("hidden");
    $("clauses-list").innerHTML = clauses
      .map(
        (c) => `
      <div class="list-item">
        <div style="font-weight:600;margin-bottom:4px;">${esc(c.clause_name || c.clause_type || c.title || "Clause")}</div>
        <div style="font-size:0.85rem;color:var(--text-muted);white-space:pre-wrap;">${esc(c.clause_text || c.text || c.summary || "")}</div>
      </div>`
      )
      .join("");
  } else {
    $("clauses-card").classList.add("hidden");
  }
}

window.submitReview = async (decision) => {
  if (!state.selectedDoc || !state.threadId) return;
  try {
    const res = await api(`/documents/${state.selectedDoc.id}/review`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ thread_id: state.threadId, decision }),
    });
    state.analysisResult = res;
    renderAnalysisResult(res);
    toast(`Review submitted: ${decision}`);
  } catch (e) {
    toast(e.message, true);
  }
};

$("download-report-btn").onclick = () => {
  if (!state.analysisResult) return;
  const blob = new Blob([JSON.stringify(state.analysisResult, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${state.selectedDoc?.file_name || "audit"}_report.json`;
  a.click();
  URL.revokeObjectURL(url);
};

/* ---------------- DOCUMENT Q&A ---------------- */

$("qa-form").onsubmit = async (e) => {
  e.preventDefault();
  const vsPath = state.analysisResult?.document_vector_store_path;
  if (!vsPath) return toast("Run an AI Audit on a document first so its vector index is ready.", true);

  const q = $("qa-input").value.trim();
  if (!q) return;
  $("qa-input").value = "";

  const box = $("qa-chat-box");
  box.innerHTML += `<div class="msg msg-user">${esc(q)}</div>`;
  box.scrollTop = box.scrollHeight;

  try {
    const res = await api("/document-qa", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        document_vector_store_path: vsPath,
        user_question: q,
        username: state.user.email,
        session_id: state.threadId,
        document_id: state.selectedDoc?.id,
      }),
    });
    box.innerHTML += `
      <div class="msg msg-ai">
        <div>${esc(res.answer)}</div>
        <div style="margin-top:8px;display:flex;gap:6px;">
          <button class="btn btn-secondary btn-sm" onclick="sendFeedback(${res.memory_id}, 1)">👍</button>
          <button class="btn btn-secondary btn-sm" onclick="sendFeedback(${res.memory_id}, -1)">👎</button>
        </div>
      </div>`;
    box.scrollTop = box.scrollHeight;
  } catch (err) {
    toast(err.message, true);
  }
};

window.sendFeedback = async (memoryId, rating) => {
  try {
    await api("/memory/feedback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ memory_id: memoryId, feedback_rating: rating, username: state.user.email }),
    });
    toast("Feedback saved");
  } catch (e) {
    toast(e.message, true);
  }
};

/* ---------------- CLAUSE SCANNER ---------------- */

$("scan-clause-btn").onclick = async () => {
  const text = $("clause-text").value.trim();
  if (!text) return toast("Paste a clause first.", true);
  $("scan-clause-btn").disabled = true;
  try {
    const res = await api("/analyze-clause", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        clause_text: text,
        contract_type: $("clause-type").value,
        language: $("clause-lang").value,
        username: state.user.email,
      }),
    });
    const card = $("clause-result-card");
    card.classList.remove("hidden");
    const risk = (res.risk_level || "medium").toLowerCase();
    const cls = risk.includes("high") ? "badge-high" : risk.includes("low") ? "badge-low" : "badge-medium";
    card.innerHTML = `
      <div class="card-title">
        <span>Clause Analysis Result</span>
        <span class="badge ${cls}">${esc(res.risk_level || "Analyzed")}</span>
      </div>
      <p style="margin-bottom:8px;"><strong>Verdict:</strong> ${esc(res.compliance_verdict || "—")}</p>
      <p style="font-size:0.88rem;color:var(--text-muted);white-space:pre-wrap;">${esc(res.explanation || res.recommendation || JSON.stringify(res, null, 2))}</p>
    `;
  } catch (e) {
    toast(e.message, true);
  } finally {
    $("scan-clause-btn").disabled = false;
  }
};

/* ---------------- MEMORY & LEARNED RULES ---------------- */

async function loadLearnedRules() {
  try {
    const rules = await api(`/memory/learned?username=${encodeURIComponent(state.user.email)}`);
    $("learned-rules-list").innerHTML = rules.length
      ? rules
          .map(
            (r) => `
        <div class="doc-item" style="cursor:default;">
          <div style="font-size:0.78rem;overflow:hidden;text-overflow:ellipsis;">${esc(r.learned_instruction)}</div>
          <button class="btn btn-danger btn-sm" onclick="deleteRule(${r.id})">✕</button>
        </div>`
          )
          .join("")
      : `<div style="font-size:0.76rem;color:var(--text-dim);">No custom rules yet.</div>`;
  } catch { /* ignore */ }
}

$("teach-rule-btn").onclick = async () => {
  const val = $("teach-rule-input").value.trim();
  if (!val) return;
  try {
    await api("/memory/teach", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ learned_instruction: val, username: state.user.email }),
    });
    $("teach-rule-input").value = "";
    toast("Rule saved to AI memory");
    loadLearnedRules();
  } catch (e) {
    toast(e.message, true);
  }
};

window.deleteRule = async (id) => {
  try {
    await api(`/memory/learned/${id}`, { method: "DELETE" });
    loadLearnedRules();
  } catch (e) {
    toast(e.message, true);
  }
};

async function loadHistory() {
  try {
    const res = await api(`/memory/history?username=${encodeURIComponent(state.user.email)}&limit=50`);
    const items = res.items || [];
    $("history-list").innerHTML = items.length
      ? items
          .map(
            (m) => `
        <div class="list-item">
          <div style="display:flex;justify-content:space-between;margin-bottom:4px;">
            <span class="badge badge-info">${esc(m.interaction_type)}</span>
            <span style="font-size:0.74rem;color:var(--text-dim);">${esc(m.created_at || "")}</span>
          </div>
          <div style="font-size:0.86rem;font-weight:600;margin-bottom:4px;">${esc(m.user_prompt)}</div>
          <div style="font-size:0.82rem;color:var(--text-muted);">${esc((m.ai_response || "").slice(0, 300))}</div>
        </div>`
          )
          .join("")
      : `<div style="color:var(--text-dim);font-size:0.86rem;">No history yet.</div>`;
  } catch (e) {
    toast(e.message, true);
  }
}

$("refresh-history-btn").onclick = loadHistory;

initAuth();
