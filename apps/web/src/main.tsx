import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import { AppearanceProvider } from "./theme";
import "./styles.css";

ReactDOM.createRoot(document.getElementById("root") as HTMLElement).render(
  <React.StrictMode>
    {/* 主题 / 密度 / 内容宽度 / 底纹都在 AppearanceProvider 里，顶栏「外观」按人切换 */}
    <AppearanceProvider>
      <App />
    </AppearanceProvider>
  </React.StrictMode>,
);
