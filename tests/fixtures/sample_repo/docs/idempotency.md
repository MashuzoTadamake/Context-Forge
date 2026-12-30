# Upload request safety

## Idempotency key

An upload is a non-idempotent POST. Retry it only when the caller supplied an
idempotency key, and reuse that same key for every attempt.
