import { useEffect, useMemo, useRef, useState } from "react";
import { Empty, Input, Modal, Tag, Typography } from "antd";
import { SearchOutlined } from "@ant-design/icons";
import { HELP_ENTRIES, searchHelp, type SearchHit } from "../help/content";

const { Text } = Typography;

const KIND_LABEL: Record<SearchHit["kind"], { text: string; color: string }> = {
  page: { text: "页面", color: "blue" },
  step: { text: "操作", color: "cyan" },
  term: { text: "术语", color: "purple" },
  faq: { text: "常见问题", color: "gold" },
};

type Item = { id: string; title: string; snippet: string; page: string; kind: SearchHit["kind"] };

/**
 * 全局搜索（Ctrl / ⌘ + K）。
 *
 * 搜的不是数据而是**能力**：用户常常知道"要做什么"但不知道"在哪一页"，
 * 让他去菜单里猜，比给一个搜索框慢十倍。所以索引里放了页面用途、操作步骤、
 * 术语解释和常见问题——这四类正好覆盖"找不到入口"的四种原因。
 */
export default function GlobalSearch({
  open,
  onClose,
  onNavigate,
  onOpenHelp,
  pages,
  allowedPages,
}: {
  open: boolean;
  onClose: () => void;
  onNavigate: (key: string) => void;
  onOpenHelp: (key: string) => void;
  pages: { key: string; label: string; desc: string; group: string }[];
  /** 当前账号能去的页面。搜出来的页面如果没权限，点进去会被弹回，不如不显示 */
  allowedPages: Set<string>;
}) {
  const [query, setQuery] = useState("");
  const [cursor, setCursor] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (open) {
      setQuery("");
      setCursor(0);
    }
  }, [open]);

  const items = useMemo<Item[]>(() => {
    const visible = pages.filter((page) => allowedPages.has(page.key));
    if (!query.trim()) {
      // 空搜索给"全部可去页面"，本质是一张可键盘操作的地图
      return visible.map((page) => ({
        id: `page-${page.key}`,
        title: page.label,
        snippet: `${page.group} · ${page.desc}`,
        page: page.key,
        kind: "page" as const,
      }));
    }
    const hits = searchHelp(query);
    const result: Item[] = hits
      .filter((hit) => hit.kind === "term" || hit.kind === "faq" || allowedPages.has(hit.page))
      .map((hit, index) => ({
        id: `${hit.kind}-${index}-${hit.page}`,
        title: hit.title,
        snippet: hit.snippet,
        page: hit.page,
        kind: hit.kind,
      }));
    // 页面名精确匹配排在结果最前：用户敲"采购"时想要的是那个页面，不是术语解释
    const byTitle = visible.filter((page) => page.label.includes(query.trim()));
    for (const page of byTitle.reverse()) {
      result.unshift({
        id: `page-${page.key}`,
        title: page.label,
        snippet: `${page.group} · ${page.desc}`,
        page: page.key,
        kind: "page",
      });
    }
    // 去重：同一个页面既按标题命中又被全文命中时只留一条
    const seen = new Set<string>();
    return result.filter((item) => {
      const key = `${item.kind}-${item.page}-${item.title}`;
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  }, [query, pages, allowedPages]);

  useEffect(() => {
    setCursor(0);
  }, [query]);

  const choose = (item: Item | undefined) => {
    if (!item) return;
    onClose();
    if (item.kind === "term" || item.kind === "faq") {
      onOpenHelp("p18");
      return;
    }
    onNavigate(item.page);
  };

  const onKeyDown = (event: React.KeyboardEvent) => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setCursor((prev) => Math.min(prev + 1, items.length - 1));
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      setCursor((prev) => Math.max(prev - 1, 0));
    } else if (event.key === "Enter") {
      event.preventDefault();
      choose(items[cursor]);
    }
  };

  return (
    <Modal
      open={open}
      onCancel={onClose}
      footer={null}
      closable={false}
      width={620}
      styles={{ body: { padding: 0 } }}
      destroyOnClose
    >
      <div className="search-head">
        <Input
          size="large"
          autoFocus
          variant="borderless"
          prefix={<SearchOutlined style={{ color: "#8c8c8c" }} />}
          placeholder="搜页面、功能或术语，例如「覆盖天数」「转可售」「审批」"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={onKeyDown}
          aria-label="全局搜索"
        />
        <Text type="secondary" style={{ fontSize: 11, whiteSpace: "nowrap" }}>
          ↑↓ 选择 · Enter 打开 · Esc 关闭
        </Text>
      </div>
      <div className="search-results" ref={listRef}>
        {items.length === 0 ? (
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description={<Text type="secondary">没有匹配的页面或说明，换个词试试</Text>}
            style={{ padding: "28px 0" }}
          />
        ) : (
          items.map((item, index) => (
            <div
              key={item.id}
              className={`search-item${index === cursor ? " is-active" : ""}`}
              onMouseEnter={() => setCursor(index)}
              onClick={() => choose(item)}
            >
              <div className="search-item-main">
                <div className="search-item-title">
                  <Tag bordered={false} color={KIND_LABEL[item.kind].color}>
                    {KIND_LABEL[item.kind].text}
                  </Tag>
                  <Text strong>{item.title}</Text>
                </div>
                <Text type="secondary" className="search-item-snippet">
                  {item.snippet}
                </Text>
              </div>
            </div>
          ))
        )}
      </div>
      <div className="search-foot">
        <Text type="secondary" style={{ fontSize: 11 }}>
          共 {HELP_ENTRIES.length} 页使用说明 · 搜不到就直接问 AI 助手（Ctrl J）
        </Text>
      </div>
    </Modal>
  );
}
