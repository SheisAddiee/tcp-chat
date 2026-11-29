// Light/dark theme. Loaded in <head> so the right colours are used before the
// page paints. Shared by the chat page and the stats dashboard.
"use strict";
(() => {
  const KEY = "tcpchat.theme";
  let saved = null;
  try { saved = localStorage.getItem(KEY); } catch { /* storage blocked */ }
  const prefersLight = window.matchMedia && matchMedia("(prefers-color-scheme: light)").matches;
  const apply = (t) => {
    document.documentElement.dataset.theme = t;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = t === "light" ? "#f6f7f9" : "#0f1419";
  };
  apply(saved || (prefersLight ? "light" : "dark"));

  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-theme-toggle]");
    if (!btn) return;
    const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    apply(next);
    try { localStorage.setItem(KEY, next); } catch { /* ignore */ }
    document.dispatchEvent(new CustomEvent("themechange", { detail: next }));
  });
  document.addEventListener("DOMContentLoaded", () => apply(document.documentElement.dataset.theme));
})();
