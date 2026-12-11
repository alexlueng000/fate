"""Locale instructions for conversational prose, excluding structured analysis."""
from app.i18n import message

_PROSE_CALLERS = {'chat_start', 'chat_send', 'regenerate', 'simplify'}


def localize_prose_messages(messages: list[dict], caller: str) -> list[dict]:
    if caller not in _PROSE_CALLERS and not caller.startswith('liuyao_chat_'):
        return messages
    instruction = message('ai.prose_language')
    result = [dict(item) for item in messages]
    for item in result:
        if item.get('role') == 'system':
            item['content'] = str(item.get('content', '')) + '\n\n' + instruction
            return result
    return [{'role': 'system', 'content': instruction}, *result]
