import { deleteReport, fetchReportDetail, updateCherryPick } from "./api.js";

function escHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export class DetailDrawer {
  constructor({ drawerEl, titleEl, bodyEl, closeBtn, backdropEl, onDataChanged }) {
    this.drawerEl = drawerEl;
    this.titleEl = titleEl;
    this.bodyEl = bodyEl;
    this.onDataChanged = onDataChanged;
    this.currentUser = null;
    this.state = null;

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

  async open({ row, dev, cell, orderedTests, initialTestId }) {
    // Pick a sensible initial test: clicked dot -> first changed test -> first failed test -> first tested
    let selectedTestId = initialTestId;
    if (!selectedTestId) {
      const changed = orderedTests.find((t) => cell.deltas[t.id] && cell.deltas[t.id] !== "none");
      const failed = orderedTests.find((t) => cell.tests[t.id] && cell.tests[t.id].s === "fail");
      const anyTested = orderedTests.find((t) => cell.tests[t.id]);
      selectedTestId = (changed || failed || anyTested || orderedTests[0])?.id || null;
    }

    this.state = {
      row,
      dev,
      cell,
      orderedTests,
      selectedTestId,
      activeTab: "cases",
    };

    this.drawerEl.classList.remove("hidden");
    await this.render();
  }

  async render() {
    const { row, dev, cell, orderedTests, selectedTestId, activeTab } = this.state;
    const baseShort = row.baseCommit.short_sha || row.baseCommit.sha.slice(0, 10);
    const canEdit = Boolean(this.currentUser && (this.currentUser.is_approved || this.currentUser.is_admin));

    this.titleEl.innerHTML =
      `<div style="font-size:14px;font-weight:700">${escHtml(dev.display_name)} <span class="dev-chip">(${escHtml(dev.soc_model || dev.soc_family)})</span></div>` +
      `<div style="font-size:12px;color:var(--text-muted);margin-top:3px">Base <code>${escHtml(baseShort)}</code> — ${escHtml(row.baseCommit.subject)}</div>`;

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
        const item = document.createElement("div");
        item.style.cssText = "border-top:1px solid #dbeafe;padding-top:6px;display:flex;flex-direction:column;gap:4px;";
        item.innerHTML =
          `<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">` +
          `<span style="font-weight:600;color:var(--text)">${escHtml(cp.subject)}</span>` +
          (cp.pr_number ? `<a class="badge badge-pr" href="https://github.com/openwrt/openwrt/pull/${cp.pr_number}" target="_blank" rel="noopener">#${cp.pr_number}</a>` : "") +
          (cp.merged_in_sha ? `<span class="badge badge-merged">merged in ${escHtml(cp.merged_in_short_sha || cp.merged_in_sha.slice(0, 10))}</span>` : "") +
          `</div>` +
          (cp.note ? `<div style="font-size:11.5px;color:var(--text-muted)">Note: ${escHtml(cp.note)}</div>` : "");

        if (canEdit) {
          const form = document.createElement("form");
          form.className = "cp-edit-form";
          form.innerHTML =
            `<input type="number" name="pr_number" placeholder="OpenWrt PR #" value="${cp.pr_number ?? ""}" style="width:120px" />` +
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

    // Sort tests: changed first, then failed/abort, then ok, then skip, then untested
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

      const summaryTxt = t ? `${t.p}/${t.p + t.f}` : "—";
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
    detailPane.appendChild(tabContent);

    split.appendChild(listEl);
    split.appendChild(detailPane);
    body.appendChild(split);

    // Populate active tab
    if (activeTab === "runs") {
      this._renderSubmissions(tabContent, cell);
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

    if (!this.state || this.state.selectedTestId !== selectedTestId || this.state.activeTab !== activeTab) {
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
      tabContent.innerHTML = curTest.log_txt
        ? `<pre class="log-pre">${escHtml(curTest.log_txt)}</pre>`
        : `<div style="color:var(--text-muted)">No raw .txt output stored for this report.</div>`;
    } else if (activeTab === "dmesg") {
      const txt = curTest.dmesg_txt || (curTest.kernel_warnings || []).join("\n");
      tabContent.innerHTML = txt
        ? `<pre class="log-pre">${escHtml(txt)}</pre>`
        : `<div style="color:var(--text-muted)">No kernel warnings or dmesg output recorded.</div>`;
    } else if (activeTab === "left") {
      const txt = curTest.left_txt || (curTest.leftover_diff || []).join("\n");
      tabContent.innerHTML = txt
        ? `<pre class="log-pre">${escHtml(txt)}</pre>`
        : `<div style="color:var(--text-muted)">No leftover state recorded.</div>`;
    }
  }

  _renderCases(container, curTest, baseTest, baseInfo) {
    const baseByName = new Map();
    for (const bc of baseTest?.cases || []) {
      baseByName.set(bc.name, bc);
    }

    const headerHtml =
      `<div style="margin-bottom:8px;display:flex;align-items:center;gap:8px;flex-wrap:wrap">` +
      `<code style="font-weight:700">${escHtml(curTest.id)}</code>` +
      `<span class="badge" style="background:var(--surface-alt)">${escHtml(curTest.raw_result || curTest.status)}</span>` +
      (baseInfo
        ? `<span style="font-size:11.5px;color:var(--text-muted)">Baseline: <code>${escHtml(baseInfo.baseShortSha)}</code> (${baseInfo.test.p}/${baseInfo.test.p + baseInfo.test.f} ${escHtml(baseInfo.test.s)})</span>`
        : `<span style="font-size:11.5px;color:var(--text-faint)">No earlier main baseline</span>`) +
      `</div>`;

    const cases = curTest.cases || [];
    if (!cases.length) {
      container.innerHTML =
        headerHtml +
        `<div style="color:var(--text-muted);font-size:12px">Summary-only report (pass=${curTest.counts?.pass ?? 0}, fail=${curTest.counts?.fail ?? 0}, skip=${curTest.counts?.skip ?? 0}).</div>`;
      return;
    }

    const rowsHtml = cases
      .map((c) => {
        const prev = baseByName.get(c.name);
        let trCls = "";
        let diffTxt = prev ? prev.verdict : "—";
        if (prev && prev.verdict !== c.verdict) {
          if (prev.verdict === "FAIL" && c.verdict === "PASS") trCls = "case-improved";
          else if (prev.verdict === "PASS" && c.verdict === "FAIL") trCls = "case-regressed";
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
        `<td>${r.pass_tests}✓ ${r.fail_tests}✗ ${r.skip_tests}s${r.is_partial ? ' <span class="badge badge-partial">partial</span>' : ""}</td>` +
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
