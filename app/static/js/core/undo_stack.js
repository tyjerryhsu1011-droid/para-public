// 純記憶體可撤銷操作堆疊（最多 25 步，鎖定瞬間清零；失敗時保留步驟供重試）

import { toast } from '../ui/toast.js';

const MAX_UNDO_STEPS = 25;
const stack = [];
let busy = false;

export function pushUndo(entry) {
  if (!entry || typeof entry.undo !== 'function') return;
  stack.push(entry);
  if (stack.length > MAX_UNDO_STEPS) {
    stack.shift();
  }
}

export async function performUndo() {
  if (busy || stack.length === 0) return null;
  const top = stack.pop();
  busy = true;
  try {
    await top.undo();
    return top;
  } catch (err) {
    stack.push(top);
    toast(err?.detail || '復原失敗，請再試一次', true);
    return false;
  } finally {
    busy = false;
  }
}

export function clearUndoStack() {
  stack.length = 0;
}
