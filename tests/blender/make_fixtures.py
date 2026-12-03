import sys
from pathlib import Path

import bpy

root = Path(sys.argv[sys.argv.index('--') + 1])
assert bpy.app.version[:2] == (5, 2), bpy.app.version
scene = bpy.context.scene
scene.render.resolution_x = scene.render.resolution_y = 32
scene.render.resolution_percentage = 100
scene.frame_end = 3
scene.cycles.samples = 1
scene.eevee.taa_render_samples = 1
bpy.context.preferences.filepaths.save_version = 0
for name, engine, fmt, save in [
    ('Cycles 测试', 'CYCLES', 'PNG', True),
    ('Eevee 测试', 'BLENDER_EEVEE', 'OPEN_EXR', True),
    ('disabled', 'CYCLES', 'PNG', False),
]:
    scene.render.engine = engine
    scene.render.image_settings.file_format = fmt
    scene.render.save_output = save
    bpy.ops.wm.save_as_mainfile(filepath=str(root / f'{name}.blend'))
scene.render.save_output = True
compositor = bpy.data.node_groups.new('Outer compositor', 'CompositorNodeTree')
nested = bpy.data.node_groups.new('Nested writes', 'CompositorNodeTree')
nested.nodes.new('CompositorNodeOutputFile')
compositor.nodes.new('CompositorNodeGroup').node_tree = nested
scene.compositing_node_group = compositor
bpy.ops.wm.save_as_mainfile(filepath=str(root / 'nested.blend'))
(root / 'version.txt').write_text('.'.join(map(str, bpy.app.version)))
scene.compositing_node_group = None
scene.name = '已保存的场景'
scene.frame_start, scene.frame_end, scene.frame_step = 3, 9, 2
scene.render.filepath = '//序列 输出/镜头_###_成品'
scene.render.use_file_extension = False
scene.render.use_overwrite = False
bpy.ops.wm.save_as_mainfile(filepath=str(root / '保存设置.blend'))
named = scene.copy()
named.name = '同名场景'
named.use_fake_user = True
named.frame_start, named.frame_end, named.frame_step = 16, 20, 2
bpy.ops.wm.save_as_mainfile(filepath=str(root / '同名场景.blend'))
