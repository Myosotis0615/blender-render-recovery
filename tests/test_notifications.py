import smtplib
import os
import shutil
import socketserver
import ssl
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest

from render_recovery.frames import publish_frame
from render_recovery.notifications import (
    SmtpConfig, cancel_pending_notifications, deliver_due_notifications, pending_notifications,
    queue_notification, queue_test,
)
from test_logon import sample
from test_store_frames import stage


def setup(store):
    config = SmtpConfig(True, 'localhost', 587, 'starttls', '', 'sender@example.test', 'user@example.test')
    store.set_config('smtp', vars(config))
    spec = sample(store.path.parent)
    job_id = store.submit(spec)
    return config, spec, job_id, store.claim(job_id)


def test_completion_requires_all_verified_frames(tmp_path):
    from render_recovery.store import JobStore

    store = JobStore(tmp_path / 'queue.sqlite')
    _, spec, job_id, attempt = setup(store)
    publish_frame(store, attempt.id, 1, stage(attempt, spec, 1))
    assert not store.complete(job_id, attempt.id)
    with store.connect() as conn:
        assert conn.execute('SELECT count(*) FROM outbox').fetchone()[0] == 0
    publish_frame(store, attempt.id, 2, stage(attempt, spec, 2))
    assert store.complete(job_id, attempt.id)


def test_disconnect_preserves_completed_state(tmp_path, monkeypatch):
    from render_recovery.store import JobStore

    store = JobStore(tmp_path / 'queue.sqlite')
    config, spec, job_id, attempt = setup(store)
    for frame in (1, 2):
        publish_frame(store, attempt.id, frame, stage(attempt, spec, frame))
    assert store.complete(job_id, attempt.id)
    sent = []

    def disconnected(*args):
        raise smtplib.SMTPServerDisconnected('offline')

    monkeypatch.setattr('render_recovery.notifications.send_message', disconnected)
    now = datetime.now(UTC)
    assert deliver_due_notifications(store, config, now) == 0
    assert store.get(job_id).state == 'completed'
    monkeypatch.setattr('render_recovery.notifications.send_message', lambda config, msg: sent.append(msg))
    assert deliver_due_notifications(store, config, now + timedelta(minutes=5)) == 1
    assert '场景' in sent[0].get_content() and spec.output_dir in sent[0].get_content()


def test_duplicate_event_is_queued_once(tmp_path):
    from render_recovery.store import JobStore

    store = JobStore(tmp_path / 'queue.sqlite')
    _, _, job_id, _ = setup(store)
    queue_notification(store, job_id, 'failed')
    queue_notification(store, job_id, 'failed')
    with store.connect() as conn:
        assert conn.execute('SELECT count(*) FROM outbox').fetchone()[0] == 1


def test_cancel_individual_then_all_survives_manager_restart(tmp_path, monkeypatch):
    from render_recovery.store import JobStore

    store = JobStore(tmp_path / 'queue.sqlite')
    config, _, job_id, _ = setup(store)
    queue_notification(store, job_id, 'failed')
    queue_test(store)
    assert cancel_pending_notifications(store, job_id, 'failed') == 1
    queue_notification(store, job_id, 'failed')
    assert len(pending_notifications(store)) == 1
    assert cancel_pending_notifications(store) == 1
    store = JobStore(store.path)
    monkeypatch.setattr('render_recovery.notifications.send_message', lambda *_: pytest.fail('cancelled mail was sent'))
    assert deliver_due_notifications(store, config, datetime.now(UTC) + timedelta(days=1)) == 0
    assert not pending_notifications(store)


def test_a_second_message_can_be_cancelled_while_the_first_is_sending(tmp_path, monkeypatch):
    from render_recovery.store import JobStore

    store = JobStore(tmp_path / 'queue.sqlite')
    config, _, job_id, _ = setup(store)
    queue_notification(store, job_id, 'failed')
    queue_test(store)
    sent = []

    def transport(config, message):
        sent.append(message)
        assert cancel_pending_notifications(store, job_id, 'failed') == 0
        assert cancel_pending_notifications(store) == 1

    monkeypatch.setattr('render_recovery.notifications.send_message', transport)
    assert deliver_due_notifications(store, config, datetime.now(UTC)) == 1
    assert len(sent) == 1
    assert not pending_notifications(store)


def test_deleting_a_job_does_not_retry_its_in_flight_mail(tmp_path, monkeypatch):
    from render_recovery.store import JobStore

    store = JobStore(tmp_path / 'queue.sqlite')
    config, _, job_id, attempt = setup(store)
    queue_notification(store, job_id, 'failed')

    def transport(*_):
        store.request_delete(job_id)
        store.apply_task_action(job_id, attempt.id)
        raise smtplib.SMTPServerDisconnected('offline')

    monkeypatch.setattr('render_recovery.notifications.send_message', transport)
    assert deliver_due_notifications(store, config, datetime.now(UTC)) == 0
    assert not pending_notifications(store)


def test_local_tls_delivery_after_disconnect(tmp_path, monkeypatch):
    from render_recovery.store import JobStore

    openssl = (os.environ.get('TEST_OPENSSL') or shutil.which('openssl') or
               'C:/Program Files/Adobe/Premiere/openssl.exe')
    if not Path(openssl).is_file():
        pytest.skip('需要 OpenSSL 为本地测试服务器生成临时证书')
    settings = tmp_path / 'openssl.cnf'
    settings.write_text('[req]\ndistinguished_name=dn\nx509_extensions=v3\n[dn]\n[v3]\n'
                        'basicConstraints=critical,CA:TRUE\nsubjectAltName=DNS:localhost\n')
    cert, key = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    subprocess.run([openssl, 'req', '-x509', '-nodes', '-newkey', 'rsa:2048', '-days', '1',
                    '-subj', '/CN=localhost', '-config', str(settings), '-out', str(cert), '-keyout', str(key)],
                   check=True, capture_output=True, timeout=20)
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert, key)
    client_tls = ssl.create_default_context(cafile=str(cert))
    monkeypatch.setattr('render_recovery.notifications.ssl.create_default_context', lambda: client_tls)
    messages, connections = [], []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            connections.append(self.client_address)
            if len(connections) == 1:
                return  # Disconnect during the first TLS handshake.
            with server_tls.wrap_socket(self.request, server_side=True) as secure, secure.makefile('rwb') as wire:
                def reply(line):
                    wire.write(line + b'\r\n')
                    wire.flush()

                reply(b'220 localhost')
                while command := wire.readline():
                    if command.lower().startswith(b'data'):
                        reply(b'354 send message')
                        data = []
                        while (line := wire.readline()) not in (b'.\r\n', b''):
                            data.append(line)
                        messages.append(BytesParser(policy=policy.default).parsebytes(b''.join(data)))
                    reply(b'250 OK')

    with socketserver.TCPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            store = JobStore(tmp_path / 'queue.sqlite')
            config = SmtpConfig(True, 'localhost', server.server_address[1], 'ssl', '',
                                'sender@example.test', 'user@example.test')
            queue_test(store)
            now = datetime.now(UTC)
            assert deliver_due_notifications(store, config, now) == 0
            assert deliver_due_notifications(store, config, now + timedelta(minutes=1)) == 1
            assert messages[0]['To'] == config.recipient
            assert '测试邮件' in messages[0]['Subject']
        finally:
            server.shutdown()
            thread.join(timeout=5)
