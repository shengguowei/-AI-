/**
 * 顶栏店铺切换器。
 *
 * 只负责"选"，不负责"过滤"：选中的 code 交给 `StoreScopeProvider`，
 * 由请求层统一注入。这样这个组件不需要知道哪个接口支持店铺维度，
 * 也就不会出现"这里加一个判断、那里漏一个判断"的分叉。
 *
 * 三种形态：
 * - 无权限 / 一家店都看不到 → 不渲染（顶栏不出现一个点了没反应的东西）；
 * - 只有一家店 → 渲染成静态标签，不给下拉（点开只有一项的下拉框会让人以为坏了）；
 * - 两家及以上 → 可搜索的下拉，第一项是「全部店铺」。
 */

import { useMemo, useState } from "react";
import { Button, Empty, Input, Popover, Spin, Tag, Typography } from "antd";
import { CheckOutlined, DownOutlined, ShopOutlined } from "@ant-design/icons";
import { useStoreScope } from "../scope/StoreScope";

export default function StoreSwitcher() {
  const { options, current, select, loading, switchable } = useStoreScope();
  const [open, setOpen] = useState(false);
  const [needle, setNeedle] = useState("");

  const filtered = useMemo(() => {
    const text = needle.trim().toLowerCase();
    if (!text) return options;
    return options.filter(
      (item) =>
        item.name.toLowerCase().includes(text) ||
        item.code.toLowerCase().includes(text) ||
        item.platform.toLowerCase().includes(text),
    );
  }, [options, needle]);

  if (loading && options.length === 0) {
    return (
      <span className="topbar-store is-loading" aria-label="正在加载店铺">
        <Spin size="small" />
      </span>
    );
  }

  // 没有任何可见店铺（无权限，或权限内一家都没有）：整个控件不出现。
  // 摆一个禁用的按钮只会让人反复点它。
  if (options.length === 0) return null;

  if (!switchable) {
    return (
      <span className="topbar-store topbar-store-static" title={`当前店铺：${options[0].name}`}>
        <ShopOutlined />
        <span className="topbar-store-text">{options[0].name}</span>
        <Tag bordered={false} className="topbar-store-platform">
          {options[0].platform_label}
        </Tag>
      </span>
    );
  }

  const pick = (code: string | null) => {
    select(code);
    setOpen(false);
    setNeedle("");
  };

  const panel = (
    <div className="store-panel">
      <Input.Search
        value={needle}
        onChange={(event) => setNeedle(event.target.value)}
        placeholder="搜索店铺名 / 编号"
        allowClear
        size="small"
      />
      <div className="store-panel-list" role="listbox" aria-label="店铺列表">
        <button
          type="button"
          role="option"
          aria-selected={current === null}
          className={`store-panel-item${current === null ? " is-active" : ""}`}
          onClick={() => pick(null)}
        >
          <span className="store-panel-main">
            <span className="store-panel-name">全部店铺</span>
            <span className="store-panel-meta">{options.length} 家可见</span>
          </span>
          {current === null && <CheckOutlined className="store-panel-check" />}
        </button>
        {filtered.map((item) => (
          <button
            key={item.code}
            type="button"
            role="option"
            aria-selected={current?.code === item.code}
            className={`store-panel-item${current?.code === item.code ? " is-active" : ""}`}
            onClick={() => pick(item.code)}
          >
            <span className="store-panel-main">
              <span className="store-panel-name">{item.name}</span>
              <span className="store-panel-meta">
                {item.platform_label} · {item.code}
              </span>
            </span>
            {current?.code === item.code && <CheckOutlined className="store-panel-check" />}
          </button>
        ))}
        {filtered.length === 0 && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的店铺" />}
      </div>
      <Typography.Text type="secondary" className="store-panel-hint">
        只影响商品刊登、平台订单、FBA 与财务结算/报表；其余页面仍按全店汇总。
      </Typography.Text>
    </div>
  );

  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) setNeedle("");
      }}
      trigger="click"
      placement="bottomLeft"
      content={panel}
      overlayClassName="store-popover"
      arrow={false}
    >
      <Button className={`topbar-store${current ? " is-scoped" : ""}`} aria-label="切换店铺">
        <ShopOutlined />
        <span className="topbar-store-text">{current ? current.name : "全部店铺"}</span>
        {current && (
          <Tag bordered={false} className="topbar-store-platform">
            {current.platform_label}
          </Tag>
        )}
        <DownOutlined className="topbar-store-caret" />
      </Button>
    </Popover>
  );
}
