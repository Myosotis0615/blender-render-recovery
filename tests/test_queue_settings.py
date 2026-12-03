from pathlib import Path

import pytest

from render_recovery.profile import read_profile


def test_saved_profile_uses_file_active_scene_frame_step_and_names(blender):
    executable, root, env = blender
    fields, names = read_profile(str(executable), root / '保存设置.blend', '', env=env)
    assert fields['scene'] == '已保存的场景'
    assert (fields['frame_start'], fields['frame_end'], fields['frame_step']) == (3, 9, 2)
    assert Path(fields['output_dir']) == root / '序列 输出'
    assert fields['format'] == 'PNG'
    assert fields['overwrite_output'] is False
    assert names == ['镜头_003_成品', '镜头_005_成品', '镜头_007_成品', '镜头_009_成品']


def test_saved_profile_reports_unknown_scene(blender):
    executable, root, env = blender
    with pytest.raises(ValueError, match='不存在'):
        read_profile(str(executable), root / '保存设置.blend', 'Other', env=env)


def test_default_scene_prefers_matching_saved_filename(blender):
    executable, root, env = blender
    fields, names = read_profile(str(executable), root / '同名场景.blend', '', env=env)
    assert fields['scene'] == '同名场景'
    assert fields['frame_start'] == 16
    assert len(names) == 3


def test_manual_output_mode_still_reads_saved_overwrite_policy(blender):
    executable, root, env = blender
    fields, names = read_profile(str(executable), root / 'Cycles 测试.blend', 'Scene', env=env, include_paths=False)
    assert fields == {'overwrite_output': True} and names is None
