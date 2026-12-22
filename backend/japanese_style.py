"""Japanese register shared by initial translation and targeted recovery."""
import re
from pathlib import Path


REPORT_TITLE = re.compile(
    r'(?:报告书?|報告書?|规格书|規格書|仕様書|\b(?:report|specification)\b)'
    r'(?:[\s\d._()（）-]|v\d)*$', re.IGNORECASE,
)


def document_register(path, segments):
    title = next((segment.text.strip() for segment in segments if segment.editable and segment.text.strip()), '')
    name = Path(path).stem if path else ''
    return 'plain' if any(len(text) <= 90 and REPORT_TITLE.search(text) for text in (name, title)) else 'polite'


def instruction(register=None):
    # Original application rules informed by humanizer-ja-editor and the JTF
    # Japanese translation style guide, linked in THIRD_PARTY_NOTICES.md.
    register_rule = {
        'plain': '本文件的说明和报告正文统一使用常体（だ・である調）。',
        'polite': '本文件的说明正文统一使用简洁敬体（です・ます調），设备操作指令使用自然的请求或指示语。',
    }.get(register, '按原文的场合和读者选择日语文体，同一段或相连正文统一敬体或常体。')
    return ('\n【日语文体】'+register_rule+
            '标题、界面标签、表格字段和原稿中的短语保留其用途和简洁程度，不加句尾敬语、标点或解释来补成句。引文保留原有语气。'
            '使用自然助词和直接动词，结合上下文省略可明确推知的主语；涉及责任、操作对象或条件时写明。'
            '选用日语技术资料中常见的动宾搭配。语义相同时，优先用「点検します」「調整できます」一类直接表达，减少「点検を実施します」「調整することが可能です」一类迂回措辞。'
            '按原文保留礼貌程度、禁止、义务、建议及不确定性。常体可用简洁的「〜する」「〜する必要がある」，仅在原文明确规定强制义务时用「〜しなければならない」。'
            '条件保留原阈值及开闭边界。「超过」对应「〜を超える」，「至少」对应「〜以上」，「不到」对应「〜未満」，「最多」对应「〜以下」。'
            '日语助数词通常紧跟数字（如「3秒」「2台」）。'
            '保持术语、型号、数字、技术单位、链接和结构边界。')
