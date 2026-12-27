import { createRoot } from "react-dom/client";
import "../styles/tokens.css";
import { initEndpoint } from "../api/edcaClient";
import ToolsPage from "../pages/ToolsPage";
initEndpoint().then(() =>
  createRoot(document.getElementById("root")!).render(
    <ToolsPage onBack={() => window.location.assign("/#tools")} />,
  ),
);
