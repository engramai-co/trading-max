import type { useCopy } from "../foundation";
import { ASSISTANT_NAME } from "../assistant-settings";

export function spendError(code: string | null | undefined, t: ReturnType<typeof useCopy>) {
  if (code === "model_daily_limit") return t("已达到每日花费上限。", "Daily spend limit reached.");
  if (code === "model_monthly_limit") return t("已达到每月花费上限。", "Monthly spend limit reached.");
  if (code === "model_price_unknown") return t("找不到该模型的价格。", "Pricing is unavailable for this model.");
  if (code === "model_concurrency_limit") return t("同时运行的模型任务已达上限，请稍后重试。", "Concurrent model limit reached. Try again shortly.");
  if (code === "model_rate_limit") return t("每分钟模型调用次数已达上限，请稍后重试。", "Model rate limit reached. Try again in a minute.");
  if (code === "provider_circuit_open") return t("该模型服务暂时熔断，请稍后重试。", "This model provider is temporarily paused. Try again shortly.");
  return undefined;
}

export function errorLabel(code: string, t: ReturnType<typeof useCopy>) {
  const spending = spendError(code, t);
  if (spending) return spending;
  if (code === "assistant_history_unavailable") return t("无法加载已保存的回复。", "Could not load the saved reply.");
  if (code === "assistant_busy" || code === "provider_rate_limited") return t("服务繁忙，稍后重试。", "The service is busy. Try again shortly.");
  if (code === "assistant_consent_required" || code === "assistant_disabled") return t("请在设置中启用 {name} 并确认数据共享。", "Enable {name} and confirm data sharing in Settings.").replace("{name}", ASSISTANT_NAME);
  if (code === "provider_auth_failed" || code === "provider_not_configured") return t("请在设置中检查模型连接。", "Check the model connection in Settings.");
  if (code === "assistant_timeout") return t("解读超时。", "The reading timed out.");
  if (code === "tool_timed_out") return t("数据读取超时，请缩小范围后重试。", "The data lookup timed out. Narrow the scope and try again.");
  if (code === "tool_data_integrity_error") return t("数据完整性校验失败，请刷新快照后重试。", "Data integrity verification failed. Refresh the snapshot and try again.");
  if (code === "tool_selection_expired") return t("当前所选数据已过期，请刷新页面后重试。", "The selected data has expired. Refresh the page and try again.");
  if (code === "tool_operation_unsupported") return t("当前视图不支持这项查询。", "This query is not supported for the current view.");
  if (code === "tool_data_empty") return t("所选范围内暂无已发布数据。", "No published data is available for that selection.");
  if (code === "assistant_limit_reached") return t("这次解读达到了使用上限。", "This reading reached its usage limit.");
  if (code === "assistant_context_too_long") return t("对话超出模型的上下文限制。", "The conversation exceeded the model’s context limit.");
  if (code === "provider_unavailable") return t("模型服务暂不可用。", "The model service is unavailable.");
  if (code === "provider_model_rejected") return t("模型服务拒绝了请求。", "The model service rejected the request.");
  if (code === "provider_content_filtered") return t("模型服务拦截了这条消息。", "The model service filtered the message.");
  if (code === "provider_invalid_output") return t("模型返回的内容不完整。", "The model returned an incomplete result.");
  return t("这次解读未能完成。", "This reading could not be completed.");
}
