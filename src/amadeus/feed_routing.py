"""Recognize direct service observations without granting coding authority."""

import re
import unicodedata


def is_feed_query(message: str) -> bool:
    """Current request only; development/admin actions retain their own route."""
    text = unicodedata.normalize("NFKC", message).lower()
    # Mentioning a tool in a negation is not a request to delegate to it.
    executors = r"(?:codex|deepseek[-_ ]?harness|dsh|cline)"
    cleaned = re.sub(r"(?:不要|不用|无需|别|不必|without|don't use)\s*(?:调用|使用|用)?\s*" + executors, "", text)
    if re.search(r"(?:调用|使用|让|交给|用|ask|use|delegate to)\s*" + executors, cleaned):
        return False
    if re.search(r"修复|修改|开发|实现|重构|编写|写个|部署|重启|安装|卸载|封禁|拉黑|解封|删除|关闭|停止|"
                 r"添加|增加|扩展|接入|配置|\b(?:implement|develop|fix|debug|deploy|restart|install|delete|block)\b", cleaned):
        return False
    if re.search(r"计费|收费|价格|教程|文档|原理|是什么|怎么实现|如何实现|\b(?:pricing|documentation|tutorial)\b", text):
        return False
    source = bool(re.search(r"aws|sd2|network[_ -]?stats|message[_ -]?feed|(?<![a-z0-9])feed(?:_get|_list)?(?![a-z0-9])|服务器|主机|已部署服务|在线玩家|在线人数|本月流量|月度流量", text))
    metric = bool(re.search(r"流量|用量|预算|连接数|在线|玩家|人数|状态|数据源|来源|排名|统计|"
                            r"\b(?:traffic|usage|budget|players|online|status|sources|top)\b|feed_(?:get|list)", text))
    request = bool(re.search(r"查|看|目前|现在|当前|本月|月度|多少|哪些|谁|列出|前\s*(?:10|十)|刷新|读取|获取|"
                             r"\b(?:show|list|fetch|refresh|current|monthly|how many|top)\b|feed_(?:get|list)", text))
    return source and metric and request
