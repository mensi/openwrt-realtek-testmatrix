import { renderGitCell } from "./git_tree.js";

function escHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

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
  const { familyGroups, devices, orderedTests, rows } = model;
  if (!rows.length || !devices.length) {
    container.innerHTML = `<div class="empty-state">No test reports yet. Sign in to generate an agent token and submit results via <code>scripts/collect-report.py</code>.</div>`;
    return;
  }

  const q = (filters.search || "").trim().toLowerCase();
  const matchingTestIds = new Set(
    q ? orderedTests.filter((t) => t.id.toLowerCase().includes(q) || (t.summary || "").toLowerCase().includes(q)).map((t) => t.id) : []
  );
  const queryIsTestSearch = q.length > 0 && matchingTestIds.size > 0;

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
    th.colSpan = grp.devices.length;
    th.className = `family-hdr-${grp.family}`;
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

  for (const row of visibleRows) {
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

      const cell = row.cells[dev.slug];
      if (!cell) {
        tr.appendChild(td);
        continue;
      }

      const card = document.createElement("div");
      card.className = "device-card";
      if (cell.negCount > 0) card.classList.add("has-fail-delta");
      else if (cell.posCount > 0) card.classList.add("has-pass-delta");

      card.addEventListener("click", () => {
        callbacks.onSelectCell(row, dev, cell, null);
      });

      const dotGrid = document.createElement("div");
      dotGrid.className = "dot-grid";

      for (const testMeta of orderedTests) {
        const t = cell.tests[testMeta.id];
        const delta = cell.deltas[testMeta.id] || "none";
        const base = cell.baselines[testMeta.id] || null;

        const dot = document.createElement("span");
        dot.className = "dot";

        if (!t) {
          dot.classList.add("dot-untested");
        } else if (t.s === "ok") {
          dot.classList.add("dot-ok");
        } else if (t.s === "fail") {
          dot.classList.add(delta === "halo-pass" ? "dot-fail-improved" : "dot-fail");
        } else if (t.s === "abort") {
          dot.classList.add("dot-abort");
        } else {
          dot.classList.add("dot-skip");
        }

        if (delta === "halo-pass") dot.classList.add("halo-pass");
        if (delta === "halo-fail") dot.classList.add("halo-fail");

        // Apply active filters
        const catMismatch = filters.category && filters.category !== "all" && testMeta.category !== filters.category;
        const changeMismatch = filters.changesOnly && delta === "none";
        const searchMismatch = queryIsTestSearch && !matchingTestIds.has(testMeta.id);

        if (catMismatch || changeMismatch || searchMismatch) {
          dot.classList.add("dimmed");
        } else if (queryIsTestSearch && matchingTestIds.has(testMeta.id)) {
          dot.classList.add("highlighted");
        }

        dot.addEventListener("mouseenter", (ev) => {
          callbacks.onDotHover(ev, { row, dev, testMeta, result: t, delta, baseline: base });
        });
        dot.addEventListener("mousemove", (ev) => {
          callbacks.onDotMove(ev);
        });
        dot.addEventListener("mouseleave", () => {
          callbacks.onDotLeave();
        });
        dot.addEventListener("click", (ev) => {
          ev.stopPropagation();
          callbacks.onSelectCell(row, dev, cell, testMeta.id);
        });

        dotGrid.appendChild(dot);
      }

      card.appendChild(dotGrid);

      // Compact footer strip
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

  table.appendChild(tbody);
  container.innerHTML = "";
  container.appendChild(table);
}
