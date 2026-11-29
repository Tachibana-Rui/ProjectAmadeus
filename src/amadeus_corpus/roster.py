"""Canonical speaker roster and aliases for the Chinese corpus."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Speaker:
    speaker_id: str
    display_name: str
    aliases: tuple[str, ...]
    is_main: bool = True


SPEAKERS: tuple[Speaker, ...] = (
    Speaker(
        "okabe_rintaro",
        "冈部伦太郎",
        ("冈部伦太郎", "凤凰院凶真", "冈部", "冈伦", "凶真"),
    ),
    Speaker(
        "makise_kurisu",
        "牧濑红莉栖",
        ("牧濑红莉栖", "克里斯蒂娜", "红莉栖", "牧濑", "助手"),
    ),
    Speaker(
        "shiina_mayuri",
        "椎名真由理",
        ("椎名真由理", "真由喜☆", "真由姐", "真由理", "真由喜"),
    ),
    Speaker(
        "hashida_itaru",
        "桥田至",
        ("桥田至", "超级黑客", "桶子", "桥田", "至"),
    ),
    Speaker(
        "amane_suzuha",
        "阿万音铃羽",
        ("阿万音铃羽", "打工战士", "打工的姐姐", "铃羽", "小铃"),
    ),
    Speaker(
        "urushibara_luka",
        "漆原琉华",
        ("漆原琉华", "琉华子", "琉华酱", "琉华"),
    ),
    Speaker(
        "faris_nyannyan",
        "菲利丝·喵喵",
        ("菲利丝·喵喵", "秋叶留未穗", "菲利斯", "菲利丝", "留未穗"),
    ),
    Speaker(
        "kiryu_moeka",
        "桐生萌郁",
        ("闪光的指压师", "桐生萌郁", "指压师", "萌郁"),
    ),
    Speaker(
        "tennouji_yuugo",
        "天王寺裕吾",
        ("天王寺裕吾", "Mr.显像管", "显像管店长", "布朗", "店长"),
    ),
    Speaker("tennouji_nae", "天王寺绹", ("天王寺绹", "绹")),
    Speaker("dr_nakabachi", "中钵博士", ("中钵博士", "中钵")),
    Speaker("john_titor", "约翰·提托", ("约翰·提托", "约翰提托", "提托")),
    Speaker("faris_father", "秋叶幸高", ("秋叶幸高", "菲利丝的爸爸", "菲利斯的爸爸")),
    Speaker("mr_4c", "四度", ("４℃", "4℃", "四度")),
    Speaker("female_staff", "女性工作人员", ("工作人员的女性", "女性工作人员"), False),
    Speaker("announcer", "主持人/广播", ("主持人", "司仪", "广播"), False),
    Speaker("shop_clerk", "店员", ("店员",), False),
    Speaker("boy", "男孩", ("男孩子", "小学生", "男孩"), False),
    Speaker("doctor", "医生", ("医生",), False),
    Speaker("police", "警察", ("警察",), False),
)

UNKNOWN_SPEAKER_ID = "unknown"
NARRATOR_SPEAKER_ID = "narrator_okabe"

SPEAKER_BY_ID = {speaker.speaker_id: speaker for speaker in SPEAKERS}
DISPLAY_NAME_BY_ID = {
    **{speaker.speaker_id: speaker.display_name for speaker in SPEAKERS},
    UNKNOWN_SPEAKER_ID: "未知说话人",
    NARRATOR_SPEAKER_ID: "冈部伦太郎（旁白）",
}

# Longest alias wins when aliases overlap, e.g. 牧濑红莉栖 before 红莉栖.
ALIASES: tuple[tuple[str, str], ...] = tuple(
    sorted(
        (
            (alias, speaker.speaker_id)
            for speaker in SPEAKERS
            for alias in speaker.aliases
        ),
        key=lambda item: len(item[0]),
        reverse=True,
    )
)

MAIN_SPEAKER_IDS = frozenset(
    speaker.speaker_id for speaker in SPEAKERS if speaker.is_main
)

