import { deleteReport, fetchReportDetail, fetchTestHistory, updateCherryPick } from "./api.js";
import { computeDelta } from "./matrix_engine.js";
import { escHtml } from "./utils.js";

const CASE_ID_PREFIX_RE = /^([A-Za-z]?\d+[a-z]?)(?:[.:]|\s)/;

function buildUniqueCasePrefixIndex(cases) {
  const byPrefix = new Map();
  for (const c of cases || []) {
    if (!c?.name || c.verdict === "NOTE") continue;
    const m = CASE_ID_PREFIX_RE.exec(c.name);
    if (!m) continue;
    const pfx = m[1];
    if (!byPrefix.has(pfx)) byPrefix.set(pfx, []);
    byPrefix.get(pfx).push(c);
  }
  const unique = new Map();
  for (const [pfx, hits] of byPrefix.entries()) {
    if (hits.length === 1) unique.set(pfx, hits[0]);
  }
  return unique;
}

function findHistoryBaseline(entries, olderBaselines, idx, deviceSlug) {
  const entry = entries[idx];
  const startIdx = entry.is_main_only ? idx + 1 : idx;
  for (let j = startIdx; j < entries.length; j++) {
    const cand = entries[j];
    if (!cand.is_main_only) continue;
    const res = cand.results?.[deviceSlug];
    if (res) {
      return {
        test: res,
        shortSha: cand.base_commit?.short_sha || (cand.base_commit?.sha || "").slice(0, 10),
      };
    }
  }
  const ob = olderBaselines?.[deviceSlug];
  if (ob) {
    return {
      test: ob,
      shortSha: ob.base_short_sha || (ob.base_sha || "").slice(0, 10),
    };
  }
  return null;
}

export class DetailDrawer {
  constructor({ drawerEl, titleEl, bodyEl, closeBtn, backdropEl, onDataChanged }) {
    this.drawerEl = drawerEl;
    this.titleEl = titleEl;
    this.bodyEl = bodyEl;
    this.onDataChanged = onDataChanged;
    this.currentUser = null;
    this.state = null;
    this._histSeq = 0;

    closeBtn.addEventListener("click", () => this.close());
    backdropEl.addEventListener("click", () => this.close());
    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && !this.drawerEl.classList.contains("hidden")) {
        this.close();
      }
    });
  }

  setUser(user) {
    this.currentUser = user;
  }

  close() {
    this.drawerEl.classList.add("hidden");
    this.state = null;
  }

  async open({ row, dev, cell, orderedTests, initialTestId, backToHistory = null }) {
    let selectedTestId = initialTestId;
    if (!selectedTestId) {
      const changed = orderedTests.find((t) => cell.deltas[t.id] && cell.deltas[t.id] !== "none");
      const failed = orderedTests.find((t) => cell.tests[t.id] && cell.tests[t.id].s === "fail");
      const anyTested = orderedTests.find((t) => cell.tests[t.id]);
      selectedTestId = (changed || failed || anyTested || orderedTests[0])?.id || null;
    }

    this.state = {
      mode: "cell",
      row,
      dev,
      cell,
      orderedTests,
      selectedTestId,
      activeTab: "cases",
      backToHistory,
      historyState: {
        includeCherrypicks: true,
        includeMerged: true,
        deviceOnly: false,
        data: null,
        loading: false,
        loadingMore: false,
        loadedForKey: "",
      },
    };

    this.drawerEl.classList.remove("hidden");
    await this.render();
  }

  async openTestHistory({ testId, orderedTests, activeDeviceSlug = null, includeMerged = true }) {
    const tid = testId || orderedTests[0]?.id;
    if (!tid) return;
    this.state = {
      mode: "history",
      orderedTests,
      selectedTestId: tid,
      activeDeviceSlug,
      historyState: {
        includeCherrypicks: true,
        includeMerged,
        deviceOnly: false,
        data: null,
        loading: false,
        loadingMore: false,
        loadedForKey: "",
      },
    };
    this.drawerEl.classList.remove("hidden");
    await this.render();
  }

  async _openReportFromHistory(entry, dev, result, baseInfo = null) {
    const prevHistorySnapshot = this.state?.mode === "history"
      ? {
          testId: this.state.selectedTestId,
          orderedTests: this.state.orderedTests,
          activeDeviceSlug: this.state.activeDeviceSlug,
          includeMerged: this.state.historyState.includeMerged,
        }
      : null;

    const tid = this.state.selectedTestId;
    const row = {
      kind: entry.is_main_only ? "main" : "cherrypick",
      target: { target_key: entry.target_key, base_sha: entry.base_commit.sha, is_main_only: entry.is_main_only },
      baseCommit: entry.base_commit,
      cherryPicks: entry.cherry_picks || [],
    };
    const baselines = Object.create(null);
    if (baseInfo?.reportId) {
      baselines[tid] = baseInfo;
    }
    const cell = {
      tests: {
        [tid]: {
          ...result,
          source_report_id: result.report_id,
        },
      },
      deltas: Object.create(null),
      baselines,
      reports: [
        {
          id: result.report_id,
          submitter_login: result.submitter_login,
          finished_at: result.finished_at,
          pass_tests: result.p || 0,
          fail_tests: result.f || 0,
          skip_tests: result.k || 0,
          is_partial: true,
        },
      ],
      counts: { ok: result.s === "ok" ? 1 : 0, fail: result.s === "fail" ? 1 : 0, skip: result.s === "skip" ? 1 : 0, abort: result.s === "abort" ? 1 : 0 },
    };

    await this.open({
      row,
      dev,
      cell,
      orderedTests: this.state.orderedTests,
      initialTestId: tid,
      backToHistory: prevHistorySnapshot,
    });
  }

  async _ensureHistoryLoaded(forceReset = false) {
    const st = this.state;
    if (!st || !st.selectedTestId) return;
    const hs = st.historyState;
    const activeDev = st.mode === "cell" ? st.dev.slug : st.activeDeviceSlug;
    const devParam = hs.deviceOnly && activeDev ? activeDev : "";
    const reqKey = `${st.selectedTestId}|${hs.includeCherrypicks}|${hs.includeMerged}|${devParam}`;

    if (!forceReset && hs.loadedForKey === reqKey && hs.data) {
      return;
    }

    const seq = ++this._histSeq;
    hs.loading = true;
    hs.loadedForKey = reqKey;
    try {
      const data = await fetchTestHistory(st.selectedTestId, {
        device: devParam,
        includeCherrypicks: hs.includeCherrypicks,
        includeMerged: hs.includeMerged,
        limit: 50,
      });
      if (seq !== this._histSeq || this.state !== st) return;
      hs.data = data;
    } finally {
      if (seq === this._histSeq && this.state === st) {
        hs.loading = false;
      }
    }
  }

  async _loadOlderHistory() {
    const st = this.state;
    const hs = st?.historyState;
    const nextCursor = hs?.data?.pagination?.next_cursor;
    if (!st || !hs || !nextCursor || hs.loadingMore) return;

    hs.loadingMore = true;
    this._renderHistoryBlock();
    const activeDev = st.mode === "cell" ? st.dev.slug : st.activeDeviceSlug;
    const devParam = hs.deviceOnly && activeDev ? activeDev : "";
    const seq = ++this._histSeq;
    try {
      const more = await fetchTestHistory(st.selectedTestId, {
        device: devParam,
        includeCherrypicks: hs.includeCherrypicks,
        includeMerged: hs.includeMerged,
        limit: 50,
        cursor: nextCursor,
      });
      if (seq !== this._histSeq || this.state !== st) return;
      const seen = new Set(hs.data.entries.map((e) => e.target_key));
      for (const entry of more.entries || []) {
        if (!seen.has(entry.target_key)) {
          hs.data.entries.push(entry);
          seen.add(entry.target_key);
        }
      }
      hs.data.older_baselines = more.older_baselines || {};
      hs.data.pagination = more.pagination;
    } finally {
      if (seq === this._histSeq && this.state === st) {
        hs.loadingMore = false;
        this._renderHistoryBlock();
      }
    }
  }

  async render() {
    if (!this.state) return;
    if (this.state.mode === "history") {
      await this._renderStandaloneHistory();
      return;
    }

    const { row, dev, cell, orderedTests, selectedTestId, activeTab, backToHistory } = this.state;
    const baseShort = row.baseCommit.short_sha || row.baseCommit.sha.slice(0, 10);
    const canEdit = Boolean(this.currentUser && (this.currentUser.is_approved || this.currentUser.is_admin));

    this.titleEl.innerHTML =
      `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">` +
      (backToHistory ? `<button type="button" class="btn btn-sm" id="backToHistoryBtn">← Back to History</button>` : "") +
      `<div style="font-size:14px;font-weight:700">${escHtml(dev.display_name)} <span class="dev-chip">(${escHtml(dev.soc_model || dev.soc_family)})</span></div>` +
      `</div>` +
      `<div style="font-size:12px;color:var(--text-muted);margin-top:3px">Base <code>${escHtml(baseShort)}</code> — ${escHtml(row.baseCommit.subject)}</div>`;

    if (backToHistory) {
      this.titleEl.querySelector("#backToHistoryBtn")?.addEventListener("click", () => {
        this.openTestHistory(backToHistory);
      });
    }

    const body = this.bodyEl;
    body.innerHTML = "";

    // Cherry-pick box with PR / note editor
    if (row.cherryPicks && row.cherryPicks.length > 0) {
      const cpBox = document.createElement("div");
      cpBox.className = "cp-box";
      const hdr = document.createElement("div");
      hdr.style.cssText = "display:flex;justify-content:space-between;align-items:center;";
      const hasAllPatches = row.cherryPicks.every((c) => c.has_patch_file);
      hdr.innerHTML = `<strong style="color:var(--blue)">Cherry-picked commits (${row.cherryPicks.length})</strong>` +
        (hasAllPatches
          ? `<a class="btn btn-sm" href="/api/targets/${encodeURIComponent(row.target.target_key)}/patches.mbox" target="_blank" rel="noopener">Download patches.mbox</a>`
          : "");
      cpBox.appendChild(hdr);

      for (const cp of row.cherryPicks) {
        const prNum = Number.isInteger(Number(cp.pr_number)) && Number(cp.pr_number) > 0 ? Number(cp.pr_number) : null;
        const item = document.createElement("div");
        item.style.cssText = "border-top:1px solid #dbeafe;padding-top:6px;display:flex;flex-direction:column;gap:4px;";
        item.innerHTML =
          `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">` +
          `<span style="font-weight:600;color:var(--text)">${escHtml(cp.subject)}</span>` +
          (prNum ? `<a class="badge badge-pr" href="https://github.com/openwrt/openwrt/pull/${encodeURIComponent(String(prNum))}" target="_blank" rel="noopener">#${escHtml(prNum)}</a>` : "") +
          (cp.merged_in_sha ? `<span class="badge badge-merged">merged in ${escHtml(cp.merged_in_short_sha || cp.merged_in_sha.slice(0, 10))}</span>` : "") +
          `</div>` +
          (cp.note ? `<div style="font-size:11.5px;color:var(--text-muted)">Note: ${escHtml(cp.note)}</div>` : "");

        if (canEdit) {
          const form = document.createElement("form");
          form.className = "cp-edit-form";
          form.innerHTML =
            `<input type="number" name="pr_number" placeholder="OpenWrt PR #" value="${prNum ?? ""}" style="width:120px" />` +
            `<input type="text" name="note" placeholder="Status note…" value="${escHtml(cp.note || "")}" style="flex:1;min-width:160px" />` +
            `<button class="btn btn-sm btn-primary" type="submit">Save</button>`;
          form.addEventListener("submit", async (ev) => {
            ev.preventDefault();
            const fd = new FormData(form);
            const prVal = fd.get("pr_number").toString().trim();
            const noteVal = fd.get("note").toString().trim();
            try {
              await updateCherryPick(cp.patch_id, {
                pr_number: prVal ? Number(prVal) : null,
                note: noteVal || null,
              });
              await this.onDataChanged();
              this.close();
            } catch (err) {
              alert(`Update failed: ${err.message}`);
            }
          });
          item.appendChild(form);
        }
        cpBox.appendChild(item);
      }
      body.appendChild(cpBox);
    }

    // Main split view: left test selector, right test detail + tabs
    const split = document.createElement("div");
    split.className = "drawer-split";

    const listEl = document.createElement("div");
    listEl.className = "test-list";

    const rank = (tid) => {
      const d = cell.deltas[tid];
      if (d === "halo-fail") return 0;
      if (d === "halo-pass") return 1;
      const t = cell.tests[tid];
      if (!t) return 5;
      if (t.s === "fail" || t.s === "abort") return 2;
      if (t.s === "ok") return 3;
      return 4;
    };
    const sortedTests = [...orderedTests].sort((a, b) => rank(a.id) - rank(b.id));

    for (const tm of sortedTests) {
      const t = cell.tests[tm.id];
      const delta = cell.deltas[tm.id] || "none";
      const rowEl = document.createElement("div");
      rowEl.className = "test-list-item" + (tm.id === selectedTestId ? " selected" : "");

      const dotCls = !t
        ? "dot-untested"
        : t.s === "ok"
          ? "dot-ok"
          : t.s === "fail"
            ? (delta === "halo-pass" ? "dot-fail-improved" : "dot-fail")
            : t.s === "abort"
              ? "dot-abort"
              : "dot-skip";
      const haloCls = delta !== "none" ? ` ${delta}` : "";

      const summaryTxt = t ? `${Number(t.p) || 0}/${(Number(t.p) || 0) + (Number(t.f) || 0)}` : "—";
      rowEl.innerHTML =
        `<span style="display:inline-flex;align-items:center;gap:6px;min-width:0">` +
        `<i class="dot ${dotCls}${haloCls}"></i>` +
        `<span class="test-list-name" title="${escHtml(tm.id)}">${escHtml(tm.id)}</span>` +
        `</span>` +
        `<span style="font-family:var(--mono);font-size:10.5px;color:var(--text-muted)">${summaryTxt}</span>`;

      rowEl.addEventListener("click", () => {
        this.state.selectedTestId = tm.id;
        this.render();
      });
      listEl.appendChild(rowEl);
    }

    const detailPane = document.createElement("div");
    detailPane.style.minWidth = "0";

    const tabs = document.createElement("div");
    tabs.className = "tabs";
    for (const [id, label] of [
      ["cases", "Sub-cases & Diff"],
      ["log", "Output (.txt)"],
      ["dmesg", "Kernel (.dmesg)"],
      ["left", "Leftover (.left)"],
      ["runs", `Submissions (${cell.reports.length})`],
      ["history", "History"],
    ]) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tab-btn" + (activeTab === id ? " active" : "");
      btn.textContent = label;
      btn.addEventListener("click", () => {
        this.state.activeTab = id;
        this.render();
      });
      tabs.appendChild(btn);
    }
    detailPane.appendChild(tabs);

    const tabContent = document.createElement("div");
    tabContent.id = "drawerHistoryMount";
    detailPane.appendChild(tabContent);

    split.appendChild(listEl);
    split.appendChild(detailPane);
    body.appendChild(split);

    if (activeTab === "runs") {
      this._renderSubmissions(tabContent, cell);
      return;
    }

    if (activeTab === "history") {
      this._renderHistoryBlock(tabContent);
      await this._ensureHistoryLoaded();
      if (this.state && this.state.mode === "cell" && this.state.activeTab === "history") {
        this._renderHistoryBlock(tabContent);
      }
      return;
    }

    const curSummary = selectedTestId ? cell.tests[selectedTestId] : null;
    if (!curSummary) {
      tabContent.innerHTML = `<div style="color:var(--text-muted);padding:12px 0">Test <code>${escHtml(selectedTestId)}</code> was not executed in this target.</div>`;
      return;
    }

    tabContent.innerHTML = `<div style="color:var(--text-muted);padding:12px 0">Loading full report…</div>`;
    const baseInfo = cell.baselines[selectedTestId] || null;
    const [fullReport, baseReport] = await Promise.all([
      fetchReportDetail(curSummary.source_report_id),
      baseInfo ? fetchReportDetail(baseInfo.reportId) : Promise.resolve(null),
    ]);

    if (!this.state || this.state.mode !== "cell" || this.state.selectedTestId !== selectedTestId || this.state.activeTab !== activeTab) {
      return;
    }

    const curTest = (fullReport?.tests || []).find((t) => t.id === selectedTestId);
    const baseTest = (baseReport?.tests || []).find((t) => t.id === selectedTestId);

    if (!curTest) {
      tabContent.innerHTML = `<div style="color:var(--text-muted)">Test details unavailable in stored JSON.</div>`;
      return;
    }

    if (activeTab === "cases") {
      this._renderCases(tabContent, curTest, baseTest, baseInfo);
    } else if (activeTab === "log") {
      if (curTest.log_txt) {
        const pre = document.createElement("pre");
        pre.className = "log-pre";
        pre.textContent = curTest.log_txt;
        tabContent.replaceChildren(pre);
      } else {
        tabContent.innerHTML = `<div style="color:var(--text-muted)">No raw .txt output stored for this report.</div>`;
      }
    } else if (activeTab === "dmesg") {
      const txt = curTest.dmesg_txt || (curTest.kernel_warnings || []).join("\n");
      if (txt) {
        const pre = document.createElement("pre");
        pre.className = "log-pre";
        pre.textContent = txt;
        tabContent.replaceChildren(pre);
      } else {
        tabContent.innerHTML = `<div style="color:var(--text-muted)">No kernel warnings or dmesg output recorded.</div>`;
      }
    } else if (activeTab === "left") {
      const txt = curTest.left_txt || (curTest.leftover_diff || []).join("\n");
      if (txt) {
        const pre = document.createElement("pre");
        pre.className = "log-pre";
        pre.textContent = txt;
        tabContent.replaceChildren(pre);
      } else {
        tabContent.innerHTML = `<div style="color:var(--text-muted)">No leftover state recorded.</div>`;
      }
    }
  }

  async _renderStandaloneHistory() {
    const st = this.state;
    const meta = st.orderedTests.find((t) => t.id === st.selectedTestId);
    const optionsHtml = st.orderedTests
      .map(
        (t) =>
          `<option value="${escHtml(t.id)}"${t.id === st.selectedTestId ? " selected" : ""}>${escHtml(t.id)} (${escHtml(t.category)})</option>`
      )
      .join("");

    this.titleEl.innerHTML =
      `<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">` +
      `<span style="font-size:14px;font-weight:700">Test Progression:</span>` +
      `<select id="drawerTestSwitch" class="toolbar-select" style="max-width:280px">${optionsHtml}</select>` +
      `</div>` +
      `<div style="font-size:12px;color:var(--text-muted);margin-top:4px">${escHtml(meta?.summary || st.selectedTestId)}</div>`;

    this.titleEl.querySelector("#drawerTestSwitch")?.addEventListener("change", async (ev) => {
      st.selectedTestId = ev.target.value;
      st.historyState.data = null;
      await this.render();
    });

    this.bodyEl.innerHTML = `<div id="drawerHistoryMount"></div>`;
    const mount = this.bodyEl.querySelector("#drawerHistoryMount");
    this._renderHistoryBlock(mount);
    await this._ensureHistoryLoaded();
    if (this.state === st && st.mode === "history") {
      this._renderHistoryBlock(mount);
    }
  }

  _renderHistoryBlock(mountEl) {
    const container = mountEl || this.bodyEl.querySelector("#drawerHistoryMount");
    const st = this.state;
    if (!container || !st) return;

    const hs = st.historyState;
    const activeDev = st.mode === "cell" ? st.dev.slug : st.activeDeviceSlug;

    const controlsHtml =
      `<div class="history-controls">` +
      `<div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">` +
      `<label class="toggle"><input type="checkbox" id="histIncludeCp" ${hs.includeCherrypicks ? "checked" : ""} /><span>Include cherry-picks</span></label>` +
      `<label class="toggle"><input type="checkbox" id="histHideMerged" ${!hs.includeMerged ? "checked" : ""} /><span>Hide merged PRs</span></label>` +
      (activeDev
        ? `<label class="toggle"><input type="checkbox" id="histDeviceOnly" ${hs.deviceOnly ? "checked" : ""} /><span>Active device only (<code>${escHtml(activeDev)}</code>)</span></label>`
        : "") +
      `</div>` +
      (hs.data ? `<span style="font-size:11.5px;color:var(--text-muted)">${hs.data.entries.length} commit/PR run(s)</span>` : "") +
      `</div>`;

    if (hs.loading && !hs.data) {
      container.innerHTML = controlsHtml + `<div style="color:var(--text-muted);padding:16px 0">Loading history for <code>${escHtml(st.selectedTestId)}</code>…</div>`;
      this._wireHistoryControls(container);
      return;
    }

    const data = hs.data;
    if (!data || !data.entries || data.entries.length === 0) {
      container.innerHTML = controlsHtml + `<div style="color:var(--text-muted);padding:16px 0">No recorded runs for <code>${escHtml(st.selectedTestId)}</code> with the current filters.</div>`;
      this._wireHistoryControls(container);
      return;
    }

    const devicesToShow = hs.deviceOnly && activeDev
      ? data.devices.filter((d) => d.slug === activeDev)
      : data.devices;

    const devHeaders = devicesToShow
      .map(
        (d) =>
          `<th class="${d.slug === activeDev ? "hist-col-active" : ""}" title="${escHtml(d.display_name)}">` +
          `<div>${escHtml(d.display_name)}</div>` +
          `<div class="dev-chip">${escHtml(d.soc_model || d.soc_family)}</div>` +
          `</th>`
      )
      .join("");

    const rowsHtml = data.entries
      .map((entry, idx) => {
        const mc = entry.base_commit;
        const shortSha = mc.short_sha || mc.sha.slice(0, 10);
        let targetHtml = "";
        if (entry.is_main_only) {
          targetHtml =
            `<div class="commit-line">` +
            `<a class="commit-sha" href="https://github.com/openwrt/openwrt/commit/${escHtml(encodeURIComponent(mc.sha))}" target="_blank" rel="noopener">${escHtml(shortSha)}</a>` +
            `<span style="font-weight:500">${escHtml(mc.subject)}</span>` +
            `</div>` +
            `<div class="commit-submeta"><span>${escHtml((mc.committed_at || "").slice(0, 10))}</span></div>`;
        } else {
          const cpBadges = (entry.cherry_picks || [])
            .map((cp) => {
              const prNum = Number.isInteger(Number(cp.pr_number)) && Number(cp.pr_number) > 0 ? Number(cp.pr_number) : null;
              return (
                `<div>` +
                `<span style="color:var(--blue);font-weight:600">${escHtml(cp.subject)}</span> ` +
                (prNum ? `<a class="badge badge-pr" href="https://github.com/openwrt/openwrt/pull/${encodeURIComponent(String(prNum))}" target="_blank" rel="noopener">#${escHtml(prNum)}</a> ` : "") +
                (cp.merged_in_sha ? `<span class="badge badge-merged">merged</span>` : "") +
                `</div>`
              );
            })
            .join("");
          targetHtml =
            cpBadges +
            `<div class="commit-submeta"><span>cherry-pick on <code>${escHtml(shortSha)}</code></span></div>`;
        }

        const devCells = devicesToShow
          .map((d) => {
            const res = entry.results?.[d.slug];
            const activeCls = d.slug === activeDev ? "hist-col-active" : "";
            if (!res) {
              return `<td class="${activeCls}" style="color:var(--text-faint)">—</td>`;
            }
            const base = findHistoryBaseline(data.entries, data.older_baselines, idx, d.slug);
            const delta = base ? computeDelta(res, base.test) : "none";
            const dotCls =
              res.s === "ok"
                ? "dot-ok"
                : res.s === "fail"
                  ? (delta === "halo-pass" ? "dot-fail-improved" : "dot-fail")
                  : res.s === "abort"
                    ? "dot-abort"
                    : "dot-skip";
            const btnDeltaCls = delta === "halo-pass" ? "hist-improved" : delta === "halo-fail" ? "hist-regressed" : "";
            const pVal = Number(res.p) || 0;
            const fVal = Number(res.f) || 0;
            const kVal = Number(res.k) || 0;
            const total = pVal + fVal;
            const baseTitle = base ? `vs ${base.shortSha}: ${Number(base.test.p) || 0}/${(Number(base.test.p) || 0) + (Number(base.test.f) || 0)} ${base.test.s}` : res.raw_result || res.s;
            return (
              `<td class="${activeCls}">` +
              `<button type="button" class="hist-cell-btn ${btnDeltaCls}" data-ei="${idx}" data-dev="${escHtml(d.slug)}" title="${escHtml(baseTitle)}">` +
              `<i class="dot ${dotCls}"></i>` +
              `<span>${pVal}/${total}${kVal ? `+${kVal}s` : ""}</span>` +
              `</button>` +
              `</td>`
            );
          })
          .join("");

        return `<tr><td>${targetHtml}</td>${devCells}</tr>`;
      })
      .join("");

    const footerHtml = data.pagination?.has_more
      ? `<div class="history-footer"><button type="button" class="btn" id="histLoadOlderBtn" ${hs.loadingMore ? "disabled" : ""}>${hs.loadingMore ? "Loading…" : "Load older history"}</button></div>`
      : "";

    container.innerHTML =
      controlsHtml +
      `<table class="history-table"><thead><tr><th>Commit / Cherry-pick</th>${devHeaders}</tr></thead><tbody>${rowsHtml}</tbody></table>` +
      footerHtml;

    this._wireHistoryControls(container);

    container.querySelector("tbody")?.addEventListener("click", (ev) => {
      const btn = ev.target.closest(".hist-cell-btn[data-ei]");
      if (!btn) return;
      const ei = Number(btn.dataset.ei);
      const devSlug = btn.dataset.dev;
      const entry = data.entries[ei];
      const dev = data.devices.find((d) => d.slug === devSlug);
      const res = entry?.results?.[devSlug];
      if (entry && dev && res) {
        const hb = findHistoryBaseline(data.entries, data.older_baselines, ei, devSlug);
        const baseInfo = hb?.test?.report_id
          ? { test: hb.test, baseShortSha: hb.shortSha, reportId: hb.test.report_id }
          : null;
        this._openReportFromHistory(entry, dev, res, baseInfo);
      }
    });

    container.querySelector("#histLoadOlderBtn")?.addEventListener("click", () => {
      this._loadOlderHistory();
    });
  }

  _wireHistoryControls(container) {
    const st = this.state;
    if (!st) return;
    const hs = st.historyState;

    const reload = async () => {
      hs.data = null;
      this._renderHistoryBlock(container);
      await this._ensureHistoryLoaded(true);
      if (this.state === st) {
        this._renderHistoryBlock(container);
      }
    };

    container.querySelector("#histIncludeCp")?.addEventListener("change", (ev) => {
      hs.includeCherrypicks = ev.target.checked;
      reload();
    });
    container.querySelector("#histHideMerged")?.addEventListener("change", (ev) => {
      hs.includeMerged = !ev.target.checked;
      reload();
    });
    container.querySelector("#histDeviceOnly")?.addEventListener("change", (ev) => {
      hs.deviceOnly = ev.target.checked;
      reload();
    });
  }

  _renderCases(container, curTest, baseTest, baseInfo) {
    const baseByName = new Map();
    for (const bc of baseTest?.cases || []) {
      baseByName.set(bc.name, bc);
    }
    const curNames = new Set((curTest.cases || []).map((c) => c.name));
    const curPfx = buildUniqueCasePrefixIndex(curTest.cases || []);
    const basePfx = buildUniqueCasePrefixIndex(baseTest?.cases || []);
    const hasBaselineCases = (baseTest?.cases || []).length > 0;

    const headerHtml =
      `<div style="margin-bottom:8px;display:flex;align-items:center;gap:8px;flex-wrap:wrap">` +
      `<code style="font-weight:700">${escHtml(curTest.id)}</code>` +
      `<span class="badge" style="background:var(--surface-alt)">${escHtml(curTest.raw_result || curTest.status)}</span>` +
      (baseInfo
        ? `<span style="font-size:11.5px;color:var(--text-muted)">Baseline: <code>${escHtml(baseInfo.baseShortSha)}</code> (${Number(baseInfo.test.p) || 0}/${(Number(baseInfo.test.p) || 0) + (Number(baseInfo.test.f) || 0)} ${escHtml(baseInfo.test.s)})</span>`
        : `<span style="font-size:11.5px;color:var(--text-faint)">No earlier main baseline</span>`) +
      `</div>`;

    const cases = curTest.cases || [];
    if (!cases.length) {
      container.innerHTML =
        headerHtml +
        `<div style="color:var(--text-muted);font-size:12px">Summary-only report (pass=${Number(curTest.counts?.pass) || 0}, fail=${Number(curTest.counts?.fail) || 0}, skip=${Number(curTest.counts?.skip) || 0}).</div>`;
      return;
    }

    const rowsHtml = cases
      .map((c) => {
        let prev = baseByName.get(c.name) || null;
        if (!prev && c.verdict !== "NOTE") {
          const m = CASE_ID_PREFIX_RE.exec(c.name || "");
          if (m && curPfx.get(m[1]) === c) {
            const cand = basePfx.get(m[1]);
            if (cand && !curNames.has(cand.name)) {
              prev = cand;
            }
          }
        }
        let trCls = "";
        let diffTxt = prev ? prev.verdict : (hasBaselineCases && c.verdict !== "NOTE" ? "NEW" : "—");
        if (prev && prev.verdict !== c.verdict) {
          if ((prev.verdict === "FAIL" || prev.verdict === "ABORT") && c.verdict === "PASS") trCls = "case-improved";
          else if (prev.verdict === "PASS" && (c.verdict === "FAIL" || c.verdict === "ABORT")) trCls = "case-regressed";
          diffTxt = `${prev.verdict} → ${c.verdict}`;
        }
        const checksHtml = (c.checks || []).length
          ? `<div style="margin-top:3px;color:var(--red);font-family:var(--mono);font-size:10.5px">${c.checks.map((ch) => `• ${escHtml(ch)}`).join("<br/>")}</div>`
          : "";
        return (
          `<tr class="${trCls}">` +
          `<td style="font-family:var(--mono);font-weight:600;color:${c.verdict === "PASS" ? "var(--green)" : c.verdict === "FAIL" ? "var(--red)" : "var(--text-muted)"}">${escHtml(c.verdict)}</td>` +
          `<td>${escHtml(c.name)}${checksHtml}</td>` +
          `<td style="font-family:var(--mono);font-size:10.5px;color:var(--text-muted)">${escHtml(c.detail || "")}</td>` +
          `<td style="font-family:var(--mono);font-size:10.5px;white-space:nowrap">${escHtml(diffTxt)}</td>` +
          `</tr>`
        );
      })
      .join("");

    container.innerHTML =
      headerHtml +
      `<table class="case-table"><thead><tr><th>Verdict</th><th>Case</th><th>Measured</th><th>Baseline</th></tr></thead><tbody>${rowsHtml}</tbody></table>`;
  }

  _renderSubmissions(container, cell) {
    const tbl = document.createElement("table");
    tbl.className = "table-simple";
    tbl.innerHTML = `<thead><tr><th>Report</th><th>Submitter</th><th>Tests</th><th>Kernel / Rev</th><th></th></tr></thead><tbody></tbody>`;
    const tbody = tbl.querySelector("tbody");

    for (const r of [...cell.reports].reverse()) {
      const tr = document.createElement("tr");
      const canDelete =
        this.currentUser &&
        (this.currentUser.is_admin ||
          this.currentUser.github_login.toLowerCase() === (r.submitter_login || "").toLowerCase());
      tr.innerHTML =
        `<td><code style="font-size:10.5px">${escHtml(r.id)}</code><div style="font-size:10.5px;color:var(--text-muted)">${escHtml((r.finished_at || r.submitted_at || "").slice(0, 19).replace("T", " "))}</div></td>` +
        `<td>@${escHtml(r.submitter_login)}</td>` +
        `<td>${Number(r.pass_tests) || 0}✓ ${Number(r.fail_tests) || 0}✗ ${Number(r.skip_tests) || 0}s${r.is_partial ? ' <span class="badge badge-partial">partial</span>' : ""}</td>` +
        `<td style="font-family:var(--mono);font-size:10.5px">${escHtml(r.kernel_version || "")} ${escHtml(r.openwrt_rev || "")}</td>` +
        `<td></td>`;
      if (canDelete) {
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "btn btn-danger btn-sm";
        delBtn.textContent = "Delete";
        delBtn.addEventListener("click", async () => {
          if (!confirm(`Delete report ${r.id}?`)) return;
          try {
            await deleteReport(r.id);
            await this.onDataChanged();
            this.close();
          } catch (err) {
            alert(`Delete failed: ${err.message}`);
          }
        });
        tr.lastElementChild.appendChild(delBtn);
      }
      tbody.appendChild(tr);
    }
    container.innerHTML = "";
    container.appendChild(tbl);
  }
}
