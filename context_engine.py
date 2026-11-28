"""Select bounded original-source references; never treat a generated translation as fact."""
import hashlib
import json
import re

CONTEXT_VERSION = 'source-context-v1'
BACKGROUND_TASK = 'Please translate the following text into Vietnamese, taking the provided background information into consideration. Output only the translation.'

def source_text(value):
    if isinstance(value, dict):
        if value.get('keep_original') or value.get('context_exclude') or (value.get('ocr_unresolved') and not value.get('manual')):
            return ''
        value = value.get('source', '')
    return re.sub(r'\s+', ' ', value).strip() if isinstance(value, str) else ''

def select_references(prior, following, target, memory=()):
    before = [source_text(item) for item in (prior or [])]
    before = [text for text in before if text and len(text) <= 600][-3:]
    after = [source_text(item) for item in (following or [])]
    after = [text for text in after if text and len(text) <= 600][:2]
    tokens = set(re.findall(r'[\w]{3,}', target.casefold()))
    related = []
    for item in reversed(list(memory or [])):
        text = source_text(item)
        if not text or len(text) > 600 or text in before or text in after or text == target: continue
        words = set(re.findall(r'[\w]{3,}', text.casefold()))
        # Conservative surface retrieval; no invented speaker/event extraction.
        if tokens & words:
            related.append({'text': text, 'chapter_id': item.get('chapter_id'), 'page_id': item.get('page_id'),
                            'group_id': item.get('group_id'), 'source_hash': item.get('source_hash')})
            if len(related) == 2: break
    return before, after, related

def build_context(user, legacy_instruction, token_count, budget=512):
    target = user['dialogues'][0]['text']
    packet = user.get('context_packet') or {}
    before, after, related = select_references(user.get('context'), user.get('following_dialogues'), target, packet.get('memory'))
    # Facts are explicit user notes. No model-written history is silently promoted.
    facts = [f['text'] for f in packet.get('facts', []) if f.get('kind') == 'user_confirmed' and isinstance(f.get('text'), str)]
    role = packet.get('roles', {}).get(user.get('context_id'))
    role_text = ''
    if role and (role.get('speaker') or role.get('listener')):
        role_text = 'Confirmed address for this source: ' + '; '.join(
            text for text in [f'speaker refers to self as {role["speaker"]}' if role.get('speaker') else '',
                              f'speaker addresses listener as {role["listener"]}' if role.get('listener') else '']) + '. Preserve the source meaning.'
    # Priority: existing glossary/confirmed addressing, then nearby source, then memory.
    base = [part for part in [legacy_instruction, role_text] if part]
    def render():
        parts = list(base)
        if facts: parts.append('Reader-confirmed background:\n' + '\n'.join(facts))
        if before: parts.append('Previous dialogue (reference only):\n' + '\n'.join(before))
        if after: parts.append('Following dialogue (reference only):\n' + '\n'.join(after))
        if related: parts.append('Earlier source (reference only):\n' + '\n'.join(item['text'] for item in related))
        return '\n'.join(parts)
    omitted = 0
    while token_count(render()) > budget:
        if related: related.pop()
        elif facts: facts.pop()
        elif len(before) > 1: before.pop(0)
        elif after: after.pop()
        elif before: before.pop()
        else: break  # Do not cut confirmed glossary/addressing into incomplete instructions.
        omitted += 1
    context = render()
    return {'text': context, 'before': before, 'after': after, 'facts': facts, 'role': role if role_text else None,
            'memory': related, 'omitted': omitted, 'tokens': token_count(context), 'version': CONTEXT_VERSION,
            'fingerprint': hashlib.sha256(context.encode()).hexdigest()}

def background_messages(context, source):
    return [{'role': 'user', 'content': '[Background Information]\n' + context + '\n\n' + BACKGROUND_TASK + '\n\n[Source Text]\n' + source}]

def obvious_leakage(value, source, snapshot):
    if any(marker in value for marker in ('Previous dialogue', 'Following dialogue', 'Reader-confirmed', 'Earlier source', 'Confirmed address')):
        return True
    # Only exact sufficiently long copies of ORIGINAL reference text. No semantic overclaims.
    for text in snapshot.get('before', []) + snapshot.get('after', []):
        if len(text) >= 16 and text != source and text.casefold() in value.casefold(): return True
    return False

def fingerprint(packet):
    return hashlib.sha256(json.dumps(packet, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
