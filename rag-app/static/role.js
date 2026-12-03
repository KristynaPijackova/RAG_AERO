// Role přihlášeného uživatele (GET /api/me) → atribut <html data-role="admin|user">.
// Prvky s třídou .admin-only vidí jen Admin, .user-only jen Uživatel. Do načtení role je .admin-only skryté.
// Skrytí je jen pohodlí – oprávnění kontroluje backend (app/auth.py, závislost ADMIN v main.py).
(() => {
  const css = document.createElement("style");
  css.textContent = `html:not([data-role="admin"]) .admin-only { display: none !important; }
    html[data-role="admin"] .user-only { display: none !important; }
    .role-badge { display: inline-block; font-size: 11px; line-height: 1.5; padding: 0 6px; border-radius: 6px;
      border: 1px solid var(--border, #ddd); color: var(--muted, #666); margin-left: 4px; vertical-align: 1px; }`;
  document.head.appendChild(css);

  // Přihlášení přes Entra ID vypršelo → API vrátí 401 s hlavičkou X-Login-Required → znovu přihlásit
  // (většinou bez hesla, SSO) a vrátit se na stejnou stránku. Bez vyskakovacích oken, jen přesměrování.
  const origFetch = window.fetch.bind(window);
  let redirecting = false;
  window.fetch = async (...args) => {
    const r = await origFetch(...args);
    if (r.status === 401 && r.headers.get("X-Login-Required") && !redirecting) {
      redirecting = true;
      location.href = "/auth/login?next=" + encodeURIComponent(location.pathname + location.search);
    }
    return r;
  };

  window.ME = fetch("/api/me", { headers: { "Accept": "application/json" } })
    .then(r => r.ok ? r.json() : {})
    .catch(() => ({}))
    .then(me => {
      document.documentElement.dataset.role = me.role || "user";
      const apply = () => {
        // <span data-me-name> → jméno, <span data-me-role> → štítek role, <a data-logout> → jen při Entra ID
        document.querySelectorAll("[data-me-name]").forEach(el => { if (me.user) el.textContent = me.user; });
        document.querySelectorAll("[data-me-role]").forEach(el => {
          if (me.role_label) { el.textContent = me.role_label; el.className = "role-badge"; el.hidden = false; }
        });
        document.querySelectorAll("[data-logout]").forEach(el => { el.hidden = me.auth_mode !== "entra"; });
      };
      document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", apply) : apply();
      return me;
    });
})();
