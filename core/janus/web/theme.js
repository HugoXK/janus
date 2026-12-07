/**
 * Resolve the theme before the stylesheet paints.
 *
 * This file is loaded synchronously in `<head>` so a reader who chose dark mode
 * never sees a light flash. It sets a data attribute rather than an inline
 * style, keeping the strict `style-src 'self'` policy intact. The console then
 * owns the toggle in `app.js`; this file only decides the first frame.
 */
(() => {
  const key = "janus.theme";
  const root = document.documentElement;
  let saved = null;
  try {
    saved = localStorage.getItem(key);
  } catch {
    saved = null;
  }
  const prefersDark =
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-color-scheme: dark)").matches;
  const theme = saved === "light" || saved === "dark"
    ? saved
    : prefersDark
      ? "dark"
      : "light";
  root.dataset.theme = theme;
})();
