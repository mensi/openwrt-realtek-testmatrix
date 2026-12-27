import {
  bootstrapLogin,
  createToken,
  fetchAdminUsers,
  fetchMe,
  fetchTokens,
  logout,
  revokeToken,
  updateAdminUser,
} from "./api.js";

function escHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export class AuthModal {
  constructor({ modalEl, bodyEl, closeBtn, backdropEl, onAuthChanged }) {
    this.modalEl = modalEl;
    this.bodyEl = bodyEl;
    this.onAuthChanged = onAuthChanged;
    this.me = null;
    this.lastCreatedToken = null;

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

  async render() {
    this.me = await fetchMe();
    const { user, github_oauth_configured } = this.me;
    const body = this.bodyEl;
    body.innerHTML = "";

    if (!user) {
      if (github_oauth_configured) {
        const ghBox = document.createElement("div");
        ghBox.innerHTML =
          `<p style="margin:0 0 8px">Sign in with GitHub to generate API tokens for your test agents and annotate in-flight PRs.</p>` +
          `<a class="btn btn-primary" href="/auth/github/login">Sign in with GitHub</a>`;
        body.appendChild(ghBox);
      } else {
        const note = document.createElement("div");
        note.style.cssText = "font-size:12px;color:var(--text-muted);background:var(--surface-alt);padding:10px;border-radius:6px;";
        note.innerHTML = `GitHub OAuth is not configured yet (set <code>GITHUB_CLIENT_ID</code> and <code>GITHUB_CLIENT_SECRET</code>). You can sign in locally with the server's bootstrap admin token from <code>data/bootstrap_admin_token.txt</code>.`;
        body.appendChild(note);
      }

      const bsForm = document.createElement("form");
      bsForm.style.cssText = "display:flex;flex-direction:column;gap:8px;border-top:1px solid var(--border);padding-top:12px;";
      bsForm.innerHTML =
        `<label style="font-weight:600">Local Admin Bootstrap Login</label>` +
        `<div class="field-row">` +
        `<input type="password" name="token" placeholder="Paste bootstrap admin token…" required />` +
        `<button class="btn btn-primary" type="submit">Sign in</button>` +
        `</div>`;
      bsForm.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        const tok = new FormData(bsForm).get("token").toString().trim();
        try {
          await bootstrapLogin(tok);
          await this.onAuthChanged();
          await this.render();
        } catch (err) {
          alert(`Login failed: ${err.message}`);
        }
      });
      body.appendChild(bsForm);
      return;
    }

    // Logged-in header
    const acct = document.createElement("div");
    acct.style.cssText = "display:flex;justify-content:space-between;align-items:center;padding-bottom:10px;border-bottom:1px solid var(--border);";
    acct.innerHTML =
      `<div><strong>@${escHtml(user.github_login)}</strong> ` +
      (user.is_admin ? `<span class="badge badge-pr">admin</span> ` : "") +
      (user.is_approved
        ? `<span class="badge badge-merged">approved contributor</span>`
        : `<span class="badge badge-partial">pending approval</span>`) +
      `</div>`;
    const outBtn = document.createElement("button");
    outBtn.type = "button";
    outBtn.className = "btn btn-ghost btn-sm";
    outBtn.textContent = "Sign out";
    outBtn.addEventListener("click", async () => {
      await logout();
      await this.onAuthChanged();
      await this.render();
    });
    acct.appendChild(outBtn);
    body.appendChild(acct);

    if (!user.is_approved && !user.is_admin) {
      const pending = document.createElement("div");
      pending.style.cssText = "background:#fef3c7;color:#92400e;padding:10px;border-radius:6px;font-size:12px;";
      pending.textContent = "Your account is awaiting contributor approval from an administrator before you can mint agent API tokens or submit reports.";
      body.appendChild(pending);
      return;
    }

    // Token creation form
    const tokForm = document.createElement("form");
    tokForm.style.cssText = "display:flex;flex-direction:column;gap:8px;";
    tokForm.innerHTML =
      `<label style="font-weight:600">Generate Agent API Token</label>` +
      `<div class="field-row">` +
      `<input type="text" name="name" placeholder="e.g. pi5-rtl9302-runner" required />` +
      `<button class="btn btn-primary" type="submit">Create token</button>` +
      `</div>`;
    tokForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const name = new FormData(tokForm).get("name").toString().trim();
      try {
        this.lastCreatedToken = await createToken(name);
        await this.render();
      } catch (err) {
        alert(`Token creation failed: ${err.message}`);
      }
    });
    body.appendChild(tokForm);

    if (this.lastCreatedToken) {
      const origin = window.location.origin;
      const box = document.createElement("div");
      box.style.cssText = "background:#f0fdf4;border:1px solid #86efac;border-radius:6px;padding:10px;display:flex;flex-direction:column;gap:6px;";
      box.innerHTML =
        `<div style="font-weight:600;color:#15803d">Token created (copy now — shown once):</div>` +
        `<div class="code-snippet">${escHtml(this.lastCreatedToken.token)}</div>` +
        `<div style="font-size:11.5px;color:var(--text-muted)">Example agent submission command:</div>` +
        `<div class="code-snippet">python3 openwrt-realtek-agent/scripts/collect-report.py \\\n  --ssh root@&lt;switch&gt; --openwrt-dir /path/to/openwrt \\\n  --submit ${escHtml(origin)} --token "${escHtml(this.lastCreatedToken.token)}"</div>`;
      body.appendChild(box);
    }

    // Existing tokens table
    const tokData = await fetchTokens();
    const tokWrap = document.createElement("div");
    tokWrap.innerHTML = `<div style="font-weight:600;margin-bottom:6px">Your API Tokens</div>`;
    if (!tokData.tokens.length) {
      tokWrap.innerHTML += `<div style="font-size:12px;color:var(--text-muted)">No API tokens created yet.</div>`;
    } else {
      const tbl = document.createElement("table");
      tbl.className = "table-simple";
      tbl.innerHTML = `<thead><tr><th>Name</th><th>Prefix</th><th>Last used</th><th></th></tr></thead><tbody></tbody>`;
      const tbody = tbl.querySelector("tbody");
      for (const t of tokData.tokens) {
        const tr = document.createElement("tr");
        tr.innerHTML =
          `<td>${escHtml(t.name)}</td>` +
          `<td><code>${escHtml(t.token_prefix)}…</code></td>` +
          `<td style="font-size:11px;color:var(--text-muted)">${t.revoked_at ? "revoked" : (t.last_used_at ? t.last_used_at.slice(0, 19).replace("T", " ") : "never")}</td>` +
          `<td></td>`;
        if (!t.revoked_at) {
          const revBtn = document.createElement("button");
          revBtn.type = "button";
          revBtn.className = "btn btn-danger btn-sm";
          revBtn.textContent = "Revoke";
          revBtn.addEventListener("click", async () => {
            await revokeToken(t.id);
            await this.render();
          });
          tr.lastElementChild.appendChild(revBtn);
        }
        tbody.appendChild(tr);
      }
      tokWrap.appendChild(tbl);
    }
    body.appendChild(tokWrap);

    // Admin user approval section
    if (user.is_admin) {
      const usersData = await fetchAdminUsers();
      const admWrap = document.createElement("div");
      admWrap.style.cssText = "border-top:1px solid var(--border);padding-top:12px;";
      admWrap.innerHTML = `<div style="font-weight:600;margin-bottom:6px">Admin: Contributors &amp; Approvals</div>`;
      const tbl = document.createElement("table");
      tbl.className = "table-simple";
      tbl.innerHTML = `<thead><tr><th>User</th><th>Status</th><th>Action</th></tr></thead><tbody></tbody>`;
      const tbody = tbl.querySelector("tbody");
      for (const u of usersData.users) {
        const tr = document.createElement("tr");
        tr.innerHTML =
          `<td>@${escHtml(u.github_login)}</td>` +
          `<td>${u.is_admin ? "admin" : u.is_approved ? "approved" : "pending"}</td>` +
          `<td></td>`;
        if (u.id !== user.id) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = u.is_approved ? "btn btn-ghost btn-sm" : "btn btn-primary btn-sm";
          btn.textContent = u.is_approved ? "Revoke" : "Approve";
          btn.addEventListener("click", async () => {
            await updateAdminUser(u.id, { is_approved: !u.is_approved });
            await this.onAuthChanged();
            await this.render();
          });
          tr.lastElementChild.appendChild(btn);
        }
        tbody.appendChild(tr);
      }
      admWrap.appendChild(tbl);
      body.appendChild(admWrap);
    }
  }
}
