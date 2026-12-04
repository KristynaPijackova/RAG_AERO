// Výběr indexů a kontejnerů (app/indexy.py) – sdílené pro chat (index.html) a správu dokumentů (dokumenty.html).
//  - RagIdx.picker(el)       – zaškrtávátka indexů pro chat (výběr v localStorage „rag-indexes“; role.js ho posílá
//                              v hlavičce X-Rag-Indexes). Výchozí index vidí všichni a je předvybraný.
//  - RagIdx.target(el, opts) – výběr cílového indexu (+ „nový index…“) a kontejneru/kontejnerů (+ „nový kontejner…“)
//                              pro nahrání a přeindexování; .resolve() případně index / kontejner nejdřív založí.
//  - RagIdx.manager(el)      – správa (jen Admin): výchozí index, název, kdo má přístup, kontejnery, odebrání.
(() => {
  const KEY = "rag-indexes";
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  async function call(path, opts = {}) {
    if (opts.json !== undefined) {
      opts = { ...opts, body: JSON.stringify(opts.json), headers: { "Content-Type": "application/json", ...(opts.headers || {}) } };
      delete opts.json;
    }
    const r = await fetch(path, opts);
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail || ("HTTP " + r.status));
    return body;
  }
  const css = document.createElement("style");
  css.textContent = `.idx-list { display: flex; flex-direction: column; gap: 2px; margin: 4px 0 8px; }
    .idx-list label { display: flex; gap: 6px; align-items: center; font-size: 14px; }
    .idx-list small, .idx-hint { color: var(--muted, #666); font-size: 12px; }
    .idx-row { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; margin: 4px 0; }
    .idx-row[hidden] { display: none; }
    .idx-row input[type=text] { flex: 1; min-width: 120px; }
    .idx-table { width: 100%; border-collapse: collapse; font-size: 14px; }
    .idx-table td, .idx-table th { border-bottom: 1px solid var(--border, #ddd); padding: 6px 4px; text-align: left; vertical-align: top; }
    .idx-table input[type=text] { width: 100%; }
    .idx-err { color: var(--error, #b3261e); font-size: 13px; white-space: pre-wrap; }
    .idx-table input[type=text], .idx-row input[type=text], .idx-table button, .idx-row button {
      background: var(--panel, #fff); color: var(--text, #1f1f1e); border: 1px solid var(--border, #ddd);
      border-radius: 8px; padding: 5px 8px; font: inherit; font-size: 14px; }
    .idx-table button, .idx-row button { cursor: pointer; white-space: nowrap; margin: 2px 0; }
    .idx-table button:hover, .idx-row button:hover { background: var(--hover, #efefed); }`;
  document.head.appendChild(css);

  const selected = () => { try { return JSON.parse(localStorage.getItem(KEY) || "[]"); } catch { return []; } };
  const setSelected = arr => { try { localStorage.setItem(KEY, JSON.stringify(arr)); } catch {} };

  // --- Chat: v kterých indexech hledat -------------------------------------------------
  async function picker(el, onChange) {
    let data;
    try { data = await call("/api/indexes"); }
    catch (e) { el.innerHTML = `<span class="idx-err">${esc(e.message)}</span>`; return; }
    const names = data.indexes.map(i => i.name);
    let sel = selected().filter(n => names.includes(n));
    if (!sel.length) sel = [data.default];
    setSelected(sel);
    if (data.indexes.length < 2) {
      el.innerHTML = `<small class="idx-hint">Hledá se v indexu ${esc(data.indexes[0]?.label || data.default)}.</small>`;
      return;
    }
    el.innerHTML = `<div class="idx-list">` + data.indexes.map(i =>
      `<label><input type="checkbox" value="${esc(i.name)}" ${sel.includes(i.name) ? "checked" : ""}>
        ${esc(i.label)} <small>${esc(i.name)}${i.default ? " · výchozí, pro všechny" : ""}</small></label>`).join("") +
      `</div><small class="idx-hint">Můžete hledat ve více indexech najednou. Vidíte jen indexy, ke kterým máte přístup.</small>`;
    el.addEventListener("change", () => {
      let s = [...el.querySelectorAll("input:checked")].map(x => x.value);
      if (!s.length) { s = [data.default]; el.querySelector(`input[value="${CSS.escape(data.default)}"]`).checked = true; }
      setSelected(s);
      onChange && onChange(s);
    });
  }

  // --- Cíl nahrání / přeindexování -----------------------------------------------------
  // opts: {multiContainers: bool, onChange: fn}. Vrací objekt s .resolve() → {index, containers[]}.
  async function target(el, opts = {}) {
    const ov = await call("/api/indexes/admin");
    const idxOpts = Object.entries(ov.indexes).map(([n, i]) =>
      `<option value="${esc(n)}">${esc(i.label || n)} (${esc(n)})${n === ov.default ? " – výchozí" : ""}</option>`).join("") +
      ov.unregistered.map(n => `<option value="adopt:${esc(n)}">${esc(n)} – převzít existující index ze služby</option>`).join("") +
      `<option value="__new__">➕ nový index…</option>`;
    el.innerHTML = `
      <div class="field"><label>Cílový index</label><select data-idx>${idxOpts}</select></div>
      <div class="idx-row" data-newidx hidden>
        <input type="text" data-newname placeholder="název indexu (malá písmena, číslice, -)">
        <input type="text" data-newlabel placeholder="popisek (volitelné)"></div>
      <div class="field"><label>${opts.multiContainers ? "Zdrojové kontejnery" : "Kontejner pro originály"}</label>
        <div data-conts></div></div>
      <div class="idx-row" data-newcont hidden><input type="text" data-newcontname placeholder="název kontejneru (3–63 znaků, malá písmena, číslice, -)"></div>`;
    const idx = el.querySelector("[data-idx]");
    idx.value = opts.initialIndex && ov.indexes[opts.initialIndex] ? opts.initialIndex : ov.default;
    const conts = el.querySelector("[data-conts]");
    function renderConts() {
      const info = ov.indexes[idx.value] || {};
      const own = info.containers?.length ? info.containers : [ov.default_container];
      if (opts.multiContainers) {
        conts.innerHTML = `<div class="idx-list">` + ov.containers.map(c =>
          `<label><input type="checkbox" value="${esc(c)}" ${own.includes(c) ? "checked" : ""}> ${esc(c)}
           ${c === ov.default_container ? "<small>výchozí</small>" : ""}</label>`).join("") +
          `<label><input type="checkbox" value="__new__"> ➕ nový kontejner…</label></div>`;
      } else {
        conts.innerHTML = `<select>` + ov.containers.map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join("") +
          `<option value="__new__">➕ nový kontejner…</option></select>`;
        const first = opts.initialContainer && ov.containers.includes(opts.initialContainer) ? opts.initialContainer : own[0];
        conts.querySelector("select").value = first;
        opts.initialContainer = null;
      }
      toggle();
    }
    function toggle() {
      el.querySelector("[data-newidx]").hidden = idx.value !== "__new__";
      const wantNew = opts.multiContainers ? !!conts.querySelector('input[value="__new__"]:checked')
        : conts.querySelector("select")?.value === "__new__";
      el.querySelector("[data-newcont]").hidden = !wantNew;
      opts.onChange && opts.onChange();
    }
    idx.addEventListener("change", renderConts);
    conts.addEventListener("change", toggle);
    renderConts();
    return {
      label: () => idx.value === "__new__" ? (el.querySelector("[data-newname]").value.trim() || "nový index")
        : idx.value.replace(/^adopt:/, ""),
      async resolve() {
        let index = idx.value, containers;
        if (opts.multiContainers) containers = [...conts.querySelectorAll("input:checked")].map(x => x.value);
        else containers = [conts.querySelector("select").value];
        if (containers.includes("__new__")) {
          const name = el.querySelector("[data-newcontname]").value.trim();
          if (!name) throw new Error("Zadejte název nového kontejneru.");
          const r = await call("/api/containers", { method: "POST", json: { name } });
          containers = containers.map(c => c === "__new__" ? r.name : c);
          ov.containers.push(r.name);
        }
        if (index === "__new__" || index.startsWith("adopt:")) {
          const name = index === "__new__" ? el.querySelector("[data-newname]").value.trim() : index.slice(6);
          if (!name) throw new Error("Zadejte název nového indexu.");
          const r = await call("/api/indexes", { method: "POST", json: {
            name, label: index === "__new__" ? el.querySelector("[data-newlabel]").value.trim() || null : null, containers } });
          index = r.name;
        }
        return { index, containers };
      },
    };
  }

  // --- Správa indexů (Admin) ------------------------------------------------------------
  async function manager(el) {
    let ov;
    try { ov = await call("/api/indexes/admin"); }
    catch (e) { el.innerHTML = `<span class="idx-err">${esc(e.message)}</span>`; return; }
    const rows = Object.entries(ov.indexes).map(([n, i]) => `
      <tr data-name="${esc(n)}">
        <td><label title="Výchozí index vidí všichni a v chatu je předvybraný"><input type="radio" name="idxDefault" value="${esc(n)}" ${n === ov.default ? "checked" : ""}> výchozí</label></td>
        <td><b>${esc(n)}</b><br><input type="text" data-f="label" value="${esc(i.label || "")}" placeholder="popisek"></td>
        <td>${n === ov.default ? '<small class="idx-hint">všichni</small>' :
          `<input type="text" data-f="allow" value="${esc((i.allow || []).join(", "))}" placeholder="app role, ID skupin, UPN… (* = všichni)">`}</td>
        <td><input type="text" data-f="containers" value="${esc((i.containers || []).join(", "))}"></td>
        <td><button type="button" data-save>Uložit</button>
          ${n === ov.default ? "" : '<button type="button" data-remove title="Odebrat z aplikace (data v AI Search zůstanou)">Odebrat</button>'}</td>
      </tr>`).join("");
    el.innerHTML = `
      ${ov.load_error ? `<p class="idx-err">Registr indexů se nepodařilo načíst: ${esc(ov.load_error)}</p>` : ""}
      <table class="idx-table"><thead><tr><th></th><th>Index</th><th>Kdo má přístup</th><th>Kontejnery</th><th></th></tr></thead>
        <tbody>${rows}</tbody></table>
      <p class="idx-hint">Přístup: názvy app rolí, object ID skupin, object ID nebo UPN uživatelů (oddělené čárkami), * = všichni.
        Správci vidí všechny indexy. Změna skupin se uživateli projeví po novém přihlášení.
        Kontejnery = odkud index bere originály při přeindexování a synchronizaci.</p>
      <div class="idx-row"><input type="text" data-newcont placeholder="nový kontejner pro originály"><button type="button" data-addcont>Založit kontejner</button>
        <small class="idx-hint">Existující: ${ov.containers.map(esc).join(", ")}</small></div>
      <p class="idx-hint">Nový index se zakládá při nahrání nebo přeindexování (volba „➕ nový index…“).</p>
      <div class="idx-err" data-msg role="status"></div>`;
    const msg = t => { el.querySelector("[data-msg]").textContent = t || ""; };
    const reload = () => manager(el);
    el.querySelectorAll('input[name="idxDefault"]').forEach(r => r.addEventListener("change", async () => {
      if (!confirm(`Přepnout výchozí index na „${r.value}“? Všem uživatelům se pak bude hledat v něm.`)) return reload();
      try { await call(`/api/indexes/${encodeURIComponent(r.value)}/default`, { method: "POST" }); reload(); }
      catch (e) { msg(e.message); }
    }));
    el.querySelectorAll("[data-save]").forEach(b => b.addEventListener("click", async () => {
      const tr = b.closest("tr"), f = k => tr.querySelector(`[data-f="${k}"]`);
      const body = { label: f("label").value, containers: f("containers").value.split(",").map(s => s.trim()).filter(Boolean) };
      if (f("allow")) body.allow = f("allow").value;
      try { await call(`/api/indexes/${encodeURIComponent(tr.dataset.name)}`, { method: "PATCH", json: body }); msg("Uloženo."); }
      catch (e) { msg(e.message); }
    }));
    el.querySelectorAll("[data-remove]").forEach(b => b.addEventListener("click", async () => {
      const n = b.closest("tr").dataset.name;
      if (!confirm(`Odebrat index „${n}“ z aplikace? Data v AI Search zůstanou.`)) return;
      const drop = confirm(`Smazat index „${n}“ i ve službě AI Search? Tohle je nevratné.\nOK = smazat i data, Zrušit = jen odebrat z aplikace.`);
      try { await call(`/api/indexes/${encodeURIComponent(n)}?drop=${drop}`, { method: "DELETE" }); reload(); }
      catch (e) { msg(e.message); }
    }));
    el.querySelector("[data-addcont]").addEventListener("click", async () => {
      const name = el.querySelector("[data-newcont]").value.trim();
      if (!name) return;
      try { await call("/api/containers", { method: "POST", json: { name } }); reload(); }
      catch (e) { msg(e.message); }
    });
  }

  window.RagIdx = { selected, setSelected, picker, target, manager };
})();
