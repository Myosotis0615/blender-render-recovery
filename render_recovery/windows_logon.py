import csv
import os
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

TASK_NS = 'http://schemas.microsoft.com/windows/2004/02/mit/task'
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def system_exe(name):
    return str(Path(os.environ['SystemRoot']) / 'System32' / f'{name}.exe')


def current_user_sid():
    result = subprocess.check_output([system_exe('whoami'), '/user', '/fo', 'csv', '/nh'],
                                     creationflags=NO_WINDOW, timeout=15)
    return next(csv.reader(result.decode('ascii', errors='replace').splitlines()))[1]


def task_name(sid):
    return f'BlenderRenderRecovery-{sid}'


def task_definition(sid, manager_path: Path):
    root = ET.Element('Task', {'xmlns': TASK_NS, 'version': '1.3'})
    ET.SubElement(ET.SubElement(root, 'RegistrationInfo'), 'Description').text = 'Resume Blender render queue at logon'
    trigger = ET.SubElement(ET.SubElement(root, 'Triggers'), 'LogonTrigger')
    ET.SubElement(trigger, 'UserId').text = sid
    principal = ET.SubElement(ET.SubElement(root, 'Principals'), 'Principal', {'id': 'RenderUser'})
    ET.SubElement(principal, 'UserId').text = sid
    ET.SubElement(principal, 'LogonType').text = 'InteractiveToken'
    ET.SubElement(principal, 'RunLevel').text = 'LeastPrivilege'
    settings = ET.SubElement(root, 'Settings')
    for key, value in {'MultipleInstancesPolicy': 'IgnoreNew', 'DisallowStartIfOnBatteries': 'false',
                       'StopIfGoingOnBatteries': 'false', 'StartWhenAvailable': 'true',
                       'ExecutionTimeLimit': 'PT0S'}.items():
        ET.SubElement(settings, key).text = value
    action = ET.SubElement(ET.SubElement(root, 'Actions', {'Context': 'RenderUser'}), 'Exec')
    ET.SubElement(action, 'Command').text = str(manager_path)
    ET.SubElement(action, 'Arguments').text = 'run'
    ET.SubElement(action, 'WorkingDirectory').text = str(manager_path.parent)
    return ET.tostring(root, encoding='utf-16', xml_declaration=True)


def set_logon_recovery(enabled: bool, manager_path: Path) -> None:
    sid = current_user_sid()
    args = [system_exe('schtasks')]
    name = task_name(sid)
    if enabled:
        manager_path = manager_path.resolve(strict=True)
        with tempfile.NamedTemporaryFile(suffix='.xml', delete_on_close=False) as document:
            document.write(task_definition(sid, manager_path))
            document.close()
            result = subprocess.run(args + ['/create', '/tn', name, '/xml', document.name, '/f'],
                                    capture_output=True, creationflags=NO_WINDOW, timeout=30)
    else:
        result = subprocess.run(args + ['/delete', '/tn', name, '/f'],
                                capture_output=True, creationflags=NO_WINDOW, timeout=30)
        if result.returncode and ('cannot find' in result.stderr.decode('oem', errors='replace').lower()
                                  or '找不到' in result.stderr.decode('oem', errors='replace')):
            return
    if result.returncode:
        detail = (result.stderr or result.stdout).decode('oem', errors='replace').strip()
        raise OSError(f'Windows 任务计划程序：{detail}')
