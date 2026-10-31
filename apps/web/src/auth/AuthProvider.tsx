/**
 * 会话上下文。
 *
 * 三个刻意的设计：
 *
 * 1. **不信任 localStorage 里的身份副本**。页面刷新时一定回后端拉一次 `/auth/me`，
 *    这样"账号被停用""权限被改"能在刷新后立刻生效，而不是等用户手动退出。
 * 2. **菜单只由 `permissions` 推导**。任何"我是管理员所以能看"的硬编码判断都会
 *    在权限被调整后变成漏洞，权限清单是唯一事实来源。
 * 3. **401 统一由请求层上报**，这里只负责清状态。反过来做（每个页面各自捕获 401
 *    再跳登录）必然漏掉几处，表现就是"偶发的白屏"。
 */

import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import {
  fetchMe,
  getToken,
  login as apiLogin,
  logout as apiLogout,
  onUnauthorized,
  setActor,
  setRole,
  setToken,
  type Profile,
} from "../api/client";

type AuthState = {
  profile: Profile | null;
  /** 首帧身份校验是否已完成。未完成时既不能渲染登录页也不能渲染主界面，否则会闪。 */
  ready: boolean;
  login: (username: string, password: string, deptCode?: string) => Promise<Profile>;
  signOut: () => Promise<void>;
  /** 权限判定。admin 直接放行，其余按 permissions 清单。 */
  has: (permission: string) => boolean;
  /** 是否至少拥有其中一个权限（菜单分组用） */
  hasAny: (permissions: string[]) => boolean;
  refresh: () => Promise<void>;
};

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [profile, setProfile] = useState<Profile | null>(null);
  const [ready, setReady] = useState(false);

  /** 把身份同步到请求头用的 localStorage（兼容 AUTH_MODE=dev 的本地调试） */
  const syncHeaders = useCallback((next: Profile) => {
    setRole(next.role.code);
    setActor(next.username);
  }, []);

  const clear = useCallback(() => {
    setToken(null);
    setProfile(null);
  }, []);

  // 令牌失效的统一出口。注意不清 localStorage 的历史 trace，
  // 那个是排障用的最后一条线索，登出后仍然有价值。
  useEffect(() => {
    onUnauthorized(() => setProfile(null));
    return () => onUnauthorized(null);
  }, []);

  useEffect(() => {
    let alive = true;
    const token = getToken();
    if (!token) {
      setReady(true);
      return;
    }
    fetchMe()
      .then((response) => {
        if (!alive) return;
        setProfile(response.data);
        syncHeaders(response.data);
      })
      .catch(() => {
        // 令牌过期或账号被停用：静默回到登录页，不用弹窗打断
        if (alive) clear();
      })
      .finally(() => {
        if (alive) setReady(true);
      });
    return () => {
      alive = false;
    };
  }, [clear, syncHeaders]);

  const login = useCallback(
    async (username: string, password: string, deptCode?: string) => {
      const response = await apiLogin(username, password, deptCode);
      setToken(response.data.token);
      setProfile(response.data.profile);
      syncHeaders(response.data.profile);
      return response.data.profile;
    },
    [syncHeaders],
  );

  const signOut = useCallback(async () => {
    try {
      // 服务端把 token_version +1，让这个账号在所有设备上的令牌一起失效。
      // 网络失败也要继续清本地状态——用户点了退出就必须退出。
      await apiLogout();
    } catch {
      /* 忽略：本地清理由 finally 保证 */
    } finally {
      clear();
      // 地址栏必须一起归位。否则下一个人在同一台电脑上登录，会直接落在
      // 上一个人的页面上（比如采购专员的 #p2）——权限过滤能兜住"无权限"，
      // 但兜不住"有权限但不想从这页开始"，而且这种残留很难被察觉。
      if (window.location.hash) {
        window.location.hash = "";
      }
    }
  }, [clear]);

  const refresh = useCallback(async () => {
    const response = await fetchMe();
    setProfile(response.data);
    syncHeaders(response.data);
  }, [syncHeaders]);

  const has = useCallback(
    (permission: string) => {
      if (!profile) return false;
      if (profile.role.code === "admin") return true;
      return profile.permissions.includes(permission);
    },
    [profile],
  );

  const hasAny = useCallback(
    (permissions: string[]) => permissions.some((item) => has(item)),
    [has],
  );

  const value = useMemo<AuthState>(
    () => ({ profile, ready, login, signOut, has, hasAny, refresh }),
    [profile, ready, login, signOut, has, hasAny, refresh],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const context = useContext(AuthContext);
  if (!context) throw new Error("useAuth 必须在 AuthProvider 内使用");
  return context;
}
