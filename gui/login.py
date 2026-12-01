"""Open the worker's own browser for manual sign-in; never collect passwords."""
from pathlib import Path
import json
import os
import subprocess
import sys
import time
from urllib.parse import urlparse

from worker_control import control, worker_pid
from gui.setup import write_file
import yaml

STATE = '.login-session.json'
CLOSE = '.login-close'
URLS = {'linkedin': 'https://www.linkedin.com/login', 'handshake': 'https://app.joinhandshake.com/login'}


def status(root):
    try:
        data = json.loads((Path(root) / STATE).read_text())
    except (OSError, ValueError):
        return {'state': 'idle'}
    if data.get('state') in ('starting', 'open'):
        try:
            os.kill(int(data['pid']), 0)
        except (OSError, ValueError, KeyError):
            data.update(state='error', message='The sign-in window closed. Connect again to retry.')
    return data


def start(root, db_path, platform, supplied_url=''):
    root = Path(root)
    if status(root).get('state') in ('starting', 'open'):
        raise ValueError('Finish the current sign-in window first.')
    if platform == 'workday':
        parsed = urlparse(supplied_url)
        host = parsed.hostname or ''
        if parsed.scheme != 'https' or parsed.username or parsed.password or not any(host.endswith('.' + h) for h in ('myworkdayjobs.com', 'myworkday.com')):
            raise ValueError('Enter the employer’s https://…myworkdayjobs.com careers URL.')
        url = supplied_url
    elif platform in URLS:
        url = URLS[platform]
    else:
        raise ValueError('Choose one of the listed job sites.')
    resume = bool(worker_pid(root, db_path))
    if resume:
        control(root, db_path, 'stop')
    (root / CLOSE).unlink(missing_ok=True)
    (root / '.login-no-resume').unlink(missing_ok=True)
    with (root / 'login.log').open('a') as log:
        proc = subprocess.Popen([sys.executable, '-u', '-m', 'gui.login', str(root), str(db_path), platform, url, '1' if resume else '0'],
                                cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    write_file(root / STATE, json.dumps({'state': 'starting', 'platform': platform, 'pid': proc.pid,
                                          'message': 'Waiting for automatic applications to stop, then opening the sign-in window.'}))
    return {'ok': True, 'message': 'Opening sign-in in a separate browser. Enter your password there, then click Save and close here.'}


def close(root):
    if status(root).get('state') not in ('starting', 'open'):
        raise ValueError('No sign-in window is open.')
    (Path(root) / CLOSE).touch()
    return {'ok': True, 'message': 'Closing the browser and saving its session.'}


def run(root, db_path, platform, url, resume):
    from playwright.sync_api import sync_playwright
    from config_loader import load_config
    root = Path(root)
    def update(state, message):
        write_file(root / STATE, json.dumps({'state': state, 'platform': platform, 'pid': os.getpid(), 'message': message}))
    try:
        # Parent writes the initial state before the browser helper begins work.
        time.sleep(.3)
        deadline = time.monotonic() + 120
        while worker_pid(root, db_path):
            if time.monotonic() > deadline:
                raise RuntimeError('The worker is still stopping. Try connecting again once it shows stopped.')
            time.sleep(.5)
        if (root / CLOSE).exists():
            (root / CLOSE).unlink(missing_ok=True)
            update('idle', 'Sign-in canceled before the browser opened.')
            return
        cfg = load_config(root / 'config.yaml')
        browser_cfg = cfg.get('browser') or {}
        engine = browser_cfg.get('type', 'firefox')
        profile = root / browser_cfg.get('user_data_dir', '.browser_profile') / engine
        with sync_playwright() as p:
            context = getattr(p, engine).launch_persistent_context(str(profile), headless=False)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(url, wait_until='domcontentloaded', timeout=45000)
            update('open', 'Sign in in the browser, then click Save and close. Your password is never entered in this dashboard.')
            while not (root / CLOSE).exists() and context.pages:
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    break
            context.close()
        (root / CLOSE).unlink(missing_ok=True)
        if platform == 'handshake':
            cfg_path = root / 'config.local.yaml'
            local = yaml.safe_load(cfg_path.read_text()) or {} if cfg_path.exists() else {}
            sources = local.setdefault('stage1', {}).setdefault('target_urls', list(cfg.get('stage1', {}).get('target_urls', [])))
            if 'https://app.joinhandshake.com/job-search/' not in sources:
                sources.append('https://app.joinhandshake.com/job-search/')
            write_file(cfg_path, yaml.safe_dump(local, sort_keys=False))
        update('saved', 'Browser session saved. Use Connect again if the website asks you to sign in.')
    except Exception as e:
        update('error', str(e)[:250])
    finally:
        # A session is saved, not asserted to be authenticated: the user signs in manually.
        if resume and not (root / '.login-no-resume').exists() and not worker_pid(root, db_path):
            try:
                control(root, db_path, 'start')
            except Exception:
                pass


if __name__ == '__main__':
    run(*sys.argv[1:5], resume=sys.argv[5] == '1')
