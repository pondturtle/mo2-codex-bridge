"""Exercise the bridge's real HTTP parser with controlled, in-memory Qt fixtures."""

import importlib.util
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
HEADER_BYTES = 16 * 1024
BODY_BYTES = 2 * 1024 * 1024
CONNECTION_LIMIT = 16
QT_BUFFER_BYTES = 64 * 1024


class FixtureSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self):
        for slot in self.slots:
            slot()


class FixtureSocket:
    def __init__(self, *, notify_abort=True):
        self.readyRead = FixtureSignal()
        self.disconnected = FixtureSignal()
        self.buffer = bytearray()
        self.read_buffer_limit = None
        self.returned = []
        self.responses = []
        self.aborted = False
        self.deletions = 0
        self.notify_abort = notify_abort

    def setReadBufferSize(self, size):
        self.read_buffer_limit = size

    def bytesAvailable(self):
        return len(self.buffer)

    def read(self, size):
        self.returned.append(size)
        raw = bytes(self.buffer[:size])
        del self.buffer[:size]
        return raw

    def readAll(self):
        return self.read(len(self.buffer))

    def feed(self, raw):
        self.buffer.extend(raw)
        self.readyRead.emit()

    def abort(self):
        self.aborted = True
        if self.notify_abort:
            self.disconnected.emit()

    def deleteLater(self):
        self.deletions += 1

    def write(self, response):
        self.responses.append(response)

    def disconnectFromHost(self):
        self.disconnected.emit()

    def reply(self):
        (raw,) = self.responses
        head, body = raw.split(b'\r\n\r\n', 1)
        return int(head.split()[1]), json.loads(body)


class FixtureServer:
    def __init__(self, parent):
        self.newConnection = FixtureSignal()
        self.pending = []
        self.pending_limit = None

    def setMaxPendingConnections(self, maximum):
        self.pending_limit = maximum

    def hasPendingConnections(self):
        return bool(self.pending)

    def nextPendingConnection(self):
        return self.pending.pop(0)

    def add(self, socket):
        self.pending.append(socket)
        self.newConnection.emit()

    def listen(self, host, port):
        return host == '127.0.0.1' and port == 0

    def serverPort(self):
        return 23456

    def close(self):
        pass

    def deleteLater(self):
        pass


class TransportResourceTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.timers = []
        self.callback_queue = []
        timers, callback_queue = self.timers, self.callback_queue

        class FixtureTimer:
            def __init__(self, parent):
                self.timeout = FixtureSignal()
                self.delay = None
                self.single_shot = False
                timers.append(self)

            @staticmethod
            def singleShot(delay, callback):
                callback_queue.append((delay, callback))

            def setSingleShot(self, single_shot):
                self.single_shot = single_shot

            def start(self, delay):
                self.delay = delay

            def isActive(self):
                return self.delay is not None

            def stop(self):
                self.delay = None

            def fire(self):
                if self.single_shot:
                    self.stop()
                self.timeout.emit()

        name = 'mo2_codex_bridge.isolated_transport_fixture'
        spec = importlib.util.spec_from_file_location(name, ROOT / 'mo2_codex_bridge/transport.py')
        self.module = importlib.util.module_from_spec(spec)
        qt = {'PyQt6': types.ModuleType('PyQt6'),
              'PyQt6.QtCore': types.SimpleNamespace(QTimer=FixtureTimer),
              'PyQt6.QtNetwork': types.SimpleNamespace(QHostAddress=str, QTcpServer=FixtureServer),
              name: self.module}
        with patch.dict(sys.modules, qt):
            spec.loader.exec_module(self.module)
        self.module.time = types.SimpleNamespace(monotonic=lambda: self.now)
        self.owner = types.SimpleNamespace(token='fixture-token',
                                           get_job=Mock(return_value={'status': 'done'}),
                                           enqueue=Mock(return_value={'job_id': 'fixture'}))
        self.transport = self.module.LocalTransport(self.owner, object())
        self.addCleanup(self.transport.close)

    def socket(self, **args):
        socket = FixtureSocket(**args)
        self.transport.server.add(socket)
        return socket

    def request_head(self, *, post=False, size=0):
        method = b'POST /rpc' if post else b'GET /jobs/fixture'
        return (method + b' HTTP/1.1\r\nHost: 127.0.0.1:23456\r\nAuthorization: Bearer fixture-token\r\n'
                b'Content-Type: application/json\r\nContent-Length: ' + str(size).encode('ascii'))

    def padded_header(self, size):
        prefix = self.request_head() + b'\r\nX-Fixture: '
        return prefix + b'x' * (size - len(prefix))

    def test_listener_limits_active_qt_buffer_and_pending_slots(self):
        admitted = [self.socket() for _ in range(CONNECTION_LIMIT)]
        overflow = self.socket()
        self.assertEqual(len(self.transport.connections), CONNECTION_LIMIT)
        self.assertEqual(self.transport.server.pending_limit, CONNECTION_LIMIT)
        self.assertTrue(all(socket.read_buffer_limit == QT_BUFFER_BYTES for socket in admitted))
        self.assertTrue(overflow.aborted)
        self.assertEqual(overflow.deletions, 1)
        overflow.feed(self.request_head() + b'\r\n\r\n')
        self.owner.get_job.assert_not_called()
        admitted[0].disconnected.emit()
        replacement = self.socket()
        replacement.feed(self.request_head() + b'\r\n\r\n')
        self.assertEqual(replacement.reply(), (200, {'status': 'done'}))
        self.owner.get_job.assert_called_once_with('fixture')

    def test_completed_connections_do_not_leave_expiry_callbacks(self):
        for _ in range(24):
            socket = self.socket()
            socket.feed(self.request_head() + b'\r\n\r\n')
            self.assertEqual(socket.reply()[0], 200)
            self.assertEqual(socket.deletions, 1)
        self.assertEqual(self.transport.connections, {})
        self.assertEqual(self.callback_queue, [])
        self.assertEqual(len(self.timers), 1)
        self.assertFalse(self.timers[0].isActive())

    def test_expiry_keeps_its_absolute_deadline_and_releases_slots(self):
        first = self.socket(notify_abort=False)
        self.assertEqual(len(self.timers), 1)
        timer = self.timers[0]
        self.assertEqual(timer.delay, 5000)
        self.now = 103
        second = self.socket()
        self.now = 104.5
        first.feed(b'GET /jobs/')
        timer.fire()
        self.assertFalse(first.aborted)
        self.assertEqual(timer.delay, 500)
        self.now = 105
        timer.fire()
        self.assertTrue(first.aborted)
        self.assertFalse(second.aborted)
        self.assertEqual(first.deletions, 1)
        self.assertEqual(timer.delay, 3000)
        self.assertEqual(list(self.transport.connections), [second])
        second.disconnected.emit()
        self.assertFalse(timer.isActive())
        self.owner.get_job.assert_not_called()

    def test_exact_header_limit_can_split_at_the_separator(self):
        socket = self.socket()
        socket.feed(self.padded_header(HEADER_BYTES) + b'\r\n\r')
        self.assertEqual(socket.responses, [])
        socket.feed(b'\n')
        self.assertEqual(socket.reply(), (200, {'status': 'done'}))
        self.owner.get_job.assert_called_once_with('fixture')

    def test_header_over_limit_refuses_even_when_the_separator_is_buffered(self):
        socket = self.socket()
        socket.feed(self.padded_header(HEADER_BYTES + 1) + b'\r\n\r\n')
        self.assertEqual(socket.reply(), (400, {'error': 'Headers too large'}))
        self.assertEqual(socket.returned, [HEADER_BYTES + 4])
        self.owner.get_job.assert_not_called()
        self.owner.enqueue.assert_not_called()

    def test_large_valid_request_is_bounded_across_fragmented_reads(self):
        start = b'{"value":"'
        body = start + b'x' * (BODY_BYTES - len(start) - 2) + b'"}'
        wire = self.request_head(post=True, size=len(body)) + b'\r\n\r\n' + body
        socket = self.socket()
        for offset in range(0, len(wire), QT_BUFFER_BYTES):
            socket.feed(wire[offset:offset + QT_BUFFER_BYTES])
        self.assertEqual(socket.reply(), (202, {'job_id': 'fixture'}))
        self.assertLessEqual(max(socket.returned), QT_BUFFER_BYTES)
        self.owner.enqueue.assert_called_once_with(json.loads(body))

    def test_excess_declared_body_is_never_read_or_submitted(self):
        socket = self.socket()
        header = self.request_head(post=True, size=BODY_BYTES + 1) + b'\r\n\r\n'
        socket.feed(header)
        self.assertEqual(socket.reply(), (400, {'error': 'Request too large'}))
        self.assertEqual(socket.returned, [len(header)])
        self.owner.enqueue.assert_not_called()

    def test_native_modal_callback_cannot_redispatch_one_socket(self):
        socket = self.socket()
        observed = []
        body = b'{"action":"installer_state"}'

        def enqueue(request):
            observed.append(request)
            if len(observed) == 1:
                # The benign fixture models a read callback while the handler's
                # native modal pumps events.
                socket.readyRead.emit()
            return {'job_id': 'fixture'}

        self.owner.enqueue.side_effect = enqueue
        socket.feed(self.request_head(post=True, size=len(body)) + b'\r\n\r\n' + body)
        self.assertEqual(self.owner.enqueue.call_count, 1)
        self.assertEqual(socket.reply(), (202, {'job_id': 'fixture'}))

    def test_listener_shutdown_retires_active_connections_and_expiry(self):
        socket = self.socket(notify_abort=False)
        self.transport.close()
        self.assertTrue(socket.aborted)
        self.assertEqual(socket.deletions, 1)
        self.assertEqual(self.transport.connections, {})
        self.assertFalse(self.timers[0].isActive())
