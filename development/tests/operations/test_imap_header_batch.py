"""Count header fetches through imaplib with a synthetic loopback mailbox."""

import imaplib
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Thread

import pytest

from eva.operations.mcp_plugins import vault_protocols
from tests.operations.test_vault_imap_read import _Vault


@pytest.mark.parametrize("operation", ["inbox_summary", "search"])
def test_reads_recent_headers_in_order_against_loopback(monkeypatch, operation):
    commands = []
    missing = empty = False
    fixture_uids = list(range(71, 79))

    class Mailbox(StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"* OK fixture ready\r\n")
            while line := self.rfile.readline():
                tag, _, command = line.strip().partition(b" ")
                commands.append(command)
                match command.split(maxsplit=2)[:2]:
                    case [b"CAPABILITY"]:
                        self.wfile.write(b"* CAPABILITY IMAP4rev1\r\n")
                    case [b"LOGIN", _]:
                        pass
                    case [b"EXAMINE", b"INBOX"]:
                        self.wfile.write(b"* 8 EXISTS\r\n* OK [UIDVALIDITY 28] fixture\r\n")
                    case [b"UID", b"SEARCH"]:
                        result = b"71 74" if command.endswith(b"UNSEEN") else b"70 71 72 73 74 75 76 77 78"
                        if empty and not command.endswith(b"UNSEEN"):
                            result = b""
                        self.wfile.write(b"* SEARCH " + result + b"\r\n")
                    case [b"UID", b"FETCH"]:
                        uid_set, query = command.split(maxsplit=3)[2:]
                        assert query == b"(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])"
                        # Report ascending regardless of requested order, with UID
                        # after the literal on even rows like some real servers.
                        for uid in sorted(int(part) for part in uid_set.split(b",")):
                            if missing and uid == 75:
                                continue
                            head = f"From: Sender <sender@example.test>\r\nSubject: Topic {uid}\r\n\r\n".encode()
                            lead = f"* {uid - 69} FETCH (".encode()
                            prefix = f"UID {uid} ".encode() if uid % 2 else b""
                            tail = b")" if uid % 2 else f" UID {uid})".encode()
                            descriptor = f"BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {{{len(head)}}}\r\n".encode()
                            self.wfile.write(lead + prefix + descriptor + head + tail + b"\r\n")
                    case [b"LOGOUT"]:
                        self.wfile.write(b"* BYE fixture\r\n" + tag + b" OK logout\r\n")
                        return
                    case _:
                        self.wfile.write(tag + b" BAD unexpected fixture command\r\n")
                        return
                self.wfile.write(tag + b" OK fixture\r\n")

    # Only the test transport is plain TCP. imaplib still parses the actual
    # IMAP exchanges; production still uses IMAP4_SSL with the same settings.
    monkeypatch.setattr(vault_protocols.imaplib, "IMAP4_SSL", imaplib.IMAP4)
    with ThreadingTCPServer(("127.0.0.1", 0), Mailbox) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        vault = _Vault()
        cfg = {"base_url": f"imaps://127.0.0.1:{server.server_address[1]}"}
        args = {"limit": 8} if operation == "inbox_summary" else {"limit": 8, "query": "Topic"}
        try:
            out = vault._exec_email("personal", cfg, operation, args)
            expected = [{"uid": str(uid), "uidvalidity": "28", "unread": uid in {71, 74},
                         "from": "Sender <sender@example.test>", "subject": f"Topic {uid}"}
                        for uid in reversed(fixture_uids)]
            assert out["ok"] and out["unread_count"] == 2 and out["recent_messages"] == expected
            fetches = [c for c in commands if c.startswith(b"UID FETCH")]
            print("Actual IMAP FETCH commands:", len(fetches))
            assert len(fetches) == 1
            if operation == "search":
                assert out["matches_truncated"] is True
            assert b"EXAMINE INBOX" in commands
            missing = True
            with pytest.raises(ValueError, match="precieze bericht"):
                vault._exec_email("personal", cfg, operation, args)
            empty = True
            commands.clear()
            assert vault._exec_email("personal", cfg, operation, args)["recent_messages"] == []
            assert not any(c.startswith(b"UID FETCH") for c in commands)
        finally:
            server.shutdown()
            worker.join(3)
