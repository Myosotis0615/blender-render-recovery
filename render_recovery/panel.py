import math
import os
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, IntProperty, PointerProperty, StringProperty

from .manager_entry import manager_alive
from .model import FRAME_LIMIT, SHUTDOWN_ACTIVE, JobSpec, data_dir, file_digest
from .notifications import SmtpConfig, cancel_pending_notifications, delete_password, pending_notifications, queue_test, save_password
from .power import SHUTDOWN_DELAY, arm_shutdown, cancel_shutdown, shutdown_status, windows_restart_on_blue_screen
from .profile import read_profile
from .runtime import ensure_runtime, launch_manager
from .store import JobStore
from .windows_logon import set_logon_recovery, system_exe

STATES = {'queued': '排队中', 'queued_profile': '排队中', 'queued_output': '排队中', 'queued_resume': '排队中', 'running': '渲染中',
          'paused_manual': '手动暂停', 'paused_disk': '等待磁盘空间',
          'blocked_project_changed': '项目已改变', 'failed': '失败 · 等待处理', 'completed': '已完成'}
ACTIONS = {'retry_original': '按当前设置重试', 'run_alone': '切换为单任务渲染',
           'disable_persistent_data': '关闭 Cycles 持久数据', 'use_cpu': 'Cycles 切换至 CPU',
           'wait_for_disk': '等待磁盘空间', 'pause_failed': '停止自动重试', 'yield': '帧边界让出资源',
           'manager_interrupted': '管理程序中断，等待恢复', 'paused_manual': '手动暂停',
           'completed': '已完成', 'blocked_project_changed': '项目已改变', 'edit': '应用任务调整'}
IMAGE_FORMATS = [('PNG', 'PNG', ''), ('OPEN_EXR', 'OpenEXR', '')]
BILIBILI_PROFILE = 'https://space.bilibili.com/396233103?spm_id_from=333.1387.0.0'

_queue = None
_executor = None
_submission = None
_snapshot = {}
_status = ''


def queue():
    global _queue
    if _queue is None:
        _queue = JobStore()
    return _queue


def refresh():
    global _submission, _snapshot, _status
    if _submission and _submission.done():
        try:
            _submission.result()
            _status = '队列已更新'
        except Exception as exc:
            _status = str(exc)
        _submission = None
    try:
        store = queue()
        if store.get_config('smtp') and store.get_config('smtp_online') != bpy.app.online_access:
            store.set_config('smtp_online', bpy.app.online_access)
        jobs = store.list_jobs()
        with store.connect() as conn:
            last_test = conn.execute("SELECT delivered,cancelled,sending,last_error FROM outbox WHERE job_id='test' "
                                     'ORDER BY created DESC LIMIT 1').fetchone()
        alive = manager_alive(store, confirm_process=True)
        auto_retry = store.get_config('auto_retry', True)
        retry_limit = store.get_config('retry_limit')
        heartbeat = store.get_config('heartbeat', {}) if alive else {}
        upgrade = alive and not heartbeat.get('resume_and_outbox_supported') and (
            not auto_retry or retry_limit is not None or store.needs_queue_upgrade())
        _snapshot = {'alive': alive, 'upgrade': upgrade, 'auto_retry': auto_retry, 'retry_limit': retry_limit,
                     'mail': pending_notifications(store), 'test': last_test,
                     'by_id': {job.id: job for job in jobs}, 'actions': store.pending_actions(),
                     'concurrency': store.get_config('concurrency', 1), 'logon': store.get_config('logon', False),
                     'shutdown': shutdown_status(store), 'blue_screen_restart': windows_restart_on_blue_screen(),
                     'smtp': store.get_config('smtp'), 'histories': {job.id: store.history(job.id, 4) for job in jobs}}
        pg = bpy.context.window_manager.brr
        ids = [job.id for job in reversed(jobs)]
        if ids != [item.name for item in pg.queue_rows]:
            selected = pg.queue_rows[pg.queue_index].name if 0 <= pg.queue_index < len(pg.queue_rows) else ''
            pg.queue_rows.clear()
            for job_id in ids:
                item = pg.queue_rows.add()
                item.name, item.label = job_id, Path(_snapshot['by_id'][job_id].spec.blend_path).name
            pg.queue_index = ids.index(selected) if selected in ids else min(pg.queue_index, max(0, len(ids) - 1))
    except (sqlite3.Error, OSError) as exc:
        _status = f'读取队列失败：{exc}'
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'PROPERTIES':
                area.tag_redraw()
    return 1.5


class BRR_QueueRow(bpy.types.PropertyGroup):
    label: StringProperty()


class BRR_Settings(bpy.types.PropertyGroup):
    project: StringProperty(name='项目文件', subtype='FILE_PATH')
    scene: StringProperty(name='场景（可选）', description='留空时优先使用文件内与 .blend 同名的场景，否则使用保存时的活动场景')
    custom: BoolProperty(name='自定义帧范围和输出', default=False)
    restart_from_beginning: BoolProperty(name='从头重渲', default=False,
                                        description='重新渲染整个指定范围，替换已有帧。默认只补缺失或损坏的帧')
    first: IntProperty(name='开始', default=1, min=-FRAME_LIMIT, max=FRAME_LIMIT)
    last: IntProperty(name='结束', default=250, min=-FRAME_LIMIT, max=FRAME_LIMIT)
    step: IntProperty(name='步长', default=1, min=1, max=2 * FRAME_LIMIT + 1)
    output: StringProperty(name='输出目录', subtype='DIR_PATH')
    prefix: StringProperty(name='文件名前缀', default='frame_')
    fmt: EnumProperty(name='格式', items=IMAGE_FORMATS)
    cpu: BoolProperty(name='允许 Cycles CPU 回退', description='CPU 可能更慢，像素结果可能随设备变化')
    queue_rows: CollectionProperty(type=BRR_QueueRow, options={'SKIP_SAVE'})
    queue_index: IntProperty(default=0, min=0, options={'SKIP_SAVE'})
    concurrency: IntProperty(name='并发数', default=1, min=1, max=16)
    retry_limit: IntProperty(name='每帧重试次数', default=4, min=0, max=99,
                             description='每帧在首次尝试之外可自动重试的次数。0 表示不重试')
    smtp_enabled: BoolProperty(name='启用 SMTP 通知')
    smtp_host: StringProperty(name='主机')
    smtp_port: IntProperty(name='端口', default=587, min=1, max=65535)
    smtp_security: EnumProperty(name='加密', items=[('starttls', 'STARTTLS', ''), ('ssl', 'SSL/TLS', '')])
    smtp_username: StringProperty(name='用户名')
    smtp_sender: StringProperty(name='发件邮箱')
    smtp_recipient: StringProperty(name='收件邮箱')


class BRR_OT_from_scene(bpy.types.Operator):
    bl_idname = 'brr.from_scene'
    bl_label = '填入当前项目'

    def execute(self, context):
        if not bpy.data.is_saved:
            self.report({'ERROR'}, '请先保存当前项目')
            return {'CANCELLED'}
        pg, scene = context.window_manager.brr, context.scene
        pg.project = bpy.data.filepath
        pg.scene = scene.name if pg.custom else ''
        if not pg.custom:
            return {'FINISHED'}
        pg.first, pg.last, pg.step = scene.frame_start, scene.frame_end, scene.frame_step
        fmt = scene.render.image_settings.file_format
        if fmt in ('PNG', 'OPEN_EXR'):
            pg.fmt = fmt
        else:
            self.report({'WARNING'}, '请将场景输出格式改为 PNG 或单层 OpenEXR，并保存项目')
        pg.output = str(Path(bpy.data.filepath).parent / f'{Path(bpy.data.filepath).stem}_render')
        return {'FINISHED'}


def prepare_manager(store):
    manager = ensure_runtime()
    if store.get_config('logon', False) and store.get_config('logon_path') != str(manager):
        set_logon_recovery(True, manager)
        store.set_config('logon_path', str(manager))
    return manager


def ensure_release_support(store, manager):
    def ready():
        return manager_alive(store, confirm_process=True) and store.get_config('heartbeat', {}).get('resume_and_outbox_supported')

    if ready():
        return
    launch_manager(manager, upgrade_for_queue=True)
    deadline = time.monotonic() + 45
    while not ready():
        if time.monotonic() >= deadline:
            raise ValueError('后台尚未完成升级，请稍后重试')
        time.sleep(.15)


def submit(store, fields, *, use_saved=False, edit_id='', frames=None, resume_existing=True):
    path = Path(fields['blend_path'])
    if not path.is_file():
        raise ValueError('请选择存在的 .blend 文件')
    if path.suffix.lower() != '.blend':
        raise ValueError('请选择已保存的 .blend 文件')
    digest = file_digest(path)
    saved, names = read_profile(fields['blender_path'], path, fields['scene'], frames, include_paths=use_saved)
    overwrite = saved.pop('overwrite_output')
    fields = {**fields, **saved}
    manager = prepare_manager(store)
    spec = JobSpec(**fields, blend_sha256=digest)
    if edit_id:
        ensure_release_support(store, manager)
        store.request_edit(edit_id, spec, names, overwrite=overwrite)
        job_id = edit_id
    else:
        job_id = store.submit(spec, names, overwrite=overwrite, resume_existing=resume_existing)
    launch_manager(manager, upgrade_for_queue=store.needs_queue_upgrade())
    return job_id


def resume_with_output_policy(store, job, manager):
    spec = job.spec
    path = Path(spec.blend_path)
    overwrite = None
    if path.is_file() and file_digest(path) == spec.blend_sha256:
        fields, _ = read_profile(spec.blender_path, path, spec.scene, include_paths=False)
        overwrite = fields['overwrite_output']
    store.request_resume(job.id, require_current=True, overwrite=overwrite)
    launch_manager(manager, upgrade_for_queue=store.needs_queue_upgrade())
    return job.id


class BRR_OT_submit(bpy.types.Operator):
    bl_idname = 'brr.submit'
    bl_label = '加入渲染队列'

    def execute(self, context):
        global _submission, _status
        pg = context.window_manager.brr
        if _submission:
            return {'CANCELLED'}
        if not pg.project or (pg.custom and (not pg.output or not pg.scene.strip())):
            self.report({'ERROR'}, '请选择项目，自定义模式还需要场景和输出目录')
            return {'CANCELLED'}
        path = Path(bpy.path.abspath(pg.project)).resolve()
        if pg.custom and bpy.data.is_dirty and bpy.data.filepath and path == Path(bpy.data.filepath).resolve():
            self.report({'ERROR'}, '当前项目有未保存的修改，请先保存')
            return {'CANCELLED'}
        fields = {'blend_path': str(path), 'blender_path': bpy.app.binary_path,
                  'blender_version': tuple(bpy.app.version), 'scene': pg.scene.strip(),
                  'frame_start': pg.first, 'frame_end': pg.last, 'frame_step': pg.step,
                  'output_dir': bpy.path.abspath(pg.output, start=str(path.parent)) if pg.custom else '',
                  'output_prefix': pg.prefix,
                  'format': pg.fmt, 'allow_cpu_fallback': pg.cpu}
        _submission = _executor.submit(submit, queue(), fields, use_saved=not pg.custom,
                                       resume_existing=not pg.restart_from_beginning)
        _status = '正在核对已保存的项目…'
        return {'FINISHED'}


class BRR_OT_job(bpy.types.Operator):
    bl_idname = 'brr.job_action'
    bl_label = '渲染任务操作'
    job_id: StringProperty()
    action: StringProperty()

    def execute(self, context):
        global _submission, _status
        try:
            store = queue()
            if self.action == 'pause':
                store.request_pause(self.job_id)
            elif self.action == 'resume':
                manager = prepare_manager(store)
                job = store.get(self.job_id)
                if job.state in ('paused_manual', 'paused_disk', 'failed') and 'overwrite_output' not in job.settings:
                    if _submission:
                        raise ValueError('请等待读取当前项目设置完成')
                    _submission = _executor.submit(resume_with_output_policy, store, job, manager)
                    _status = '正在读取保存的覆盖设置…'
                else:
                    store.request_resume(self.job_id, require_current=True)
                    launch_manager(manager, upgrade_for_queue=store.needs_queue_upgrade())
            elif self.action == 'delete':
                store.request_delete(self.job_id)
                if store.needs_queue_upgrade():
                    launch_manager(prepare_manager(store), upgrade_for_queue=True)
            elif self.action == 'log':
                path = Path(store.get(self.job_id).log_path)
                if not path.is_file():
                    raise ValueError('该尝试暂时没有日志文件')
                os.startfile(path)
            elif self.action == 'output':
                os.startfile(store.get(self.job_id).spec.output_dir)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}

    def invoke(self, context, event):
        if self.action == 'delete':
            return context.window_manager.invoke_confirm(self, event, title='从队列删除任务？',
                message='正在渲染的任务会停止当前帧。磁盘上的成品会保留。')
        return self.execute(context)


class BRR_OT_edit_job(bpy.types.Operator):
    bl_idname = 'brr.edit_job'
    bl_label = '调整任务'
    job_id: StringProperty(options={'SKIP_SAVE'})
    scene: StringProperty(name='场景')
    first: IntProperty(name='开始', min=-FRAME_LIMIT, max=FRAME_LIMIT)
    last: IntProperty(name='结束', min=-FRAME_LIMIT, max=FRAME_LIMIT)
    step: IntProperty(name='步长', min=1, max=2 * FRAME_LIMIT + 1)
    saved_output: BoolProperty(name='使用文件中保存的输出')
    output: StringProperty(name='输出目录', subtype='DIR_PATH')
    prefix: StringProperty(name='文件名前缀')
    fmt: EnumProperty(name='格式', items=IMAGE_FORMATS)
    cpu: BoolProperty(name='允许 Cycles CPU 回退')

    def invoke(self, context, event):
        store = queue()
        spec = store.get(self.job_id).spec
        self.scene, self.first, self.last, self.step = spec.scene, spec.frame_start, spec.frame_end, spec.frame_step
        self.output, self.prefix, self.fmt, self.cpu = spec.output_dir, spec.output_prefix, spec.format, spec.allow_cpu_fallback
        self.saved_output = bool(store.profile_output(self.job_id))
        return context.window_manager.invoke_props_dialog(self, width=460)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'scene')
        row = layout.row(align=True)
        for name in ('first', 'last', 'step'):
            row.prop(self, name)
        layout.prop(self, 'saved_output')
        if not self.saved_output:
            for name in ('output', 'prefix', 'fmt'):
                layout.prop(self, name)
        layout.prop(self, 'cpu')
        if queue().get(self.job_id).state == 'running':
            layout.label(text='当前帧结束后自动应用调整', icon='TIME')

    def execute(self, context):
        global _submission, _status
        if _submission:
            self.report({'WARNING'}, '请等待当前项目设置读取完成')
            return {'CANCELLED'}
        if not self.saved_output and (not self.scene.strip() or not self.output):
            self.report({'ERROR'}, '请填写场景和输出目录')
            return {'CANCELLED'}
        store = queue()
        spec = store.get(self.job_id).spec
        fields = dict(blend_path=spec.blend_path, blender_path=spec.blender_path, blender_version=spec.blender_version,
                      scene=self.scene.strip(), frame_start=self.first, frame_end=self.last, frame_step=self.step,
                      allow_cpu_fallback=self.cpu, format=self.fmt, output_prefix=self.prefix,
                      output_dir=bpy.path.abspath(self.output, start=str(Path(spec.blend_path).parent)))
        _submission = _executor.submit(submit, store, fields, edit_id=self.job_id, use_saved=self.saved_output,
                                       frames=(self.first, self.last, self.step))
        _status = '正在保存任务调整…'
        return {'FINISHED'}


def apply_retry_setting(store, key, value):
    heartbeat = store.get_config('heartbeat', {})
    upgrade = not heartbeat.get('resume_and_outbox_supported') and manager_alive(store, confirm_process=True)
    if upgrade or store.get_config('logon', False):
        manager = prepare_manager(store)
        if upgrade:
            launch_manager(manager, upgrade_for_queue=True)
    store.set_config(key, value)


class BRR_OT_service(bpy.types.Operator):
    bl_idname = 'brr.service'
    bl_label = '后台设置'
    action: StringProperty()

    @classmethod
    def description(cls, context, properties):
        if properties.action == 'start':
            return '手动启动渲染队列后台。提交任务时也会自动启动。'
        if properties.action == 'auto_retry':
            return '渲染异常时自动从缺帧重试。配置错误或重试次数用完后暂停。'
        return ''

    def execute(self, context):
        pg, store = context.window_manager.brr, queue()
        try:
            if self.action == 'start':
                launch_manager(prepare_manager(store), upgrade_for_queue=bool(_snapshot.get('upgrade')) or
                               store.needs_queue_upgrade())
            elif self.action == 'concurrency':
                store.set_config('concurrency', pg.concurrency)
            elif self.action == 'logon':
                enabled = not store.get_config('logon', False)
                manager = ensure_runtime() if enabled else data_dir()
                set_logon_recovery(enabled, manager)
                store.set_config('logon', enabled)
                store.set_config('logon_path', str(manager) if enabled else '')
            elif self.action == 'auto_retry':
                apply_retry_setting(store, 'auto_retry', not store.get_config('auto_retry', True))
            elif self.action in ('retry_limit', 'retry_default'):
                apply_retry_setting(store, 'retry_limit', pg.retry_limit if self.action == 'retry_limit' else None)
            elif self.action == 'data':
                os.startfile(data_dir())
            elif self.action == 'arm_shutdown':
                manager = prepare_manager(store)
                if not arm_shutdown(store):
                    return {'FINISHED'}
                try:
                    launch_manager(manager, upgrade_for_shutdown=True)
                except OSError:
                    cancel_shutdown(store)
                    raise
            elif self.action == 'cancel_shutdown':
                if not cancel_shutdown(store):
                    self.report({'WARNING'}, '没有可取消的倒计时')
            elif self.action == 'recovery_options':
                os.startfile(system_exe('SystemPropertiesAdvanced'))
            elif self.action == 'uninstall':
                import uuid

                cancel_shutdown(store)
                set_logon_recovery(False, data_dir())
                store.set_config('logon', False)
                cfg = store.get_config('smtp') or {}
                store.set_config('smtp', {**cfg, 'enabled': False})
                delete_password()
                store.set_config('stop_token', uuid.uuid4().hex)
                self.report({'INFO'}, '已移除登录触发器和 SMTP 凭据，后台将退出')
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}

    def invoke(self, context, event):
        if self.action == 'arm_shutdown':
            return context.window_manager.invoke_confirm(
                self, event, title='本轮队列完成后关闭电脑？',
                message=f'本轮所有任务成功后倒计时 {SHUTDOWN_DELAY} 秒，可在面板取消。')
        if self.action == 'uninstall':
            return context.window_manager.invoke_confirm(self, event, title='停用渲染助手后台？',
                                                         message='正在渲染的帧会停止。队列和成品会保留。')
        return self.execute(context)


class BRR_OT_smtp(bpy.types.Operator):
    bl_idname = 'brr.smtp'
    bl_label = 'SMTP 设置'
    action: StringProperty()
    password: StringProperty(name='SMTP 密码', subtype='PASSWORD', options={'SKIP_SAVE'})
    job_id: StringProperty(options={'SKIP_SAVE'})
    event_key: StringProperty(options={'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.action == 'password':
            self.password = ''
            return context.window_manager.invoke_props_dialog(self, title='保存 SMTP 密码')
        if self.action == 'cancel_all':
            return context.window_manager.invoke_confirm(self, event, title='取消全部待投递邮件？')
        return self.execute(context)

    def draw(self, context):
        self.layout.prop(self, 'password')

    def execute(self, context):
        pg, store = context.window_manager.brr, queue()
        try:
            if self.action == 'load':
                for key, value in (store.get_config('smtp') or {}).items():
                    setattr(pg, f'smtp_{key}', value)
            elif self.action == 'save':
                cfg = SmtpConfig(pg.smtp_enabled, pg.smtp_host.strip(), pg.smtp_port, pg.smtp_security,
                                 pg.smtp_username.strip(), pg.smtp_sender.strip(), pg.smtp_recipient.strip())
                if cfg.enabled:
                    cfg.validate()
                store.set_config('smtp', vars(cfg))
                store.set_config('smtp_online', bpy.app.online_access)
                self.report({'INFO'}, 'SMTP 设置已保存')
            elif self.action == 'password':
                try:
                    cfg = store.get_config('smtp') or {}
                    if not cfg.get('username') or not self.password:
                        raise ValueError('请先保存 SMTP 用户名和连接设置，再输入密码')
                    smtp = SmtpConfig(**cfg)
                    smtp.validate()
                    save_password(smtp, self.password)
                finally:
                    self.password = ''
                self.report({'INFO'}, '密码已保存到 Windows 凭据管理器')
            elif self.action == 'test':
                if not bpy.app.online_access:
                    raise ValueError('请先在 Blender 偏好设置中允许联网')
                cfg = store.get_config('smtp') or {}
                if not cfg.get('enabled'):
                    raise ValueError('请先启用并保存 SMTP 设置')
                manager = prepare_manager(store)
                queue_test(store)
                launch_manager(manager)
                self.report({'INFO'}, '测试邮件已加入发送队列')
            elif self.action in ('cancel', 'cancel_all'):
                keys = (self.job_id, self.event_key) if self.action == 'cancel' else ()
                cancelled = cancel_pending_notifications(store, *keys)
                self.report({'INFO'}, f'已取消 {cancelled} 封待投递邮件' if cancelled else '没有可取消的待投递邮件')
                heartbeat = store.get_config('heartbeat', {})
                if cancelled and manager_alive(store, confirm_process=True) and not heartbeat.get('resume_and_outbox_supported'):
                    launch_manager(prepare_manager(store), upgrade_for_queue=True)
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
            self.report({'ERROR'}, str(exc))
            return {'CANCELLED'}
        return {'FINISHED'}


def job_button(layout, job, action, text, icon='NONE'):
    op = layout.operator('brr.job_action', text=text, icon=icon)
    op.job_id, op.action = job.id, action


class BRR_UL_jobs(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        job = _snapshot.get('by_id', {}).get(item.name)
        if job is None:
            return
        spec = job.spec
        action = _snapshot.get('actions', {}).get(job.id)
        status = {'edit': '等待应用调整', 'delete': '等待删除'}.get(action, STATES[job.state])
        if not action and job.state == 'running' and job.pause_requested:
            status = '等待暂停'
        frames = (spec.frame_end - spec.frame_start) // spec.frame_step + 1
        row = layout.row(align=True)
        row.label(text=item.label, icon='RENDER_ANIMATION')
        row.label(text=status)
        row.label(text=f'{spec.frame_start}–{spec.frame_end}')
        row.label(text=f'{job.completed_frames}/{frames}')

    def filter_items(self, context, data, propname):
        items = getattr(data, propname)
        return bpy.types.UI_UL_list.filter_items_by_name(self.filter_name, self.bitflag_filter_item, items, 'label'), []


class BRR_PT_queue(bpy.types.Panel):
    bl_label = '渲染助手'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'output'

    def draw(self, context):
        layout, pg = self.layout, context.window_manager.brr
        if os.name != 'nt':
            layout.label(text='此扩展需要 Windows', icon='ERROR')
            return
        form = layout.box()
        form.operator('brr.from_scene', icon='SCENE_DATA')
        form.prop(pg, 'project')
        form.prop(pg, 'scene')
        form.prop(pg, 'custom')
        if pg.custom:
            row = form.row(align=True)
            for field in ('first', 'last', 'step'):
                row.prop(pg, field)
            for field in ('output', 'prefix', 'fmt'):
                form.prop(pg, field)
        else:
            form.label(text='读取文件保存时的渲染设置和帧范围', icon='FILE_BLEND')
        form.prop(pg, 'cpu')
        form.prop(pg, 'restart_from_beginning')
        row = form.row()
        row.enabled = _submission is None
        row.operator('brr.submit', icon='ADD')
        if _status:
            form.label(text=_status)
        layout.label(text=f'任务队列 · 后台{"在线" if _snapshot.get("alive") else "未运行"}')
        header = layout.row(align=True)
        for name in ('项目', '状态', '帧范围', '已完成'):
            header.label(text=name)
        layout.template_list('BRR_UL_jobs', '', pg, 'queue_rows', pg, 'queue_index', rows=5)
        if not 0 <= pg.queue_index < len(pg.queue_rows):
            return
        job = _snapshot.get('by_id', {}).get(pg.queue_rows[pg.queue_index].name)
        if job is None:
            return
        spec = job.spec
        card = layout.box()
        count = (spec.frame_end - spec.frame_start) // spec.frame_step + 1
        card.progress(factor=min(1.0, job.completed_frames / count), type='BAR',
                      text=f'{job.completed_frames}/{count} 帧')
        engine = {'BLENDER_EEVEE': 'Eevee', 'CYCLES': 'Cycles'}.get(job.engine, '待确认')
        frame = job.current_frame if job.current_frame is not None else '—'
        card.label(text=f'{spec.scene} · {engine} · {spec.format} · 步长 {spec.frame_step} · 当前帧 {frame}')
        card.label(text=spec.output_dir, icon='FILE_FOLDER')
        if job.seconds_per_frame and job.completed_frames < count:
            minutes = (count - job.completed_frames) * job.seconds_per_frame / 60
            card.label(text=f'预计剩余 {minutes:.1f} 分钟')
        if job.reason:
            card.label(text=job.reason.splitlines()[0][:160], icon='INFO')
        controls = card.row(align=True)
        controls.operator_context = 'INVOKE_DEFAULT'
        action = _snapshot.get('actions', {}).get(job.id)
        if action != 'delete':
            controls.operator('brr.edit_job', icon='GREASEPENCIL').job_id = job.id
            job_button(controls, job, 'delete', '删除', 'TRASH')
        row = card.row(align=True)
        if not action and job.state in ('queued', 'queued_profile', 'queued_output', 'queued_resume', 'running', 'paused_disk') and not job.pause_requested:
            job_button(row, job, 'pause', '暂停', 'PAUSE')
        if not action and (job.state in ('paused_manual', 'paused_disk', 'failed') or (
                job.state == 'running' and job.pause_requested)):
            job_button(row, job, 'resume', '继续', 'PLAY')
        job_button(row, job, 'output', '输出', 'FILE_FOLDER')
        if job.log_path:
            job_button(row, job, 'log', '日志', 'TEXT')
        for item in _snapshot.get('histories', {}).get(job.id, []):
            if item.action:
                attempted = item.frame if item.frame is not None else '—'
                saved = item.last_published if item.last_published is not None else '—'
                card.label(text=f'{ACTIONS.get(item.action, item.action)} · 帧 {attempted} · 成品 {saved}')


def background_start_status(snapshot):
    if 'alive' not in snapshot:
        return '正在检查后台…', False, 'TIME'
    if snapshot.get('upgrade'):
        return '更新旧版后台', True, 'FILE_REFRESH'
    if snapshot['alive']:
        return '后台运行中 · 已启动', False, 'CHECKMARK'
    return '启动后台 · 未运行', True, 'PLAY'


class BRR_PT_service(bpy.types.Panel):
    bl_label = '后台、关机与登录恢复'
    bl_parent_id = 'BRR_PT_queue'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'output'
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout, pg = self.layout, context.window_manager.brr
        label, available, icon = background_start_status(_snapshot)
        start = layout.row()
        start.enabled = available
        start.operator('brr.service', text=label, icon=icon).action = 'start'
        row = layout.row(align=True)
        row.prop(pg, 'concurrency')
        row.operator('brr.service', text='应用').action = 'concurrency'
        layout.label(text=f'当前并发上限 {_snapshot.get("concurrency", 1)}')
        recovery = layout.box()
        enabled = _snapshot.get('logon')
        status_label = {True: '已启用', False: '未启用', None: '未能读取'}
        recovery.label(text=f'重启后登录续渲 · {status_label[enabled]}')
        recovery.operator('brr.service', text='关闭登录续跑' if enabled else '启用登录续跑',
                          icon='CHECKBOX_HLT' if enabled else 'CHECKBOX_DEHLT').action = 'logon'
        restart = _snapshot.get('blue_screen_restart')
        recovery.label(text=f'Windows 蓝屏自动重启 · {status_label[restart]}')
        recovery.operator('brr.service', text='打开 Windows 高级系统设置').action = 'recovery_options'
        retry = _snapshot.get('auto_retry')
        retry_status = '等待后台更新' if _snapshot.get('upgrade') and retry is False else status_label[retry]
        retry_limit = _snapshot.get('retry_limit')
        if retry and retry_limit == 0:
            retry_status = '未启用（重试次数为 0）'
        recovery.label(text=f'渲染失败自动重试 · {retry_status}')
        recovery.operator('brr.service', text='关闭失败自动重试' if retry else '启用失败自动重试',
                          icon='CHECKBOX_HLT' if retry else 'CHECKBOX_DEHLT').action = 'auto_retry'
        retry_row = recovery.row(align=True)
        retry_row.prop(pg, 'retry_limit')
        retry_row.operator('brr.service', text='应用').action = 'retry_limit'
        retry_row.operator('brr.service', text='默认').action = 'retry_default'
        recovery.label(text='当前重试策略 · 默认' if retry_limit is None else f'当前每帧最多重试 {retry_limit} 次')
        power = layout.box()
        status = _snapshot.get('shutdown', {'phase': 'off'})
        state = status['phase']
        if state in SHUTDOWN_ACTIVE:
            if state == 'countdown':
                remaining = max(0, math.ceil(status['deadline'] - time.time()))
                power.label(text=f'{remaining} 秒后关机', icon='TIME')
            elif state == 'dispatching':
                power.label(text='正在提交关机请求', icon='TIME')
            else:
                power.label(text='等待本轮所有任务渲染成功', icon='TIME')
            power.operator('brr.service', text='取消自动关机').action = 'cancel_shutdown'
        else:
            power.operator_context = 'INVOKE_DEFAULT'
            power.operator('brr.service', text='本轮队列完成后关机').action = 'arm_shutdown'
            if state == 'error':
                power.label(text=f'关机请求失败：{status["message"][:100]}', icon='ERROR')
            if state == 'requested':
                power.label(text='已向 Windows 提交关机请求')
        layout.operator('brr.service', text='打开队列与日志目录', icon='FILE_FOLDER').action = 'data'
        layout.operator('brr.service', text='卸载前停用后台与登录任务').action = 'uninstall'


class BRR_PT_smtp(bpy.types.Panel):
    bl_label = 'SMTP 邮件通知'
    bl_parent_id = 'BRR_PT_queue'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'output'
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout, pg = self.layout, context.window_manager.brr
        for key in ('enabled', 'host', 'port', 'security', 'username', 'sender', 'recipient'):
            layout.prop(pg, f'smtp_{key}')
        row = layout.row(align=True)
        row.operator('brr.smtp', text='读取配置').action = 'load'
        row.operator('brr.smtp', text='保存设置').action = 'save'
        row.operator('brr.smtp', text='设置密码').action = 'password'
        row.operator('brr.smtp', text='发送测试邮件').action = 'test'
        if not bpy.app.online_access:
            layout.label(text='Blender 当前禁用联网', icon='INFO')
        mail = _snapshot.get('mail', [])
        outbox = layout.box()
        outbox.label(text=f'待投递 {sum(not item["sending"] for item in mail)} 封')
        for item in mail:
            row = outbox.row(align=True)
            row.label(text=item['title'], icon='TIME' if item['sending'] else 'FILE_TEXT')
            if item['sending']:
                row.label(text='投递中')
            else:
                cancel = row.operator('brr.smtp', text='取消', icon='X')
                cancel.action, cancel.job_id, cancel.event_key = 'cancel', item['job_id'], item['event_key']
        if any(not item['sending'] for item in mail):
            outbox.operator('brr.smtp', text='取消全部待投递', icon='TRASH').action = 'cancel_all'
        test = _snapshot.get('test')
        if test:
            if test['delivered']:
                label = '测试邮件已发送'
            elif test['cancelled']:
                label = '测试邮件已取消'
            elif test['sending']:
                label = '测试邮件投递中'
            else:
                label = test['last_error'] or '测试邮件待发送'
            layout.label(text=label)


class BRR_PT_feedback(bpy.types.Panel):
    bl_label = '问题反馈'
    bl_parent_id = 'BRR_PT_queue'
    bl_space_type = 'PROPERTIES'
    bl_region_type = 'WINDOW'
    bl_context = 'output'

    def draw(self, context):
        self.layout.operator('wm.url_open', text='前往 B 站个人主页反馈', icon='HELP').url = BILIBILI_PROFILE


CLASSES = (BRR_QueueRow, BRR_Settings, BRR_OT_from_scene, BRR_OT_submit, BRR_OT_job, BRR_OT_edit_job,
           BRR_OT_service, BRR_OT_smtp, BRR_UL_jobs, BRR_PT_queue, BRR_PT_service, BRR_PT_smtp, BRR_PT_feedback)


def register():
    global _executor
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.brr = PointerProperty(type=BRR_Settings)
    _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='render-queue')
    if os.name == 'nt':
        bpy.app.timers.register(refresh, first_interval=.3, persistent=True)


def unregister():
    global _executor, _queue, _snapshot, _status, _submission
    if bpy.app.timers.is_registered(refresh):
        bpy.app.timers.unregister(refresh)
    if _executor:
        _executor.shutdown(wait=False, cancel_futures=True)
    _executor, _queue, _snapshot, _status, _submission = None, None, {}, '', None
    del bpy.types.WindowManager.brr
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
