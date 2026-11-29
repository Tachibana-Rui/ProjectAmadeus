"""Static upstream error categories and user-facing messages."""

ACCOUNT_OVERDUE_MESSAGE = (
    "方舟账号已欠费，模型服务暂停。请在火山引擎控制台充值或结清欠费后重试；现有对话已保留。"
)


def known_error(code: object, fallback: str) -> str:
    if code == "AccountOverdueError":
        return "account_overdue"
    if code == "ToolNotOpen":
        return "web_search_not_enabled"
    return fallback


def model_error_message(code: str, provider: str = "ark") -> str | None:
    if code == "account_overdue":
        return (ACCOUNT_OVERDUE_MESSAGE if provider == "ark" else
                "当前模型服务或中转站账号已欠费，请检查服务账号余额与额度后重试；现有对话已保留。")
    return {
        "research_query_planning_failed": "模型未返回有效的检索规划，尚未生成综述；可重新执行，查询不会用整段需求凑成。",
        "research_source_admission_failed": "模型未通过论文相关性筛选格式检查，尚未将候选网页作为综述证据。",
        "research_sensitive_input": "科研任务包含凭据，请移除后再进行检索。",
        "search_not_configured": "尚未配置独立搜索，请在“记忆与设置 → 独立联网搜索”中填写搜索 Host 和 Key 并启用。",
        "search_authentication": "搜索 API Key 无效或无权限，请检查独立搜索设置；聊天模型 Key 无需在此更换。",
        "search_billing_error": "独立搜索服务余额或额度不足，请检查搜索账号；关闭联网后仍可使用普通对话。",
        "search_forbidden": "独立搜索服务拒绝了请求，请检查搜索权限或网页访问限制。",
        "search_endpoint_unavailable": "当前搜索 Host 不提供所需的 DeepSeek Search/Fetch 接口，请检查独立搜索服务地址。",
        "search_rate_limit": "独立搜索服务请求过于频繁，请稍后重试。",
        "search_upstream": "独立搜索服务暂时不可用，请稍后重试。",
        "search_invalid_request": "独立搜索服务未接受当前请求，请检查搜索 Host 和服务接口兼容性。",
        "search_invalid_response": "独立搜索服务返回格式不正确，未将其作为网页证据使用。",
        "search_response_too_large": "独立搜索服务返回内容过大，请减少搜索结果数或正文页数后重试。",
        "search_timeout": "独立搜索超时，请稍后重试或减少正文补充页数。",
        "search_network": "无法连接独立搜索服务，请检查搜索 API Host 与网络。",
        "search_unavailable": "独立搜索配置正在更新或服务已关闭，请稍后重试。",
        "search_invalid_query": "搜索关键词无效，请填写有效问题。",
        "search_sensitive_input": "问题包含凭据，请移除密钥后再执行联网搜索。",
        "not_configured": "尚未配置模型 API Key，请在“记忆与设置”中填写并保存。",
        "authentication": "模型 API Key 无效或没有访问权限，请检查“记忆与设置”中的 Key 与模型权限。",
        "quota_exceeded": "当前模型服务或中转站的可用额度已用尽，请检查额度后重试。",
        "billing_error": "当前模型服务或中转站余额不足或触及费用限制，请检查账号状态后重试。",
        "model_unavailable": "当前服务不提供这个模型，请在“记忆与设置”中填写中转站支持的模型名称。",
        "context_length_exceeded": "当前模型的上下文长度不足，请减少附件或缩短对话上下文后重试。",
        "output_truncated": "模型输出达到长度上限，结果未完整生成。请缩小问题或任务范围后重试；科研任务也可提高配置中的 research_max_output_tokens 后重新执行。",
        "invalid_output_token_limit": "本次模型输出长度配置无效，请使用 1～8192 之间的整数。",
        "web_search_unsupported": "当前 OpenAI 兼容接口未配置原生联网搜索，请关闭联网选项后继续对话。",
        "configuration_updating": "正在应用模型配置，请稍后再发送消息。",
        "network": "无法连接模型服务，请检查 API Host 与网络后重试。",
        "timeout": "模型服务响应超时，请稍后重试或检查 API Host。",
        "rate_limit": "模型服务请求过于频繁，请稍后重试。",
    }.get(code)
