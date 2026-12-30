from collections.abc import Callable

Transport = Callable[[bytes, str | None], int]


def post(body: bytes, send: Transport, *, idempotency_key: str | None) -> int:
    return send(body, idempotency_key)
