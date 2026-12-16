import re
from pathlib import Path

import blueye.protocol as bp


def test_protocol_messages_page_lists_every_control_and_request_message():
    """A message added to blueye.protocol has to be sorted into one of the tables of the page."""
    page = (Path(__file__).parent.parent / "docs" / "protocol-messages.md").read_text()
    listed = set(re.findall(r"`(\w+(?:Ctrl|Req))`", page))
    messages = {name for name in dir(bp) if name.endswith(("Ctrl", "Req"))}

    assert messages - listed == set()
    assert listed - messages == set()
