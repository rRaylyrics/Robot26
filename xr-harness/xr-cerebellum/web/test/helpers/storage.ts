/** 内存版 localStorage（audit finding #12）：node 环境没有真的 localStorage，
 *  存储纪律测试（operator / mode 等）统一经 stubGlobal 注入这份。 */
export function makeStorage(initial: Record<string, string> = {}) {
  const store = new Map(Object.entries(initial));
  return {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => void store.set(key, value),
    removeItem: (key: string) => void store.delete(key),
    clear: () => store.clear(),
  };
}

/** 隐私模式/禁用存储：读写删一律抛错——被测模块需静默降级而不是崩。 */
export function makeBrokenStorage() {
  return {
    getItem: () => {
      throw new Error('denied');
    },
    setItem: () => {
      throw new Error('denied');
    },
    removeItem: () => {
      throw new Error('denied');
    },
  };
}
