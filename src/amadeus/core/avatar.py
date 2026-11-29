"""Small, bounded presentation protocol for avatar expressions and roleplay."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, cast

TouchRegion = Literal["head", "cheek", "shoulder", "hand", "chest"]
AvatarExpression = Literal["neutral", "shy", "angry", "confused", "dazed", "thinking", "happy"]

TOUCH_ACTIONS: dict[TouchRegion, str] = {
    "head": "（我伸出手，摸了摸你的额头。）",
    "cheek": "（我伸出手，轻轻戳了戳你的脸颊。）",
    "shoulder": "（我轻轻拍了拍你的肩膀。）",
    "chest": "（我伸出手，轻碰了一下你的胸前。）",
    # This portrait ends at the torso; the reachable lower side is the sleeve.
    "hand": "（我轻轻拉了拉你的衣袖。）",
}
TOUCH_EXPRESSIONS: dict[TouchRegion, AvatarExpression] = {
    "head": "shy", "cheek": "angry", "shoulder": "confused", "hand": "confused", "chest": "angry",
}
EXPRESSIONS = frozenset({"neutral", "shy", "angry", "confused", "dazed", "thinking", "happy"})
_MOOD_TONES = {
    "shy": "还带着一点不自在，说话少一些，亲近时也留一点余地",
    "angry": "仍有些不快，说话紧一些，顾虑可以直说",
    "confused": "还有些没弄明白，先接住真正没想通的那一处",
    "dazed": "之前的意外还没完全消化，反应可以慢半拍",
    "thinking": "还在琢磨刚才那件事，有关的话就接着想下去",
    "happy": "心情比平常松快，回应可以更轻，也可以接个玩笑",
}


@dataclass(frozen=True)
class RoleplayMood:
    expression: AvatarExpression = "neutral"
    remaining: int = 0

    @classmethod
    def restore(cls, raw: object) -> RoleplayMood:
        if isinstance(raw, dict):
            expression, remaining = raw.get("expression"), raw.get("remaining")
            if isinstance(expression, str) and expression in _MOOD_TONES and type(remaining) is int and 1 <= remaining <= 3:
                return cls(cast(AvatarExpression, expression), remaining)
        return cls()

    def after(self, observed: AvatarExpression | None) -> RoleplayMood:
        if observed is None or observed == "neutral":
            return RoleplayMood(self.expression, self.remaining - 1) if self.remaining > 1 else RoleplayMood()
        if observed != self.expression and self.remaining > 1:
            return RoleplayMood(self.expression, self.remaining - 1)
        return RoleplayMood(observed, 3)

    def prompt(self, *, touch: bool = False) -> str:
        instructions = (
            "\n有前文就接住实际发生的事。日常回应先接对方话里的一个具体地方，"
            "一句够了就停。让态度体现在用词、停顿和取舍上。"
            "有新情况就当下反应，语气可以转变；刚才的情绪可以留下余韵，随后淡下来。"
        )
        if self.remaining:
            instructions += "\n目前的语气参考：" + _MOOD_TONES[self.expression] + "。直接说话，别解释这条标注。"
        if not touch:
            instructions += (
                "\n每轮先输出一个内部表情标记，再直接接台词。"
                "普通接话、换话题或延续原来的语气用 [[mood:keep]]。"
                "刚发生的事明显引起或加深情绪时，选这个反应，例如受到挑衅而恼火可用 [[mood:angry]]。"
                "其他名称为 shy、confused、dazed、thinking、happy、neutral。"
                "标记只有表情名，不写心情分析，不在台词中提及标记。"
            )
        return instructions


def touch_prompt(region: TouchRegion) -> str:
    """This instruction is application owned; no user strings become protocol."""
    return (
        "\n本轮是用户明确点击角色形象发起的日常场景互动，动作是：" + TOUCH_ACTIONS[region]
        + "\n结合已有对话和牧濑红莉栖的性格自然回应这一个动作，不转成科研问答。"
        "不预设恋爱关系，亲近或不满的程度依照上下文；可以表达自己的边界。"
        "这是当前对话中的动作场景，不主动插入身份说明、虚构免责声明或功能介绍。"
        "\n给界面的内部表情控制：回复最开头必须写一个标记 [[emotion:名称]]，名称只能是 "
        "neutral、shy、angry、confused、dazed、thinking、happy 中的一个，选择符合本次台词的情绪。"
        "标记后立即接自然的简体中文第一人称台词，通常一到三句。"
        "标记不是台词，不解释它；不输出JSON、代码块、标题或括号动作旁白。"
        "保持人物语气，不逐字重复用户的动作。"
    )


class AvatarExpressionFilter:
    """Consume only a leading control header before existing output guards.

    Ordinary text starts flowing as soon as it cannot be a header. A truncated
    or malformed header is never shown or saved, including on provider failure.
    The holdback is bounded independently of model output size.
    """

    _maximum = 96

    def __init__(self, fallback: AvatarExpression | None, *, marker: Literal["emotion", "mood"] = "emotion") -> None:
        self.fallback = fallback
        self._opener = "[[" + marker
        self.buffer = ""
        self.expression: AvatarExpression | None = None
        self.resolved = False

    def push(self, value: str, *, final: bool = False) -> tuple[str, AvatarExpression | None]:
        if self.resolved:
            return value, None
        self.buffer += value
        candidate = self.buffer.lstrip("\ufeff \t\r\n")
        if self._opener.startswith(candidate):
            if not final:
                if len(self.buffer) > self._maximum:
                    self.buffer = candidate
                return "", None
            # Partial protocol (including an empty response) is not dialogue.
            return self._resolve("", self.fallback)
        if candidate.startswith(self._opener):
            closing = candidate.find("]]")
            if closing >= 0:
                header = candidate[:closing + 2]
                match = re.fullmatch(re.escape(self._opener) + r":([a-z]+)\]\]", header)
                expression = match.group(1) if match else None
                selected = cast(AvatarExpression, expression) if expression in EXPRESSIONS else self.fallback
                # The set above is closed to model supplied executable values.
                return self._resolve(candidate[closing + 2:].lstrip(" \t\r\n"), selected)
            newline = candidate.find("\n")
            if final and newline >= 0:
                return self._resolve(candidate[newline + 1:], self.fallback)
            if final:
                return self._resolve("", self.fallback)
            if len(candidate) > self._maximum:
                # Continue dropping malformed metadata without retaining it.
                self.buffer = self._opener
            return "", None
        return self._resolve(self.buffer, self.fallback)

    def _resolve(self, text: str, expression: AvatarExpression | None) -> tuple[str, AvatarExpression | None]:
        self.expression = expression
        self.resolved = True
        self.buffer = ""
        return text, expression
