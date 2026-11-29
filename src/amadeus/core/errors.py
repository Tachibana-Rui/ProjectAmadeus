"""Safe, actionable errors for research lifecycle conflicts."""


class ResearchStateError(ValueError):
    """A state conflict, rather than malformed input or a model failure."""

    MESSAGES = {
        "research_confirmation_required": "请先确认研究计划，再点击“执行证据综合”开始运行。",
        "research_resume_required": "任务已暂停或执行失败。请先点击“继续”，再点击“执行证据综合”重新运行。",
        "research_already_running": "任务正在运行，请等待结果；也可以点击“暂停”或“取消”。",
        "research_already_ready": "计划已就绪，请点击“执行证据综合”开始运行；“继续”用于恢复暂停或失败的任务。",
        "research_already_completed": "任务已完成。若需重新执行，请先重新确认计划，再点击“执行证据综合”。",
        "research_cancelled": "任务已取消。请创建新的科研任务。",
        "research_invalid_transition": "当前任务状态不支持此操作，请刷新任务状态后重试。",
    }

    def __init__(self, code: str):
        self.code = code if code in self.MESSAGES else "research_invalid_transition"
        super().__init__(self.MESSAGES[self.code])


class InsufficientResearchEvidence(ValueError):
    """A valid run that cannot yet produce a literature review."""

    def __init__(self, reason: str, details: dict | None = None):
        self.reason = reason
        self.details = details or {}
        super().__init__(reason)
