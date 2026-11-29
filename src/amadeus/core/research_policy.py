"""Three user-selected review depths; citation integrity applies to every depth."""

from dataclasses import dataclass
from typing import Literal

AcceptanceLevel = Literal["loose", "moderate", "strict"]


@dataclass(frozen=True)
class ReviewPolicy:
    level: AcceptanceLevel
    minimum_sources: int
    minimum_relevance: float
    full_coverage: bool
    minimum_sections: int
    minimum_claims: int
    instruction: str


POLICIES = {
    "loose": ReviewPolicy("loose", 1, 0.0, False, 1, 0,
        "宽松：帮助用户建立大致认识。有一条相关资料即可先产出易懂概览，允许借助通用知识解释概念；"
        "文献报告与一般解释要区分。未覆盖的方法、全文或统一基准列为局限，不因这些缺口拒绝输出。"
        "不要求覆盖所有方向、置信分数、每节引用或固定结论数量。"),
    "moderate": ReviewPolicy("moderate", 2, 0.4, False, 2, 1,
        "中等：用至少两篇相关资料组织主要方法与基本比较，允许覆盖不全，明确列出未覆盖部分与不确定性。"
        "不因缺少统一基准或穷尽式覆盖拒绝输出，至少两节正文。"),
    "strict": ReviewPolicy("strict", 3, 0.7, True, 3, 2,
        "严苛：至少三篇独立相关论文，覆盖必要研究方面，通过模型充分性判断。"
        "至少三节正文，每节带真实引用，并有至少两条来源结论；必要证据不足时停止生成。"),
}


def review_policy(level: str) -> ReviewPolicy:
    if level not in POLICIES:
        raise ValueError("Invalid research acceptance level")
    return POLICIES[level]
