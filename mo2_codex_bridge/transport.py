"""Qt-native HTTP listener. It stays responsive in MO2's installer event loops."""
from dataclasses import dataclass, field
import hmac
import json
import math
import time

from PyQt6.QtCore import QTimer
from PyQt6.QtNetwork import QHostAddress, QTcpServer

from .common import MAX_REQUEST_BYTES, RemovedActionError
from .job_store import SubmissionQueueFull, WritePermissionDenied


_MAX_CONNECTIONS = 16
_SOCKET_READ_BUFFER = 64 * 1024
_MAX_HEADER_BYTES = 16 * 1024
_HEADER_END = b'\r\n\r\n'
_CONNECTION_SECONDS = 5


@dataclass(slots=True)
class _Request:
    deadline: float
    buffer: bytearray | None = field(default_factory=bytearray)
    head: tuple[str, str, int] | None = None


class LocalTransport:
    def __init__(self, owner, parent):
        self.owner = owner
        self.server = QTcpServer(parent)
        self.connections = {}
        self.expiry_timer = None
        try:
            self.expiry_timer = QTimer(self.server)
            self.expiry_timer.setSingleShot(True)
            self.expiry_timer.timeout.connect(self.expire)
            self.server.setMaxPendingConnections(_MAX_CONNECTIONS)
            self.server.newConnection.connect(self.accept)
            if not self.server.listen(QHostAddress('127.0.0.1'), 0):
                raise RuntimeError(self.server.errorString())
            self.server_port = self.server.serverPort()
        except BaseException:
            self.close()
            raise

    def accept(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            if socket is None:
                return
            if len(self.connections) >= _MAX_CONNECTIONS:
                socket.abort()
                socket.deleteLater()
                continue
            socket.setReadBufferSize(_SOCKET_READ_BUFFER)
            self.connections[socket] = _Request(time.monotonic() + _CONNECTION_SECONDS)
            socket.readyRead.connect(lambda s=socket: self.receive(s))
            socket.disconnected.connect(lambda s=socket: self.close_socket(s))
            if not self.expiry_timer.isActive():
                self._schedule_expiry()
            if socket.bytesAvailable():
                self.receive(socket)

    def _schedule_expiry(self):
        if self.connections:
            deadline = min(request.deadline for request in self.connections.values())
            self.expiry_timer.start(max(1, math.ceil((deadline - time.monotonic()) * 1000)))

    def expire(self):
        now = time.monotonic()
        for socket, request in list(self.connections.items()):
            if request.deadline <= now:
                self._abort(socket)
        self._schedule_expiry()

    def close_socket(self, socket):
        if self.connections.pop(socket, None) is not None:
            if not self.connections:
                self.expiry_timer.stop()
            socket.deleteLater()

    def _abort(self, socket):
        if socket in self.connections:
            # Drop Python state even when Qt does not emit disconnected.
            self.close_socket(socket)
            socket.abort()

    def respond(self, socket, code, value):
        request = self.connections.get(socket)
        if request is None:
            return
        request.buffer = None
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        title = {200: 'OK', 202: 'Accepted', 400: 'Bad Request', 403: 'Forbidden',
                 404: 'Not Found', 410: 'Gone', 503: 'Service Unavailable'}.get(code, 'Error')
        header = (f'HTTP/1.1 {code} {title}\r\nContent-Type: application/json; charset=utf-8\r\n'
                  f'Content-Length: {len(body)}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n').encode('ascii')
        socket.write(header + body)
        socket.disconnectFromHost()

    @staticmethod
    def _read_into(socket, buffer, limit):
        available = min(limit - len(buffer), socket.bytesAvailable())
        if available > 0:
            buffer.extend(bytes(socket.read(available)))

    def _read_head(self, socket, buffer):
        wire_limit = _MAX_HEADER_BYTES + len(_HEADER_END)
        self._read_into(socket, buffer, wire_limit)
        end = buffer.find(_HEADER_END)
        if end == -1:
            if len(buffer) == wire_limit:
                self.respond(socket, 400, {'error': 'Headers too large'})
            return
        rows = bytes(buffer[:end]).decode('iso-8859-1').split('\r\n')
        method, route, _protocol = rows[0].split(' ')
        headers = {}
        for row in rows[1:]:
            key, value = row.split(':', 1)
            key = key.strip().lower()
            if key in headers:
                raise ValueError('Duplicate headers are not accepted')
            headers[key] = value.strip()
        if (headers.get('host') != '127.0.0.1:' + str(self.server_port)
                or 'origin' in headers
                or not hmac.compare_digest(headers.get('authorization', ''), 'Bearer ' + self.owner.token)):
            self.respond(socket, 403, {'error': 'Unauthorized local request'})
            return
        if 'transfer-encoding' in headers:
            raise ValueError('Chunked requests are not accepted')
        size = int(headers.get('content-length', '0'))
        if not 0 <= size <= MAX_REQUEST_BYTES:
            raise ValueError('Request too large')
        if not (method == 'GET' and route.startswith('/jobs/')) and (
                method != 'POST' or route != '/rpc'
                or headers.get('content-type', '').split(';')[0] != 'application/json'):
            raise ValueError('Use the JSON RPC endpoint')
        del buffer[:end + len(_HEADER_END)]
        return method, route, size

    def receive(self, socket):
        connection = self.connections.get(socket)
        if connection is None or connection.buffer is None:
            return
        buffer = connection.buffer
        try:
            if connection.head is None:
                connection.head = self._read_head(socket, buffer)
                if connection.head is None:
                    return
            method, route, size = connection.head
            self._read_into(socket, buffer, size)
            if len(buffer) < size:
                return
            # Qt can deliver another read while native installer handling pumps
            # events. Claim this connection's single request before dispatch.
            connection.buffer = None
            if method == 'GET':
                result = self.owner.get_job(route[len('/jobs/'):])
                return self.respond(socket, 200 if result else 404, result or {
                    'error': 'Unknown job ID', 'error_code': 'job_not_found',
                })
            if len(buffer) > size:
                del buffer[size:]
            request = json.loads(buffer)
            del buffer
            try:
                result = self.owner.enqueue(request)
            except RemovedActionError as error:
                return self.respond(socket, 410, {
                    'error': str(error), 'error_code': 'action_removed',
                    'request_id': request.get('request_id'), 'submitted': False,
                })
            except WritePermissionDenied as error:
                return self.respond(socket, 403, {
                    'error': str(error), 'error_code': 'write_permission_denied',
                    'request_id': request.get('request_id'), 'submitted': False,
                })
            except SubmissionQueueFull as error:
                return self.respond(socket, 503, {
                    'error': str(error), 'error_code': 'queue_full',
                    'request_id': request.get('request_id'), 'submitted': False,
                })
            return self.respond(socket, 202, result)
        except Exception as error:
            self.respond(socket, 400, {'error': str(error)})

    def close(self):
        try:
            if self.expiry_timer is not None:
                self.expiry_timer.stop()
            self.server.close()
            for socket in list(self.connections):
                self._abort(socket)
        finally:
            self.server.deleteLater()
