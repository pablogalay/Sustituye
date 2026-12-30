"""Stand-ins of the mail server and of the EducaMadrid sync service, for the end-to-end tests.

    python frontend/tests/e2e/fakes.py <mail port> <sync port>

Both listen on 127.0.0.1 and keep nothing: the messages are read and dropped. The mail server refuses
the messages for an address that contains "falla", so that a failed delivery can be tested. The whole
message, not that recipient alone: every one has a hidden copy to the sender, and smtplib only fails
when nobody is accepted."""
import json
import socketserver
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Mail(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        def say(line: str) -> None: self.wfile.write(f'{line}\r\n'.encode())
        refused = False
        say('220 synthetic')
        while line := self.rfile.readline():
            command = line.decode('utf-8', 'replace').strip().upper()
            if command.startswith('MAIL'): refused = False
            if command.startswith('RCPT') and 'FALLA' in command: refused = True
            if command == 'DATA' and refused: say('554 refused')
            elif command == 'DATA':
                say('354 go on')
                while self.rfile.readline() not in (b'.\r\n', b''): pass
                say('250 dropped')
            elif command == 'QUIT': return say('221 bye')
            else: say('250 ok')


class Sync(BaseHTTPRequestHandler):
    def _answer(self, body) -> None:
        data = json.dumps(body).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def do_POST(self): self._answer({'fetched': 3, 'complete': 2, 'imported': 1, 'pending': 1})
    def do_GET(self): self._answer([{'response_id': '1', 'username': 'sintetico', 'date': '2099-09-07', 'period': '1', 'class_group': 'E2E',
                                     'code': 'teacher_not_found', 'detail': None, 'assignment_ids': []}])
    def log_message(self, *_): pass


def start(mail_port: int, sync_port: int) -> list:
    socketserver.ThreadingTCPServer.allow_reuse_address = socketserver.ThreadingTCPServer.daemon_threads = True
    servers = [socketserver.ThreadingTCPServer(('127.0.0.1', mail_port), Mail), ThreadingHTTPServer(('127.0.0.1', sync_port), Sync)]
    for server in servers: threading.Thread(target=server.serve_forever, daemon=True).start()
    return servers


if __name__ == '__main__':
    start(int(sys.argv[1]), int(sys.argv[2]))
    print('ready', flush=True)
    threading.Event().wait()
