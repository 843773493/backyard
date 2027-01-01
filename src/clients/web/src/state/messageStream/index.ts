// 消息流模块对外唯一入口：保持拆分前的公共契约不变。
export * from "./types";
export { toolUiFromValue, createMessageStreamState, isTerminalStatus, messageStreamProjectionFits, writeMessageStreamCache } from "./state";
export { applyMessageStreamEvent } from "./eventReducer";
export { messageStreamToResponseItems, messageStreamActivityItems } from "./responseProjection";
