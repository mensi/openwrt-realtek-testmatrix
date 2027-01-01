import { renderGitCell } from "./git_tree.js";
import { escHtml } from "./utils.js";

function matchesSearchRow(row, query) {
  if (!query) return true;
  const q = query.toLowerCase();
  if (row.baseCommit.sha.toLowerCase().includes(q)) return true;
  if ((row.baseCommit.subject || "").toLowerCase().includes(q)) return true;
  for (const cp of row.cherryPicks || []) {
    if ((cp.subject || "").toLowerCase().includes(q)) return true;
    if (cp.pr_number && (`#${cp.pr_number}`.includes(q) || String(cp.pr_number).includes(q))) return true;
    if ((cp.note || "").toLowerCase().includes(q)) return true;
  }
  return false;
}

export function renderMatrixTable(container, model, filters, callbacks) {
  const { familyGroups, devices, orderedTests, rows, pagination } = model;
  const devBySlug = new Map(devices.map((d) => [d.slug, d]));
  const testById = new Map(orderedTests.map((t) => [t.id, t]));

  const q = (filters.search || "").trim().toLowerCase();
  const matchingTestIds = new Set(
    q ? orderedTests.filter((t) => t.id.toLowerCase().includes(q) || (t.summary || "").toLowerCase().includes(q)).map((t) => t.id) : []
  );
  const queryIsTestSearch = q.length > 0 && matchingTestIds.size > 0;

  const wrapper = document.createElement("div");
  wrapper.className = "matrix-shell";

  if (callbacks.serverQuery) {
    const banner = document.createElement("div");
    banner.className = "matrix-banner";
    banner.innerHTML =
      `<span>Showing server matches for <code>${escHtml(callbacks.serverQuery)}</code> (${pagination?.total_targets ?? rows.length} total)</span>` +
      `<button type="button" class="btn btn-sm" id="clearSearchBtn">Clear search</button>`;
    banner.querySelector("#clearSearchBtn").addEventListener("click", () => callbacks.onClearSearch?.());
    wrapper.appendChild(banner);
  }

  if (queryIsTestSearch && matchingTestIds.size <= 3) {
    const chipsBar = document.createElement("div");
    chipsBar.className = "matrix-banner matrix-banner-chips";
    const lbl = document.createElement("span");
    lbl.textContent = "Inspect test progression over time:";
    chipsBar.appendChild(lbl);
    for (const tid of matchingTestIds) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-sm";
      btn.textContent = `${tid} →`;
      btn.addEventListener("click", () => callbacks.onOpenTestHistory?.(tid));
      chipsBar.appendChild(btn);
    }
    wrapper.appendChild(chipsBar);
  }

  if (!rows.length || !devices.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.innerHTML = callbacks.serverQuery || !callbacks.includeMerged
      ? `No matching test targets in this view.`
      : `No test reports yet. Click <strong>Upload Results</strong> to sign in, generate an API token, and upload logs with <code>curl</code>.`;
    wrapper.appendChild(empty);
    container.innerHTML = "";
    container.appendChild(wrapper);
    return;
  }

  const visibleRows = q && !queryIsTestSearch
    ? rows.filter((r) => matchesSearchRow(r, q))
    : rows;

  const table = document.createElement("table");
  table.className = "matrix-table";

  // Two-tier sticky header: SoC families -> device models
  const thead = document.createElement("thead");
  const trFam = document.createElement("tr");
  trFam.className = "family-row";

  const cornerTop = document.createElement("th");
  cornerTop.className = "corner-cell";
  cornerTop.rowSpan = 2;
  cornerTop.innerHTML = `<div style="font-size:12px;font-weight:700;color:var(--text)">OpenWrt Git History &amp; Cherry-Picks</div>` +
    `<div style="font-size:10.5px;font-weight:400;color:var(--text-muted);text-transform:none;letter-spacing:0;margin-top:2px">${orderedTests.length} tests · click any device box or dot to inspect logs</div>`;
  trFam.appendChild(cornerTop);

  for (const grp of familyGroups) {
    const th = document.createElement("th");
    const famCls = /^RTL[0-9A-Za-z]+$/.test(grp.family) ? grp.family : "unknown";
    th.colSpan = grp.devices.length;
    th.className = `family-hdr-${famCls}`;
    th.textContent = grp.family;
    trFam.appendChild(th);
  }
  thead.appendChild(trFam);

  const trDev = document.createElement("tr");
  trDev.className = "device-row";
  for (const dev of devices) {
    const th = document.createElement("th");
    th.innerHTML = `<div class="dev-name" title="${escHtml(dev.display_name)}">${escHtml(dev.display_name)}</div>` +
      `<div class="dev-chip">${escHtml(dev.soc_model || dev.soc_family)}</div>`;
    trDev.appendChild(th);
  }
  thead.appendChild(trDev);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");

  for (let ri = 0; ri < visibleRows.length; ri++) {
    const row = visibleRows[ri];
    const tr = document.createElement("tr");
    tr.className = `row-${row.kind}`;

    const gitTd = renderGitCell(row, {
      canEdit: callbacks.canEdit,
      onEditCherryPick: callbacks.onEditCherryPick,
    });
    tr.appendChild(gitTd);

    for (const dev of devices) {
      const td = document.createElement("td");
      td.className = "device-cell";

      if (row.kind === "anchor") {
        td.textContent = "";
        tr.appendChild(td);
        continue;
      }

      const cell = Object.hasOwn(row.cells, dev.slug) ? row.cells[dev.slug] : null;
      if (!cell) {
        tr.appendChild(td);
        continue;
      }

      const card = document.createElement("div");
      card.className = "device-card";
      if (cell.negCount > 0) card.classList.add("has-fail-delta");
      else if (cell.posCount > 0) card.classList.add("has-pass-delta");
      card.dataset.ri = String(ri);
      card.dataset.dev = dev.slug;

      const dotGrid = document.createElement("div");
      dotGrid.className = "dot-grid";

      const dotParts = [];
      for (const testMeta of orderedTests) {
        const t = cell.tests[testMeta.id];
        const delta = cell.deltas[testMeta.id] || "none";

        let dotCls = "dot ";
        if (!t) {
          dotCls += "dot-untested";
        } else if (t.s === "ok") {
          dotCls += "dot-ok";
        } else if (t.s === "fail") {
          dotCls += delta === "halo-pass" ? "dot-fail-improved" : "dot-fail";
        } else if (t.s === "abort") {
          dotCls += "dot-abort";
        } else {
          dotCls += "dot-skip";
        }

        if (delta === "halo-pass") dotCls += " halo-pass";
        else if (delta === "halo-fail") dotCls += " halo-fail";

        const catMismatch = filters.category && filters.category !== "all" && testMeta.category !== filters.category;
        const changeMismatch = filters.changesOnly && delta === "none";
        const searchMismatch = queryIsTestSearch && !matchingTestIds.has(testMeta.id);

        if (catMismatch || changeMismatch || searchMismatch) {
          dotCls += " dimmed";
        } else if (queryIsTestSearch && matchingTestIds.has(testMeta.id)) {
          dotCls += " highlighted";
        }

        dotParts.push(`<span class="${dotCls}" data-tid="${escHtml(testMeta.id)}"></span>`);
      }
      dotGrid.innerHTML = dotParts.join("");
      card.appendChild(dotGrid);

      const footer = document.createElement("div");
      footer.className = "card-footer";
      const countsHtml =
        `<span class="card-counts">` +
        `<span class="c-ok">${cell.counts.ok}✓</span>` +
        `<span class="c-fail">${cell.counts.fail + cell.counts.abort}✗</span>` +
        `</span>`;

      const rightBits = [];
      if (cell.isPartial) {
        rightBits.push(`<span class="badge badge-partial">${cell.testedCount}t</span>`);
      }
      if (cell.posCount > 0) {
        rightBits.push(`<span class="c-delta-pos">+${cell.posCount}</span>`);
      }
      if (cell.negCount > 0) {
        rightBits.push(`<span class="c-delta-neg">-${cell.negCount}</span>`);
      }
      footer.innerHTML = `${countsHtml}<span style="display:inline-flex;gap:3px">${rightBits.join("")}</span>`;
      card.appendChild(footer);

      td.appendChild(card);
      tr.appendChild(td);
    }

    tbody.appendChild(tr);
  }

  // Event delegation across all cards & dots (4 listeners total instead of 300+ per card)
  let hoveredDot = null;
  function lookupContext(target, requireDot) {
    const dot = target.closest(".dot[data-tid]");
    if (requireDot && !dot) return null;
    const card = target.closest(".device-card[data-ri]");
    if (!card) return null;
    const row = visibleRows[Number(card.dataset.ri)];
    const dev = devBySlug.get(card.dataset.dev);
    if (!row || !dev) return null;
    const cell = Object.hasOwn(row.cells, dev.slug) ? row.cells[dev.slug] : null;
    if (!cell) return null;
    if (!dot) return { row, dev, cell, testMeta: null, tid: null };
    const tid = dot.dataset.tid;
    const testMeta = testById.get(tid);
    if (!testMeta) return null;
    return {
      dot,
      row,
      dev,
      cell,
      testMeta,
      tid,
      result: cell.tests[tid],
      delta: cell.deltas[tid] || "none",
      baseline: cell.baselines[tid] || null,
    };
  }

  tbody.addEventListener("mouseover", (ev) => {
    const ctx = lookupContext(ev.target, true);
    if (!ctx) return;
    hoveredDot = ctx.dot;
    callbacks.onDotHover(ev, ctx);
  });

  tbody.addEventListener("mousemove", (ev) => {
    if (hoveredDot) callbacks.onDotMove(ev);
  });

  tbody.addEventListener("mouseout", (ev) => {
    if (!hoveredDot) return;
    const related = ev.relatedTarget;
    if (!related || (related !== hoveredDot && !hoveredDot.contains(related))) {
      hoveredDot = null;
      callbacks.onDotLeave();
    }
  });

  tbody.addEventListener("click", (ev) => {
    const ctx = lookupContext(ev.target, false);
    if (!ctx) return;
    callbacks.onSelectCell(ctx.row, ctx.dev, ctx.cell, ctx.tid);
  });

  table.appendChild(tbody);
  wrapper.appendChild(table);

  // Pagination & window summary bar
  if (pagination) {
    const footerBar = document.createElement("div");
    footerBar.className = "matrix-footer";
    const loadedTargets = rows.filter((r) => r.target != null).length;
    const totalTargets = pagination.total_targets ?? loadedTargets;
    const infoSpan = document.createElement("span");
    infoSpan.textContent = `Showing ${loadedTargets} of ${totalTargets} target(s)`;
    footerBar.appendChild(infoSpan);

    if (pagination.has_more) {
      const moreBtn = document.createElement("button");
      moreBtn.type = "button";
      moreBtn.className = "btn";
      moreBtn.disabled = Boolean(callbacks.loadingMore);
      moreBtn.textContent = callbacks.loadingMore ? "Loading older…" : `Load older (next ${pagination.limit})`;
      moreBtn.addEventListener("click", () => callbacks.onLoadMore?.());
      footerBar.appendChild(moreBtn);
    }
    wrapper.appendChild(footerBar);
  }

  container.innerHTML = "";
  container.appendChild(wrapper);
}
