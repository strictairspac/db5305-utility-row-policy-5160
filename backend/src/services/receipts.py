"""Self-contained signed receipts for evidence read on the read-only replica.

A receipt is only minted after the signing transaction commits. It carries the
signing sequence, evidence identity, report digest, signer and signing origin,
and is authenticated with HMAC-SHA256. Verification therefore never needs the
primary database: an old receipt keeps proving exactly the original signing even
when the primary is unreachable or a different server has been promoted.

This module deliberately depends on the standard library only so the token
format can be exercised without a database or the application settings.
"""

import base64
import hashlib
import hmac
import json

VERSION = 1
_DIGEST_LENGTH = 64


class ReceiptError(ValueError):
    """The token is not a receipt this service issued, or it was altered."""


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True,
                      allow_nan=False).encode('utf-8')


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=')


def _unb64(text):
    padding = b'=' * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def _keys(secret):
    if isinstance(secret, (list, tuple)):
        keys = [_key(item) for item in secret if item]
    else:
        keys = [_key(secret)]
    if not keys:
        raise ReceiptError('回执校验密钥未配置。')
    return keys


def _key(secret):
    if isinstance(secret, str):
        return secret.encode('utf-8')
    return bytes(secret)


def issue(record, secret):
    """Mint a receipt for a committed signing record.

    ``record`` must come from the committed signing row and provide
    ``evidence_id``, ``run_id``, ``digest``, ``signer``, ``signed_at``,
    ``seq`` and ``origin``.
    """
    body = {
        'v': VERSION,
        'e': int(record['evidence_id']),
        'r': int(record['run_id']),
        'd': record['digest'],
        'g': record['signer'],
        's': record['signed_at'],
        'q': int(record['seq']),
        'o': record['origin'],
    }
    raw = _canonical(body)
    # Mint with the first (current) key; verification accepts the whole list so
    # receipts signed before a rotation keep working.
    tag = hmac.new(_keys(secret)[0], raw, hashlib.sha256).digest()
    return f"{_b64(raw).decode('ascii')}.{_b64(tag).decode('ascii')}"


def verify(token, secret):
    """Return the signed receipt body, or raise ReceiptError.

    ``secret`` may be a single key or a sequence of keys so a rotation during a
    primary switchover keeps older receipts verifiable.
    """
    if not isinstance(token, str) or token.count('.') != 1:
        raise ReceiptError('回执格式不正确。')
    encoded_body, encoded_tag = token.split('.', 1)
    try:
        raw = _unb64(encoded_body.encode('ascii'))
        tag = _unb64(encoded_tag.encode('ascii'))
    except (ValueError, UnicodeEncodeError) as exc:
        raise ReceiptError('回执格式不正确。') from exc
    if not any(hmac.compare_digest(tag, hmac.new(key, raw, hashlib.sha256).digest())
               for key in _keys(secret)):
        raise ReceiptError('回执签名校验失败。')
    try:
        body = json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ReceiptError('回执内容无法解析。') from exc
    if not isinstance(body, dict) or body.get('v') != VERSION:
        raise ReceiptError('回执版本不受支持。')
    required = {'e': int, 'r': int, 'd': str, 'g': str, 's': str, 'q': int, 'o': str}
    for field, kind in required.items():
        value = body.get(field)
        if not isinstance(value, kind) or isinstance(value, bool):
            raise ReceiptError('回执字段不完整。')
    if body['q'] < 1 or body['e'] < 1 or body['r'] < 1:
        raise ReceiptError('回执字段不完整。')
    if len(body['d']) != _DIGEST_LENGTH or any(ch not in '0123456789abcdef' for ch in body['d']):
        raise ReceiptError('回执摘要格式不正确。')
    if not body['g'].strip() or not body['o'].strip() or not body['s'].strip():
        raise ReceiptError('回执字段不完整。')
    return body
