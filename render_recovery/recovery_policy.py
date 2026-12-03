from dataclasses import dataclass
from typing import Literal

RecoveryAction = Literal['retry_original', 'run_alone', 'disable_persistent_data', 'use_cpu',
                         'wait_for_disk', 'pause_failed']


@dataclass(frozen=True)
class CrashContext:
    engine: str | None
    frame: int | None
    reason: str
    settings: dict
    retries: int
    original: int
    parallel: bool
    persistent: bool
    allow_cpu_fallback: bool
    retry_limit: int | None = None


def decide_recovery(context: CrashContext) -> RecoveryAction:
    if context.reason == 'disk':
        return 'wait_for_disk'
    limit = 4 if context.retry_limit is None else context.retry_limit
    if context.retries >= limit or context.reason in ('configuration', 'output_conflict', 'start'):
        return 'pause_failed'
    if context.reason in ('gpu_memory', 'memory'):
        if context.parallel and not context.settings.get('exclusive'):
            return 'run_alone'
        if context.engine == 'CYCLES':
            if context.persistent and not context.settings.get('disable_persistent_data'):
                return 'disable_persistent_data'
            if context.reason == 'gpu_memory' and context.allow_cpu_fallback and not context.settings.get('use_cpu'):
                return 'use_cpu'
    return 'retry_original' if context.retry_limit is not None or context.original == 0 else 'pause_failed'


def classify_error(error: str) -> str:
    error = error.lower()
    if any(text in error for text in ('no space left', 'not enough space on the disk', 'disk full',
                                      'disk quota exceeded', '磁盘空间不足')):
        return 'disk'
    if any(text in error for text in ('out of memory', 'memory allocation failed', 'bad_alloc',
                                      'failed to allocate', 'out_of_device_memory', 'insufficient memory')):
        if any(text in error for text in ('cuda', 'optix', 'gpu', 'hip error', 'vram', 'device_memory', 'oneapi')):
            return 'gpu_memory'
        return 'memory'
    return 'unknown'
