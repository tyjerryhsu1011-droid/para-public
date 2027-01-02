// 相容層：保留 f1b1061 的匯入與變數掃描介面，底層統一交由 engine_parser.js 處理

import { normalizeEngine } from './engine_core.js';
import {
  countMissingVarsInPrompt,
  detectVariablesFromPrompt,
  parseEngineImportFromMessage,
} from './engine_parser.js';

export function scanVariablesFromPrompt(promptText, existingVars = []) {
  const existing = Array.isArray(existingVars)
    ? normalizeEngine({ enabled: true, vars: existingVars })
    : existingVars;
  return detectVariablesFromPrompt(promptText, existing).addedVars;
}

export function extractInteractiveSetupFromReply(replyText) {
  return parseEngineImportFromMessage(replyText);
}

export {
  countMissingVarsInPrompt,
  detectVariablesFromPrompt,
  parseEngineImportFromMessage,
};
