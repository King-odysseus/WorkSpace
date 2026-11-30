"""Reading a provider's reply while it is still being written.

The reply arrives as server-sent events carrying fragments of the JSON object
Zuri was asked for. What a reader should see is the text of its "answer" field,
so that is pulled out of the unfinished object as it grows.
"""

import json
import re

BACKSLASH = chr(92)
_ANSWER_START = re.compile(r'"answer"\s*:\s*"')
# A placeholder the stream has only half delivered, such as "[MEMB".
_UNFINISHED_PLACEHOLDER = re.compile(r'\[[A-Z_0-9]*$')


def partial_answer(raw):
    """The readable text so far of a reply that may still be arriving."""
    text = str(raw or '').lstrip()
    if text.startswith('`'):
        text = re.sub(r'^```(?:json)?\s*', '', text)
        if text.startswith('`'):
            return ''
    if not text.startswith('{'):
        return text
    match = _ANSWER_START.search(text)
    if match is None:
        return ''
    index = match.end()
    pieces = []
    while index < len(text) and text[index] != '"':
        size = 1
        if text[index] == BACKSLASH:
            size = 6 if text[index + 1:index + 2] == 'u' else 2
            if index + size > len(text):
                break
        pieces.append(text[index:index + size])
        index += size
    try:
        answer = json.loads('"' + ''.join(pieces) + '"', strict=False)
    except ValueError:
        return ''
    # Half of a two-part character waits for the other half.
    if answer and '\ud800' <= answer[-1] <= '\udbff':
        answer = answer[:-1]
    return answer


def visible_reply(raw, names):
    """`partial_answer` with member placeholders turned back into names."""
    text = _UNFINISHED_PLACEHOLDER.sub('', partial_answer(raw))
    for placeholder, name in names.items():
        text = text.replace(placeholder, name)
    return text


def read_provider_stream(provider, response):
    """Yield the reply's raw text as it grows; return the finished response.

    The return value has the shape of an unstreamed response, so everything
    after the call treats the two alike. A provider that ignores the request to
    stream and answers in one piece is read as exactly that.
    """
    line = response.readline()
    if line and not line.lstrip().startswith((b'data:', b'event:', b':')):
        return json.loads((line + response.read()).decode())
    pieces = []
    usage = {}
    finished = None
    while line:
        text = line.decode('utf-8', 'replace').strip()
        line = response.readline()
        if not text.startswith('data:'):
            continue
        data = text[5:].strip()
        if data == '[DONE]':
            break
        try:
            event = json.loads(data)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get('error'):
            raise ValueError('The provider reported an error part-way through its reply.')
        if provider == 'claude':
            delta = event.get('delta') or {}
            # Plain text, or the input of the reply tool arriving in fragments.
            piece = (delta.get('text') or delta.get('partial_json')) if event.get('type') == 'content_block_delta' else None
            usage.update((event.get('message') or {}).get('usage') or {})
            usage.update(event.get('usage') or {})
            finished = delta.get('stop_reason') or finished
        else:
            choice = (event.get('choices') or [{}])[0]
            piece = (choice.get('delta') or {}).get('content')
            usage = event.get('usage') or usage
            finished = choice.get('finish_reason') or finished
        if piece:
            pieces.append(piece)
            yield ''.join(pieces)
    raw = ''.join(pieces)
    if provider == 'claude':
        return {'content': [{'type': 'text', 'text': raw}], 'stop_reason': finished, 'usage': usage}
    return {'choices': [{'message': {'content': raw}, 'finish_reason': finished}], 'usage': usage}
