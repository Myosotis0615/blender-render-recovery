import json
import os
from pathlib import Path

from .model import FORMATS, file_digest
from .store import JobStore


class ImageReadError(OSError):
    """An image could not be checked because of permissions, I/O or decoder limits."""


def validate_image(path: Path, fmt: str) -> str:
    try:
        if fmt == 'PNG':
            from PIL import Image

            try:
                with Image.open(path, formats=['PNG']) as image:
                    image.verify()
                with Image.open(path, formats=['PNG']) as image:
                    image.load()
            except Image.DecompressionBombError as exc:
                raise ImageReadError('PNG 尺寸超出解码器的安全限制') from exc
            # Pillow stops verifying at IEND. Require its complete, valid footer.
            with path.open('rb') as file:
                file.seek(-12, os.SEEK_END)
                if file.read() != b'\x00\x00\x00\x00IEND\xaeB\x60\x82':
                    raise ValueError('PNG 缺少完整的 IEND')
        else:
            import OpenEXR

            # Surface OS-level failures separately from decoder errors.
            with path.open('rb'):
                pass
            with OpenEXR.File(str(path)) as image:
                if not image.parts or any(not part.channels for part in image.parts):
                    raise ValueError('OpenEXR 缺少像素通道')
        return file_digest(path)
    except ImageReadError:
        raise
    except MemoryError as exc:
        raise ImageReadError(f'内存不足，无法校验 {path.name}') from exc
    except (OSError, RuntimeError, SyntaxError, ValueError) as exc:
        if isinstance(exc, OSError) and exc.errno is not None:
            raise ImageReadError(f'无法读取 {path.name}：{exc}') from exc
        raise ValueError(f'无法完整解码 {path.name}：{exc}') from exc


def file_identity(path):
    try:
        status = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def replace_existing_outputs(job):
    if 'resume_existing' in job.settings:
        return not job.settings['resume_existing']
    return job.settings.get('overwrite_output', False)


def pending_frames(store: JobStore, job_id: str) -> tuple[int, ...]:
    job = store.get(job_id)
    with store.connect() as conn:
        rows = list(conn.execute('''SELECT frames.*,frame_outputs.name AS output_name FROM frames
            LEFT JOIN frame_outputs USING (job_id,frame) WHERE frames.job_id=? ORDER BY frames.frame''', (job_id,)))
    updates, pending, recovered = [], [], []
    overwrite = replace_existing_outputs(job)
    for row in rows:
        frame = row['frame']
        expected = tuple(d for d in (row['intent'], row['digest']) if d)
        digest = None
        if expected or not overwrite:
            try:
                path = final_path(job, row)
                if not path.is_symlink() and path.is_file() and (not overwrite or file_digest(path) in expected):
                    decoded = validate_image(path, job.spec.format)
                    if not overwrite or decoded in expected:
                        digest = decoded
            except (OSError, ValueError):
                pass
        if digest is None:
            pending.append(frame)
        if digest and digest == row['intent'] and row['intent_attempt']:
            recovered.append((frame, row['intent_attempt']))
        if row['verified'] != bool(digest) or (digest and row['intent']):
            updates.append((digest, bool(digest), bool(digest), bool(digest), bool(digest), job_id, frame))
    if updates:
        with store.connect(write=True) as conn:
            current = conn.execute('SELECT state,settings FROM jobs WHERE id=?', (job_id,)).fetchone()
            if current['state'] == 'deleted' or json.loads(current['settings']).get('revision') != job.settings.get('revision'):
                return tuple(pending)
            conn.executemany('''UPDATE frames SET digest=coalesce(?,digest), verified=?,
                previously_published=max(previously_published, ?), intent=CASE WHEN ? THEN NULL ELSE intent END,
                intent_attempt=CASE WHEN ? THEN NULL ELSE intent_attempt END
                WHERE job_id=? AND frame=?''', updates)
            conn.executemany('UPDATE attempts SET last_published=max(coalesce(last_published, ?1), ?1) WHERE id=?2',
                             recovered)
    return tuple(pending)


def publish_frame(store: JobStore, attempt_id: str, frame: int, staged_path: Path, seconds=None) -> None:
    attempt = store.get_attempt(attempt_id)
    job = store.get(attempt.job_id)
    staged_path = Path(staged_path)
    if (staged_path.is_symlink() or staged_path.resolve().parent != attempt.stage_dir(job.spec).resolve()
            or staged_path.suffix.lower() != FORMATS[job.spec.format]):
        raise ValueError('临时图片路径无效')
    digest = validate_image(staged_path, job.spec.format)
    with staged_path.open('rb+') as file:
        os.fsync(file.fileno())
    overwrite = replace_existing_outputs(job)
    for _ in range(3):
        existing_digest = None
        identity = None
        with store.connect(write=True) as conn:
            row = conn.execute('''SELECT frames.*,frame_outputs.name AS output_name FROM frames
                JOIN jobs ON jobs.id=frames.job_id LEFT JOIN frame_outputs ON
                frame_outputs.job_id=frames.job_id AND frame_outputs.frame=frames.frame
                WHERE jobs.attempt_id=? AND jobs.state='running' AND frames.frame=?''',
                (attempt_id, frame)).fetchone()
            if not row or row['verified']:
                raise ValueError('此尝试没有该帧的发布权')
            final = final_path(job, row)
            exists = os.path.lexists(final)
            if exists and (final.is_symlink() or not final.is_file()):
                raise ValueError(f'帧输出位置不是普通文件：{final}')
            if exists and not overwrite:
                identity = file_identity(final)
                if identity is None:
                    continue
                try:
                    existing_digest = validate_image(final, job.spec.format)
                except ValueError:
                    pass
            conn.execute('UPDATE frames SET intent=?, intent_attempt=? WHERE job_id=? AND frame=?',
                         (existing_digest or digest, attempt_id, job.id, frame))
        if identity is not None and file_identity(final) != identity:
            continue
        try:
            if existing_digest:
                staged_path.unlink()
            elif exists:
                os.replace(staged_path, final)
            elif os.name == 'nt':
                os.rename(staged_path, final)
            else:
                os.link(staged_path, final)
                staged_path.unlink()
        except FileExistsError:
            continue
        store.mark_published(attempt_id, frame, existing_digest or digest, None if existing_digest else seconds)
        return
    raise OSError(f'帧输出正在被其他程序更改：{final}')


def final_path(job, row):
    if row['output_name'] is not None:
        return Path(job.spec.output_dir) / row['output_name']
    return job.spec.output_path(row['frame'])
