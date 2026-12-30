# Upload retry policy

Use at most three attempts, including the initial upload.

## Retryable responses

Retry only HTTP 429, 502, 503, and 504. Return other responses immediately.

Required prerequisite: [Idempotency key](idempotency.md#idempotency-key).
