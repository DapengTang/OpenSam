import pytest

from im_bridge.work_language import START, parse


@pytest.mark.parametrize(
    ("text", "op", "term"),
    [
        ("帮我整理项目记忆里关于上线计划的待办", "", "上线计划"),
        ("请自动提取项目记忆中关于Alpha-1的待办事项。", "待办", "Alpha-1"),
        ("请帮我自动概括项目记忆《版本发布》的进展", "摘要", "版本发布"),
        ("总结 项目记忆「验收」", "", "验收"),
    ],
)
def test_project_request(text, op, term):
    assert START.match(text)
    result = parse(text)
    assert result.op == op and result.term == term and result.agent == "codex"


@pytest.mark.parametrize(
    "text",
    [
        "请不要自动总结项目记忆《上线》",
        "自动总结项目记忆《上线》吗？",
        "自动总结项目记忆《上线》并发布",
        "自动总结项目记忆《上线》的",
        "自动提取项目记忆《上线》",
        "自动整理项目记忆《  》",
        "把项目记忆《上线》拆成两项：检查",
        "把项目记忆《上线》拆成两项：检查；",
        "解释这句话「自动整理项目记忆《上线》」",
        "怎么配置项目记忆",
    ],
)
def test_no_inferred_permission(text):
    assert parse(text) is None


def test_split_does_not_promote_instructions():
    req = parse("把项目记忆《发布》拆成两项：检查进展；自动总结项目记忆《上线》")
    assert req.op == "" and len(req.titles) == 2
