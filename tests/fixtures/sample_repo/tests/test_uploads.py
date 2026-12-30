from uploads.client import upload


def test_upload_forwards_body_and_key():
    def send(body: bytes, key: str | None) -> int:
        assert body == b"example"
        assert key == "upload-1"
        return 201

    assert upload(b"example", send, idempotency_key="upload-1") == 201
