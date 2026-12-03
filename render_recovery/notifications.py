import ctypes as c
import json
import os
import smtplib
import ssl
import time
import uuid
from ctypes import wintypes as w
from dataclasses import dataclass
from datetime import datetime
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate

TARGET = 'BlenderRenderRecovery/SMTP'
EVENT_LABELS = {'completed': '渲染完成', 'failed': '渲染暂停', 'paused_disk': '输出盘空间不足'}


class Credential(c.Structure):
    _fields_ = [('flags', w.DWORD), ('type', w.DWORD), ('target', w.LPWSTR), ('comment', w.LPWSTR),
                ('last_written', w.FILETIME), ('blob_size', w.DWORD), ('blob', c.c_void_p),
                ('persist', w.DWORD), ('attribute_count', w.DWORD), ('attributes', c.c_void_p),
                ('alias', w.LPWSTR), ('username', w.LPWSTR)]


if os.name == 'nt':
    advapi = c.WinDLL('advapi32', use_last_error=True)
    advapi.CredReadW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(c.POINTER(Credential))]
    advapi.CredWriteW.argtypes = [c.POINTER(Credential), w.DWORD]
    advapi.CredDeleteW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD]
    advapi.CredFree.argtypes = [c.c_void_p]
    advapi.CredFree.restype = None


def credential_user(config):
    return f'{config.security}://{config.host.casefold()}:{config.port}/{config.username}'


def save_password(config, password):
    encoded = password.encode('utf-16-le')
    if len(encoded) > 2560:
        raise ValueError('SMTP 密码过长')
    buffer = c.create_string_buffer(encoded)
    entry = Credential(type=1, target=TARGET, blob_size=len(encoded), blob=c.cast(buffer, c.c_void_p),
                       persist=2, username=credential_user(config))  # Persist in this user's local Windows vault.
    try:
        if not advapi.CredWriteW(c.byref(entry), 0):
            raise c.WinError(c.get_last_error())
    finally:
        c.memset(buffer, 0, c.sizeof(buffer))


def load_password(config):
    entry = c.POINTER(Credential)()
    if not advapi.CredReadW(TARGET, 1, 0, c.byref(entry)):
        if c.get_last_error() == 1168:
            raise ValueError('请在 Blender 面板中保存 SMTP 密码')
        raise c.WinError(c.get_last_error())
    try:
        if entry.contents.username != credential_user(config):
            raise ValueError('请为当前 SMTP 主机、加密方式和用户名重新保存密码')
        return c.string_at(entry.contents.blob, entry.contents.blob_size).decode('utf-16-le')
    finally:
        advapi.CredFree(entry)


def delete_password():
    if not advapi.CredDeleteW(TARGET, 1, 0) and c.get_last_error() != 1168:
        raise c.WinError(c.get_last_error())


@dataclass(frozen=True)
class SmtpConfig:
    enabled: bool
    host: str
    port: int
    security: str
    username: str
    sender: str
    recipient: str

    def validate(self):
        if not self.host or any(char.isspace() for char in self.host) or not 1 <= self.port <= 65535:
            raise ValueError('请检查 SMTP 主机和端口')
        if self.security not in ('starttls', 'ssl'):
            raise ValueError('SMTP 需要 STARTTLS 或 SSL/TLS')
        for value in (self.sender, self.recipient):
            try:
                address = Address(addr_spec=value)
            except (ValueError, HeaderParseError) as exc:
                raise ValueError('请输入完整的发件和收件邮箱地址') from exc
            if not address.domain or not address.username:
                raise ValueError('请输入完整的发件和收件邮箱地址')


def queue_notification(store, job_id: str, event_key: str) -> None:
    from .store import JOB_SQL

    with store.connect(write=True) as conn:
        job = conn.execute(JOB_SQL + ' WHERE jobs.id=?', (job_id,)).fetchone()
        if job is None:
            raise ValueError('找不到渲染任务')
        if event_key == 'completed' and job['state'] != 'completed':
            return
        store.insert_notification(conn, job, event_key, job['state'], job['reason'])


def queue_test(store):
    now = time.time()
    with store.connect(write=True) as conn:
        conn.execute('''INSERT INTO outbox (job_id,event_key,payload,created,next_at)
            VALUES ('test', ?, '{}', ?, ?)''', (uuid.uuid4().hex, now, now))


def pending_notifications(store):
    with store.connect() as conn:
        rows = conn.execute('''SELECT job_id,event_key,payload,sending FROM outbox
            WHERE delivered IS NULL AND cancelled IS NULL ORDER BY created, rowid''').fetchall()
    items = []
    for row in rows:
        payload = json.loads(row['payload'])
        title = '测试邮件'
        if row['job_id'] != 'test':
            project = os.path.basename(payload['spec']['blend_path'])
            title = f'{EVENT_LABELS.get(payload["state"], "渲染状态更新")} · {project}'
        items.append({'job_id': row['job_id'], 'event_key': row['event_key'], 'title': title,
                      'sending': row['sending'] is not None})
    return items


def cancel_pending_notifications(store, job_id=None, event_key=None):
    if (job_id is None) != (event_key is None):
        raise ValueError('取消单封邮件需要任务和事件编号')
    # The far-future schedule also keeps an older installed manager from picking up this row.
    sql = '''UPDATE outbox SET cancelled=?,next_at=9e15
             WHERE delivered IS NULL AND cancelled IS NULL AND sending IS NULL'''
    params = (time.time(),)
    if job_id is not None:
        sql += ' AND job_id=? AND event_key=?'
        params += (job_id, event_key)
    with store.connect(write=True) as conn:
        return conn.execute(sql, params).rowcount


def recover_outbox(store):
    with store.connect(write=True) as conn:
        conn.execute('UPDATE outbox SET sending=NULL WHERE sending IS NOT NULL')


def message_for(config, row):
    msg = EmailMessage()
    msg['From'], msg['To'] = config.sender, config.recipient
    msg['Date'] = formatdate(row['created'], usegmt=True)
    msg['Message-ID'] = f'<{row["job_id"]}.{row["event_key"]}@blender-render-recovery.local>'
    if row['job_id'] == 'test':
        msg['Subject'] = 'Blender 渲染助手 · 测试邮件'
        msg.set_content('如果你收到了这封信，SMTP 设置可以发送通知。')
        return msg
    payload = json.loads(row['payload'])
    spec = payload['spec']
    status = EVENT_LABELS.get(payload['state'], '渲染状态更新')
    msg['Subject'] = f'Blender 渲染助手 · {status}'
    msg.set_content(f"{status}\n项目：{spec['blend_path']}\n场景：{spec['scene']}\n"
                    f"帧范围：{spec['frame_start']}–{spec['frame_end']}（步长 {spec['frame_step']}）\n"
                    f"耗时：{payload['seconds']:.0f} 秒\n输出目录：{spec['output_dir']}\n"
                    f"最后处理帧：{payload['frame']}\n原因：{payload['reason']}\n日志：{payload['log']}\n")
    return msg


def send_message(config: SmtpConfig, msg: EmailMessage) -> None:
    config.validate()
    tls = ssl.create_default_context()
    password = load_password(config) if config.username else None
    connection = (smtplib.SMTP_SSL(config.host, config.port, timeout=10, context=tls)
                  if config.security == 'ssl' else smtplib.SMTP(config.host, config.port, timeout=10))
    # A dropped QUIT response after DATA acceptance should not trigger a second send.
    try:
        if config.security == 'starttls':
            connection.starttls(context=tls)
        if password is not None:
            connection.login(config.username, password)
        connection.send_message(msg)
    finally:
        connection.close()


def deliver_due_notifications(store, config: SmtpConfig, now: datetime, stop=None) -> int:
    if not config.enabled:
        return 0
    now = now.timestamp()
    with store.connect() as conn:
        rows = list(conn.execute('''SELECT * FROM outbox WHERE delivered IS NULL AND cancelled IS NULL
            AND sending IS NULL AND next_at<=? ORDER BY next_at, rowid LIMIT 10''', (now,)))
    delivered = 0
    for row in rows:
        if stop is not None and stop.is_set():
            break
        args = (row['job_id'], row['event_key'])
        with store.connect(write=True) as conn:
            claimed = conn.execute('''UPDATE outbox SET sending=? WHERE job_id=? AND event_key=?
                AND delivered IS NULL AND cancelled IS NULL AND sending IS NULL AND next_at<=?''',
                (now, *args, now)).rowcount
        if not claimed:
            continue
        try:
            send_message(config, message_for(config, row))
        except (OSError, ValueError, smtplib.SMTPException) as exc:
            delay = min(3600, 30 * 2 ** min(7, row['retries']))
            with store.connect(write=True) as conn:
                conn.execute('''UPDATE outbox SET sending=NULL,retries=retries+1,last_error=?,
                    next_at=CASE WHEN cancelled IS NULL THEN ? ELSE next_at END
                    WHERE job_id=? AND event_key=?''', (str(exc)[:750], now + delay, *args))
        else:
            with store.connect(write=True) as conn:
                conn.execute("UPDATE outbox SET sending=NULL, delivered=?, last_error='' WHERE job_id=? AND event_key=?",
                             (now, *args))
            delivered += 1
    return delivered
