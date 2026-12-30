# Sample upload client

The [upload client](src/uploads/client.py) uses the [HTTP helper](src/uploads/http.py)
to send one request. See the [retry policy](docs/retries.md) for the planned behavior.

Run `python -m pytest` from this directory to exercise the current client.
