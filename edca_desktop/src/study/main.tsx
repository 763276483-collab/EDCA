import { createRoot } from "react-dom/client";
import "../styles/tokens.css";
import { initEndpoint } from "../api/edcaClient";
import ToolsPage from "../pages/ToolsPage";
// A standalone study window uses the same appearance as the main window.
const scheme = matchMedia("(prefers-color-scheme: light)");
function syncAppearance() {
  let mode: string | null = null;
  try { mode = localStorage.getItem("edca.appearance"); } catch { /* optional */ }
  document.documentElement.dataset.theme =
    mode === "light" || ((!mode || mode === "system") && scheme.matches) ? "light" : "dark";
}
syncAppearance();
scheme.addEventListener("change", syncAppearance);
window.addEventListener("storage", syncAppearance);
initEndpoint().then(() =>
  createRoot(document.getElementById("root")!).render(
    <ToolsPage onBack={() => window.location.assign("/#tools")} />,
  ),
);
