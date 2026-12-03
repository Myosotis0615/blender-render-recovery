import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

FORMATS = {'PNG': '.png', 'OPEN_EXR': '.exr'}
ENGINES = {'CYCLES', 'BLENDER_EEVEE'}
FRAME_LIMIT = 1_048_574
SHUTDOWN_KEY = 'shutdown_after_queue'
SHUTDOWN_ACTIVE = {'armed', 'countdown', 'dispatching'}


def data_dir() -> Path:
    return Path(os.environ.get('BLENDER_RENDER_RECOVERY_HOME') or
                Path(os.environ['LOCALAPPDATA']) / 'BlenderRenderRecovery')


def file_digest(path: Path | str) -> str:
    with open(path, 'rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


@dataclass(frozen=True)
class JobSpec:
    blend_path: str
    blend_sha256: str
    blender_path: str
    blender_version: tuple[int, int, int]
    scene: str
    frame_start: int
    frame_end: int
    frame_step: int
    output_dir: str
    output_prefix: str
    format: str
    allow_cpu_fallback: bool

    def output_path(self, frame: int) -> Path:
        return Path(self.output_dir) / f'{self.output_prefix}{frame:04d}{FORMATS[self.format]}'


def target_frames(spec: JobSpec) -> tuple[int, ...]:
    if not -FRAME_LIMIT <= spec.frame_start <= spec.frame_end <= FRAME_LIMIT or spec.frame_step < 1:
        raise ValueError('请检查帧范围和步长')
    return tuple(range(spec.frame_start, spec.frame_end + 1, spec.frame_step))


@dataclass(frozen=True)
class Job:
    id: str
    spec: JobSpec
    state: str
    attempt_id: str | None
    engine: str | None
    current_frame: int | None
    pause_requested: bool
    settings: dict
    reason: str
    created: float
    started: float | None
    completed_frames: int
    seconds_per_frame: float | None
    log_path: str


@dataclass(frozen=True)
class Attempt:
    id: str
    job_id: str
    engine: str | None
    frame: int | None
    persistent: bool
    log_path: str
    command: str
    error: str
    error_kind: str
    exit_code: int | None
    action: str
    last_published: int | None
    started_at: float
    ended_at: float | None

    def stage_dir(self, spec: JobSpec) -> Path:
        return Path(spec.output_dir) / '.blender-render-recovery' / self.job_id / self.id
