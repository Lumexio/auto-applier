import io
import json
import os
from unittest.mock import patch

import pytest
import yaml
from gui import setup, login
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject


def preferences():
    return dict(name='Test Person', first_name='Test', last_name='Person', email='person@example.com', phone='+15551234567',
                city='El Paso', region='TX', country='US', work_authorization='US', citizenship='US', requires_sponsorship=False,
                target_titles='Software Engineer, Software Developer', min_salary=55000, currency='USD', remote_ok=True,
                mode='dry_run', max_applications_per_day=5)


def resume_pdf():
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({
        NameObject('/F1'): DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})})})
    stream = DecodedStreamObject(); stream.set_data(b'BT /F1 12 Tf 72 720 Td (Test Person Software Engineer Resume) Tj ET')
    page[NameObject('/Contents')] = writer._add_object(stream)
    out = io.BytesIO(); writer.write(out)
    return out.getvalue()


def test_save_preferences_updates_facts_and_searches_without_losing_other_settings(tmp_path):
    (tmp_path / 'profile.json').write_text(json.dumps({'skills': ['Python'], 'attachments': {'resume_path': '/existing.pdf'}}))
    (tmp_path / 'config.local.yaml').write_text('llm:\n  model: local-model\nstage1:\n  target_urls: [https://jobs.lever.co/example]\n')
    setup.save_settings(tmp_path, preferences())
    p = json.loads((tmp_path / 'profile.json').read_text())
    f = yaml.safe_load((tmp_path / 'facts.yaml').read_text())
    cfg = yaml.safe_load((tmp_path / 'config.local.yaml').read_text())
    assert p['skills'] == ['Python'] and p['attachments']['resume_path'] == '/existing.pdf'
    assert f['work_authorization']['requires_sponsorship'] is False
    assert f['location']['country'] == 'US'
    assert cfg['llm']['model'] == 'local-model'
    assert 'https://jobs.lever.co/example' in cfg['stage1']['target_urls']
    assert len(cfg['stage1']['target_urls']) == 3
    assert p['mode'] == cfg['stage3']['mode'] == 'dry_run'
    assert [x['id'] for x in setup.settings(tmp_path)['platforms']] == ['linkedin', 'handshake', 'workday']


def test_invalid_preferences_do_not_change_files(tmp_path):
    setup.save_settings(tmp_path, preferences())
    original = (tmp_path / 'profile.json').read_bytes()
    for changes in ({'min_salary': -1}, {'max_applications_per_day': 0}, {'country': 'invalid'}, {'email': '<script>'}):
        with pytest.raises(ValueError):
            setup.save_settings(tmp_path, {**preferences(), **changes})
        assert (tmp_path / 'profile.json').read_bytes() == original


def test_resume_upload_is_validated_and_kept_inside_private_resume_folder(tmp_path):
    setup.save_settings(tmp_path, preferences())
    setup.upload_resume(tmp_path, '../../current.pdf', resume_pdf())
    p = json.loads((tmp_path / 'profile.json').read_text())
    target = __import__('pathlib').Path(p['attachments']['resume_path'])
    assert target.is_relative_to(tmp_path / 'me' / 'resumes')
    assert target.is_file() and 'Software Engineer' in target.with_suffix('.md').read_text()
    assert p['mode'] == 'dry_run'
    with pytest.raises(ValueError): setup.upload_resume(tmp_path, 'bad.pdf', b'%PDF-broken')
    with pytest.raises(ValueError): setup.upload_resume(tmp_path, 'bad.pdf', b'x' * (2 * 1024 * 1024 + 1))


def test_login_only_opens_supported_platforms_and_rejects_fake_workday_domains(tmp_path):
    with patch.object(login, 'worker_pid', return_value=None), patch.object(login.subprocess, 'Popen') as spawn:
        spawn.return_value.pid = os.getpid()
        for url in ('https://myworkdayjobs.com.evil.example/', 'http://company.myworkdayjobs.com/', 'https://example.com/'):
            with pytest.raises(ValueError): login.start(tmp_path, tmp_path / 'state.db', 'workday', url)
        spawn.assert_not_called()
        result = login.start(tmp_path, tmp_path / 'state.db', 'workday', 'https://company.wd1.myworkdayjobs.com/jobs')
        assert result['ok']
        command = spawn.call_args.args[0]
        assert command[3] == 'gui.login'
        assert 'https://company.wd1.myworkdayjobs.com/jobs' in command
        assert login.status(tmp_path)['state'] == 'starting'
        assert login.close(tmp_path)['ok']
        assert (tmp_path / login.CLOSE).exists()
        with pytest.raises(ValueError): login.start(tmp_path, tmp_path / 'state.db', 'linkedin')


def test_setup_and_upload_endpoints_require_token_and_pdf_content():
    from tests.test_p11_gui import served, call, token_of
    with served() as (server, desk):
        assert call(server, 'GET', '/api/setup')[0] == 403
        token = token_of(server)
        assert call(server, 'GET', '/api/setup', headers={'X-Desk-Token': token})[0] == 200
        payload = resume_pdf()
        assert call(server, 'POST', '/api/resume', headers={'Content-Type': 'application/pdf'}, body=payload)[0] == 403
        status, _, body = call(server, 'POST', '/api/resume', headers={'X-Desk-Token': token, 'Content-Type': 'application/pdf', 'X-File-Name': 'current.pdf'}, body=payload)
        assert status == 200, body
        assert desk.settings()['resume']['uploaded']
        assert call(server, 'POST', '/api/resume', headers={'X-Desk-Token': token, 'Content-Type': 'application/pdf'}, body=b'not a pdf')[0] == 400
