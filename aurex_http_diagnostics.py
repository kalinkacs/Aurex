"""Safe JSON response parsing diagnostics without exposing response bodies."""
import json


def status_class(code):
    """Coarse HTTP status class (2xx, 4xx, ...) for the failure receipt."""
    if isinstance(code, int) and 100 <= code <= 599:
        return f"{code // 100}xx"
    return "unknown"


class ReceiptedBody(dict):
    """A decoded JSON object that still knows how it arrived.

    A 200 body is not evidence of a usable model answer. Keeping the transport
    facts (status, content type, byte count) attached to the decoded object is
    what lets a later shape failure earn the same five-field receipt instead of
    dying at a bare KeyError with the byte count left behind.
    """

    receipt = None


def transport_receipt(stage, status, content_type, byte_count):
    """The five safe fields minus the exception category, never the payload."""
    media_type = (content_type or '').split(';', 1)[0].strip() or 'none'
    return {
        'stage': stage,
        'status': status if isinstance(status, int) else 'none',
        'status_class': status_class(status),
        'content_type': media_type,
        'bytes': byte_count if isinstance(byte_count, int) and byte_count >= 0 else 0,
    }


def receipt_message(marker, receipt, category):
    """Render one receipt line, core fields contiguous, category last."""
    return (
        f"{marker} stage={receipt.get('stage', 'none')} "
        f"status={receipt.get('status', 'none')} "
        f"status_class={receipt.get('status_class', 'unknown')} "
        f"content_type={receipt.get('content_type', 'none')} "
        f"bytes={receipt.get('bytes', 0)} type={category}"
    )


def decode_json_response(raw, status, content_type, stage):
    """Decode HTTP JSON; on failure raise the one receipt a run reports.

    The receipt carries only the five safe collaboration-record fields:
    stage, HTTP status (with its class), content type, byte count and the
    redacted exception category. Body bytes, header values and error-text
    content never reach the message.
    """
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        media_type = content_type.split(';', 1)[0].strip()
        raise ValueError(
            f"AUREX_INVALID_JSON status_class={status_class(status)} "
            f"type={type(exc).__name__} stage={stage} status={status} "
            f"content_type={media_type} bytes={len(raw)}"
        ) from exc
    if isinstance(payload, dict):
        receipted = ReceiptedBody(payload)
        receipted.receipt = transport_receipt(
            stage, status, content_type,
            len(raw) if isinstance(raw, (bytes, bytearray)) else 0)
        return receipted
    return payload


def extract_choice_content(payload, stage='model'):
    """Pull the assistant text out of a decoded chat-completions body.

    A 200 that is valid JSON but not the expected shape is still a model-call
    death, so it earns the same one receipt as every other death: the five
    fields carried from the body that actually arrived, never its bytes.
    """
    receipt = getattr(payload, 'receipt', None)
    if not isinstance(receipt, dict):
        receipt = transport_receipt(stage, None, '', 0)
    try:
        content = payload['choices'][0]['message']['content']
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(
            receipt_message('AUREX_EXTRACTION_FAILURE', receipt,
                            type(exc).__name__)
        ) from None
    if not isinstance(content, str):
        raise RuntimeError(
            receipt_message('AUREX_EXTRACTION_FAILURE', receipt,
                            'NonTextContent')
        )
    if not content.strip():
        raise RuntimeError(
            receipt_message('AUREX_EXTRACTION_FAILURE', receipt,
                            'EmptyContent')
        )
    return content
