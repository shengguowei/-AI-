import { useState } from "react";
import { Tabs } from "antd";
import { fetchData } from "../../api/client";
import { useAsync } from "../../hooks/useAsync";
import { PageTitle } from "../../components/AgentOutput";
import AskTab, { EmbedModeAlert } from "./AskTab";
import DocumentsTab from "./DocumentsTab";
import TenantsTab from "./TenantsTab";
import type { KbMeta } from "./constants";

/**
 * P44 知识库：单页三 Tab。
 *
 * Tab 3 的显隐由 /meta/knowledge 的 rag_multi_tenant 驱动：关着时**不渲染**
 * 而不是渲染出来点进去吃 404——"资源不存在"不该以可点击的 Tab 形式出现。
 * /meta 只拉一次（挂在页面级 useAsync），三个 Tab 共享，不各自重复请求。
 */
export default function KnowledgePage({ initialTab }: { initialTab?: string }) {
  const [tab, setTab] = useState(initialTab || "documents");
  const meta = useAsync<KbMeta>(() => fetchData<KbMeta>("/meta/knowledge"), []);
  const [jumpDocId, setJumpDocId] = useState<string | undefined>();
  const [jumpSeq, setJumpSeq] = useState<number | null>(null);

  // 问答引用 → 文档库详情抽屉的页内跳转：切 Tab + 记住 docId 与切块序号，
  // DocumentsTab 打开抽屉后回调清掉（再点同一条引用也能重新触发）。
  const jumpToDoc = (docId: string, seq: number) => {
    setJumpDocId(docId);
    setJumpSeq(seq);
    setTab("documents");
  };

  return (
    <div>
      <PageTitle title="知识库" desc="上传制度文档入库，按租户隔离检索，回答附带可点回原文的引用" />
      <EmbedModeAlert meta={meta.data} />
      <Tabs
        activeKey={tab}
        onChange={setTab}
        items={[
          {
            key: "documents",
            label: "文档库",
            children: (
              <DocumentsTab
                jumpDocId={jumpDocId}
                jumpSeq={jumpSeq}
                onJumpConsumed={() => {
                  setJumpDocId(undefined);
                  setJumpSeq(null);
                }}
              />
            ),
          },
          { key: "ask", label: "问答工作台", children: <AskTab meta={meta.data} onJumpToDoc={jumpToDoc} /> },
          ...(meta.data?.rag_multi_tenant ? [{ key: "tenants", label: "租户管理", children: <TenantsTab /> }] : []),
        ]}
      />
    </div>
  );
}
