import { fetchMatrix, fetchMe, fetchOverview, updateCherryPick } from "./api.js";
import { AuthModal } from "./auth_modal.js";
import { DetailDrawer } from "./detail_drawer.js";
import { renderMatrixTable } from "./device_grid.js";
import { buildMatrixModel, buildOrderedTests, computeDelta, mergeMatrixPage } from "./matrix_engine.js";
import { renderTestOverviewTable } from "./test_grid.js";
import { UploadModal } from "./upload_modal.js";
import { escHtml } from "./utils.js";

const DEFAULT_PAGE_LIMIT = 20;

const state = {
  viewMode: location.hash === "#tests" ? "tests" : "commits",
  rawMatrix: null,
  model: null,
  overviewData: null,
  me: null,
  includeMerged: true,
  serverQuery: "",
  loadingMore: false,
  searchTimer: null,
  loadSeq: 0,
  filters: {
    category: "all",
    changesOnly: false,
    search: "",
  },
};

const viewportEl = document.getElementById("matrixViewport");
const categoryFiltersEl = document.getElementById("categoryFilters");
const viewTabs = [...document.querySelectorAll(".view-tab")];
const testHistorySelect = document.getElementById("testHistorySelect");
const hideMergedLabel = document.getElementById("hideMergedLabel");
const hideMergedToggle = document.getElementById("hideMergedToggle");
const changesOnlyToggle = document.getElementById("changesOnlyToggle");
const searchInput = document.getElementById("searchInput");
const refreshBtn = document.getElementById("refreshBtn");
const uploadBtn = document.getElementById("uploadBtn");
const authBtn = document.getElementById("authBtn");
const tooltipEl = document.getElementById("tooltip");

const detailDrawer = new DetailDrawer({
  drawerEl: document.getElementById("detailDrawer"),
  titleEl: document.getElementById("drawerTitle"),
  bodyEl: document.getElementById("drawerBody"),
  closeBtn: document.getElementById("drawerClose"),
  backdropEl: document.getElementById("drawerBackdrop"),
  onDataChanged: () => {
    state.overviewData = null;
    state.rawMatrix = null;
    state.model = null;
    loadAll();
  },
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

const uploadModal = new UploadModal({
  modalEl: document.getElementById("uploadModal"),
  bodyEl: document.getElementById("uploadModalBody"),
  closeBtn: document.getElementById("uploadModalClose"),
  backdropEl: document.getElementById("uploadModalBackdrop"),
  onOpenAuth: () => authModal.open(),
  onAuthChanged: async () => {
    await refreshAuth();
    renderMatrix();
  },
});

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
    const rp = Number(result.p) || 0;
    const rf = Number(result.f) || 0;
    const rk = Number(result.k) || 0;
    const rkw = Number(result.kw) || 0;
    const total = rp + rf;
    html += `<div style="margin-top:3px"><strong>${escHtml(String(result.s || "").toUpperCase())}</strong> (${rp}/${total} pass${rk ? `, ${rk} skip` : ""}${rkw ? `, ${rkw} kernel warn` : ""})</div>`;
    if (baseline) {
      const bt = baseline.test;
      const bp = Number(bt.p) || 0;
      const bf = Number(bt.f) || 0;
      const bTotal = bp + bf;
      const cls = delta === "halo-pass" ? "tt-delta-pos" : delta === "halo-fail" ? "tt-delta-neg" : "tt-sub";
      const label = delta === "halo-pass" ? "▲ Improved vs " : delta === "halo-fail" ? "▼ Regressed vs " : "Baseline ";
      const cd = result.cd && (!result.cd.b || !baseline.reportId || result.cd.b === baseline.reportId) ? result.cd : null;
      let extra = "";
      if (cd) {
        const cdr = Number(cd.r) || 0;
        const cdi = Number(cd.i) || 0;
        const cdnf = Number(cd.nf) || 0;
        if (delta === "halo-fail" && cdr > 0) extra = ` (${cdr} regressed)`;
        else if (delta === "halo-pass" && cdi > 0) extra = ` (${cdi} fixed)`;
        else if (delta === "none" && cdnf > 0) extra = ` (+${cdnf} new failing case${cdnf === 1 ? "" : "s"})`;
      }
      html += `<div class="${cls}">${label}${escHtml(baseline.baseShortSha)}: ${bp}/${bTotal} ${escHtml(bt.s)}${escHtml(extra)}</div>`;
    }
  }
  tooltipEl.innerHTML = html;
  tooltipEl.classList.remove("hidden");
  positionTooltip(ev);
}

function hideTooltip() {
  tooltipEl.classList.add("hidden");
}

function getActiveCatalog() {
  if (state.viewMode === "tests" && state.overviewData) {
    return state.overviewData.catalog;
  }
  return state.model?.catalog || state.overviewData?.catalog || null;
}

function getActiveOrderedTests() {
  if (state.viewMode === "tests" && state.overviewData) {
    return buildOrderedTests(state.overviewData.catalog || { categories: [], tests: [] });
  }
  if (state.model?.orderedTests) return state.model.orderedTests;
  if (state.overviewData?.catalog) return buildOrderedTests(state.overviewData.catalog);
  return [];
}

function syncViewModeUI() {
  for (const tab of viewTabs) {
    const active = tab.dataset.view === state.viewMode;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
  }
  hideMergedLabel?.classList.toggle("hidden", state.viewMode === "tests");
}

function renderCategoryFilters() {
  const cats = getActiveCatalog()?.categories || [];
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

function populateTestHistorySelect() {
  if (!testHistorySelect) return;
  const catalog = getActiveCatalog();
  const ordered = getActiveOrderedTests();
  if (!catalog || !ordered.length) return;
  const cats = catalog.categories || [];
  const byCat = new Map(cats.map((c) => [c.id, []]));
  for (const t of ordered) {
    if (!byCat.has(t.category)) byCat.set(t.category, []);
    byCat.get(t.category).push(t);
  }
  testHistorySelect.innerHTML = `<option value="">Test History…</option>`;
  for (const [catId, list] of byCat.entries()) {
    if (!list.length) continue;
    const catMeta = cats.find((c) => c.id === catId);
    const og = document.createElement("optgroup");
    og.label = catMeta ? catMeta.label : catId;
    for (const t of list) {
      const opt = document.createElement("option");
      opt.value = t.id;
      opt.textContent = t.id;
      og.appendChild(opt);
    }
    testHistorySelect.appendChild(og);
  }
}

function openOverviewCell({ testId, dev, kind }) {
  const ov = state.overviewData;
  if (!ov) return;
  const commits = ov.commits || {};
  const cherryPicks = ov.cherry_picks || {};
  const mainRes = ov.latest_main?.[dev.slug]?.[testId] || null;
  const isMain = kind !== "inflight";
  const entry = isMain ? mainRes : ov.in_flight?.[dev.slug]?.[testId] || null;
  if (!entry) return;

  const baseCommit = commits[entry.base_sha] || {
    sha: entry.base_sha,
    short_sha: entry.base_sha.slice(0, 10),
    subject: `OpenWrt ${entry.base_sha.slice(0, 10)}`,
  };
  const cpList = isMain
    ? []
    : (entry.cherry_pick_ids || []).map((id) => cherryPicks[id]).filter(Boolean);

  const row = {
    kind: isMain ? "main" : "cherrypick",
    target: {
      target_key: entry.target_key,
      base_sha: entry.base_sha,
      is_main_only: isMain,
    },
    baseCommit,
    cherryPicks: cpList,
  };

  const baselines = Object.create(null);
  const deltas = Object.create(null);
  const baselineSource = isMain ? mainRes?.prev : mainRes;
  if (baselineSource) {
    const bCommit = commits[baselineSource.base_sha];
    baselines[testId] = {
      test: {
        s: baselineSource.s,
        r: baselineSource.r,
        p: baselineSource.p,
        f: baselineSource.f,
        k: baselineSource.k,
        n: baselineSource.n,
        kw: baselineSource.kw,
        lf: baselineSource.lf,
        d: baselineSource.d,
        report_id: baselineSource.report_id,
      },
      baseSha: baselineSource.base_sha,
      baseShortSha: bCommit?.short_sha || baselineSource.base_sha.slice(0, 10),
      reportId: baselineSource.report_id,
    };
    deltas[testId] = computeDelta(entry, baselineSource);
  }

  const testsMap = Object.create(null);
  testsMap[testId] = {
    s: entry.s,
    r: entry.r,
    p: entry.p,
    f: entry.f,
    k: entry.k,
    n: entry.n,
    kw: entry.kw,
    lf: entry.lf,
    d: entry.d,
    cd: entry.cd,
    source_report_id: entry.report_id,
  };

  const cell = {
    tests: testsMap,
    deltas,
    baselines,
    reports: [
      {
        id: entry.report_id,
        submitter_login: entry.submitter_login,
        finished_at: entry.finished_at,
        pass_tests: entry.pass_tests || 0,
        fail_tests: entry.fail_tests || 0,
        skip_tests: entry.skip_tests || 0,
        is_partial: Boolean(entry.is_partial),
      },
    ],
    counts: {
      ok: entry.s === "ok" ? 1 : 0,
      fail: entry.s === "fail" ? 1 : 0,
      skip: entry.s === "skip" ? 1 : 0,
      abort: entry.s === "abort" ? 1 : 0,
    },
  };

  detailDrawer.open({
    row,
    dev,
    cell,
    orderedTests: getActiveOrderedTests(),
    initialTestId: testId,
  });
}

function renderMatrix() {
  if (state.viewMode === "tests") {
    if (!state.overviewData) return;
    hideTooltip();
    renderTestOverviewTable(viewportEl, state.overviewData, state.filters, {
      onSelectOverviewCell: openOverviewCell,
      onOpenTestHistory: (testId) => {
        hideTooltip();
        detailDrawer.openTestHistory({
          testId,
          orderedTests: getActiveOrderedTests(),
          includeMerged: state.includeMerged,
        });
      },
    });
    return;
  }

  if (!state.model) return;
  const user = state.me?.user || null;
  const canEdit = Boolean(user && (user.is_approved || user.is_admin));

  renderMatrixTable(viewportEl, state.model, state.filters, {
    canEdit,
    includeMerged: state.includeMerged,
    serverQuery: state.serverQuery,
    loadingMore: state.loadingMore,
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
    onOpenTestHistory: (testId) => {
      hideTooltip();
      detailDrawer.openTestHistory({
        testId,
        orderedTests: state.model.orderedTests,
        includeMerged: state.includeMerged,
      });
    },
    onLoadMore: () => loadMore(),
    onClearSearch: () => {
      searchInput.value = "";
      state.filters.search = "";
      if (state.serverQuery) {
        state.serverQuery = "";
        loadMatrixOnly();
      } else {
        renderMatrix();
      }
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

async function loadOverviewOnly() {
  const seq = ++state.loadSeq;
  try {
    const ovData = await fetchOverview({ includeCherrypicks: true });
    if (seq !== state.loadSeq) return;
    state.overviewData = ovData;
    renderCategoryFilters();
    populateTestHistorySelect();
    renderMatrix();
  } catch (err) {
    if (seq === state.loadSeq) {
      viewportEl.innerHTML = `<div class="empty-state">Failed to load test overview: ${escHtml(err.message)}</div>`;
    }
  }
}

async function loadMatrixOnly() {
  const seq = ++state.loadSeq;
  try {
    const matrixData = await fetchMatrix({
      limit: DEFAULT_PAGE_LIMIT,
      includeMerged: state.includeMerged,
      q: state.serverQuery,
    });
    if (seq !== state.loadSeq) return;
    state.rawMatrix = matrixData;
    state.model = buildMatrixModel(matrixData);
    renderCategoryFilters();
    populateTestHistorySelect();
    renderMatrix();
  } catch (err) {
    if (seq === state.loadSeq) {
      viewportEl.innerHTML = `<div class="empty-state">Failed to load matrix: ${escHtml(err.message)}</div>`;
    }
  }
}

async function loadAll() {
  syncViewModeUI();
  const seq = ++state.loadSeq;
  try {
    if (state.viewMode === "tests") {
      const [ovData] = await Promise.all([fetchOverview({ includeCherrypicks: true }), refreshAuth()]);
      if (seq !== state.loadSeq) return;
      state.overviewData = ovData;
    } else {
      const [matrixData] = await Promise.all([
        fetchMatrix({
          limit: DEFAULT_PAGE_LIMIT,
          includeMerged: state.includeMerged,
          q: state.serverQuery,
        }),
        refreshAuth(),
      ]);
      if (seq !== state.loadSeq) return;
      state.rawMatrix = matrixData;
      state.model = buildMatrixModel(matrixData);
    }
    renderCategoryFilters();
    populateTestHistorySelect();
    renderMatrix();
  } catch (err) {
    if (seq === state.loadSeq) {
      viewportEl.innerHTML = `<div class="empty-state">Failed to load matrix: ${escHtml(err.message)}</div>`;
    }
  }
}

function switchViewMode(mode) {
  if (mode !== "commits" && mode !== "tests") return;
  if (state.viewMode === mode) return;
  state.viewMode = mode;
  history.replaceState(null, "", mode === "tests" ? "#tests" : "#commits");
  syncViewModeUI();
  hideTooltip();

  if (mode === "tests") {
    clearTimeout(state.searchTimer);
    if (!state.overviewData) {
      viewportEl.innerHTML = `<div class="loading-state">Loading test overview…</div>`;
      loadOverviewOnly();
    } else {
      renderCategoryFilters();
      populateTestHistorySelect();
      renderMatrix();
    }
  } else {
    const trimmed = searchInput.value.trim();
    const isTestQ = queryMatchesTest(trimmed.toLowerCase());
    const wantedServerQ = !trimmed || isTestQ ? "" : trimmed;
    if (!state.model || state.serverQuery !== wantedServerQ) {
      state.serverQuery = wantedServerQ;
      viewportEl.innerHTML = `<div class="loading-state">Loading matrix…</div>`;
      loadMatrixOnly();
    } else {
      renderCategoryFilters();
      populateTestHistorySelect();
      renderMatrix();
    }
  }
}

async function loadMore() {
  const nextCursor = state.rawMatrix?.pagination?.next_cursor;
  if (!nextCursor || state.loadingMore) return;
  state.loadingMore = true;
  renderMatrix();
  try {
    const nextData = await fetchMatrix({
      limit: DEFAULT_PAGE_LIMIT,
      cursor: nextCursor,
      includeMerged: state.includeMerged,
      q: state.serverQuery,
    });
    state.rawMatrix = mergeMatrixPage(state.rawMatrix, nextData);
    state.model = buildMatrixModel(state.rawMatrix);
  } catch (err) {
    alert(`Failed to load older targets: ${err.message}`);
  } finally {
    state.loadingMore = false;
    renderMatrix();
  }
}

function queryMatchesTest(q) {
  if (!q) return false;
  return getActiveOrderedTests().some(
    (t) => t.id.toLowerCase().includes(q) || (t.summary || "").toLowerCase().includes(q)
  );
}

for (const tab of viewTabs) {
  tab.addEventListener("click", () => switchViewMode(tab.dataset.view));
}

hideMergedToggle?.addEventListener("change", () => {
  state.includeMerged = !hideMergedToggle.checked;
  if (state.viewMode === "commits") {
    loadMatrixOnly();
  }
});

testHistorySelect?.addEventListener("change", () => {
  const tid = testHistorySelect.value;
  const ordered = getActiveOrderedTests();
  if (!tid || !ordered.length) return;
  testHistorySelect.value = "";
  detailDrawer.openTestHistory({
    testId: tid,
    orderedTests: ordered,
    includeMerged: state.includeMerged,
  });
});

changesOnlyToggle.addEventListener("change", () => {
  state.filters.changesOnly = changesOnlyToggle.checked;
  renderMatrix();
});

searchInput.addEventListener("input", () => {
  state.filters.search = searchInput.value;
  renderMatrix();

  clearTimeout(state.searchTimer);
  if (state.viewMode === "tests") {
    return;
  }

  const trimmed = searchInput.value.trim();
  const isTestQ = queryMatchesTest(trimmed.toLowerCase());

  if (!trimmed || isTestQ) {
    if (state.serverQuery) {
      state.serverQuery = "";
      loadMatrixOnly();
    }
    return;
  }

  state.searchTimer = setTimeout(() => {
    if (state.serverQuery !== trimmed) {
      state.serverQuery = trimmed;
      loadMatrixOnly();
    }
  }, 300);
});

searchInput.addEventListener("keydown", (ev) => {
  if (ev.key !== "Enter") return;
  clearTimeout(state.searchTimer);
  if (state.viewMode === "tests") return;
  const trimmed = searchInput.value.trim();
  if (trimmed && !queryMatchesTest(trimmed.toLowerCase()) && state.serverQuery !== trimmed) {
    state.serverQuery = trimmed;
    loadMatrixOnly();
  }
});

refreshBtn.addEventListener("click", () => {
  state.overviewData = null;
  state.rawMatrix = null;
  state.model = null;
  loadAll();
});
uploadBtn?.addEventListener("click", () => uploadModal.open());
authBtn.addEventListener("click", () => authModal.open());

loadAll();
