import { escHtml } from "./utils.js";

function shortDate(iso) {
  if (!iso) return "";
  return iso.slice(0, 10);
}

/**
 * Renders the sticky left git-tree cell for a matrix row (main, anchor, or cherrypick).
 */
export function renderGitCell(row, { canEdit, onEditCherryPick }) {
  const td = document.createElement("td");
  td.className = "git-cell";

  const inner = document.createElement("div");
  inner.className = "git-cell-inner";

  // SVG lane column (56px wide): main spine at x=18, cherry-pick lane at x=42
  const graphCol = document.createElement("div");
  graphCol.className = "git-graph-col";

  const svgParts = [];
  // Main vertical spine
  if (row.kind === "cherrypick") {
    if (row.hasSpineAbove) {
      svgParts.push(`<line x1="18" y1="0" x2="18" y2="100%" stroke="#1e293b" stroke-width="2" />`);
    } else {
      svgParts.push(`<line x1="18" y1="50%" x2="18" y2="100%" stroke="#1e293b" stroke-width="2" stroke-dasharray="3 3" />`);
    }
    // Blue curve from blue node (42, 50%) down-left towards main spine (18, 100%)
    svgParts.push(
      `<path d="M 42 50% C 42 82%, 18 76%, 18 100%" fill="none" stroke="#2563eb" stroke-width="2" vector-effect="non-scaling-stroke" />`
    );
    // If multiple cherry-picks stacked in one row, draw a small vertical blue connector
    if (row.cherryPicks.length > 1) {
      svgParts.push(`<line x1="42" y1="26%" x2="42" y2="62%" stroke="#2563eb" stroke-width="2" />`);
      svgParts.push(`<circle cx="42" cy="28%" r="4" fill="#2563eb" stroke="#ffffff" stroke-width="1.5" />`);
      svgParts.push(`<circle cx="42" cy="56%" r="4" fill="#2563eb" stroke="#ffffff" stroke-width="1.5" />`);
    } else {
      svgParts.push(`<circle cx="42" cy="50%" r="4.5" fill="#2563eb" stroke="#ffffff" stroke-width="1.5" />`);
    }
  } else {
    // main or anchor node
    if (row.hasSpineAbove) {
      svgParts.push(`<line x1="18" y1="0" x2="18" y2="50%" stroke="#1e293b" stroke-width="2" />`);
    }
    if (row.hasSpineBelow) {
      svgParts.push(`<line x1="18" y1="50%" x2="18" y2="100%" stroke="#1e293b" stroke-width="2" />`);
    }
    if (row.hasStacksAbove) {
      svgParts.push(`<line x1="18" y1="0" x2="18" y2="50%" stroke="#2563eb" stroke-width="2" stroke-opacity="0.7" />`);
    }
    const r = row.kind === "anchor" ? 4.5 : 5.5;
    const fill = row.kind === "anchor" ? "#475569" : "#0f172a";
    svgParts.push(`<circle cx="18" cy="50%" r="${r}" fill="${fill}" stroke="#ffffff" stroke-width="1.5" />`);
  }

  // Use normalized viewBox so percentage-like coordinates render smoothly across variable row heights
  const vbSvg = svgParts
    .join("")
    .replaceAll("100%", "100")
    .replaceAll("82%", "82")
    .replaceAll("76%", "76")
    .replaceAll("62%", "62")
    .replaceAll("56%", "56")
    .replaceAll("50%", "50")
    .replaceAll("28%", "28")
    .replaceAll("26%", "26");

  graphCol.innerHTML = `<svg class="git-graph-svg" viewBox="0 0 56 100" preserveAspectRatio="none">${vbSvg}</svg>`;
  // Overlay crisp non-distorted circle dots using fixed SVG or CSS dots so circles stay circular regardless of row height
  graphCol.innerHTML = buildCrispGraphHtml(row);

  const meta = document.createElement("div");
  meta.className = "git-meta";

  if (row.kind === "cherrypick") {
    for (const cp of row.cherryPicks) {
      const line = document.createElement("div");
      line.className = "cp-line";

      const subj = document.createElement("span");
      subj.className = "cp-subject";
      subj.title = cp.subject;
      subj.textContent = cp.subject;
      line.appendChild(subj);

      if (cp.pr_number) {
        const prNum = Number.isInteger(Number(cp.pr_number)) && Number(cp.pr_number) > 0 ? Number(cp.pr_number) : null;
        if (prNum) {
          const pr = document.createElement("a");
          pr.className = "badge badge-pr";
          pr.href = `https://github.com/openwrt/openwrt/pull/${encodeURIComponent(String(prNum))}`;
          pr.target = "_blank";
          pr.rel = "noopener";
          pr.textContent = `#${prNum}`;
          line.appendChild(pr);
        }
      }
      if (cp.merged_in_sha) {
        const merged = document.createElement("span");
        merged.className = "badge badge-merged";
        merged.title = `Merged on main as ${cp.merged_in_short_sha || cp.merged_in_sha.slice(0, 10)}`;
        merged.textContent = "merged";
        line.appendChild(merged);
      }
      if (canEdit) {
        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "btn btn-ghost btn-sm";
        editBtn.textContent = "✎";
        editBtn.title = "Attach/edit OpenWrt PR# or note";
        editBtn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          onEditCherryPick(cp, row);
        });
        line.appendChild(editBtn);
      }
      meta.appendChild(line);
    }

    const sub = document.createElement("div");
    sub.className = "commit-submeta";
    const baseShort = row.baseCommit.short_sha || row.baseCommit.sha.slice(0, 10);
    const hasPatches = row.cherryPicks.length > 0 && row.cherryPicks.every((c) => c.has_patch_file);
    sub.innerHTML = `<span>on <code>${escHtml(baseShort)}</code></span>` +
      (hasPatches
        ? `<a href="/api/targets/${encodeURIComponent(row.target.target_key)}/patches.mbox" target="_blank" rel="noopener" style="color:var(--blue);text-decoration:none">patches.mbox</a>`
        : "");
    meta.appendChild(sub);
  } else {
    const mc = row.baseCommit;
    const line = document.createElement("div");
    line.className = "commit-line";
    line.innerHTML = `<a class="commit-sha" href="https://github.com/openwrt/openwrt/commit/${escHtml(encodeURIComponent(mc.sha))}" target="_blank" rel="noopener" style="text-decoration:none">${escHtml(mc.short_sha || mc.sha.slice(0, 10))}</a>` +
      `<span class="commit-subject" title="${escHtml(mc.subject)}">${escHtml(mc.subject)}</span>`;
    meta.appendChild(line);

    const sub = document.createElement("div");
    sub.className = "commit-submeta";
    const bits = [];
    if (mc.committed_at) bits.push(`<span>${escHtml(shortDate(mc.committed_at))}</span>`);
    if (mc.author_name) bits.push(`<span>${escHtml(mc.author_name)}</span>`);
    const aheadCount = Number(mc.commits_since_older) || 0;
    if (aheadCount > 1) {
      bits.push(`<span class="badge badge-dist" title="${aheadCount} commits ahead of next tested main commit">⋮ +${aheadCount} commits</span>`);
    }
    if (row.kind === "anchor") {
      bits.push(`<span>base only</span>`);
    }
    sub.innerHTML = bits.join("");
    meta.appendChild(sub);
  }

  inner.appendChild(graphCol);
  inner.appendChild(meta);
  td.appendChild(inner);
  return td;
}

function buildCrispGraphHtml(row) {
  const lines = [];
  const dots = [];

  if (row.kind === "cherrypick") {
    if (row.hasSpineAbove) {
      lines.push(`<line x1="18" y1="0" x2="18" y2="100" stroke="#1e293b" stroke-width="2" vector-effect="non-scaling-stroke" />`);
    } else {
      lines.push(`<line x1="18" y1="45" x2="18" y2="100" stroke="#94a3b8" stroke-width="1.5" stroke-dasharray="3 3" vector-effect="non-scaling-stroke" />`);
    }
    lines.push(
      `<path d="M 40 50 C 40 84, 18 76, 18 100" fill="none" stroke="#2563eb" stroke-width="2" vector-effect="non-scaling-stroke" />`
    );
    if (row.cherryPicks.length > 1) {
      lines.push(`<line x1="40" y1="28" x2="40" y2="56" stroke="#2563eb" stroke-width="2" vector-effect="non-scaling-stroke" />`);
      dots.push(`<span style="position:absolute;left:35px;top:28%;transform:translateY(-50%);width:10px;height:10px;border-radius:50%;background:#2563eb;border:2px solid #fff;"></span>`);
      dots.push(`<span style="position:absolute;left:35px;top:58%;transform:translateY(-50%);width:10px;height:10px;border-radius:50%;background:#2563eb;border:2px solid #fff;"></span>`);
    } else {
      dots.push(`<span style="position:absolute;left:35px;top:50%;transform:translateY(-50%);width:10px;height:10px;border-radius:50%;background:#2563eb;border:2px solid #fff;"></span>`);
    }
  } else {
    if (row.hasSpineAbove) {
      lines.push(`<line x1="18" y1="0" x2="18" y2="50" stroke="#1e293b" stroke-width="2" vector-effect="non-scaling-stroke" />`);
    }
    if (row.hasSpineBelow) {
      lines.push(`<line x1="18" y1="50" x2="18" y2="100" stroke="#1e293b" stroke-width="2" vector-effect="non-scaling-stroke" />`);
    }
    const bg = row.kind === "anchor" ? "#475569" : "#0f172a";
    const sz = row.kind === "anchor" ? 9 : 11;
    const left = 18 - sz / 2;
    dots.push(`<span style="position:absolute;left:${left}px;top:50%;transform:translateY(-50%);width:${sz}px;height:${sz}px;border-radius:50%;background:${bg};border:2px solid #fff;"></span>`);
  }

  return `<svg class="git-graph-svg" viewBox="0 0 56 100" preserveAspectRatio="none">${lines.join("")}</svg>${dots.join("")}`;
}
