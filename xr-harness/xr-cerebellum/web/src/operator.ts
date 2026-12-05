/**
 * 系统操作人员 ID（operator）——进平台即要求填写的归因身份（用户定调）。
 *
 * 全链路语义：创建卡片记 created_by（技术员）、每次 /run 自动附 operator_id
 * （数采场景 = 执行员，专业模式 = 技术员自测归因）。它是「逐次身份」不是
 * 「平台默认」——localStorage 持久、不进 SETTINGS_KEYS、不进卡片文本。
 *
 * 纯 localStorage 工具集：writer = 「生成卡片」对话框署名确认（经 RunForm →
 * App 落盘）；reader = App 启动预填 + 对话框署名预填。执行台的执行人
 * ID 是另一套身份（控制台会话级、选卡前现输一次、换卡沿用不清空、不进本
 * 存储），仅复用这里的白名单 isValidOperatorId——与服务端
 * task_cards._OPERATOR_RE 同源（^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$）。
 */

export const OPERATOR_STORAGE_KEY = 'xr.operatorId';

const OPERATOR_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

/** 操作人员 ID 是否合法（字母数字开头 + . _ -，≤64 字）。 */
export function isValidOperatorId(value: string | null | undefined): value is string {
  return typeof value === 'string' && OPERATOR_RE.test(value.trim());
}

/** 读出已保存的操作人员 ID（未填/非法/存储不可用 → null）。 */
export function loadOperatorId(): string | null {
  try {
    const value = localStorage.getItem(OPERATOR_STORAGE_KEY);
    return isValidOperatorId(value) ? value!.trim() : null;
  } catch {
    // 隐私模式/禁用存储：平台仍可用，只是每次会话要重填。
    return null;
  }
}

/** 保存操作人员 ID；返回是否成功（非法输入拒绝保存）。 */
export function saveOperatorId(value: string): boolean {
  if (!isValidOperatorId(value)) return false;
  try {
    localStorage.setItem(OPERATOR_STORAGE_KEY, value.trim());
    return true;
  } catch {
    return false;
  }
}

/** 清除已保存的操作人员 ID（横幅清空输入时调用；存储不可用时静默）。 */
export function clearOperatorId(): void {
  try {
    localStorage.removeItem(OPERATOR_STORAGE_KEY);
  } catch {
    // 隐私模式/禁用存储：无可清之物。
  }
}
