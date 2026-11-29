"""Literature completion requires relevant papers and a source-backed article."""

import re

from amadeus.contracts import Evidence

from .errors import InsufficientResearchEvidence
from .research_retrieval import paper_identity
from .schemas import ResearchOutput
from .research_policy import AcceptanceLevel, review_policy


def independent_research_sources(evidence: list[Evidence]) -> set[str]:
    identities = set()
    for item in evidence:
        if item.source_type not in {"research", "web"}:
            continue
        if item.metadata.get("research_admitted") is not True:
            continue
        if item.source_type == "web" and item.metadata.get("excerpt_kind") not in {
            "page_content", "search_summary",
        }:
            continue
        url = item.metadata.get("url")
        identity = paper_identity(url) if isinstance(url, str) else ""
        identities.add(identity or "source:" + item.source_id)
    return identities


def require_review_sources(evidence: list[Evidence], *, minimum: int | None = None,
                           acceptance_level: AcceptanceLevel = "strict") -> None:
    minimum = review_policy(acceptance_level).minimum_sources if minimum is None else minimum
    count = len(independent_research_sources(evidence))
    if count < minimum:
        raise InsufficientResearchEvidence(
            "通过筛选且可用于正文的独立相关文献不足，尚未生成综述。",
            {"independent_paper_count": count, "minimum_papers": minimum},
        )


def require_review_coverage(evidence: list[Evidence], required_aspects: list[str], *,
                            acceptance_level: AcceptanceLevel = "strict") -> None:
    if not review_policy(acceptance_level).full_coverage:
        return
    def normalized(value: str) -> str:
        return " ".join(value.split()).casefold()

    retained = {normalized(aspect) for item in evidence
                if item.metadata.get("research_admitted") is True
                for aspect in item.metadata.get("research_admission", {}).get("covered_aspects", [])}
    missing = [aspect for aspect in required_aspects if normalized(aspect) not in retained]
    if missing:
        raise InsufficientResearchEvidence(
            "可用于正文的资料未覆盖必要研究方面，尚未生成综述。",
            {"coverage_gaps": missing},
        )


def validate_review_completion(parsed: ResearchOutput, evidence: list[Evidence],
                               required_aspects: list[str] | None = None, *,
                               acceptance_level: AcceptanceLevel = "strict") -> dict:
    policy = review_policy(acceptance_level)
    require_review_sources(evidence, acceptance_level=acceptance_level)
    require_review_coverage(evidence, required_aspects or [], acceptance_level=acceptance_level)
    assessment = parsed.review_assessment
    required = {" ".join(aspect.split()).casefold() for aspect in required_aspects or []}
    missing_required = [aspect for aspect in assessment.missing_aspects
                        if " ".join(aspect.split()).casefold() in required] if assessment else []
    if policy.full_coverage and (assessment is None or not assessment.sufficient or not assessment.covered_aspects
                                or assessment.blocking_gaps or missing_required):
        raise InsufficientResearchEvidence(
            "模型判断现有文献不足以回答原始研究目标，尚未生成可交付综述。",
            {"review_assessment": assessment.model_dump() if assessment else None},
        )
    article = parsed.review
    if article is None:
        raise InsufficientResearchEvidence("未生成具有摘要、分节讨论和结论的综述正文。")
    if len(article.sections) < policy.minimum_sections:
        raise InsufficientResearchEvidence("正文篇幅未达到所选验收档位，请重试或调低验收标准。")
    if policy.full_coverage and (len(article.abstract) < 80 or len(article.conclusion) < 80
                                 or any(len(section.body) < 80 for section in article.sections)):
        raise InsufficientResearchEvidence("正文结构未达到严苛档位的详细程度。")
    allowed = {item.citation_id for item in evidence if item.source_type in {"research", "web"}}
    cited = set(re.findall(r"\[([SW]\d+)\]", article.abstract + article.conclusion)) | set(article.citation_ids)
    for section in article.sections:
        references = set(re.findall(r"\[([SW]\d+)\]", section.body))
        if not references <= allowed or (policy.full_coverage and not references):
            raise InsufficientResearchEvidence("综述分节缺少可解析的文献依据，尚未通过完成检查。")
        cited.update(references)
    supported = [claim for claim in parsed.claims
                 if claim.status in {"fact", "source_conclusion"} and set(claim.citation_ids) & allowed]
    cited_evidence = [item for item in evidence if item.citation_id in cited]
    if len(supported) < policy.minimum_claims or len(independent_research_sources(cited_evidence)) < policy.minimum_sources:
        raise InsufficientResearchEvidence("正文引用未达到所选验收档位的来源数量。")
    return {"passed": True, "acceptance_level": acceptance_level,
            "independent_paper_count": len(independent_research_sources(evidence)),
            "article_cited_papers": len(independent_research_sources(cited_evidence)),
            "supported_claims": len(supported), "covered_aspects": assessment.covered_aspects if assessment else [],
            "factual_entailment": "source_admission_and_citation_checks_not_independent_replication"}
