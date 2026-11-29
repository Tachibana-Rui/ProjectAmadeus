"""Readable research exports using only stored, verified citation destinations."""

from __future__ import annotations

from html import escape
import re
from typing import Any
from urllib.parse import urlsplit

_LINK = re.compile(r"!?\[([^\]\n]*)\]\(([^)\n]*)\)")
_URL = re.compile(r"https?://[^\s<>\"\)\]]+", re.IGNORECASE)
_REFERENCE_DEFINITION = re.compile(r"(?m)^\s{0,3}\[[^\]\n]+\]:\s*.*$")
_CLAIM_LABELS = {
    "fact": "事实", "source_conclusion": "来源结论", "inference": "推断",
    "hypothesis": "待验证假设", "unknown": "尚未确定",
}
_INCOMPLETE = {"needs_sources", "evidence_insufficient", "insufficient_evidence"}


def _url(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if any(character.isspace() or ord(character) < 32 for character in value):
        return None
    if any(character in value for character in '<>"\\'):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            return None
        _ = parsed.port
    except ValueError:
        return None
    return value


def _sources(result: dict[str, Any]) -> list[dict[str, str]]:
    sources = []
    seen = set()
    for source in result.get("citations", []):
        if not isinstance(source, dict):
            continue
        identifier = str(source.get("citation_id", ""))
        if not identifier or identifier in seen:
            continue
        seen.add(identifier)
        metadata = source.get("metadata", {})
        metadata = metadata if isinstance(metadata, dict) else {}
        sources.append({
            "id": identifier,
            "title": str(source.get("title") or metadata.get("title") or identifier),
            "url": _url(metadata.get("url")) or "",
            "year": str(metadata.get("year") or ""),
        })
    return sources


def _text(value: Any, allowed_urls: set[str]) -> str:
    """Keep prose, citations and tables; generated link destinations are not evidence."""
    value = value if isinstance(value, str) else str(value or "")
    value = _REFERENCE_DEFINITION.sub("", value)
    value = _LINK.sub(lambda match: match.group(1), value)
    value = _URL.sub(
        lambda match: match.group(0) if match.group(0).rstrip(".,;，。；") in allowed_urls
        else "（未核验链接已省略）", value,
    )
    return value.strip()


def _document(task: dict[str, Any]) -> tuple[str, list[tuple[str, Any]], list[dict[str, str]]]:
    result = task.get("result")
    result = result if isinstance(result, dict) else {}
    sources = _sources(result)
    urls = {source["url"] for source in sources if source["url"]}
    review = result.get("review")
    review = review if isinstance(review, dict) else {}
    title = _text(review.get("title") or task.get("objective") or "科研综述", urls)
    blocks: list[tuple[str, Any]] = []
    if task.get("status") in _INCOMPLETE:
        blocks.append(("paragraph", "状态：资料不足，尚未完成综述。以下为检索诊断，不作为已完成的研究成果。"))
    elif task.get("status") not in {"completed", None}:
        blocks.append(("paragraph", "任务尚未完成。"))
    if not result:
        message = task.get("error", {})
        blocks.append(("paragraph", _text(
            message.get("message", "当前没有可导出的科研正文。") if isinstance(message, dict)
            else "当前没有可导出的科研正文。", urls,
        )))
    else:
        abstract = _text(review.get("abstract") or result.get("summary"), urls)
        if abstract:
            blocks.extend([("heading", "摘要"), ("paragraph", abstract)])
        for section in review.get("sections", []):
            if isinstance(section, dict):
                heading = _text(section.get("heading") or "研究讨论", urls)
                body = _text(section.get("body"), urls)
                if body:
                    blocks.extend([("heading", heading), ("paragraph", body)])
        conclusion = _text(review.get("conclusion"), urls)
        if conclusion:
            blocks.extend([("heading", "结论"), ("paragraph", conclusion)])
        claims = result.get("claims", [])
        for status, label in _CLAIM_LABELS.items():
            selected = []
            for claim in claims:
                if not isinstance(claim, dict) or claim.get("status") != status:
                    continue
                text = _text(claim.get("text"), urls)
                ids = [str(value) for value in claim.get("citation_ids", [])
                       if any(source["id"] == value for source in sources)]
                if ids:
                    text += " " + " ".join("[" + value + "]" for value in ids)
                if text:
                    selected.append(text)
            if selected:
                blocks.extend([("heading", label + "与证据"), ("list", selected)])
        for key, label in [("conflicts", "分歧与冲突"), ("limitations", "局限"),
                           ("open_questions", "后续研究问题")]:
            values = [_text(value, urls) for value in result.get(key, []) if value]
            if values:
                blocks.extend([("heading", label), ("list", values)])
        if result.get("analysis"):
            # Preserve numerical results in legacy analysis exports without presenting JSON as the article.
            analysis = result["analysis"]
            values = analysis.get("result", {}) if isinstance(analysis, dict) else {}
            if isinstance(values, dict) and values:
                blocks.extend([("heading", "分析结果"),
                               ("list", [f"{key}：{value}" for key, value in values.items()])])
    return title, blocks, sources


def research_markdown(task: dict[str, Any]) -> str:
    """Return a self-contained UTF-8 article, not an application state dump."""
    title, blocks, sources = _document(task)
    title = title.replace("\n", " ").replace("\r", " ")
    output = ["# " + escape(title, quote=False), ""]
    for kind, value in blocks:
        if kind == "heading":
            output.extend(["## " + escape(str(value).replace("\n", " "), quote=False), ""])
        elif kind == "list":
            output.extend("- " + escape(str(item), quote=False) for item in value)
            output.append("")
        else:
            output.extend([escape(str(value), quote=False), ""])
    if sources:
        output.extend(["## 参考文献", ""])
        for source in sources:
            label = source["id"] + " · " + source["title"]
            label = escape(label, quote=False).replace("[", "\\[").replace("]", "\\]")
            link = f"[{label}](<{source['url']}>)" if source["url"] else label
            output.append("- " + link + ("（" + escape(source["year"], quote=False) + "）" if source["year"] else ""))
        output.append("")
    return "\n".join(output).rstrip() + "\n"


def research_html(task: dict[str, Any]) -> str:
    """Return printable standalone HTML; only stored source URLs become active links."""
    title, blocks, sources = _document(task)
    output = ["<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
              '<meta name="viewport" content="width=device-width,initial-scale=1">',
              '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
              "style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\">",
              "<title>" + escape(title) + "</title>",
              "<style>body{max-width:52rem;margin:3rem auto;padding:0 1.25rem;color:#182326;"
              "font:17px/1.9 system-ui,sans-serif}h1,h2{line-height:1.4}p,li{white-space:pre-wrap;"
              "overflow-wrap:anywhere}a{color:#126b68}h2{margin-top:2rem}@media print{body{margin:0;"
              "max-width:none}a{color:inherit}h2{break-after:avoid}}</style></head><body><article>",
              "<h1>" + escape(title) + "</h1>"]
    for kind, value in blocks:
        if kind == "heading":
            output.append("<h2>" + escape(str(value)) + "</h2>")
        elif kind == "list":
            output.append("<ul>" + "".join("<li>" + escape(str(item)) + "</li>" for item in value) + "</ul>")
        else:
            output.append("<p>" + escape(str(value)) + "</p>")
    if sources:
        output.append("<h2>参考文献</h2><ul>")
        for source in sources:
            label = escape(source["id"] + " · " + source["title"])
            if source["url"]:
                label = ('<a href="' + escape(source["url"], quote=True)
                         + '" rel="noopener noreferrer">' + label + "</a>")
            output.append("<li>" + label + ("（" + escape(source["year"]) + "）" if source["year"] else "")
                          + "</li>")
        output.append("</ul>")
    output.append("</article></body></html>")
    return "\n".join(output) + "\n"
