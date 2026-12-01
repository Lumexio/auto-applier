"""Personal settings and résumé storage for the local dashboard."""
from pathlib import Path
import io
import json
import re
import threading
import hashlib
import os
from urllib.parse import urlencode

import yaml

LOCK = threading.Lock()
FIELDS = ('name', 'first_name', 'last_name', 'email', 'phone', 'location', 'remote_ok',
          'work_authorization', 'min_salary', 'currency', 'target_titles', 'mode',
          'max_applications_per_day')


def write_file(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(content, encoding='utf-8')
    os.replace(temporary, path)


def read_profile(root):
    path = Path(root) / 'profile.json'
    return json.loads(path.read_text()) if path.is_file() else {}


def read_yaml(path):
    return yaml.safe_load(path.read_text()) or {} if path.is_file() else {}


def settings(root):
    root = Path(root)
    p = read_profile(root)
    f = read_yaml(root / 'facts.yaml')
    location = f.get('location') or {}
    auth = f.get('work_authorization') or {}
    resume = Path((p.get('attachments') or {}).get('resume_path') or '')
    return {'profile': {k: p.get(k) for k in FIELDS},
            'city': location.get('city') or '', 'region': location.get('region') or '',
            'country': location.get('country') or '', 'requires_sponsorship': auth.get('requires_sponsorship'),
            'citizenship': auth.get('citizenship') or '',
            'resume': {'name': resume.name if resume.is_file() else '', 'uploaded': resume.is_file()},
            'platforms': [
                {'id': 'linkedin', 'name': 'LinkedIn', 'note': 'Search and Easy Apply. Uses your saved browser session.'},
                {'id': 'handshake', 'name': 'Handshake', 'note': 'Search and supported application forms.'},
                {'id': 'workday', 'name': 'Workday', 'note': 'Enter an employer’s Workday careers URL. Accounts are specific to each employer.'},
            ]}


def save_settings(root, args):
    root = Path(root)
    def text(key, limit=200):
        value = args.get(key, '')
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError(f'Invalid {key.replace("_", " ")}.')
        return value.strip()
    name, email = text('name'), text('email')
    if not name or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
        raise ValueError('Enter your name and a valid email address.')
    titles = [t.strip() for t in text('target_titles', 1000).split(',') if t.strip()]
    if not titles:
        raise ValueError('Enter at least one target job title.')
    salary, cap = args.get('min_salary'), args.get('max_applications_per_day')
    if type(salary) is not int or not 1 <= salary <= 10000000:
        raise ValueError('Enter a positive minimum annual salary.')
    if type(cap) is not int or not 1 <= cap <= 100:
        raise ValueError('Daily application limit must be between 1 and 100.')
    city, region, country = text('city'), text('region'), text('country').upper()
    countries = [c.strip().upper() for c in text('work_authorization').split(',') if c.strip()]
    if not city or not re.fullmatch('[A-Z]{2}', country) or not countries or any(not re.fullmatch('[A-Z]{2}', c) for c in countries):
        raise ValueError('Enter your city and two-letter country codes, such as US.')
    currency = text('currency').upper()
    if currency not in ('USD', 'CAD', 'EUR', 'GBP', 'MXN'):
        raise ValueError('Choose a supported salary currency.')
    mode = text('mode')
    if mode not in ('dry_run', 'autonomous'):
        raise ValueError('Choose review-only or automatic applications.')
    if type(args.get('remote_ok')) is not bool or (args.get('requires_sponsorship') is not None and type(args.get('requires_sponsorship')) is not bool):
        raise ValueError('Choose your remote-work and sponsorship preferences.')
    citizenship = text('citizenship').upper()
    if citizenship and not re.fullmatch('[A-Z]{2}', citizenship):
        raise ValueError('Citizenship must be a two-letter country code, or blank.')
    with LOCK:
        p = read_profile(root)
        p.update(schema_version='2.0', name=name, first_name=text('first_name'), last_name=text('last_name'),
                 email=email, phone=text('phone'), location=', '.join(x for x in (city, region, country) if x),
                 remote_ok=args['remote_ok'], work_authorization=countries, min_salary=salary, currency=currency,
                 target_titles=titles, mode=mode, max_applications_per_day=cap, auto_submit_local_city=city)
        f = read_yaml(root / 'facts.yaml')
        f.setdefault('location', {}).update(city=city, region=region, country=country, open_to_remote=args['remote_ok'])
        f.setdefault('work_authorization', {}).update(authorized_countries=countries,
             requires_sponsorship=args.get('requires_sponsorship'), citizenship=citizenship or None)
        f.setdefault('compensation', {}).update(expected_salary=salary, currency=currency)
        # Keep free-text preferences in sync with the structured settings.
        narrative = f.setdefault('narrative', {})
        if 'I am seeking software developer or software engineer positions' in str(narrative.get('summary') or ''):
            narrative['summary'] = None
        notes = root / 'me' / 'experience' / 'job-preferences.md'
        if notes.exists() and notes.read_text().startswith('# Job preferences and work authorization'):
            note = '# Job preferences\n\nCurrent job preferences and work authorization are stored in profile.json and facts.yaml.\n'
            if f.get('preferences', {}).get('willing_to_undergo_background_check') is True:
                note += 'I am willing to undergo an employment background check in accordance with applicable laws.\n'
            write_file(notes, note)
        cfg_path = root / 'config.local.yaml'
        cfg = read_yaml(cfg_path)
        cfg.setdefault('stage3', {})['mode'] = mode
        params = {'keywords': ' OR '.join(titles), 'location': p['location']}
        urls = ['https://www.linkedin.com/jobs/search/?' + urlencode(params)]
        if p['remote_ok']:
            urls.insert(0, 'https://www.linkedin.com/jobs/search/?' + urlencode({'keywords': params['keywords'], 'location': country, 'f_WT': '2'}))
        # Preserve non-LinkedIn sources already configured by the user.
        urls += [u for u in cfg.get('stage1', {}).get('target_urls', []) if 'linkedin.com/' not in u]
        cfg.setdefault('stage1', {})['target_urls'] = urls
        cfg.setdefault('stage2', {}).setdefault('location', {})['preferred'] = countries
        write_file(root / 'profile.json', json.dumps(p, ensure_ascii=False, indent=2) + '\n')
        write_file(root / 'facts.yaml', yaml.safe_dump(f, sort_keys=False, allow_unicode=True))
        write_file(cfg_path, yaml.safe_dump(cfg, sort_keys=False))
    return {'ok': True, 'message': 'Saved. Changes apply to the next run.'}


def upload_resume(root, name, content):
    from pypdf import PdfReader
    if not content or len(content) > 2 * 1024 * 1024 or not content.startswith(b'%PDF-'):
        raise ValueError('Choose a PDF résumé smaller than 2 MB.')
    try:
        reader = PdfReader(io.BytesIO(content))
        if reader.is_encrypted or not reader.pages:
            raise ValueError('Encrypted or empty PDF')
        extracted = '\n\n'.join(page.extract_text() or '' for page in reader.pages)
    except Exception as e:
        raise ValueError('This PDF could not be read. Choose an unlocked PDF résumé.') from e
    if not extracted.strip():
        raise ValueError('This PDF contains no readable text. Use a text-based résumé PDF.')
    safe_name = re.sub(r'[^\w. -]', '_', Path(name).name)[:120]
    if not safe_name.lower().endswith('.pdf'):
        raise ValueError('Choose a .pdf résumé file.')
    root = Path(root)
    with LOCK:
        folder = root / 'me' / 'resumes'
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / (hashlib.sha256(content).hexdigest()[:10] + '-' + safe_name)
        target.write_bytes(content)
        write_file(target.with_suffix('.md'), extracted)
        p = read_profile(root)
        p.setdefault('attachments', {})['resume_path'] = str(target.resolve())
        write_file(root / 'profile.json', json.dumps(p, ensure_ascii=False, indent=2) + '\n')
    return {'ok': True, 'message': 'Résumé uploaded and selected for future applications.', 'name': target.name}
