import { buildOrderedTests, computeDelta } from "./matrix_engine.js";
import { escHtml } from "./utils.js";

function groupDevicesByFamily(devices) {
  const groups = [];
  const byFamily = new Map();
  for (const d of devices) {
    if (!byFamily.has(d.soc_family)) {
      const grp = { family: d.soc_family, devices: [] };
      byFamily.set(d.soc_family, grp);
      groups.push(grp);
    }
    byFamily.get(d.soc_family).devices.push(d);
  }
  return groups;
}

function dotClass(summary) {
  if (!summary) return "dot-untested";
  if (summary.s === "ok") return "dot-ok";
  if (summary.s === "fail") {
    return summary.f > 0 && summary.p > 0 ? "dot-fail-improved" : "dot-fail";
  }
  if (summary.s === "skip") return "dot-skip";
  if (summary.s === "abort") return "dot-abort";
  return "dot-untested";
}

function isAllDevicesPassing(testId, devices, latestMain, inFlight) {
  if (!devices.length) return false;
  for (const dev of devices) {
    const m = latestMain[dev.slug]?.[testId];
    if (!m || m.s !== "ok" || (m.f || 0) !== 0 || (m.kw || 0) !== 0 || (m.lf || 0) !== 0) {
      return false;
    }
    if (inFlight[dev.slug]?.[testId]) {
      return false;
    }
  }
  return true;
}

function formatShortDate(iso) {
  if (!iso) return "";
  return String(iso).slice(5, 10);
}

function formatCounts(summary) {
  if (!summary) return "";
  if (summary.f > 0) return `${summary.p}/${summary.p + summary.f}`;
  if (summary.p > 0) return `${summary.p} pass`;
  if (summary.s === "skip") return "skip";
  if (summary.s === "abort") return "abort";
  return summary.s || "";
}

function formatPrLabel(cpIds, cherryPicks) {
  if (!cpIds || !cpIds.length) return "PR";
  const first = Object.hasOwn(cherryPicks, cpIds[0]) ? cherryPicks[cpIds[0]] : null;
  if (!first) return "PR";
  const base = first.pr_number ? `PR #${first.pr_number}` : `CP ${first.orig_sha?.slice(0, 8) || cpIds[0].slice(0, 8)}`;
  return cpIds.length > 1 ? `${base} +${cpIds.length - 1}` : base;
}

function cellMatchesQuery(q, dev, mainRes, inflightRes, commits, cherryPicks) {
  if (mainRes) {
    const commit = commits[mainRes.base_sha];
    if (
      (mainRes.base_sha || "").toLowerCase().includes(q) ||
      (commit?.short_sha || "").toLowerCase().includes(q) ||
      (commit?.subject || "").toLowerCase().includes(q)
    ) {
      return true;
    }
  }
  if (inflightRes) {
    const commit = commits[inflightRes.base_sha];
    if (
      (inflightRes.base_sha || "").toLowerCase().includes(q) ||
      (commit?.short_sha || "").toLowerCase().includes(q)
    ) {
      return true;
    }
    for (const cpId of inflightRes.cherry_pick_ids || []) {
      const cp = Object.hasOwn(cherryPicks, cpId) ? cherryPicks[cpId] : null;
      if (!cp) continue;
      if (
        (cp.subject || "").toLowerCase().includes(q) ||
        (cp.pr_number && (`#${cp.pr_number}`.includes(q) || `pr ${cp.pr_number}`.includes(q)))
      ) {
        return true;
      }
    }
  }
  if (
    (mainRes || inflightRes) &&
    ((dev.display_name || "").toLowerCase().includes(q) || (dev.slug || "").toLowerCase().includes(q))
  ) {
    return true;
  }
  return false;
}

/**
 * Render the test-oriented 2D overview matrix:
 * - Y axis: test cases grouped by catalog category
 * - X axis: SoC family -> Device columns
 * - Cells: latest main result + delta vs previous main, plus in-flight unmerged PR badge if newer/same base
 */
export function renderTestOverviewTable(container, overviewData, filters, callbacks) {
  const catalog = overviewData?.catalog || { categories: [], tests: [] };
  const devices = overviewData?.devices || [];
  const commits = overviewData?.commits || {};
  const cherryPicks = overviewData?.cherry_picks || {};
  const latestMain = overviewData?.latest_main || {};
  const inFlight = overviewData?.in_flight || {};

  const orderedTests = buildOrderedTests(catalog);
  if (!orderedTests.length || !devices.length) {
    container.innerHTML = `<div class="empty-state">No test overview data available yet.</div>`;
    return;
  }

  const q = (filters.search || "").trim().toLowerCase();
  const visibleTests = orderedTests.filter((test) => {
    if (filters.category !== "all" && test.category !== filters.category) {
      return false;
    }
    if (filters.changesOnly) {
      const hasChange = devices.some((d) => {
        const m = latestMain[d.slug]?.[test.id];
        const inf = inFlight[d.slug]?.[test.id];
        if (inf) return true;
        if (m && m.prev && computeDelta(m, m.prev) !== "none") return true;
        return false;
      });
      if (!hasChange) return false;
    }
    if (q) {
      const matchesTestMeta =
        test.id.toLowerCase().includes(q) ||
        (test.summary || "").toLowerCase().includes(q) ||
        (test.category || "").toLowerCase().includes(q);
      const matchesAnyCell = devices.some((d) =>
        cellMatchesQuery(
          q,
          d,
          latestMain[d.slug]?.[test.id],
          inFlight[d.slug]?.[test.id],
          commits,
          cherryPicks
        )
      );
      if (!matchesTestMeta && !matchesAnyCell) return false;
    }
    return true;
  });

  if (!visibleTests.length) {
    container.innerHTML = `<div class="empty-state">No tests match the current filter.</div>`;
    return;
  }

  const familyGroups = groupDevicesByFamily(devices);
  const categoriesOrder = [];
  const byCategory = new Map();
  for (const cat of catalog.categories || []) {
    byCategory.set(cat.id, { meta: cat, tests: [] });
    categoriesOrder.push(cat.id);
  }
  for (const t of visibleTests) {
    if (!byCategory.has(t.category)) {
      byCategory.set(t.category, { meta: { id: t.category, label: t.category }, tests: [] });
      categoriesOrder.push(t.category);
    }
    byCategory.get(t.category).tests.push(t);
  }

  const table = document.createElement("table");
  table.className = "matrix-table overview-table";

  // colgroup for crisp columns aligned with By Commit view
  const colgroup = document.createElement("colgroup");
  const testCol = document.createElement("col");
  testCol.className = "git-col-w";
  colgroup.appendChild(testCol);
  for (let i = 0; i < devices.length; i++) {
    const col = document.createElement("col");
    col.className = "dev-col-w";
    colgroup.appendChild(col);
  }
  table.appendChild(colgroup);

  // Two-tier sticky header matching device_grid.js
  const thead = document.createElement("thead");
  const famRow = document.createElement("tr");
  famRow.className = "family-row";

  const cornerTh = document.createElement("th");
  cornerTh.className = "corner-cell";
  cornerTh.rowSpan = 2;
  cornerTh.innerHTML = `<div class="corner-title">Test Case &amp; Category</div><div class="corner-sub">Latest main + in-flight PRs per device</div>`;
  famRow.appendChild(cornerTh);

  for (const grp of familyGroups) {
    const th = document.createElement("th");
    const famCls = /^RTL[0-9A-Za-z]+$/.test(grp.family) ? grp.family : "unknown";
    th.colSpan = grp.devices.length;
    th.className = `family-hdr-${famCls}`;
    th.textContent = grp.family;
    famRow.appendChild(th);
  }
  thead.appendChild(famRow);

  const devRow = document.createElement("tr");
  devRow.className = "device-row";
  for (const d of devices) {
    const th = document.createElement("th");
    const devChip = d.soc_model || d.soc_family;
    th.title = `${d.display_name} (${devChip})`;
    th.innerHTML = `<div class="dev-name">${escHtml(d.display_name)}</div><div class="dev-chip">${escHtml(devChip)}</div>`;
    devRow.appendChild(th);
  }
  thead.appendChild(devRow);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  const totalCols = devices.length + 1;
  let compactCount = 0;

  for (const catId of categoriesOrder) {
    const group = byCategory.get(catId);
    if (!group || !group.tests.length) continue;

    const grpRow = document.createElement("tr");
    grpRow.className = "cat-group-row";
    const groupCount = Number(group.tests.length) || 0;
    grpRow.innerHTML = `<th colspan="${totalCols}" scope="colgroup"><span class="cat-group-sticky"><span class="cat-group-label">${escHtml(group.meta.label || catId)}</span><span class="cat-group-count">${groupCount} test${groupCount === 1 ? "" : "s"}</span></span></th>`;
    tbody.appendChild(grpRow);

    for (const test of group.tests) {
      const tr = document.createElement("tr");
      const isCompact = isAllDevicesPassing(test.id, devices, latestMain, inFlight);

      if (isCompact) {
        compactCount++;
        tr.className = "test-row test-row-compact";
        const nameTitle = test.summary
          ? `${test.summary}\nInspect progression of ${test.id} over time`
          : `Inspect progression of ${test.id} over time`;
        let rowHtml = `<td class="test-name-cell"><button type="button" class="test-name-btn" data-tid="${escHtml(test.id)}" title="${escHtml(nameTitle)}"><span class="test-name-id">${escHtml(test.id)}</span></button></td>`;

        for (const dev of devices) {
          const mainRes = latestMain[dev.slug][test.id];
          const delta = mainRes.prev ? computeDelta(mainRes, mainRes.prev) : "none";
          const deltaCls = delta === "none" ? "" : ` ${delta}`;
          const commit = commits[mainRes.base_sha];
          const shortSha = commit?.short_sha || mainRes.base_sha.slice(0, 12);
          const deltaLabel = delta === "halo-pass" ? " · FIXED" : delta === "halo-fail" ? " · REGRESSED" : "";
          const title = `${test.id} on ${dev.display_name}\nMain ${shortSha}: ${mainRes.s.toUpperCase()} (${mainRes.p} pass, ${mainRes.f} fail, ${mainRes.k} skip)${deltaLabel}\nClick to inspect report`;
          const countLabel = mainRes.p > 0 ? String(mainRes.p) : "ok";

          rowHtml += `<td class="test-overview-cell"><button type="button" class="ov-main-btn ov-compact-btn${deltaCls}" data-tid="${escHtml(test.id)}" data-dev="${escHtml(dev.slug)}" data-kind="main" title="${escHtml(title)}"><span class="dot dot-sm dot-ok"></span><span class="ov-v-ok">${escHtml(countLabel)}</span></button></td>`;
        }

        tr.innerHTML = rowHtml;
        tbody.appendChild(tr);
        continue;
      }

      tr.className = "test-row";

      const loopNum = Number(test.loops) || 0;
      const loopBadge = loopNum > 1 ? `<span class="test-loop-badge">×${loopNum}</span>` : "";
      let rowHtml = `<td class="test-name-cell"><button type="button" class="test-name-btn" data-tid="${escHtml(test.id)}" title="Inspect progression of ${escHtml(test.id)} over time"><span class="test-name-id">${escHtml(test.id)}</span>${loopBadge}</button>${test.summary ? `<div class="test-summary-sub" title="${escHtml(test.summary)}">${escHtml(test.summary)}</div>` : ""}</td>`;

      for (const dev of devices) {
        const mainRes = latestMain[dev.slug]?.[test.id] || null;
        const inflightRes = inFlight[dev.slug]?.[test.id] || null;

        let cellInner = "";
        if (mainRes) {
          const delta = mainRes.prev ? computeDelta(mainRes, mainRes.prev) : "none";
          const deltaCls = delta === "none" ? "" : ` ${delta}`;
          const commit = commits[mainRes.base_sha];
          const shortSha = commit?.short_sha || mainRes.base_sha.slice(0, 12);
          const dateStr = formatShortDate(commit?.committed_at || mainRes.finished_at);
          const kwNote = mainRes.kw > 0 ? ` (${mainRes.kw} kw)` : "";
          const mainCd = mainRes.cd && mainRes.prev && (!mainRes.cd.b || mainRes.cd.b === mainRes.prev.report_id) ? mainRes.cd : null;
          const newFailNote = delta === "none" && mainCd && mainCd.nf > 0
            ? ` · +${mainCd.nf} new failing case${mainCd.nf === 1 ? "" : "s"}`
            : "";
          const deltaLabel = delta === "halo-pass" ? " · FIXED" : delta === "halo-fail" ? " · REGRESSED" : "";
          const title = `${test.id} on ${dev.display_name}\nMain ${shortSha}: ${mainRes.s.toUpperCase()} (${mainRes.p} pass, ${mainRes.f} fail, ${mainRes.k} skip${kwNote})${deltaLabel}${newFailNote}\nClick to inspect report`;

          cellInner += `<button type="button" class="ov-main-btn${deltaCls}" data-tid="${escHtml(test.id)}" data-dev="${escHtml(dev.slug)}" data-kind="main" title="${escHtml(title)}">`;
          cellInner += `<span class="ov-main-top"><span class="dot ${dotClass(mainRes)}"></span><span class="ov-verdict ov-v-${escHtml(mainRes.s)}">${escHtml(formatCounts(mainRes))}</span></span>`;
          cellInner += `<span class="ov-main-meta"><span class="mono">${escHtml(shortSha)}</span>${dateStr ? ` · ${escHtml(dateStr)}` : ""}</span>`;
          cellInner += `</button>`;
        } else {
          cellInner += `<div class="ov-empty-main" title="No main baseline run recorded for ${escHtml(test.id)} on ${escHtml(dev.display_name)}">—</div>`;
        }

        if (inflightRes) {
          const prLabel = formatPrLabel(inflightRes.cherry_pick_ids, cherryPicks);
          const cpDelta = mainRes ? computeDelta(inflightRes, mainRes) : "none";
          const cpDeltaCls = cpDelta === "none" ? "" : ` ${cpDelta}`;
          const cpTitleParts = [`In-flight ${prLabel} on ${dev.display_name}: ${inflightRes.s.toUpperCase()} (${inflightRes.p} pass, ${inflightRes.f} fail)`];
          for (const cpId of inflightRes.cherry_pick_ids || []) {
            const cp = Object.hasOwn(cherryPicks, cpId) ? cherryPicks[cpId] : null;
            if (cp?.subject) cpTitleParts.push(cp.subject);
          }
          if (cpDelta === "halo-pass") cpTitleParts.push("Fixes latest main result!");
          else if (cpDelta === "halo-fail") cpTitleParts.push("Regresses vs latest main result!");
          else if (
            cpDelta === "none" &&
            inflightRes.cd &&
            mainRes &&
            (!inflightRes.cd.b || inflightRes.cd.b === mainRes.report_id) &&
            inflightRes.cd.nf > 0
          ) {
            const nf = inflightRes.cd.nf;
            cpTitleParts.push(`+${nf} new failing case${nf === 1 ? "" : "s"} (no regressions)`);
          }

          cellInner += `<button type="button" class="ov-cp-btn${cpDeltaCls}" data-tid="${escHtml(test.id)}" data-dev="${escHtml(dev.slug)}" data-kind="inflight" title="${escHtml(cpTitleParts.join("\n"))}">`;
          cellInner += `<span class="dot dot-sm ${dotClass(inflightRes)}"></span><span class="ov-cp-label">${escHtml(prLabel)}</span><span class="ov-cp-count">${escHtml(formatCounts(inflightRes))}</span>`;
          cellInner += `</button>`;
        }

        rowHtml += `<td class="test-overview-cell">${cellInner}</td>`;
      }

      tr.innerHTML = rowHtml;
      tbody.appendChild(tr);
    }
  }

  table.appendChild(tbody);

  const deviceBySlug = new Map(devices.map((d) => [d.slug, d]));
  tbody.addEventListener("click", (ev) => {
    const testBtn = ev.target.closest(".test-name-btn");
    if (testBtn) {
      const tid = testBtn.dataset.tid;
      if (tid) callbacks.onOpenTestHistory?.(tid);
      return;
    }
    const cellBtn = ev.target.closest(".ov-main-btn, .ov-cp-btn");
    if (cellBtn) {
      const tid = cellBtn.dataset.tid;
      const slug = cellBtn.dataset.dev;
      const kind = cellBtn.dataset.kind;
      const dev = deviceBySlug.get(slug);
      if (tid && dev) {
        callbacks.onSelectOverviewCell?.({ testId: tid, dev, kind });
      }
    }
  });

  const banner = document.createElement("div");
  banner.className = "matrix-banner";
  const compactNote = compactCount > 0 ? ` (${compactCount} passing on all devices)` : "";
  banner.textContent = `Showing ${visibleTests.length} of ${orderedTests.length} test case${orderedTests.length === 1 ? "" : "s"} across ${devices.length} device${devices.length === 1 ? "" : "s"}${compactNote} · Latest main + active in-flight PRs`;

  container.innerHTML = "";
  container.appendChild(banner);
  container.appendChild(table);
}
