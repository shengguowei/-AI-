/**
 * 外观抽屉：顶栏那个「外观」按钮的全部内容。
 *
 * 三组开关分开是因为它们解决的问题不同：
 * 主题 = 观感（浅/深/科技感），密度 = 一屏能放多少行，宽度 = 大屏上内容散不散。
 * 合在一个"主题"里会让人以为选错一个就得全部重选。
 */
import { BgColorsOutlined, CheckOutlined } from "@ant-design/icons";
import { Button, Divider, Drawer, Segmented, Space, Switch, Tooltip, Typography } from "antd";
import { useState } from "react";
import { DENSITIES, THEMES, WIDTHS, useAppearance } from "../theme";

const { Text } = Typography;

export function AppearanceButton() {
  const [open, setOpen] = useState(false);
  const { theme } = useAppearance();
  // 按钮描边跟随当前主题：切到深色后还是个浅色小方块会显得没生效
  const active = theme !== "classic";
  return (
    <>
      <Tooltip title="外观：主题 / 密度 / 宽度">
        <Button
          type="text"
          size="small"
          className={`topbar-icon-btn${active ? " is-on" : ""}`}
          onClick={() => setOpen(true)}
          icon={<BgColorsOutlined style={{ fontSize: 16 }} />}
          aria-label="外观设置"
        />
      </Tooltip>
      <Drawer title="外观设置" width={372} open={open} onClose={() => setOpen(false)} destroyOnClose={false}>
        <AppearancePanel />
      </Drawer>
    </>
  );
}

export function AppearancePanel() {
  const { theme, density, width, texture, set, reset } = useAppearance();

  return (
    <Space direction="vertical" size={18} style={{ width: "100%" }}>
      <div>
        <Text strong style={{ fontSize: 13 }}>
          主题风格
        </Text>
        <Text type="secondary" style={{ fontSize: 12, display: "block", marginBottom: 10 }}>
          即时生效，按浏览器记住；不影响别人的界面
        </Text>
        <div className="appearance-themes">
          {THEMES.map((item) => (
            <button
              key={item.key}
              type="button"
              className={`appearance-theme${theme === item.key ? " is-active" : ""}`}
              onClick={() => set({ theme: item.key })}
            >
              <span className="appearance-theme-swatch">
                {item.swatch.map((color) => (
                  <i key={color} style={{ background: color }} />
                ))}
              </span>
              <span className="appearance-theme-body">
                <span className="appearance-theme-name">
                  {item.label}
                  {theme === item.key ? <CheckOutlined className="appearance-check" /> : null}
                </span>
                <span className="appearance-theme-desc">{item.desc}</span>
              </span>
            </button>
          ))}
        </div>
      </div>

      <div>
        <Text strong style={{ fontSize: 13 }}>
          界面密度
        </Text>
        <Text type="secondary" style={{ fontSize: 12, display: "block", marginBottom: 8 }}>
          表格行高与卡片内边距，数据多的时候调紧凑
        </Text>
        <Segmented
          block
          value={density}
          onChange={(value) => set({ density: value as typeof density })}
          options={DENSITIES.map((item) => ({ label: item.label, value: item.key }))}
        />
      </div>

      <div>
        <Text strong style={{ fontSize: 13 }}>
          内容宽度
        </Text>
        <Text type="secondary" style={{ fontSize: 12, display: "block", marginBottom: 8 }}>
          {WIDTHS.find((item) => item.key === width)?.hint}
        </Text>
        <Segmented
          block
          value={width}
          onChange={(value) => set({ width: value as typeof width })}
          options={WIDTHS.map((item) => ({ label: item.label, value: item.key }))}
        />
      </div>

      <div>
        <Space style={{ width: "100%", justifyContent: "space-between" }}>
          <div>
            <Text strong style={{ fontSize: 13 }}>
              科技底纹
            </Text>
            <Text type="secondary" style={{ fontSize: 12, display: "block" }}>
              内容区叠一层淡网格，深色主题下更明显
            </Text>
          </div>
          <Switch checked={texture} onChange={(checked) => set({ texture: checked })} size="small" />
        </Space>
      </div>

      <Divider style={{ margin: "4px 0" }} />
      <Space style={{ width: "100%", justifyContent: "space-between" }}>
        <Text type="secondary" style={{ fontSize: 12 }}>
          当前：{THEMES.find((item) => item.key === theme)?.label} ·{" "}
          {DENSITIES.find((item) => item.key === density)?.label} · {WIDTHS.find((item) => item.key === width)?.label}
        </Text>
        <Button size="small" onClick={reset}>
          恢复默认
        </Button>
      </Space>
    </Space>
  );
}
