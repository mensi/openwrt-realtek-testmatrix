import { createToken, fetchMe, fetchTokens } from "./api.js";
import { escHtml } from "./utils.js";

function shQuote(val) {
  const s = String(val ?? "");
  return "'" + s.replace(/'/g, "'\\''") + "'";
}

export class UploadModal {
  constructor({ modalEl, bodyEl, closeBtn, backdropEl, onOpenAuth, onAuthChanged }) {
    this.modalEl = modalEl;
    this.bodyEl = bodyEl;
    this.onOpenAuth = onOpenAuth;
    this.onAuthChanged = onAuthChanged;
    this.lastCreatedToken = null;
    this.opts = {
      sshTarget: "root@192.168.1.1",
      remoteDir: "/tmp/realtek-tests",
      pr: "",
      note: "",
      baseCommit: "",
      localFile: "realtek-tests.tar.gz",
    };

    closeBtn.addEventListener("click", () => this.close());
    backdropEl.addEventListener("click", () => this.close());
  }

  async open() {
    this.lastCreatedToken = null;
    this.modalEl.classList.remove("hidden");
    await this.render();
  }

  close() {
    this.modalEl.classList.add("hidden");
  }

  _buildUploadUrl() {
    const base = `${window.location.origin}/api/reports/upload`;
    const params = new URLSearchParams();
    const prRaw = this.opts.pr.trim();
    if (prRaw) {
      for (const tok of prRaw.split(/[,\s]+/).filter(Boolean)) {
        const clean = tok.replace(/^#/, "");
        if (/^\d+$/.test(clean)) params.append("pr", clean);
      }
    }
    if (this.opts.note.trim()) params.set("note", this.opts.note.trim());
    if (this.opts.baseCommit.trim()) params.set("base_commit", this.opts.baseCommit.trim());
    const qs = params.toString();
    return qs ? `${base}?${qs}` : base;
  }

  _buildCommands() {
    const url = this._buildUploadUrl();
    const tokenVal = this.lastCreatedToken?.token || "<YOUR_TOKEN>";
    const ssh = this.opts.sshTarget.trim() || "root@192.168.1.1";
    const remoteDir = this.opts.remoteDir.trim() || "/tmp/realtek-tests";
    const localFile = this.opts.localFile.trim() || "realtek-tests.tar.gz";

    const sshCmd =
      `ssh -- ${shQuote(ssh)} ${shQuote(`tar czf - -C ${shQuote(remoteDir)} .`)} | \\\n` +
      `  curl -fsS -X POST ${shQuote(url)} \\\n` +
      `    -H "Authorization: Bearer ${tokenVal}" \\\n` +
      `    -H "Content-Type: application/gzip" \\\n` +
      `    --data-binary @-`;

    const fileCmd =
      `curl -fsS -X POST ${shQuote(url)} \\\n` +
      `  -H "Authorization: Bearer ${tokenVal}" \\\n` +
      `  -H "Content-Type: application/gzip" \\\n` +
      `  --data-binary @${shQuote(localFile)}`;

    return { sshCmd, fileCmd, url };
  }

  _makeCodeSection(title, text) {
    const wrap = document.createElement("div");
    wrap.className = "upload-code-block";

    const hdr = document.createElement("div");
    hdr.className = "code-block-header";
    const lbl = document.createElement("span");
    lbl.textContent = title;
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn btn-sm copy-btn";
    copyBtn.textContent = "Copy";
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(text);
        copyBtn.textContent = "Copied!";
        setTimeout(() => { copyBtn.textContent = "Copy"; }, 1500);
      } catch {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
        copyBtn.textContent = "Copied!";
        setTimeout(() => { copyBtn.textContent = "Copy"; }, 1500);
      }
    });
    hdr.append(lbl, copyBtn);

    const pre = document.createElement("div");
    pre.className = "code-snippet";
    pre.textContent = text;
    wrap.append(hdr, pre);
    return wrap;
  }

  async render() {
    const body = this.bodyEl;
    body.innerHTML = `<div style="font-size:12px;color:var(--text-muted)">Checking account status…</div>`;
    let me;
    try {
      me = await fetchMe();
    } catch (err) {
      body.innerHTML = `<div class="upload-banner upload-banner-warn">Failed to check account status: ${escHtml(err.message)}</div>`;
      return;
    }

    const { user, github_oauth_configured, bootstrap_enabled } = me;
    body.innerHTML = "";

    // State 1: Not signed in
    if (!user) {
      const intro = document.createElement("p");
      intro.style.margin = "0";
      intro.textContent =
        "Upload raw run-all.sh log directories directly with curl — the server parses info, results, and per-test logs automatically.";
      body.appendChild(intro);

      const steps = document.createElement("ol");
      steps.className = "upload-steps";
      steps.innerHTML =
        `<li><strong>Sign in</strong> with your GitHub account${bootstrap_enabled ? " (or local admin bootstrap token)" : ""}.</li>` +
        `<li><strong>Wait for contributor approval</strong> from a test matrix administrator.</li>` +
        `<li><strong>Create an API token</strong> and run the generated <code>curl</code> command to upload your <code>.tar.gz</code> logs.</li>`;
      body.appendChild(steps);

      const actions = document.createElement("div");
      actions.style.cssText = "display:flex;gap:8px;flex-wrap:wrap;align-items:center;";
      if (github_oauth_configured) {
        const ghBtn = document.createElement("a");
        ghBtn.className = "btn btn-primary";
        ghBtn.href = "/auth/github/login";
        ghBtn.textContent = "Sign in with GitHub";
        actions.appendChild(ghBtn);
      }
      const acctBtn = document.createElement("button");
      acctBtn.type = "button";
      acctBtn.className = github_oauth_configured ? "btn" : "btn btn-primary";
      acctBtn.textContent = github_oauth_configured ? "Open Sign-in / Account" : "Sign in";
      acctBtn.addEventListener("click", () => {
        this.close();
        this.onOpenAuth?.();
      });
      actions.appendChild(acctBtn);
      body.appendChild(actions);

      if (!github_oauth_configured && !bootstrap_enabled) {
        const note = document.createElement("div");
        note.className = "upload-note";
        note.textContent = "No interactive login provider is configured on this server yet.";
        body.appendChild(note);
      }
      return;
    }

    // State 2: Signed in, pending approval
    if (!user.is_approved && !user.is_admin) {
      const hdr = document.createElement("div");
      hdr.innerHTML = `<strong>@${escHtml(user.github_login)}</strong> <span class="badge badge-partial">pending approval</span>`;
      body.appendChild(hdr);

      const msg = document.createElement("div");
      msg.className = "upload-banner upload-banner-warn";
      msg.textContent =
        "Your account is signed in, but is waiting for an administrator to approve contributor access. Once approved, return here to create an API token and copy your curl upload command.";
      body.appendChild(msg);

      const actions = document.createElement("div");
      actions.style.cssText = "display:flex;gap:8px;flex-wrap:wrap;";
      const refreshBtn = document.createElement("button");
      refreshBtn.type = "button";
      refreshBtn.className = "btn btn-primary";
      refreshBtn.textContent = "Refresh status";
      refreshBtn.addEventListener("click", async () => {
        await this.onAuthChanged?.();
        await this.render();
      });
      const acctBtn = document.createElement("button");
      acctBtn.type = "button";
      acctBtn.className = "btn";
      acctBtn.textContent = "Account";
      acctBtn.addEventListener("click", () => {
        this.close();
        this.onOpenAuth?.();
      });
      actions.append(refreshBtn, acctBtn);
      body.appendChild(actions);
      return;
    }

    // State 3: Approved contributor / admin
    let activeTokens = [];
    try {
      const tokData = await fetchTokens();
      activeTokens = (tokData.tokens || []).filter((t) => !t.revoked_at);
    } catch {
      // ignore if token list fails
    }

    // Token section
    const tokCard = document.createElement("div");
    tokCard.className = "upload-token-box";
    if (this.lastCreatedToken) {
      tokCard.innerHTML =
        `<div style="font-weight:600;color:#15803d;margin-bottom:4px">New token created (shown once — already inserted below):</div>` +
        `<div class="code-snippet">${escHtml(this.lastCreatedToken.token)}</div>`;
    } else if (activeTokens.length > 0) {
      const list = activeTokens
        .slice(0, 3)
        .map((t) => `<span><strong>${escHtml(t.name)}</strong> <code>${escHtml(t.token_prefix)}…</code></span>`)
        .join(" · ");
      const extra = activeTokens.length > 3 ? ` (+${activeTokens.length - 3} more)` : "";
      tokCard.innerHTML =
        `<div style="font-size:12px">Active API tokens: ${list}${extra}. Replace <code>&lt;YOUR_TOKEN&gt;</code> below with your saved token, or create a new one:</div>`;
    } else {
      tokCard.innerHTML =
        `<div style="font-size:12px">Create an API token to fill directly into the <code>curl</code> commands below:</div>`;
    }

    const tokForm = document.createElement("form");
    tokForm.className = "field-row";
    tokForm.style.marginTop = "8px";
    tokForm.innerHTML =
      `<input type="text" name="name" placeholder="Token label, e.g. my-laptop" required />` +
      `<button class="btn btn-primary" type="submit">Create token</button>`;
    const manageBtn = document.createElement("button");
    manageBtn.type = "button";
    manageBtn.className = "btn";
    manageBtn.textContent = "Manage tokens";
    manageBtn.addEventListener("click", () => {
      this.close();
      this.onOpenAuth?.();
    });
    tokForm.appendChild(manageBtn);
    tokForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const name = new FormData(tokForm).get("name").toString().trim();
      if (!name) return;
      try {
        this.lastCreatedToken = await createToken(name);
        await this.render();
      } catch (err) {
        alert(`Token creation failed: ${err.message}`);
      }
    });
    tokCard.appendChild(tokForm);
    body.appendChild(tokCard);

    // Optional parameters grid
    const optsWrap = document.createElement("div");
    optsWrap.innerHTML = `<div style="font-weight:600;margin-bottom:6px">Upload Options (optional)</div>`;
    const grid = document.createElement("div");
    grid.className = "upload-opts-grid";

    const fields = [
      { key: "sshTarget", label: "Switch SSH target", placeholder: "root@192.168.1.1" },
      { key: "remoteDir", label: "Log directory on switch", placeholder: "/tmp/realtek-tests" },
      { key: "pr", label: "OpenWrt PR #(s)", placeholder: "e.g. 28068 or 28068, 28070" },
      { key: "note", label: "Patch / branch note", placeholder: "e.g. local-fix-vlan" },
      { key: "baseCommit", label: "Base commit override", placeholder: "auto from DISTRIB_REVISION" },
      { key: "localFile", label: "Local archive path", placeholder: "realtek-tests.tar.gz" },
    ];

    const cmdContainer = document.createElement("div");
    cmdContainer.style.cssText = "display:flex;flex-direction:column;gap:10px;";

    const refreshCommands = () => {
      const { sshCmd, fileCmd } = this._buildCommands();
      cmdContainer.innerHTML = "";
      cmdContainer.append(
        this._makeCodeSection("1. Stream directly from the switch over SSH", sshCmd),
        this._makeCodeSection("2. Upload an existing .tar.gz archive", fileCmd),
      );
    };

    for (const f of fields) {
      const label = document.createElement("label");
      label.className = "upload-field";
      const span = document.createElement("span");
      span.textContent = f.label;
      const input = document.createElement("input");
      input.type = "text";
      input.value = this.opts[f.key];
      input.placeholder = f.placeholder;
      input.addEventListener("input", () => {
        this.opts[f.key] = input.value;
        refreshCommands();
      });
      label.append(span, input);
      grid.appendChild(label);
    }
    optsWrap.appendChild(grid);
    body.appendChild(optsWrap);

    refreshCommands();
    body.appendChild(cmdContainer);

    const note = document.createElement("div");
    note.className = "upload-note";
    note.innerHTML =
      `The server safely unpacks the archive in memory (no disk extraction, capped at 16&nbsp;MiB decompressed) and parses <code>info</code>, <code>results</code>, <code>DONE</code>, and per-test <code>.txt</code>/<code>.dmesg</code>/<code>.left</code> logs automatically. ` +
      `If your image has patches on top of OpenWrt <code>main</code>, set <strong>OpenWrt PR #</strong> or a <strong>Patch / branch note</strong> so it isn't recorded as plain <code>main</code>. ` +
      `Note that uploaded <code>.dmesg</code> files may include device MAC addresses.`;
    body.appendChild(note);
  }
}
