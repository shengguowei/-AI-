import { Drawer, Space } from "antd";
import { QuestionCircleOutlined } from "@ant-design/icons";
import { HELP_BY_KEY } from "../help/content";
import HelpArticle from "./HelpContent";

/**
 * 页面级使用说明抽屉。
 *
 * 挂在 App 层而不是每个页面里：19 个页面各挂一次，必然有几页忘了挂，
 * 而那几页正好是新人最不熟的。这里由当前页 key 自动取内容，
 * 新增页面只要在 help/content.ts 补一条就会自动有说明。
 *
 * 正文渲染交给 HelpArticle，与帮助中心共用同一套排版——
 * 两处各写一份的话，"抽屉说三步、帮助中心说四步"迟早会发生。
 */
export default function PageHelp({
  pageKey,
  open,
  onClose,
  onNavigate,
}: {
  pageKey: string;
  open: boolean;
  onClose: () => void;
  onNavigate?: (key: string) => void;
}) {
  const entry = HELP_BY_KEY[pageKey];

  return (
    <Drawer
      title={
        <Space size={8}>
          <QuestionCircleOutlined style={{ color: "#1f5fbf" }} />
          <span>使用说明 · {entry?.title || "当前页面"}</span>
        </Space>
      }
      placement="right"
      width={480}
      open={open}
      onClose={onClose}
      styles={{ body: { paddingTop: 16 } }}
    >
      {entry ? (
        <HelpArticle entry={entry} onNavigate={(key) => { onNavigate?.(key); onClose(); }} />
      ) : (
        <Space direction="vertical">
          <span>这一页还没写说明。</span>
          <span style={{ color: "#8c8c8c", fontSize: 12 }}>
            说明由 help/content.ts 统一维护，补一条 key 为 <code>{pageKey}</code> 的条目即可出现在这里。
          </span>
        </Space>
      )}
    </Drawer>
  );
}
