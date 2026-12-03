from dataclasses import replace
from pathlib import Path
import os

import pytest
from PIL import Image

from render_recovery.frames import pending_frames, publish_frame
from render_recovery.model import JobSpec, file_digest, target_frames
from render_recovery.store import JobStore


@pytest.fixture
def queue(tmp_path):
    blend = tmp_path / '项目.blend'
    blend.write_bytes(b'saved project')
    spec = JobSpec(str(blend), file_digest(blend), str(blend), (5, 2, 2),
                   'Scene', -2, 6, 3, str(tmp_path / 'render'), 'shot_', 'PNG', False)
    return JobStore(tmp_path / 'jobs.sqlite'), spec


def stage(attempt, spec, frame):
    path = attempt.stage_dir(spec) / f'{frame}.png'
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new('RGB', (32, 32)).save(path)
    return path


def test_sparse_ranges(queue):
    assert target_frames(queue[1]) == (-2, 1, 4)


def test_existing_output_path(queue):
    store, spec = queue
    store.submit(spec)
    with pytest.raises(ValueError, match='输出'):
        store.submit(replace(spec, frame_start=1))
    path = spec.output_path(-2)
    other = path.with_name('other_-002.png')
    other.write_bytes(b'external')
    assert store.submit(replace(spec, output_prefix='other_'))
    assert other.read_bytes() == b'external'


def test_existing_valid_frames_are_reused_and_partial_frames_repaired(queue):
    store, spec = queue
    Path(spec.output_dir).mkdir()
    existing = spec.output_path(-2)
    Image.new('RGB', (32, 32), 'red').save(existing)
    mtime = existing.stat().st_mtime_ns
    partial = spec.output_path(1)
    partial.write_bytes(existing.read_bytes()[:50])
    job_id = store.submit(spec, overwrite=False)
    with store.connect(write=True) as conn:
        conn.execute("UPDATE jobs SET state='queued' WHERE state='queued_profile'")
    assert store.get(job_id).state == 'queued_output'
    store.promote_profiles()
    assert pending_frames(store, job_id) == (1, 4)
    attempt = store.claim(job_id)
    publish_frame(store, attempt.id, 1, stage(attempt, spec, 1))
    assert pending_frames(store, job_id) == (4,)
    assert existing.stat().st_mtime_ns == mtime
    with Image.open(partial) as image:
        image.load()


def test_resubmitting_a_sparse_sequence_reuses_existing_frames_even_with_saved_overwrite(queue):
    store, spec = queue
    Path(spec.output_dir).mkdir()
    for frame in (-2, 4):
        Image.new('RGB', (32, 32), 'blue').save(spec.output_path(frame))
    job_id = store.submit(spec, overwrite=True, resume_existing=True)
    assert store.get(job_id).state == 'queued_resume'
    assert pending_frames(store, job_id) == (1,)
    assert store.get(job_id).completed_frames == 2


def test_continue_upgrades_old_task_with_an_existing_sequence(queue):
    store, spec = queue
    job_id = store.submit(spec, overwrite=True)
    store.request_pause(job_id)
    Image.new('RGB', (32, 32), 'blue').save(spec.output_path(-2))
    store.request_resume(job_id, require_current=True)
    assert pending_frames(store, job_id) == (1, 4)


def test_explicit_rerender_keeps_its_policy_on_retry(queue):
    store, spec = queue
    job_id = store.submit(spec, overwrite=False, resume_existing=False)
    store.request_pause(job_id)
    Image.new('RGB', (32, 32), 'blue').save(spec.output_path(-2))
    store.request_resume(job_id, require_current=True)
    assert pending_frames(store, job_id) == (-2, 1, 4)


def test_editing_to_a_different_scene_does_not_reuse_its_previous_images(queue):
    store, spec = queue
    job_id = store.submit(spec, resume_existing=True)
    Image.new('RGB', (32, 32), 'blue').save(spec.output_path(-2))
    assert pending_frames(store, job_id) == (1, 4)
    store.request_edit(job_id, replace(spec, scene='Another scene'))
    assert pending_frames(store, job_id) == (-2, 1, 4)


def test_completed_paths_can_be_submitted_again_and_overwritten(queue):
    store, spec = queue
    spec = replace(spec, frame_end=-2)
    first = store.submit(spec)
    attempt = store.claim(first)
    original_stage = stage(attempt, spec, -2)
    Image.new('RGB', (32, 32), 'red').save(original_stage)
    publish_frame(store, attempt.id, -2, original_stage)
    assert store.complete(first, attempt.id)
    # A queue created by the previous release still has this historical reservation.
    with store.connect(write=True) as conn:
        conn.execute('UPDATE frames SET path_key=? WHERE job_id=?', (os.path.normcase(str(spec.output_path(-2))), first))
    original = spec.output_path(-2).read_bytes()
    second = store.submit(spec, overwrite=True)
    store.promote_profiles()
    assert pending_frames(store, second) == (-2,)
    attempt = store.claim(second)
    publish_frame(store, attempt.id, -2, stage(attempt, spec, -2))
    assert spec.output_path(-2).read_bytes() != original
    assert pending_frames(store, second) == ()


def test_publish_keeps_a_valid_file_that_arrived_after_scan(queue):
    store, spec = queue
    job_id = store.submit(spec, overwrite=False)
    store.promote_profiles()
    attempt = store.claim(job_id)
    assert pending_frames(store, job_id) == (-2, 1, 4)
    existing = spec.output_path(-2)
    Image.new('RGB', (32, 32), 'red').save(existing)
    original = existing.read_bytes()
    publish_frame(store, attempt.id, -2, stage(attempt, spec, -2))
    assert existing.read_bytes() == original
    assert pending_frames(store, job_id) == (1, 4)


def test_no_overwrite_keeps_an_image_when_validation_is_inconclusive(queue, monkeypatch):
    from render_recovery.frames import ImageReadError

    store, spec = queue
    job_id = store.submit(spec, overwrite=False)
    store.promote_profiles()
    attempt = store.claim(job_id)
    final = spec.output_path(-2)
    Image.new('RGB', (32, 32), 'red').save(final)
    original = final.read_bytes()
    staged = stage(attempt, spec, -2)
    Image.new('RGB', (1, 1)).save(staged)
    monkeypatch.setattr(Image, 'MAX_IMAGE_PIXELS', 1)
    with pytest.raises(ImageReadError):
        publish_frame(store, attempt.id, -2, staged)
    assert final.read_bytes() == original


def test_no_overwrite_rechecks_a_frame_replaced_during_validation(queue, monkeypatch):
    import render_recovery.frames as frames

    store, spec = queue
    job_id = store.submit(spec, overwrite=False)
    store.promote_profiles()
    attempt = store.claim(job_id)
    final = spec.output_path(-2)
    final.write_bytes(b'partial')
    staged = stage(attempt, spec, -2)
    actual_validate = frames.validate_image

    def finish_externally(path, fmt):
        if path == final and path.read_bytes() == b'partial':
            Image.new('RGB', (32, 32), 'red').save(path)
            raise ValueError('the prior copy was truncated')
        return actual_validate(path, fmt)

    monkeypatch.setattr(frames, 'validate_image', finish_externally)
    publish_frame(store, attempt.id, -2, staged)
    with Image.open(final) as image:
        assert image.getpixel((0, 0)) == (255, 0, 0)


def test_duplicate_claim(queue):
    store, spec = queue
    job_id = store.submit(spec)
    store.claim(job_id)
    with pytest.raises(ValueError):
        store.claim(job_id)


@pytest.mark.parametrize('fmt', ['PNG', 'OPEN_EXR'])
def test_truncated_image_is_pending(queue, fmt):
    store, spec = queue
    spec = replace(spec, format=fmt)
    job_id = store.submit(spec)
    attempt = store.claim(job_id)
    path = stage(attempt, spec, -2)
    if fmt == 'OPEN_EXR':
        import numpy as np
        import OpenEXR

        path = path.with_suffix('.exr')
        with OpenEXR.File({}, {'R': np.ones((32, 32), dtype=np.float32)}) as exr:
            exr.write(str(path))
    path.write_bytes(path.read_bytes()[:-20])
    with pytest.raises(ValueError):
        publish_frame(store, attempt.id, -2, path)
    assert pending_frames(store, job_id) == (-2, 1, 4)


def test_rename_before_commit_is_reconciled(queue, monkeypatch):
    store, spec = queue
    job_id = store.submit(spec)
    attempt = store.claim(job_id)

    def interrupted(*args):
        raise RuntimeError('after rename')

    monkeypatch.setattr(store, 'mark_published', interrupted)
    with pytest.raises(RuntimeError, match='after rename'):
        publish_frame(store, attempt.id, -2, stage(attempt, spec, -2))
    assert spec.output_path(-2).is_file()
    assert pending_frames(JobStore(store.path), job_id) == (1, 4)
    assert store.get_attempt(attempt.id).last_published == -2


def test_changed_project_is_paused(queue):
    store, spec = queue
    job_id = store.submit(spec)
    spec_path = spec.blend_path
    Path(spec_path).write_bytes(b'updated')
    assert not store.verify_project(job_id)
    assert store.get(job_id).state == 'blocked_project_changed'


def test_profile_paths_are_used_for_publication(queue):
    store, spec = queue
    job_id = store.submit(spec, ['序列A', '序列B', '序列C'])
    assert store.get(job_id).state == 'queued_profile'
    store.promote_profiles()
    attempt = store.claim(job_id)
    publish_frame(store, attempt.id, -2, stage(attempt, spec, -2))
    assert (Path(spec.output_dir) / '序列A').is_file()
    assert pending_frames(store, job_id) == (1, 4)


def test_edit_after_frame_keeps_compatible_finished_images(queue):
    store, spec = queue
    job_id = store.submit(spec)
    attempt = store.claim(job_id)
    store.request_edit(job_id, replace(spec, frame_end=7))
    assert store.get(job_id).pause_requested and store.get(job_id).spec == spec
    publish_frame(store, attempt.id, -2, stage(attempt, spec, -2))
    store.apply_task_action(job_id, attempt.id, 0)
    assert pending_frames(store, job_id) == (1, 4, 7)
    assert store.get(job_id).state == 'queued'


def test_deleting_running_job_keeps_images_and_hides_row(queue):
    store, spec = queue
    job_id = store.submit(spec)
    attempt = store.claim(job_id)
    publish_frame(store, attempt.id, -2, stage(attempt, spec, -2))
    store.request_delete(job_id)
    assert store.get(job_id).pause_requested
    store.apply_task_action(job_id, attempt.id, 0)
    assert not store.list_jobs()
    assert spec.output_path(-2).is_file()
    store.submit(replace(spec, frame_start=1))


def test_edit_conflict_keeps_the_original_queued_task(queue):
    store, spec = queue
    job_id = store.submit(spec)
    other = replace(spec, output_prefix='other_')
    store.submit(other)
    with pytest.raises(ValueError, match='已由其他任务占用'):
        store.request_edit(job_id, other)
    assert store.get(job_id).spec == spec and store.get(job_id).state == 'queued'


def test_completion_requires_current_task_revision(queue):
    store, spec = queue
    job_id = store.submit(spec)
    store.request_edit(job_id, replace(spec, frame_end=7))
    with store.connect(write=True) as conn:
        conn.execute('UPDATE frames SET verified=1 WHERE job_id=?', (job_id,))
    assert not store.complete(job_id, revision='')
    assert store.complete(job_id, revision=store.get(job_id).settings['revision'])
