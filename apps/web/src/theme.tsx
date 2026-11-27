/**
 * 外观中心：主题 / 密度 / 内容宽度 / 底纹，四件互不干扰的开关。
 *
 * 为什么要做成"可切换"而不是直接换一套皮：
 * 这套系统已经在用，页面里有大量自定义区块（侧栏、工作台卡片、热力图、
 * 登录页渐变）。直接改默认值等于把所有人熟悉的位置重新排一遍；
 * 而做成可切换的皮肤，默认仍是原来的样子，想看科技感的自己切过去。
 *
 * 实现上分两层：
 * 1. antd 组件走 ConfigProvider（换算法 + token），一行覆盖表格、弹窗、表单；
 * 2. 自定义区块走 `data-theme` 上的 CSS 变量与少量覆盖（styles.css 末尾）。
 *    两层的边界就是"是不是 antd 画的"。
 */
import { ConfigProvider, App as AntApp, theme as antdTheme } from "antd";
import zhCN from "antd/locale/zh_CN";
import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";

export type ThemeKey = "classic" | "tech-light" | "tech-dark";
export type Density = "loose" | "normal" | "compact";
export type ContentWidth = "full" | "wide" | "boxed";

export type Appearance = {
  theme: ThemeKey;
  density: Density;
  width: ContentWidth;
  texture: boolean;
};

export const THEMES: { key: ThemeKey; label: string; desc: string; swatch: string[] }[] = [
  {
    key: "classic",
    label: "经典浅色",
    desc: "系统原本的样子，蓝白商务风",
    swatch: ["#ffffff", "#f4f6fa", "#1f5fbf"],
  },
  {
    key: "tech-light",
    label: "科技浅色",
    desc: "浅底 + 网格底纹 + 玻璃卡片，白天也够科技",
    swatch: ["#f7faff", "#e3edff", "#2b6cff"],
  },
  {
    key: "tech-dark",
    label: "科技深色",
    desc: "深空底 + 冷光强调色，适合盯盘与演示",
    swatch: ["#0a1524", "#13223a", "#4c8dff"],
  },
];

export const DENSITIES: { key: Density; label: string }[] = [
  { key: "loose", label: "宽松" },
  { key: "normal", label: "标准" },
  { key: "compact", label: "紧凑" },
];

export const WIDTHS: { key: ContentWidth; label: string; hint: string }[] = [
  { key: "full", label: "通栏", hint: "铺满内容区，表格最宽" },
  { key: "wide", label: "宽屏", hint: "最宽 1560px，超宽屏不散" },
  { key: "boxed", label: "居中", hint: "最宽 1280px，阅读更聚焦" },
];

const STORAGE_KEY = "wh.appearance.v1";

const DEFAULTS: Appearance = { theme: "classic", density: "normal", width: "full", texture: true };

const WIDTH_MAX: Record<ContentWidth, string> = { full: "none", wide: "1560px", boxed: "1280px" };

const DENSITY_TOKENS: Record<Density, { card: number; cellY: number; cellX: number; rowGap: number }> = {
  loose: { card: 22, cellY: 14, cellX: 16, rowGap: 16 },
  normal: { card: 18, cellY: 9, cellX: 12, rowGap: 12 },
  compact: { card: 12, cellY: 6, cellX: 10, rowGap: 8 },
};

function load(): Appearance {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return DEFAULTS;
    const parsed = JSON.parse(raw) as Partial<Appearance>;
    const theme = THEMES.some((item) => item.key === parsed.theme) ? (parsed.theme as ThemeKey) : DEFAULTS.theme;
    const density = DENSITIES.some((item) => item.key === parsed.density)
      ? (parsed.density as Density)
      : DEFAULTS.density;
    const width = WIDTHS.some((item) => item.key === parsed.width) ? (parsed.width as ContentWidth) : DEFAULTS.width;
    return { theme, density, width, texture: parsed.texture ?? DEFAULTS.texture };
  } catch {
    // 存储被清或被写坏时不该白屏：退回默认外观即可
    return DEFAULTS;
  }
}

type Ctx = Appearance & {
  set: (patch: Partial<Appearance>) => void;
  reset: () => void;
};

const AppearanceCtx = createContext<Ctx>({ ...DEFAULTS, set: () => {}, reset: () => {} });

export function useAppearance(): Ctx {
  return useContext(AppearanceCtx);
}

function buildTheme(state: Appearance) {
  const density = DENSITY_TOKENS[state.density];
  const card = { bodyPadding: density.card };
  const table = { cellPaddingBlock: density.cellY, cellPaddingInline: density.cellX };

  if (state.theme === "classic") {
    return {
      token: { colorPrimary: "#1f5fbf", borderRadius: 6, fontSize: 13 },
      components: {
        Layout: { headerBg: "#ffffff", siderBg: "#0f1c2e" },
        Menu: { darkItemBg: "#0f1c2e", darkItemSelectedBg: "#1f5fbf" },
        Card: card,
        Table: table,
      },
    };
  }

  if (state.theme === "tech-light") {
    return {
      token: {
        colorPrimary: "#2b6cff",
        colorInfo: "#2b6cff",
        colorBgLayout: "transparent",
        colorBgContainer: "rgba(255,255,255,0.9)",
        colorBorderSecondary: "#e2ecff",
        borderRadius: 10,
        fontSize: 13,
        boxShadowTertiary: "0 8px 28px rgba(31,95,191,0.10)",
      },
      components: {
        Layout: { headerBg: "rgba(255,255,255,0.86)", siderBg: "#0b1a33" },
        Menu: { darkItemBg: "#0b1a33", darkItemSelectedBg: "#2b6cff" },
        Card: { ...card, headerBg: "transparent" },
        Table: { ...table, headerBg: "#f1f6ff", headerColor: "#3f5a80" },
        Button: { primaryShadow: "0 6px 16px rgba(43,108,255,0.22)" },
      },
    };
  }

  return {
    algorithm: antdTheme.darkAlgorithm,
    token: {
      colorPrimary: "#4c8dff",
      colorInfo: "#4c8dff",
      colorBgBase: "#070d18",
      colorBgLayout: "#070d18",
      colorBgContainer: "#0e1a2d",
      colorBgElevated: "#13223a",
      colorBorder: "#1e3050",
      colorBorderSecondary: "#182740",
      colorText: "#dbe8f8",
      colorTextSecondary: "#8ba6c9",
      colorTextTertiary: "#6b83a3",
      colorFillSecondary: "rgba(76,141,255,0.12)",
      borderRadius: 10,
      fontSize: 13,
    },
    components: {
      Layout: { headerBg: "#0a1524", siderBg: "#08111f", bodyBg: "#070d18" },
      Menu: { darkItemBg: "#08111f", darkItemSelectedBg: "#1c3f7a" },
      Card: { ...card, headerBg: "transparent" },
      Table: {
        ...table,
        headerBg: "#101f36",
        headerColor: "#a8c2e2",
        rowHoverBg: "rgba(76,141,255,0.10)",
        borderColor: "#182740",
      },
      Segmented: { itemSelectedBg: "#1c3661" },
      Modal: { contentBg: "#0e1a2d", headerBg: "#0e1a2d" },
      Drawer: { colorBgElevated: "#0e1a2d" },
    },
  };
}

export function AppearanceProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<Appearance>(load);

  const set = useCallback((patch: Partial<Appearance>) => {
    setState((prev) => {
      const next = { ...prev, ...patch };
      try {
        localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
      } catch {
        // 隐私模式下 localStorage 会抛，外观失效不该影响业务
      }
      return next;
    });
  }, []);

  const reset = useCallback(() => {
    setState(DEFAULTS);
    try {
      localStorage.removeItem(STORAGE_KEY);
    } catch {
      /* 同上 */
    }
  }, []);

  // 主题值挂在 <html> 上，CSS 与画布（ECharts）都能读到，不必给每个组件传 prop
  useEffect(() => {
    const root = document.documentElement;
    root.dataset.theme = state.theme;
    root.dataset.density = state.density;
    root.dataset.width = state.width;
    root.dataset.texture = state.texture ? "on" : "off";
    root.style.setProperty("--wb-content-max", WIDTH_MAX[state.width]);
    root.style.setProperty("--wb-row-gap", `${DENSITY_TOKENS[state.density].rowGap}px`);
  }, [state]);

  const antdConfig = useMemo(() => buildTheme(state), [state]);

  const value = useMemo<Ctx>(() => ({ ...state, set, reset }), [state, set, reset]);

  return (
    <AppearanceCtx.Provider value={value}>
      <ConfigProvider locale={zhCN} theme={antdConfig}>
        <AntApp>{children}</AntApp>
      </ConfigProvider>
    </AppearanceCtx.Provider>
  );
}
