from .http import Transport, post


def upload(
    body: bytes, send: Transport, *, idempotency_key: str | None = None
) -> int:
    return post(body, send, idempotency_key=idempotency_key)
