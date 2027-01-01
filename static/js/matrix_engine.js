/**
 * Pure browser-side matrix engine:
 * - Orders tests grouped by category for fixed-position dot grids
 * - Merges multiple/partial (-t) reports per (target_key, device_slug)
 * - Orders rows along main commits + cherry-pick branches off each base commit
 * - Computes per-test baseline lookup along main ancestors (so partial runs never shadow untouched tests)
 * - Classifies full flips and sub-case improvements/regressions into halo-pass / halo-fail
 */

export function buildOrderedTests(catalog) {
  const catOrder = new Map();
  (catalog.categories || []).forEach((c, idx) => catOrder.set(c.id, idx));
  return [...(catalog.tests || [])].sort((a, b) => {
    const ca = catOrder.has(a.category) ? catOrder.get(a.category) : 99;
    const cb = catOrder.has(b.category) ? catOrder.get(b.category) : 99;
    if (ca !== cb) return ca - cb;
    return (a.run_order || 0) - (b.run_order || 0);
  });
}

export function computeDelta(curr, base) {
  if (!curr || !base) return "none";
  if (curr.s === "skip" || base.s === "skip") return "none";

  // Staying ok with more passing cases is neither a fix nor a regression
  if (base.s === "ok" && curr.s === "ok") {
    return "none";
  }

  // Full status transitions
  if ((base.s === "fail" || base.s === "abort") && curr.s === "ok") {
    return "halo-pass";
  }
  if (base.s === "abort") {
    return "none";
  }
  if (curr.s === "abort") {
    return base.s === "ok" ? "halo-fail" : "none";
  }

  // New kernel warnings or leftover state
  const currKw = curr.kw || 0;
  const baseKw = base.kw || 0;
  if (currKw > baseKw && curr.s !== "ok") {
    return "halo-fail";
  }

  // Exact per-case diff when available for this baseline report
  const baseRid = base.report_id || base.source_report_id || "";
  const cd = curr.cd;
  if (cd && (!cd.b || !baseRid || cd.b === baseRid) && cd.c > 0) {
    if (cd.r > 0) return "halo-fail";
    if (cd.i > 0) return "halo-pass";
    if (curr.p > base.p && curr.f <= base.f && cd.nf === 0) return "halo-pass";
    return "none";
  }

  // Fallback for legacy summary-only reports without per-case data
  if (base.s === "ok" && curr.s === "fail") {
    if ((base.p === 0 && base.f === 0) || curr.p < base.p) {
      return "halo-fail";
    }
    return "none";
  }

  if (curr.p > base.p && curr.f <= base.f) {
    return "halo-pass";
  }
  if (curr.p < base.p && curr.f > base.f) {
    return "halo-fail";
  }

  return "none";
}

export function mergeMatrixPage(prevData, nextData) {
  if (!prevData) return nextData;

  const commitMap = new Map();
  for (const mc of prevData.main_commits || []) commitMap.set(mc.sha, mc);
  for (const mc of nextData.main_commits || []) commitMap.set(mc.sha, mc);
  const mainCommits = [...commitMap.values()].sort((a, b) => {
    const ap = a.main_position != null;
    const bp = b.main_position != null;
    if (ap !== bp) return bp ? 1 : -1;
    if ((a.main_position ?? -1) !== (b.main_position ?? -1)) {
      return (b.main_position ?? -1) - (a.main_position ?? -1);
    }
    return (b.committed_at || "").localeCompare(a.committed_at || "");
  });
  for (let i = 0; i < mainCommits.length; i++) {
    if (i + 1 < mainCommits.length) {
      const pc = mainCommits[i].main_position;
      const pp = mainCommits[i + 1].main_position;
      mainCommits[i].commits_since_older = pc != null && pp != null && pc > pp ? pc - pp : null;
    } else if (nextData.main_commits?.length) {
      const lastNext = nextData.main_commits[nextData.main_commits.length - 1];
      if (lastNext.sha === mainCommits[i].sha) {
        mainCommits[i].commits_since_older = lastNext.commits_since_older ?? null;
      }
    }
  }

  const targetMap = new Map();
  for (const t of prevData.targets || []) targetMap.set(t.target_key, t);
  for (const t of nextData.targets || []) targetMap.set(t.target_key, t);

  const reportMap = new Map();
  for (const r of prevData.reports || []) reportMap.set(r.id, r);
  for (const r of nextData.reports || []) reportMap.set(r.id, r);

  return {
    catalog: nextData.catalog || prevData.catalog,
    devices: nextData.devices || prevData.devices,
    main_commits: mainCommits,
    targets: [...targetMap.values()],
    cherry_picks: { ...(prevData.cherry_picks || {}), ...(nextData.cherry_picks || {}) },
    reports: [...reportMap.values()],
    window_baselines: nextData.window_baselines || {},
    pagination: nextData.pagination || prevData.pagination,
  };
}

export function buildMatrixModel(data) {
  const orderedTests = buildOrderedTests(data.catalog || { categories: [], tests: [] });
  const testIds = orderedTests.map((t) => t.id);

  // Group devices by SoC family
  const familyGroups = [];
  const famMap = new Map();
  for (const dev of data.devices || []) {
    if (!famMap.has(dev.soc_family)) {
      const grp = { family: dev.soc_family, devices: [] };
      famMap.set(dev.soc_family, grp);
      familyGroups.push(grp);
    }
    famMap.get(dev.soc_family).devices.push(dev);
  }

  // Index targets by key and by base_sha
  const targetByKey = new Map();
  const stacksByBase = new Map();
  const mainTargetBySha = new Map();
  for (const t of data.targets || []) {
    targetByKey.set(t.target_key, t);
    if (t.is_main_only) {
      mainTargetBySha.set(t.base_sha, t);
    } else {
      if (!stacksByBase.has(t.base_sha)) stacksByBase.set(t.base_sha, []);
      stacksByBase.get(t.base_sha).push(t);
    }
  }
  for (const list of stacksByBase.values()) {
    list.sort((a, b) => (b.latest_activity_at || "").localeCompare(a.latest_activity_at || ""));
  }

  // Group reports per (target_key, device_slug) and merge partial/multiple runs by taking latest per test_id
  const reportsByCell = new Map();
  for (const r of data.reports || []) {
    const k = `${r.target_key}::${r.device_slug}`;
    if (!reportsByCell.has(k)) reportsByCell.set(k, []);
    reportsByCell.get(k).push(r);
  }

  const mergedCells = new Map();
  for (const [cellKey, reps] of reportsByCell.entries()) {
    // Reports are already chronologically ascending from API, re-sort defensively
    reps.sort((a, b) =>
      (a.finished_at || a.submitted_at || "").localeCompare(b.finished_at || b.submitted_at || "") ||
      (a.submitted_at || "").localeCompare(b.submitted_at || "")
    );
    const mergedTests = Object.create(null);
    for (const r of reps) {
      for (const [tid, tdata] of Object.entries(r.tests || {})) {
        mergedTests[tid] = {
          ...tdata,
          source_report_id: r.id,
          submitter_login: r.submitter_login,
          finished_at: r.finished_at || r.submitted_at,
        };
      }
    }
    const testedIds = Object.keys(mergedTests);
    let okCount = 0;
    let failCount = 0;
    let skipCount = 0;
    let abortCount = 0;
    for (const tid of testedIds) {
      const st = mergedTests[tid].s;
      if (st === "ok") okCount++;
      else if (st === "fail") failCount++;
      else if (st === "skip") skipCount++;
      else if (st === "abort") abortCount++;
    }
    mergedCells.set(cellKey, {
      reports: reps,
      tests: mergedTests,
      testedCount: testedIds.length,
      isPartial: testedIds.length < 20,
      counts: { ok: okCount, fail: failCount, skip: skipCount, abort: abortCount },
    });
  }

  // Build ordered main commits (newest at index 0, oldest at end)
  const mainCommits = data.main_commits || [];
  const mainIndexBySha = new Map();
  mainCommits.forEach((mc, idx) => mainIndexBySha.set(mc.sha, idx));

  // Helper: find per-test baseline for (deviceSlug, testId, startMainIdx), falling back to window_baselines
  function findBaseline(deviceSlug, testId, startMainIdx) {
    for (let i = startMainIdx; i < mainCommits.length; i++) {
      const sha = mainCommits[i].sha;
      const mt = mainTargetBySha.get(sha);
      if (!mt) continue;
      const cell = mergedCells.get(`${mt.target_key}::${deviceSlug}`);
      if (!cell) continue;
      const t = cell.tests[testId];
      if (t) {
        return {
          test: t,
          baseSha: sha,
          baseShortSha: mainCommits[i].short_sha || sha.slice(0, 10),
          reportId: t.source_report_id,
        };
      }
    }
    const wb = data.window_baselines?.[deviceSlug]?.[testId];
    if (wb) {
      return {
        test: wb,
        baseSha: wb.base_sha,
        baseShortSha: wb.base_short_sha || (wb.base_sha || "").slice(0, 10),
        reportId: wb.report_id,
      };
    }
    return null;
  }

  // Build flat visual rows:
  // For each main commit M (newest -> oldest):
  //   - Each tested cherry-pick stack off M (renders blue curve down to M)
  //   - Then M itself: if plain M has reports, full matrix row; else compact branch-anchor row
  const rows = [];
  for (let mIdx = 0; mIdx < mainCommits.length; mIdx++) {
    const mc = mainCommits[mIdx];
    const stacks = stacksByBase.get(mc.sha) || [];
    const mainTarget = mainTargetBySha.get(mc.sha) || null;
    const hasMainReports =
      mainTarget != null &&
      (data.devices || []).some((d) => mergedCells.has(`${mainTarget.target_key}::${d.slug}`));

    stacks.forEach((st, sIdx) => {
      const cps = (st.cherry_pick_ids || [])
        .map((pid) => (Object.hasOwn(data.cherry_picks, pid) ? data.cherry_picks[pid] : null))
        .filter(Boolean);
      const cells = Object.create(null);
      for (const dev of data.devices || []) {
        const cell = mergedCells.get(`${st.target_key}::${dev.slug}`);
        if (!cell) continue;
        const deltas = Object.create(null);
        const baselines = Object.create(null);
        let posCount = 0;
        let negCount = 0;
        for (const tid of testIds) {
          const curr = cell.tests[tid];
          if (!curr) continue;
          const base = findBaseline(dev.slug, tid, mIdx);
          if (base) {
            baselines[tid] = base;
            const d = computeDelta(curr, base.test);
            if (d !== "none") {
              deltas[tid] = d;
              if (d === "halo-pass") posCount++;
              if (d === "halo-fail") negCount++;
            }
          }
        }
        cells[dev.slug] = { ...cell, deltas, baselines, posCount, negCount };
      }

      rows.push({
        kind: "cherrypick",
        id: st.target_key,
        target: st,
        baseCommit: mc,
        cherryPicks: cps,
        stackIndex: sIdx,
        stackCount: stacks.length,
        hasSpineAbove: mIdx > 0 || sIdx > 0,
        hasSpineBelow: true,
        cells,
      });
    });

    if (hasMainReports) {
      const cells = Object.create(null);
      for (const dev of data.devices || []) {
        const cell = mergedCells.get(`${mainTarget.target_key}::${dev.slug}`);
        if (!cell) continue;
        const deltas = Object.create(null);
        const baselines = Object.create(null);
        let posCount = 0;
        let negCount = 0;
        for (const tid of testIds) {
          const curr = cell.tests[tid];
          if (!curr) continue;
          const base = findBaseline(dev.slug, tid, mIdx + 1);
          if (base) {
            baselines[tid] = base;
            const d = computeDelta(curr, base.test);
            if (d !== "none") {
              deltas[tid] = d;
              if (d === "halo-pass") posCount++;
              if (d === "halo-fail") negCount++;
            }
          }
        }
        cells[dev.slug] = { ...cell, deltas, baselines, posCount, negCount };
      }

      rows.push({
        kind: "main",
        id: mainTarget.target_key,
        target: mainTarget,
        baseCommit: mc,
        cherryPicks: [],
        hasStacksAbove: stacks.length > 0,
        hasSpineAbove: mIdx > 0 || stacks.length > 0,
        hasSpineBelow: mIdx < mainCommits.length - 1,
        cells,
      });
    } else if (stacks.length > 0) {
      rows.push({
        kind: "anchor",
        id: `anchor:${mc.sha}`,
        target: null,
        baseCommit: mc,
        cherryPicks: [],
        hasStacksAbove: true,
        hasSpineAbove: mIdx > 0 || stacks.length > 0,
        hasSpineBelow: mIdx < mainCommits.length - 1,
        cells: Object.create(null),
      });
    }
  }

  return {
    catalog: data.catalog,
    orderedTests,
    devices: data.devices || [],
    familyGroups,
    rows,
    cherryPicksMap: data.cherry_picks || {},
    pagination: data.pagination || null,
  };
}
