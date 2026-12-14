#!/usr/bin/env python3
"""One-host migration for the three taki-* services reported on 2026-10-22.

Run on that Linux host as root: prepare, apply, status, or rollback.
Never imports the application, rotates keys, or changes Nginx.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.request

OLD = Path(os.getenv('TAKI_MIGRATE_OLD_DIR', '/srv/taki-legacy/releases/0f8a000-r1'))
SOURCE = Path(os.getenv('TAKI_MIGRATE_SOURCE_DIR', '/srv/taki-legacy/Taki-Shiina_Bot/Taki_Shiina_Bot'))
NEW = Path(os.getenv('TAKI_MIGRATE_NEW_DIR', '/srv/taki/releases/0f8a000-r1'))
DATA = Path(os.getenv('TAKI_MIGRATE_DATA_DIR', '/var/lib/taki'))
CONFIG = Path(os.getenv('TAKI_MIGRATE_CONFIG_PATH', '/etc/taki/backend.env'))
STATE = Path(os.getenv('TAKI_MIGRATE_STATE_DIR', '/var/lib/taki-nonroot-migration'))
SERVICES = ('taki-auth', 'taki-http', 'taki-ws')
DATA_DROP = '95-taki-data.conf'
USER_DROP = '99-taki-nonroot.conf'
MARKER = '# Managed by migrate_taki_nonroot.py\n'
SKIP = {'.venv', '.git', '__pycache__', '.pytest_cache'}


def run(*args: str) -> str:
    result = subprocess.run([str(x) for x in args], capture_output=True, text=True)
    if result.returncode:
        # Logs stay on the server, root-only. Do not echo configuration/credentials.
        with (STATE / 'commands.log').open('a', encoding='utf-8') as log:
            log.write(f'\n{args[0]}: exit {result.returncode}\n')
            log.write(result.stdout + result.stderr)
        raise RuntimeError(f'{args[0]} failed; details: {STATE}/commands.log')
    return result.stdout.strip()


def prop(service: str, name: str) -> str:
    return run('systemctl', 'show', service, '--no-pager', f'--property={name}', '--value')


def drop(service: str, name: str) -> Path:
    return Path('/etc/systemd/system') / (service + '.service.d') / name


def save(phase: str) -> None:
    tmp = STATE / 'state.tmp'
    tmp.write_text(json.dumps({'phase': phase}), encoding='utf-8')
    tmp.replace(STATE / 'state.json')


def phase() -> str:
    return json.loads((STATE / 'state.json').read_text(encoding='utf-8'))['phase']


def migrate_unit(text: str) -> str:
    if not all(s in text for s in ('ExecStart=', 'WorkingDirectory=', str(OLD))):
        raise ValueError('90-tks-controlled-upgrade.conf does not match the reported deployment')
    return text.replace(str(OLD), str(NEW))


def pinned_requirements(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith('#')]
    if not lines or any(not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*==[A-Za-z0-9_.+!\-]+', x) for x in lines):
        raise ValueError('Installed packages include unpinned/editable/local/direct-URL requirements; no packages changed')
    return '\n'.join(lines) + '\n'


def check_token_writer(text: str) -> None:
    """The pinned release must support writing through its existing token symlink."""
    tree = ast.parse(text)
    stores = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'RefreshTokenStore']
    methods = [node for store in stores for node in store.body if isinstance(node, ast.FunctionDef) and node.name == '_save']
    if len(methods) != 1:
        raise ValueError('Cannot establish deployed refresh-token writer behavior')
    def is_self_path(node: ast.AST) -> bool:
        return isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == 'self' and node.attr == 'path'
    def is_realpath_self(node: ast.AST) -> bool:
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'realpath'
                and isinstance(node.func.value, ast.Attribute) and isinstance(node.func.value.value, ast.Name)
                and node.func.value.value.id == 'os' and node.func.value.attr == 'path'
                and len(node.args) == 1 and is_self_path(node.args[0]))
    calls = [node for node in ast.walk(methods[0]) if isinstance(node, ast.Call)]
    direct_write = any(
        isinstance(call.func, ast.Name) and call.func.id == 'open' and len(call.args) >= 2
        and is_self_path(call.args[0]) and isinstance(call.args[1], ast.Constant) and call.args[1].value == 'w'
        for call in calls
    )
    resolved = {
        target.id for node in ast.walk(methods[0])
        if isinstance(node, ast.Assign) and is_realpath_self(node.value)
        for target in node.targets if isinstance(target, ast.Name)
    }
    replace_calls = [call for call in calls if isinstance(call.func, ast.Attribute) and call.func.attr in ('replace', 'rename')]
    safe_replace = bool(replace_calls) and all(
        call.func.attr == 'replace' and isinstance(call.func.value, ast.Name) and call.func.value.id == 'os'
        and len(call.args) >= 2 and ((isinstance(call.args[1], ast.Name) and call.args[1].id in resolved) or is_realpath_self(call.args[1]))
        for call in replace_calls
    )
    if not ((direct_write and not replace_calls) or safe_replace):
        raise ValueError('Deployed token writer differs: readonly-code symlink layout needs review before migration')


def ignore_for(source: Path):
    def ignore(directory, names):
        ignored = set(names) & SKIP
        if Path(directory) == source:
            ignored |= set(names) & {'.env', 'refresh_tokens.json'} if source == OLD / 'Taki_Shiina_Bot' else set(names) & {'.env'}
        if source == OLD and Path(directory) == OLD / 'Taki_Shiina_Bot':
            ignored |= set(names) & {'.env', 'refresh_tokens.json'}
        return ignored
    return ignore


def inventory(source: Path) -> dict[str, tuple[str, int | str]]:
    result = {}
    ignore = ignore_for(source)
    for directory, dirs, files in os.walk(source, followlinks=False):
        ignored = ignore(directory, dirs + files)
        for name in list(dirs) + files:
            if name in ignored:
                continue
            path = Path(directory) / name
            rel = str(path.relative_to(source))
            if path.is_symlink():
                result[rel] = ('link', os.readlink(path))
            elif path.is_file():
                result[rel] = ('file', path.stat().st_size)
            elif path.is_dir():
                result[rel] = ('directory', 0)
            else:
                raise ValueError(f'Unsupported special file: {path}')
        dirs[:] = [d for d in dirs if d not in ignored]
    return result


def mapped_link(source_link: Path) -> Path:
    target = source_link.resolve(strict=True)
    for old, new in ((SOURCE, DATA), (OLD, NEW)):
        if target.is_relative_to(old):
            relative = target.relative_to(old)
            if any(part in SKIP for part in relative.parts):
                raise ValueError(f'Link points into excluded tooling: {source_link}')
            if target == SOURCE / '.env':
                return CONFIG
            return new / relative
    if target.is_relative_to('/root'):
        raise ValueError(f'Additional private /root dependency: {source_link}')
    return target


def copy_payload(source: Path, destination: Path) -> dict:
    before = inventory(source)
    for name, (kind, _) in before.items():
        if kind == 'link':
            mapped_link(source / name)
    shutil.copytree(source, destination, symlinks=True, ignore=ignore_for(source))
    # Use the same inventory exclusion rules at the destination.
    after = inventory(destination)
    if before != after:
        raise RuntimeError('Copied file/directory inventory or sizes differ; no cutover permitted')
    for name, (kind, _) in before.items():
        if kind == 'link':
            link = destination / name
            target = mapped_link(source / name)
            link.unlink()
            link.symlink_to(target, target_is_directory=(source / name).is_dir())
    return before


def secure_tree(root: Path, uid: int, gid: int, writable: bool) -> None:
    for directory, dirs, files in os.walk(root, followlinks=False):
        path = Path(directory)
        os.chown(path, uid, gid)
        os.chmod(path, 0o700 if writable else 0o750)
        for name in dirs + files:
            path = Path(directory) / name
            if path.is_symlink():
                os.lchown(path, uid, gid)
            elif path.is_file():
                executable = bool(path.stat().st_mode & 0o111)
                os.chown(path, uid, gid)
                os.chmod(path, (0o700 if executable else 0o600) if writable else (0o750 if executable else 0o640))


def replace_link(path: Path, target: Path) -> None:
    temp = path.with_name(path.name + '.taki-migration')
    if os.path.lexists(temp):
        raise RuntimeError(f'Temporary link already exists: {temp}')
    temp.symlink_to(target)
    temp.replace(path)


def account() -> tuple[int, int]:
    import pwd
    import grp
    entry = pwd.getpwnam('taki')
    if entry.pw_uid == 0 or entry.pw_dir != str(DATA) or not entry.pw_shell.endswith('/nologin'):
        raise ValueError('Existing taki account is not the expected dedicated no-login account')
    if grp.getgrnam('taki').gr_gid != entry.pw_gid:
        raise ValueError('The taki account must have primary group taki')
    return entry.pw_uid, entry.pw_gid


def health(expected_uid: int, timeout: int = 90) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    urls = ('http://127.0.0.1:8080/api/v1/health', 'http://127.0.0.1:8000/healthz', 'http://127.0.0.1:8001/healthz')
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            for service, url in zip(SERVICES, urls):
                if prop(service, 'ActiveState') != 'active':
                    raise RuntimeError('Not active')
                pid = int(prop(service, 'MainPID'))
                if pid <= 0 or Path(f'/proc/{pid}').stat().st_uid != expected_uid:
                    raise RuntimeError('Unexpected process identity')
                with opener.open(url, timeout=2) as response:
                    if response.status != 200:
                        raise RuntimeError('Health endpoint failed')
                    json.load(response)
            return
        except (OSError, ValueError, RuntimeError):
            time.sleep(2)
    raise RuntimeError('Service identity/health checks did not pass within 90 seconds')


def original_preflight() -> None:
    expected = {
        'taki-auth': (
            f'{OLD}/.venv/bin/python -m uvicorn Taki_Shiina_Bot.entrypoints.main:app --host 127.0.0.1 --port 8080',
            f'{OLD}/.venv/bin/python -m uvicorn Taki_Shiina_Bot.main:app --host 127.0.0.1 --port 8080',
        ),
        'taki-http': (
            f'{OLD}/.venv/bin/python {OLD}/Taki_Shiina_Bot/entrypoints/http_api.py',
            f'{OLD}/.venv/bin/python {OLD}/Taki_Shiina_Bot/http_api.py',
        ),
        'taki-ws': (
            f'{OLD}/.venv/bin/python {OLD}/Taki_Shiina_Bot/entrypoints/ws_api.py',
            f'{OLD}/.venv/bin/python {OLD}/Taki_Shiina_Bot/ws_api.py',
        ),
    }
    for service in SERVICES:
        if prop(service, 'User') not in ('', 'root'):
            raise ValueError(f'{service}: not the reported root deployment')
        command = prop(service, 'ExecStart')
        if not any(f'argv[]={cmd} ;' in command for cmd in expected[service]):
            raise ValueError(f'{service}: launch command changed')
        env = dict(x.split('=', 1) for x in shlex.split(prop(service, 'Environment')) if '=' in x)
        if env.get('BOT_DATA_DIR') != str(SOURCE):
            raise ValueError(f'{service}: data directory changed')
        for name in (DATA_DROP, USER_DROP):
            if os.path.lexists(drop(service, name)):
                raise ValueError(f'Would overwrite an existing drop-in: {drop(service, name)}')
    for name in ('.env', 'refresh_tokens.json'):
        link = OLD / 'Taki_Shiina_Bot' / name
        if not link.is_symlink() or link.resolve(strict=True) != SOURCE / name:
            raise ValueError(f'Reported state link changed: {link}')
    health(0, timeout=10)


def prepare() -> None:
    if (STATE / 'state.json').exists():
        raise RuntimeError(f'Migration state already exists: {phase()}; use status, do not overwrite it')
    for path in (NEW, DATA, CONFIG):
        if os.path.lexists(path):
            raise ValueError(f'Destination already exists: {path}')
        if any(parent.is_symlink() for parent in path.parents):
            raise ValueError(f'Destination parent is a symlink: {path}')
    original_preflight()
    candidates = {}
    for service in SERVICES:
        original = drop(service, '90-tks-controlled-upgrade.conf').read_text(encoding='utf-8')
        candidates[service] = (original, migrate_unit(original))
    check_token_writer((OLD / 'Taki_Shiina_Bot/services/security/auth_store.py').read_text(encoding='utf-8'))
    # Reject additional path dependencies without printing credential values.
    for line in (SOURCE / '.env').read_text(encoding='utf-8').splitlines():
        match = re.match(r'\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([\'\"]?/(?:root|home/(?!taki\b)[^/\s]+)/.*)', line)
        if match:
            raise ValueError(f'Additional absolute private path in config key: {match[1]}')
    for name, (kind, _) in inventory(SOURCE).items():
        if kind == 'link':
            mapped_link(SOURCE / name)
    save('preparing')
    print('Preparing: services remain running; no application imports or model requests.', flush=True)
    import pwd
    try:
        pwd.getpwnam('taki')
    except KeyError:
        run('useradd', '--system', '--user-group', '--home-dir', str(DATA), '--no-create-home', '--shell', '/usr/sbin/nologin', 'taki')
    uid, gid = account()
    for path in (Path('/srv/taki'), Path('/srv/taki/releases'), CONFIG.parent):
        path.mkdir(parents=True, exist_ok=True)
        os.chown(path, 0, gid)
        os.chmod(path, 0o750)
    for service, (original, candidate) in candidates.items():
        (STATE / f'{service}.90.original').write_text(original, encoding='utf-8')
        (STATE / f'{service}.90.new').write_text(candidate, encoding='utf-8')
    for service in SERVICES:
        (STATE / f'{service}.unit.original').write_text(run('systemctl', 'cat', '--no-pager', service), encoding='utf-8')
    # Fix world-readable original credentials without changing their contents.
    for name in ('.env', 'refresh_tokens.json'):
        os.chmod(SOURCE / name, 0o600)
    shutil.copy2(SOURCE / '.env', CONFIG)
    os.chown(CONFIG, 0, gid)
    os.chmod(CONFIG, 0o640)
    copy_payload(OLD, NEW)
    backend = NEW / 'Taki_Shiina_Bot'
    (backend / '.env').symlink_to(CONFIG)
    (backend / 'refresh_tokens.json').symlink_to(DATA / 'refresh_tokens.json')
    pins = pinned_requirements(run(str(OLD / '.venv/bin/python'), '-m', 'pip', 'freeze', '--all'))
    requirements = STATE / 'installed-requirements.txt'
    requirements.write_text(pins, encoding='utf-8')
    base_python = run(str(OLD / '.venv/bin/python'), '-B', '-c', 'import sys; print(sys._base_executable)')
    run(base_python, '-m', 'venv', str(NEW / '.venv'))
    python = str(NEW / '.venv/bin/python')
    print('Recreating the venv with installed package versions (wheel downloads may take time).', flush=True)
    run(python, '-m', 'pip', 'install', '--only-binary=:all:', '-r', str(requirements))
    run(python, '-m', 'pip', 'check')
    if pinned_requirements(run(python, '-m', 'pip', 'freeze', '--all')) != pins:
        raise RuntimeError('Installed package snapshot differs; services have not been changed')
    secure_tree(NEW, 0, gid, writable=False)
    run('runuser', '-u', 'taki', '--', python, '-B', '-c',
        'from pathlib import Path; import fastapi,uvicorn,httpx,cryptography; '
        f'assert Path({str(CONFIG)!r}).is_file(); '
        f'assert not __import__("os").access({str(NEW)!r}, __import__("os").W_OK); '
        f'open({str(CONFIG)!r}, "rb").read(1)')
    save('prepared')
    print(f'PREPARED. Existing services are unchanged. State/logs: {STATE}')


def write_drop(service: str, name: str, text: str) -> None:
    path = drop(service, name)
    if path.exists() and not path.read_text(encoding='utf-8').startswith(MARKER):
        raise RuntimeError(f'Refusing to replace an unowned drop-in: {path}')
    path.write_text(text, encoding='utf-8')
    os.chmod(path, 0o644)


def remove_owned(service: str, name: str) -> None:
    path = drop(service, name)
    if path.exists():
        if not path.read_text(encoding='utf-8').startswith(MARKER):
            raise RuntimeError(f'Refusing to remove an unowned drop-in: {path}')
        path.unlink()


def data_cutover() -> None:
    # The latest state stays authoritative here, INCLUDING after a root rollback.
    for service in SERVICES:
        write_drop(service, DATA_DROP, MARKER + '[Service]\nEnvironment=BOT_DATA_DIR=' + str(DATA) + '\n')
    replace_link(OLD / 'Taki_Shiina_Bot/.env', CONFIG)
    replace_link(OLD / 'Taki_Shiina_Bot/refresh_tokens.json', DATA / 'refresh_tokens.json')


def rollback() -> None:
    current = phase()
    if current in ('stopping', 'copying', 'aborted-before-cutover'):
        # Recovery if the SSH session/process ended before the data commit.
        run('systemctl', 'start', *SERVICES)
        health(0)
        save('aborted-before-cutover')
        print('Original services recovered before cutover. Original data remains authoritative; partial targets retained.')
        return
    if current not in ('data-ready', 'switching', 'applied', 'rolling-back', 'rolled-back'):
        raise RuntimeError(f'No committed migration to roll back: {current}')
    save('rolling-back')
    run('systemctl', 'stop', *SERVICES)
    data_cutover()
    for service in SERVICES:
        remove_owned(service, USER_DROP)
        original = (STATE / f'{service}.90.original').read_text(encoding='utf-8')
        drop(service, '90-tks-controlled-upgrade.conf').write_text(original, encoding='utf-8')
    run('systemctl', 'daemon-reload')
    run('systemctl', 'start', *SERVICES)
    health(0)
    save('rolled-back')
    print('ROLLED BACK to root/original code paths. Latest data remains in /var/lib/taki; no old snapshot restored.')


def apply() -> None:
    if phase() != 'prepared':
        raise RuntimeError(f'Expected prepared, found {phase()}')
    original_preflight()
    for service in SERVICES:
        path = drop(service, '90-tks-controlled-upgrade.conf')
        if path.read_text(encoding='utf-8') != (STATE / f'{service}.90.original').read_text(encoding='utf-8'):
            raise RuntimeError(f'{service}: configuration changed since preparation')
    if CONFIG.read_bytes() != (SOURCE / '.env').read_bytes():
        raise RuntimeError('Source .env changed since preparation; services remain running')
    uid, gid = account()
    print('Stopping all three services. Client connections will disconnect.', flush=True)
    save('stopping')
    try:
        run('systemctl', 'stop', *SERVICES)
        for service in SERVICES:
            if prop(service, 'MainPID') != '0' or prop(service, 'ActiveState') not in ('inactive', 'failed'):
                raise RuntimeError(f'{service} did not stop; no data copied')
        save('copying')
        copied = copy_payload(SOURCE, DATA)
        secure_tree(DATA, uid, gid, writable=True)
        python = str(NEW / '.venv/bin/python')
        run('runuser', '-u', 'taki', '--', python, '-B', '-c',
            'import os,tempfile; '
            f'fd=os.open({str(NEW / "Taki_Shiina_Bot/refresh_tokens.json")!r}, os.O_WRONLY); os.close(fd); '
            f'f=tempfile.TemporaryFile(dir={str(DATA)!r}); f.write(b"permission probe"); f.close()')
        (STATE / 'data-inventory.json').write_text(json.dumps(copied, ensure_ascii=True, indent=2), encoding='utf-8')
        # No writer has used DATA yet. This phase is the recovery boundary.
        save('data-ready')
        data_cutover()
        for service in SERVICES:
            candidate = (STATE / f'{service}.90.new').read_text(encoding='utf-8')
            drop(service, '90-tks-controlled-upgrade.conf').write_text(candidate, encoding='utf-8')
            write_drop(service, USER_DROP, MARKER + '''[Service]
User=taki
Group=taki
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
Environment=PYTHONDONTWRITEBYTECODE=1
''')
        save('switching')
        run('systemctl', 'daemon-reload')
        run('systemctl', 'start', *SERVICES)
        health(uid)
        save('applied')
        print('APPLIED: all three services run as taki and pass local HTTP health checks.')
        print('Check existing-client login/session, history, images and WebSocket sync; no paid model test was sent.')
    except BaseException:
        if phase() in ('data-ready', 'switching', 'applied'):
            print('Cutover failed; attempting root rollback WITHOUT reverting latest data.', flush=True)
            rollback()
        else:
            # Copy/preparation failed: the original state remains authoritative.
            run('systemctl', 'start', *SERVICES)
            health(0)
            save('aborted-before-cutover')
            print('Stopped migration before data cutover; original services restarted. Partial targets retained for inspection.')
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'apply', 'status', 'rollback'))
    args = parser.parse_args()
    if sys.platform != 'linux' or os.geteuid() != 0:
        parser.error('Run as root on the reported Linux server, not on the Windows workstation')
    import fcntl
    os.umask(0o077)
    STATE.mkdir(mode=0o700, exist_ok=True)
    if STATE.is_symlink() or STATE.stat().st_uid != 0:
        parser.error('Unsafe migration state directory')
    os.chmod(STATE, 0o700)
    with (STATE / 'lock').open('a') as lock:
        try:
            if args.action != 'status':
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    print('Another migration action is running; inspect status/journal, do not start a second action.', file=sys.stderr)
                    return 2
            if args.action == 'status':
                print('Phase:', phase() if (STATE / 'state.json').exists() else 'not-started')
                print('Authoritative data after cutover:', DATA)
                for service in SERVICES:
                    print(service, 'active=' + prop(service, 'ActiveState'), 'user=' + (prop(service, 'User') or 'root'), 'pid=' + prop(service, 'MainPID'))
            else:
                globals()[args.action]()
        except Exception as exc:
            print(f'ERROR: {exc}', file=sys.stderr)
            print(f'Inspect: {STATE}; do not delete original data or blindly rerun prepare.', file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
