import React from "react";
import ReactDOM from "react-dom/client";
import { ConfigProvider, App as AntApp } from "antd";
import zhCN from "antd/locale/zh_CN";
import App from "./App";
import "./styles.css";

ReactDOM.createRoot(document.getElementById("root") as HTMLElement).render(
  <React.StrictMode>
    <ConfigProvider
      locale={zhCN}
      theme={{
        token: {
          colorPrimary: "#1f5fbf",
          borderRadius: 6,
          fontSize: 13,
        },
        components: {
          Layout: { headerBg: "#ffffff", siderBg: "#0f1c2e" },
          Menu: { darkItemBg: "#0f1c2e", darkItemSelectedBg: "#1f5fbf" },
        },
      }}
    >
      <AntApp>
        <App />
      </AntApp>
    </ConfigProvider>
  </React.StrictMode>,
);
