import { fetchMatrix, fetchMe, updateCherryPick } from "./api.js";
import { AuthModal } from "./auth_modal.js";
import { DetailDrawer } from "./detail_drawer.js";
import { renderMatrixTable } from "./device_grid.js";
import { buildMatrixModel } from "./matrix_engine.js";

const state = {
  rawMatrix: null,
  model: null,
  me: null,
  filters: {
    category: "all",
    changesOnly: false,
    search: "",
  },
};

const viewportEl = document.getElementById("matrixViewport");
const categoryFiltersEl = document.getElementById("categoryFilters");
const changesOnlyToggle = document.getElementById("changesOnlyToggle");
const searchInput = document.getElementById("searchInput");
const refreshBtn = document.getElementById("refreshBtn");
const authBtn = document.getElementById("authBtn");
const tooltipEl = document.getElementById("tooltip");

const detailDrawer = new DetailDrawer({
  drawerEl: document.getElementById("detailDrawer"),
  titleEl: document.getElementById("drawerTitle"),
  bodyEl: document.getElementById("drawerBody"),
  closeBtn: document.getElementById("drawerClose"),
  backdropEl: document.getElementById("drawerBackdrop"),
  onDataChanged: () => loadAll(),
});

const authModal = new AuthModal({
  modalEl: document.getElementById("authModal"),
  bodyEl: document.getElementById("authModalBody"),
  closeBtn: document.getElementById("authModalClose"),
  backdropEl: document.getElementById("authModalBackdrop"),
  onAuthChanged: async () => {
    await refreshAuth();
    renderMatrix();
  },
});

function escHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function positionTooltip(ev) {
  const pad = 12;
  const rect = tooltipEl.getBoundingClientRect();
  let x = ev.clientX + pad;
  let y = ev.clientY + pad;
  if (x + rect.width > window.innerWidth - 8) x = ev.clientX - rect.width - pad;
  if (y + rect.height > window.innerHeight - 8) y = ev.clientY - rect.height - pad;
  tooltipEl.style.left = `${Math.max(8, x)}px`;
  tooltipEl.style.top = `${Math.max(8, y)}px`;
}

function showDotTooltip(ev, { dev, testMeta, result, delta, baseline }) {
  let html = `<div class="tt-title">${escHtml(testMeta.id)}</div>`;
  html += `<div class="tt-sub">${escHtml(dev.display_name)} · ${escHtml(testMeta.category)}</div>`;
  if (!result) {
    html += `<div class="tt-sub">Not executed in this run</div>`;
  } else {
    const total = (result.p || 0) + (result.f || 0);
    html += `<div style="margin-top:3px"><strong>${escHtml(result.s.toUpperCase())}</strong> (${result.p}/${total} pass${result.k ? `, ${result.k} skip` : ""}${result.kw ? `, ${result.kw} kernel warn` : ""})</div>`;
    if (baseline) {
      const bt = baseline.test;
      const bTotal = (bt.p || 0) + (bt.f || 0);
      const cls = delta === "halo-pass" ? "tt-delta-pos" : delta === "halo-fail" ? "tt-delta-neg" : "tt-sub";
      const label = delta === "halo-pass" ? "▲ Improved vs " : delta === "halo-fail" ? "▼ Regressed vs " : "Baseline ";
      html += `<div class="${cls}">${label}${escHtml(baseline.baseShortSha)}: ${bt.p}/${bTotal} ${escHtml(bt.s)}</div>`;
    }
  }
  tooltipEl.innerHTML = html;
  tooltipEl.classList.remove("hidden");
  positionTooltip(ev);
}

function hideTooltip() {
  tooltipEl.classList.add("hidden");
}

function renderCategoryFilters() {
  const cats = state.model?.catalog?.categories || [];
  categoryFiltersEl.innerHTML = "";
  const items = [{ id: "all", label: "All tests" }, ...cats];
  for (const c of items) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "cat-pill" + (state.filters.category === c.id ? " active" : "");
    btn.textContent = c.label;
    btn.addEventListener("click", () => {
      state.filters.category = c.id;
      renderCategoryFilters();
      renderMatrix();
    });
    categoryFiltersEl.appendChild(btn);
  }
}

function renderMatrix() {
  if (!state.model) return;
  const user = state.me?.user || null;
  const canEdit = Boolean(user && (user.is_approved || user.is_admin));

  renderMatrixTable(viewportEl, state.model, state.filters, {
    canEdit,
    onDotHover: showDotTooltip,
    onDotMove: positionTooltip,
    onDotLeave: hideTooltip,
    onSelectCell: (row, dev, cell, testId) => {
      hideTooltip();
      detailDrawer.open({
        row,
        dev,
        cell,
        orderedTests: state.model.orderedTests,
        initialTestId: testId,
      });
    },
    onEditCherryPick: async (cp) => {
      const prStr = prompt(`OpenWrt PR number for "${cp.subject}" (leave blank to clear):`, cp.pr_number ?? "");
      if (prStr === null) return;
      const noteStr = prompt(`Optional note for "${cp.subject}":`, cp.note ?? "");
      if (noteStr === null) return;
      try {
        await updateCherryPick(cp.patch_id, {
          pr_number: prStr.trim() ? Number(prStr.trim()) : null,
          note: noteStr.trim() || null,
        });
        await loadAll();
      } catch (err) {
        alert(`Update failed: ${err.message}`);
      }
    },
  });
}

async function refreshAuth() {
  state.me = await fetchMe();
  const user = state.me?.user || null;
  detailDrawer.setUser(user);
  if (user) {
    const pendingBadge = state.me.pending_approvals > 0 ? ` (${state.me.pending_approvals} pending)` : "";
    authBtn.textContent = `@${user.github_login}${pendingBadge}`;
  } else {
    authBtn.textContent = "Sign in";
  }
}

async function loadAll() {
  try {
    const [matrixData] = await Promise.all([fetchMatrix(), refreshAuth()]);
    state.rawMatrix = matrixData;
    state.model = buildMatrixModel(matrixData);
    renderCategoryFilters();
    renderMatrix();
  } catch (err) {
    viewportEl.innerHTML = `<div class="empty-state">Failed to load matrix: ${escHtml(err.message)}</div>`;
  }
}

changesOnlyToggle.addEventListener("change", () => {
  state.filters.changesOnly = changesOnlyToggle.checked;
  renderMatrix();
});

searchInput.addEventListener("input", () => {
  state.filters.search = searchInput.value;
  renderMatrix();
});

refreshBtn.addEventListener("click", () => loadAll());
authBtn.addEventListener("click", () => authModal.open());

loadAll();
