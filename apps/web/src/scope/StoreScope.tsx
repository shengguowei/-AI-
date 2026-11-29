/**
 * 全局店铺范围。
 *
 * 顶栏那个「全部店铺 / 某某店」的切换器，管的就是这里的状态。
 *
 * 四个刻意的设计：
 *
 * 1. **不把 store 从组件树往下传**。`store` 由请求层统一注入（见 `api/client.ts`
 *    的 `withStoreScope`），页面一行都不用改。缺点是隐式，所以只在明确列出的
 *    路径前缀上注入——「所有 GET 都加一个参数、让后端自己忽略」看着省事，
 *    实际会让没接入的页面在切换后毫无变化却没有任何提示。
 * 2. **选择权来自后端，不来自前端**。下拉里能出现哪几家店，完全取决于
 *    `GET /stores/options` 返回什么——它已经按店铺级数据范围过滤过。
 *    前端再按权限二次筛选，就会出现「两端各有一套规则、谁也不知道以谁为准」。
 * 3. **存 localStorage 但每次都要校验**。存的是"上次看的店"，不是"我能看的店"。
 *    店铺被删、被停用、权限被收回，都要在下一次进页面时安静地退回「全部店铺」，
 *    而不是让页面带着一个不存在的 code 去请求、然后拿到 404 或空列表。
 * 4. **只有一家店时不渲染下拉**。能切但只有一项的下拉框是个陷阱：
 *    用户点开发现只有自己这一家，会怀疑是坏了。
 */

import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { App as AntApp } from "antd";
import { fetchData, setActiveStoreCode } from "../api/client";
import { useAuth } from "../auth/AuthProvider";

const STORAGE_KEY = "wh.store-scope";

export type StoreOption = {
  code: string;
  name: string;
  platform: string;
  platform_label: string;
  active: boolean;
};

type OptionsPayload = { items: StoreOption[] };

type StoreScopeState = {
  /** 可切换的店铺（后端已按数据范围过滤，这里不再二次筛） */
  options: StoreOption[];
  /** null = 全部店铺 */
  current: StoreOption | null;
  select: (code: string | null) => void;
  loading: boolean;
  /** 有两家以上才值得给下拉 */
  switchable: boolean;
  /** 当前范围的稳定标识，页面容器拿它当 key 用，切换时强制重挂载并重新取数 */
  scopeKey: string;
  reload: () => void;
};

const StoreScopeContext = createContext<StoreScopeState | null>(null);

function readSaved(): string | null {
  try {
    return localStorage.getItem(STORAGE_KEY);
  } catch {
    // 隐私模式 / 存储被禁用：不记偏好而已，不影响功能
    return null;
  }
}

function writeSaved(code: string | null): void {
  try {
    if (code) localStorage.setItem(STORAGE_KEY, code);
    else localStorage.removeItem(STORAGE_KEY);
  } catch {
    /* 同上，忽略 */
  }
}

export function StoreScopeProvider({ children }: { children: React.ReactNode }) {
  const { profile, has } = useAuth();
  const { message } = AntApp.useApp();
  const allowed = has("store:read");

  const [options, setOptions] = useState<StoreOption[]>([]);
  const [current, setCurrent] = useState<StoreOption | null>(null);
  const [loading, setLoading] = useState(false);
  const [nonce, setNonce] = useState(0);

  // 换账号必须重新拉：上一个人能看的店，下一个人不一定能看。
  // 用 username 而不是 profile 对象当依赖——profile 每次 refresh 都是新对象，
  // 会把「点一下刷新权限」变成一次不必要的重新拉取。
  const who = profile?.username || "";

  useEffect(() => {
    if (!allowed || !who) {
      setOptions([]);
      setCurrent(null);
      setActiveStoreCode(null);
      setLoading(false);
      return;
    }
    let alive = true;
    setLoading(true);
    fetchData<OptionsPayload>("/stores/options")
      .then((payload) => {
        if (!alive) return;
        const list = payload.items ?? [];
        setOptions(list);
        const saved = readSaved();
        const hit = saved ? list.find((item) => item.code === saved && item.active) : undefined;
        if (saved && !hit) {
          // 存的店没了 / 停了 / 被收权：退回全部，并说一句为什么，
          // 否则用户会以为"昨天明明选着 A 店，今天怎么变成全部了"。
          writeSaved(null);
          setCurrent(null);
          message.warning("上次选择的店铺已不可用，已切回全部店铺");
        } else {
          setCurrent(hit ?? null);
        }
      })
      .catch(() => {
        // 拉不到店铺列表不该挡住整个系统：切换器不显示，页面按全店口径工作。
        // 这里不弹错——`GET /stores/options` 失败通常意味着后端在重启，
        // 页面自己的错误提示已经足够。
        if (alive) setOptions([]);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
    // message 是 antd 的稳定引用，不放进依赖避免重复拉取
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [allowed, who, nonce]);

  // 状态 → 请求层。放在 effect 里而不是 select 里，是为了让「从 localStorage
  // 恢复」和「用户点选」走同一条路，只有一处需要维护。
  useEffect(() => {
    setActiveStoreCode(current?.code ?? null);
  }, [current]);

  // 登出时清掉注入值，避免下一个账号在首帧（options 还没回来）就用上一个人的店号请求。
  useEffect(() => {
    if (!who) setActiveStoreCode(null);
  }, [who]);

  const select = useCallback(
    (code: string | null) => {
      if (!code) {
        setCurrent(null);
        writeSaved(null);
        return;
      }
      const hit = options.find((item) => item.code === code) ?? null;
      if (!hit) return;
      setCurrent(hit);
      writeSaved(hit.code);
      message.success(`已切换到 ${hit.name}`, 1.2);
    },
    [options, message],
  );

  const reload = useCallback(() => setNonce((value) => value + 1), []);

  const value = useMemo<StoreScopeState>(
    () => ({
      options,
      current,
      select,
      loading,
      switchable: options.length > 1,
      scopeKey: current?.code ?? "all",
      reload,
    }),
    [options, current, select, loading, reload],
  );

  return <StoreScopeContext.Provider value={value}>{children}</StoreScopeContext.Provider>;
}

export function useStoreScope(): StoreScopeState {
  const context = useContext(StoreScopeContext);
  if (!context) throw new Error("useStoreScope 必须在 StoreScopeProvider 内使用");
  return context;
}
