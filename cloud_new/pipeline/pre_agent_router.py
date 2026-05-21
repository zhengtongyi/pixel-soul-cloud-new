from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PreAgentRouteResult:
    """进入 Agent 前的最小路由结果，只保留 pipeline 实际消费的字段。"""

    should_call_agent: bool
    intent_type: str
    user_text: str
    device_action_hint: str | None = None
    agent_hint: str | None = None
    reason: str | None = None


# 控制词允许短句宽松命中，但必须配合否定保护，避免普通语句被误取消。
_STOP_TEXTS = {
    "别说了",
    "不要说了",
    "不用了",
    "够了",
    "取消",
    "算了",
    "停下",
    "停止",
    "太吵了",
    "有点吵",
    "别吵",
    "别吵了",
    "安静点",
    "声音太大",
    "声音太大了",
    "太大声",
    "太大声了",
    "cancel",
    "stop",
}

_STOP_NEGATION_TEXTS = {
    "不是让你停下",
    "不是叫你停下",
    "先别停下",
    "别停下",
    "不要停下",
    "等会再停下",
    "等会儿再停下",
    "不是让你停止",
    "不是叫你停止",
    "先别停止",
    "别停止",
    "不要停止",
    "等会再停止",
    "等会儿再停止",
}

_END_SESSION_TEXTS = {
    "拜拜",
    "拜拜了",
    "拜拜啦",
    "拜拜咯",
    "拜拜喽",
    "再见",
    "结束对话",
    "退出",
    "先这样",
    "下次聊",
    "bye",
    "goodbye",
}

_DEVICE_ACTION_TEXTS = {
    "上一首": "previous",
    "下一首": "next",
    "大声点": "volume_up",
    "小声点": "volume_down",
    "暂停": "pause",
}

_FEEDBACK_HINTS = {
    "以后回答短一点": "用户希望后续回答更短。",
    "你太吵了": "用户反馈声音或表达太打扰，请降低打扰感。",
    "我不喜欢你一直追问": "用户不喜欢连续追问，请减少追问。",
}

_ROUTE_EDGE_PUNCTUATION = "。！？!?；;，,、."
_ROUTE_DROP_CHARS = set(_ROUTE_EDGE_PUNCTUATION + " \t\r\n")
_SHORT_STOP_MATCH_MAX_CHARS = 5


def route_pre_agent_text(user_text: str) -> PreAgentRouteResult:
    """在调用 Agent 前识别空文本、控制指令和普通用户输入。"""
    normalized = user_text.strip()
    route_text = _strip_route_edge_punctuation(normalized)
    # 空文本不进入 Agent，避免无意义调用和空轮次状态。
    if not route_text:
        return PreAgentRouteResult(
            should_call_agent=False,
            intent_type="empty",
            user_text="",
            reason="empty_text",
        )

    normalized_key = route_text.casefold()
    # 英文控制词忽略大小写，中文仍保持原文精确匹配。
    if normalized_key in _END_SESSION_TEXTS:
        return PreAgentRouteResult(
            should_call_agent=False,
            intent_type="end_session",
            user_text=normalized,
            reason="goodbye_text",
        )

    if _is_stop_text(route_text, normalized_key):
        return PreAgentRouteResult(
            should_call_agent=False,
            intent_type="stop",
            user_text=normalized,
            reason="cancel_text",
        )

    # 设备动作只返回 action hint，由上层决定是否映射到真实设备控制。
    if route_text in _DEVICE_ACTION_TEXTS:
        return PreAgentRouteResult(
            should_call_agent=False,
            intent_type="device_action",
            user_text=normalized,
            device_action_hint=_DEVICE_ACTION_TEXTS[route_text],
            reason="device_action_text",
        )

    # 普通文本继续进入 Agent，可附带轻量行为提示但不在本层保存长期偏好。
    return PreAgentRouteResult(
        should_call_agent=True,
        intent_type="normal",
        user_text=normalized,
        agent_hint=_FEEDBACK_HINTS.get(route_text),
    )


def _strip_route_edge_punctuation(text: str) -> str:
    """只剥离整句首尾标点，其他宽松匹配由 stop 专用规则处理。"""
    return text.strip().strip(_ROUTE_EDGE_PUNCTUATION).strip()


def _is_stop_text(route_text: str, normalized_key: str) -> bool:
    """短句内命中停止词才取消；否定句和较长普通句继续交给 Agent。"""
    compact = _compact_route_text(route_text)
    if not compact:
        return False
    if any(text in compact for text in _STOP_NEGATION_TEXTS):
        return False
    if len(compact) > _SHORT_STOP_MATCH_MAX_CHARS:
        return False
    if normalized_key in _STOP_TEXTS:
        return True
    return any(text in compact for text in _STOP_TEXTS)


def _compact_route_text(text: str) -> str:
    """去掉空白和常见标点，给 ASR 短控制句做稳健匹配。"""
    return "".join(ch for ch in text.casefold() if ch not in _ROUTE_DROP_CHARS)
