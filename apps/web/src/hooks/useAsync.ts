import { useCallback, useEffect, useRef, useState } from "react";

export type AsyncState<T> = {
  data: T | null;
  error: unknown | null;
  loading: boolean;
  /** 手动重拉；出错页面的「重试」按钮直接调它 */
  reload: () => void;
  setData: (next: T) => void;
};

/**
 * 首屏数据加载的统一状态机。
 *
 * 手写 `useEffect + setLoading + catch(message.error)` 时有三个坑是反复出现的：
 * 1. **卸载后 setState**：切页快时 React 报警告，且可能把旧页数据写进新页；
 * 2. **错误丢失**：只 message.error 弹一下，页面仍按「空数据」渲染；
 * 3. **没有重试入口**：出错只能刷新整页，把用户填了一半的表单一起干掉。
 *
 * 这个 hook 把 alive 标记、错误留存、reload 都收进一处。
 */
export function useAsync<T>(factory: () => Promise<T>, deps: unknown[]): AsyncState<T> {
  const [data, setDataState] = useState<T | null>(null);
  const [error, setError] = useState<unknown | null>(null);
  const [loading, setLoading] = useState(true);
  const [nonce, setNonce] = useState(0);
  const aliveRef = useRef(true);
  const factoryRef = useRef(factory);
  factoryRef.current = factory;

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    factoryRef
      .current()
      .then((value) => {
        if (!cancelled && aliveRef.current) setDataState(value);
      })
      .catch((caught) => {
        if (!cancelled && aliveRef.current) setError(caught);
      })
      .finally(() => {
        if (!cancelled && aliveRef.current) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, nonce]);

  const reload = useCallback(() => setNonce((value) => value + 1), []);
  const setData = useCallback((next: T) => setDataState(next), []);

  return { data, error, loading, reload, setData };
}
