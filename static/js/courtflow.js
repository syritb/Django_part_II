/* CourtFlow front-end helpers — vanilla JS, no build step.
   Everything degrades gracefully: without JS, forms still post and pages still load. */
(function () {
  "use strict";

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  /* ---------- Toasts ---------- */
  document.querySelectorAll(".messages .alert").forEach((el) => {
    el.querySelector("button")?.addEventListener("click", () => el.remove());
    if (el.classList.contains("alert-success")) setTimeout(() => el.remove(), 7000);
  });

  /* ---------- Loading state on submit (prevents double submits) ---------- */
  document.addEventListener("submit", (e) => {
    const form = e.target;
    if (form.dataset.confirm && !form.dataset.confirmed) return; // handled below
    const btn = e.submitter || form.querySelector("button[type=submit], button:not([type])");
    if (btn && !btn.dataset.noLoading) {
      setTimeout(() => {
        btn.setAttribute("aria-disabled", "true");
        btn.disabled = true;
        btn.insertAdjacentHTML("afterbegin", '<span class="spinner" aria-hidden="true"></span>');
      }, 0);
    }
  });

  /* ---------- Accessible confirm dialog for destructive actions ---------- */
  const dialog = document.getElementById("confirm-dialog");
  document.addEventListener("submit", (e) => {
    const form = e.target;
    if (!form.dataset.confirm || form.dataset.confirmed || !dialog || !dialog.showModal) return;
    e.preventDefault();
    dialog.querySelector("[data-confirm-text]").textContent = form.dataset.confirm;
    const ok = dialog.querySelector("[data-confirm-ok]");
    ok.textContent = form.dataset.confirmButton || "Confirm";
    dialog.showModal();
    ok.focus();
    dialog.onclose = () => {
      if (dialog.returnValue === "ok") {
        form.dataset.confirmed = "1";
        if (e.submitter && e.submitter.name) {
          const hidden = document.createElement("input");
          hidden.type = "hidden"; hidden.name = e.submitter.name; hidden.value = e.submitter.value;
          form.appendChild(hidden);
        }
        form.requestSubmit ? form.requestSubmit() : form.submit();
      }
    };
  }, true);

  /* ---------- Copy to clipboard ---------- */
  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const text = btn.dataset.copy;
      try {
        await navigator.clipboard.writeText(text);
      } catch {
        const ta = document.createElement("textarea");
        ta.value = text; document.body.appendChild(ta); ta.select();
        document.execCommand("copy"); ta.remove();
      }
      const old = btn.innerHTML;
      btn.innerHTML = "Copied!";
      btn.setAttribute("aria-live", "polite");
      setTimeout(() => (btn.innerHTML = old), 1800);
    });
  });

  /* ---------- Tabs inside a page (leaderboards) ---------- */
  document.querySelectorAll("[role=tablist]").forEach((list) => {
    const tabs = [...list.querySelectorAll("[role=tab]")];
    const select = (tab) => {
      tabs.forEach((t) => {
        const on = t === tab;
        t.setAttribute("aria-selected", on);
        t.tabIndex = on ? 0 : -1;
        document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
      });
    };
    tabs.forEach((t, i) => {
      t.addEventListener("click", () => select(t));
      t.addEventListener("keydown", (e) => {
        if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
          const next = tabs[(i + (e.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length];
          select(next); next.focus();
        }
      });
    });
  });

  /* ---------- Live polling (standings + spectator board) ---------- */
  function renderTable(tbody, rows, kind, unit) {
    if (!tbody) return;
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="8" class="empty">No finalized scores yet.</td></tr>`;
      return;
    }
    tbody.innerHTML = rows.map((r) => `
      <tr class="${r.rank === 1 ? "top-1" : ""}">
        <td><span class="rank" aria-label="Rank ${r.rank}">${r.rank}</span></td>
        <th scope="row">${esc(r.name)}</th>
        <td class="num">${r.played}</td><td class="num">${r.wins}</td><td class="num">${r.losses}</td>
        <td class="num">${kind === "points" && tbody.dataset.mode === "winning" ? r.winning_points : r.points_for}</td>
        <td class="num">${r.points_against}</td>
        <td class="num">${r.diff > 0 ? "+" : ""}${r.diff}</td>
      </tr>`).join("");
  }

  function renderBoard(container, matches) {
    if (!container) return;
    if (!matches.length) {
      container.innerHTML = `<div class="empty"><h3>No published matches yet</h3><p>Check back soon.</p></div>`;
      return;
    }
    const byRound = {};
    matches.forEach((m) => (byRound[m.round] ||= []).push(m));
    container.innerHTML = Object.entries(byRound).map(([round, ms]) => `
      <div class="agenda-round" style="display:block">
        <h4>Round ${esc(round)} <small>· ${esc(ms[0].time)}</small></h4>
        <div class="grid grid-3">${ms.map((m) => `
          <div class="match-card">
            <div class="foot"><strong>${esc(m.court)}</strong>
              <span class="badge badge-${esc(m.status)}">${esc(m.status_label)}</span></div>
            <div class="side">${esc(m.side1)}</div><div class="vs">VS</div><div class="side">${esc(m.side2)}</div>
            ${m.score ? `<div class="score">${esc(m.score)}</div>` : ""}
          </div>`).join("")}
        </div>
      </div>`).join("");
  }

  document.querySelectorAll("[data-live-url]").forEach((root) => {
    const url = root.dataset.liveUrl;
    const base = (parseInt(root.dataset.pollSeconds, 10) || 8) * 1000;
    const status = root.querySelector("[data-live-status]");
    const updated = root.querySelector("[data-live-updated]");
    let etag = null, delay = base, timer = null;

    const apply = (data) => {
      const s = data.standings;
      if (s) {
        renderTable(root.querySelector("[data-rows=win_loss]"), s.win_loss, "win_loss", s.unit);
        renderTable(root.querySelector("[data-rows=points]"), s.points, "points", s.unit);
        if (updated) updated.textContent = s.updated;
      }
      if (data.matches) renderBoard(root.querySelector("[data-board]"), data.matches);
    };

    const tick = async () => {
      if (document.hidden) { schedule(base * 3); return; } // slow down in hidden tabs
      try {
        const res = await fetch(url, { headers: etag ? { "If-None-Match": etag } : {}, credentials: "same-origin" });
        if (res.status === 304) { /* unchanged */ }
        else if (res.ok) { etag = res.headers.get("ETag"); apply(await res.json()); }
        else throw new Error(res.status);
        status?.classList.remove("error");
        if (status) status.querySelector("span:last-child").textContent = "Live";
        delay = base;
      } catch (err) {
        status?.classList.add("error");
        if (status) status.querySelector("span:last-child").textContent = "Reconnecting…";
        delay = Math.min(delay * 2, 60000); // back off gracefully
      }
      schedule(delay);
    };
    const schedule = (ms) => { clearTimeout(timer); timer = setTimeout(tick, ms); };
    document.addEventListener("visibilitychange", () => { if (!document.hidden) schedule(200); });
    schedule(base);
  });

  /* ---------- Wizard: live feasibility on the Courts step ---------- */
  const feas = document.querySelector("[data-feasibility]");
  if (feas) {
    const form = feas.closest("form");
    const fixed = feas.dataset.fixed === "1";
    const entrants = parseInt(feas.dataset.entrants, 10) || 0;
    const out = feas.querySelector("[data-feas-out]");
    const val = (name) => parseInt(form.querySelector(`[name=${name}]`)?.value, 10) || 0;
    const update = () => {
      const courts = val("court_count"), session = val("session_minutes"), slot = val("slot_minutes");
      const autoBox = form.querySelector("[name=auto_scramble_target]");
      const auto = !fixed && autoBox && autoBox.checked;
      const targetsField = form.querySelector("[data-field=weekly_targets]");
      if (targetsField) targetsField.hidden = auto;   // not needed in automatic mode
      const targets = auto ? [Math.max(1, entrants - 1)]
        : (form.querySelector("[name=weekly_targets]")?.value || "").split(",").map((v) => parseInt(v, 10)).filter((v) => v > 0);      const slots = slot > 0 ? Math.floor(session / slot) : 0;
      const per = fixed ? 2 : 4;
      const conc = Math.min(courts, Math.floor(entrants / per));
      const cap = conc * slots;
      const unit = fixed ? "teams" : "players";
      let html = `<dl><div><dt>${unit}</dt><dd>${entrants || "?"}</dd></div><div><dt>Slots</dt><dd>${slots}</dd></div>
        <div><dt>At once</dt><dd>${conc}</dd></div><div><dt>Capacity</dt><dd>${cap} matches</dd></div></dl>`;
      const problems = [];
      if (!entrants) problems.push(`Add players on the Roster step (or "Expected players") to check feasibility.`);
      targets.forEach((t, i) => {
        const need = Math.floor((entrants * t) / per);
        const label = targets.length > 1 ? `Week ${i + 1}: ` : "";
        if (entrants && need > cap) problems.push(`${label}${t} games each needs ${need} matches; only ${cap} fit.`);
        if (t > slots) problems.push(`${label}${t} games but only ${slots} slots — each entrant plays at most once per slot.`);
      });
      if (courts > conc && entrants) problems.push(`${courts - conc} court(s) will sit unused.`);
      html += problems.length ? `<ul>${problems.map((p) => `<li>${esc(p)}</li>`).join("")}</ul>` : `<p><strong>Looks feasible.</strong> Repeat rules are checked on the Review step.</p>`;
      out.innerHTML = html;
      feas.classList.toggle("bad", problems.some((p) => p.includes("only")));
    };
    form.addEventListener("change", update);
    update();
  }

  /* ---------- Show/hide gender field on Division step ---------- */
  const divRadios = document.querySelectorAll("input[name=division]");
  const genderField = document.querySelector("[data-field=gender_division]");
  if (divRadios.length && genderField) {
    const sync = () => {
      const v = document.querySelector("input[name=division]:checked")?.value || "";
      genderField.hidden = !v.startsWith("gender");
    };
    divRadios.forEach((r) => r.addEventListener("change", sync));
    sync();
  }
})();
