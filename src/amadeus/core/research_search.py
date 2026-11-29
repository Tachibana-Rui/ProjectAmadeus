"""Explicit research source scopes and an honest retrieval date for synthesis."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import urlsplit

from amadeus.contracts import Evidence

_SCHOLAR = re.compile(r"谷歌\s*学术|Google\s*Scholar|scholar\.google\.com", re.IGNORECASE)
_SITE = re.compile(r"(?<!\S)-?site:\S+", re.IGNORECASE)
_POSITIVE_SITE = re.compile(r"(?<!\S)site:([a-z0-9.-]+)(?=\s|$)", re.IGNORECASE)
_SHANGHAI = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class ResearchSearchRequest:
    query: str
    scope: str
    as_of: str
    allowed_domains: tuple[str, ...] = ()

    def provenance(self, *, external: bool) -> dict[str, str]:
        metadata = {
            "as_of": self.as_of,
            "timezone": "Asia/Shanghai",
            "scope": self.scope,
            "backend": "deepseek_search" if external else "native_web_search",
        }
        if self.allowed_domains:
            metadata["allowed_domains"] = ", ".join(self.allowed_domains)
        return metadata

    def policy(self, *, external: bool) -> str:
        policy = (
            f"本次科研检索截至 {self.as_of}（Asia/Shanghai）。检索日期不是论文发表日期；"
            "只按来源实际提供的发布日期判断新旧，日期未知则明确标记未知，不能将旧论文冒充最新进展。"
        )
        if self.scope == "google_scholar":
            channel = "DeepSeek Search" if external else "联网搜索工具"
            policy += (
                f"本次通过 {channel} 限定检索 Google Scholar 已索引页面，"
                "不是直接调用 Google Scholar API。只有域名为 scholar.google.com 的网页才是本轮谷歌学术结果；"
                "本地资料如有引用须单独标明来源。若无匹配结果，明确说明未获得谷歌学术来源，不能声称已完成学术检索。"
            )
        elif self.scope == "specified_sites":
            channel = "DeepSeek Search" if external else "联网搜索工具"
            policy += (
                f"本次通过 {channel} 按已确认检索式限定检索以下网站：{', '.join(self.allowed_domains)}。"
                "仅使用这些域名及其子域名返回的网页；这不等于直接调用各网站或会议的专用 API。"
                "本地资料如有引用须单独标明来源；无匹配网页时明确说明来源不足，不能声称检索了其他未提供的网站。"
            )
        return policy


def research_search_request(
    objective: str, queries: list[str], *, at: datetime | None = None
) -> ResearchSearchRequest:
    """Preserve ordinary web behavior; honor explicitly requested Scholar scope."""
    first = queries[0].strip() if queries else ""
    scholar = bool(_SCHOLAR.search(objective) or _SCHOLAR.search(first))
    domains = tuple(dict.fromkeys(
        domain.lower().rstrip(".")
        for domain in _POSITIVE_SITE.findall(first)
        if "." in domain.rstrip(".") and all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label, re.IGNORECASE)
            for label in domain.rstrip(".").split(".")
        )
    ))
    query = objective
    scope = "web"
    if scholar:
        # The confirmed query remains the user's query; strip only scope labels
        # and conflicting site operators. Do not translate or guess the topic.
        terms = _SCHOLAR.sub(" ", _SITE.sub(" ", first or objective))
        terms = " ".join(terms.split()).strip(" ：:，,。.;；") or "research"
        prefix = "site:scholar.google.com "
        query = prefix + terms[: 128 - len(prefix)]
        scope = "google_scholar"
        domains = ("scholar.google.com",)
    elif domains:
        query = first
        scope = "specified_sites"
    timestamp = at or datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        raise ValueError("Research retrieval date requires a timezone")
    return ResearchSearchRequest(
        query=query,
        scope=scope,
        as_of=timestamp.astimezone(_SHANGHAI).date().isoformat(),
        allowed_domains=domains,
    )


def scoped_web_evidence(request: ResearchSearchRequest, items: list[Evidence]) -> list[Evidence]:
    if request.scope not in {"google_scholar", "specified_sites"}:
        return items
    accepted = []
    for item in items:
        try:
            hostname = urlsplit(str(item.metadata.get("url", ""))).hostname or ""
            if request.scope == "google_scholar":
                matches = hostname == "scholar.google.com"
            else:
                hostname = hostname.lower().rstrip(".")
                matches = any(hostname == domain or hostname.endswith("." + domain)
                              for domain in request.allowed_domains)
            if matches:
                accepted.append(item)
        except ValueError:
            continue
    return accepted
