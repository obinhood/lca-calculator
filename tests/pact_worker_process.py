"""The PACT delivery cron entry point in a process of its own. Not a test module: the
two-process tests in test_pact_delivery_row_gone.py run it.

    python -m tests.pact_worker_process <block-host> <started-file> <go-file>

runs `scripts.deliver_pact_events.main` against DATABASE_URL, as cron does, with a fake
transport that never opens a socket and a resolver that answers one public address. Every
token endpoint issues a token and every events endpoint answers 200, except the events
endpoint on <block-host> ("-" for none): there it creates <started-file>, waits for
<go-file>, then answers 302 to a host only that partner's endpoint names. main() prints
its summary line; its return value is this process's exit status.
"""
import json
import os
import sys
import time

from app.services.outbound_http import TransportResponse
from scripts import deliver_pact_events

REDIRECT = "https://redirect-only-{host}/p?tok=x"


class Transport:
    def __init__(self, block_host, started, go):
        self.block_host, self.started, self.go = block_host, started, go

    def post(self, url, *, headers, body, connect_ip):
        host = url.split("/")[2]
        if url.endswith("/auth/token"):
            token = json.dumps({"access_token": "t-" + host, "token_type": "Bearer"})
            return TransportResponse(200, token.encode(), False)
        if host == self.block_host:
            open(self.started, "w").close()
            deadline = time.monotonic() + 60
            while not os.path.exists(self.go) and time.monotonic() < deadline:
                time.sleep(0.05)
            return TransportResponse(302, b"", False,
                                     location=REDIRECT.format(host=host))
        return TransportResponse(200, b"", False)


if __name__ == "__main__":
    block_host, started, go = sys.argv[1:4]
    sys.exit(deliver_pact_events.main(
        [], transport=Transport(block_host, started, go),
        resolver=lambda host, port: ["93.184.216.34"]))
