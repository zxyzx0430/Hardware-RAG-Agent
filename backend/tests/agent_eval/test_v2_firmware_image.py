"""Image recipe validation with fake files; never builds a container."""
import json
import pytest
from . import scenario_v2_image as image


def inputs(root):
    for path in ('wheelhouse/a.whl','debs/g++.deb','core/platforms/espressif32/platform.json',
                 'core/packages/framework-arduinoespressif32/package.json',
                 'core/packages/toolchain-xtensa-esp32s3/package.json',
                 'core/packages/tool-esptoolpy/package.json'):
        file=root/path
        file.parent.mkdir(parents=True,exist_ok=True)
        file.write_text('{"version":"7.0.1"}' if path.endswith('platform.json') else 'fixture',encoding='utf-8')


def test_lock_detects_modified_added_and_missing_files(tmp_path):
    inputs(tmp_path)
    (tmp_path/image.LOCK).write_text(json.dumps(image.snapshot(tmp_path)),encoding='utf-8')
    image.validate(tmp_path)
    wheel=tmp_path/'wheelhouse/a.whl'
    wheel.write_text('different',encoding='utf-8')
    with pytest.raises(ValueError,match='differs'): image.validate(tmp_path)
    wheel.write_text('fixture',encoding='utf-8')
    (tmp_path/'core/new').write_text('new',encoding='utf-8')
    with pytest.raises(ValueError,match='differs'): image.validate(tmp_path)
    (tmp_path/'core/new').unlink()
    wheel.unlink()
    with pytest.raises(ValueError): image.validate(tmp_path)


def test_platform_and_storage_are_fail_closed(tmp_path):
    inputs(tmp_path)
    (tmp_path/'core/platforms/espressif32/platform.json').write_text('{"version":"6.0.0"}')
    with pytest.raises(ValueError,match='7.0.1'): image.snapshot(tmp_path)
    proof=tmp_path/'proof.json'
    proof.write_text(json.dumps({'verified':True,'host_data_path':'C:/Docker','daemon_data_path':'/var/lib/docker','method':'test'}))
    with pytest.raises(ValueError,match='backing storage'): image.storage_attestation(proof)


def test_offline_recipe_has_no_remote_install():
    recipe=image.DOCKERFILE.format(base=image.BASE)
    assert '--no-index' in recipe and 'platformio==6.1.19' in recipe
    assert 'COPY --chown=65534:65534 core/ /opt/platformio/' in recipe
    assert 'apt-get' not in recipe and 'curl ' not in recipe


def test_failed_input_validation_does_not_create_empty_lock(tmp_path):
    inputs(tmp_path)
    (tmp_path/'core/platforms/espressif32/platform.json').write_text('{"version":"wrong"}')
    with pytest.raises(ValueError, match='7.0.1'):
        image.write_lock(tmp_path)
    assert not (tmp_path/image.LOCK).exists()
    (tmp_path/'core/platforms/espressif32/platform.json').write_text('{"version":"7.0.1"}')
    image.write_lock(tmp_path)
    image.validate(tmp_path)
    with pytest.raises(ValueError, match='already exists'):
        image.write_lock(tmp_path)


def test_base_alias_must_match_pinned_id_and_cannot_reappear_after_build(monkeypatch):
    from types import SimpleNamespace
    calls = []
    output = {'returncode': 0, 'stdout': image.BASE + '\n'}
    def fake_run(argv, **kwargs):
        calls.append(argv)
        if '--format' in argv:
            return SimpleNamespace(**output)
        return SimpleNamespace(returncode=0, stdout='')
    monkeypatch.setattr(image.subprocess, 'run', fake_run)
    image.ensure_local_base()
    assert not any('tag' in cmd for cmd in calls)
    output['stdout'] = 'sha256:' + '0'*64
    with pytest.raises(ValueError, match='does not match'):
        image.ensure_local_base()
    output['returncode'] = 1
    with pytest.raises(ValueError, match='disappeared'):
        image.ensure_local_base(create=False)
    assert not any('tag' in cmd for cmd in calls)


def test_failed_lock_publication_leaves_no_partial_lock_or_temp(tmp_path, monkeypatch):
    inputs(tmp_path)
    def fail_link(*_args):
        raise OSError('synthetic filesystem failure')
    monkeypatch.setattr(image.os, 'link', fail_link)
    with pytest.raises(OSError, match='synthetic'):
        image.write_lock(tmp_path)
    assert not (tmp_path/image.LOCK).exists()
    assert not list(tmp_path.glob('.pinproof-lock-*'))


def test_archived_context_matches_every_locked_file_and_recipe(tmp_path):
    import io
    import tarfile
    root=tmp_path/'source'
    inputs(root)
    image.write_lock(root)
    archive=tmp_path/'context.tar'
    recipe=image.DOCKERFILE.format(base=image.BASE_ALIAS)
    def create(*, changed=False, extra=False, link=False, duplicate=False, missing=False):
        with tarfile.open(archive,'w') as tar:
            for name in image.snapshot(root)['files']:
                if missing and name=='wheelhouse/a.whl':
                    continue
                path=root/name
                data=path.read_bytes()
                if changed and name=='wheelhouse/a.whl':
                    data=b'forged'
                info=tarfile.TarInfo(name)
                info.size=len(data)
                if link and name=='wheelhouse/a.whl':
                    info.type=tarfile.SYMTYPE
                    info.linkname='../../elsewhere'
                    info.size=0
                    tar.addfile(info)
                else:
                    tar.addfile(info,io.BytesIO(data))
                if duplicate and name=='wheelhouse/a.whl':
                    tar.addfile(info,io.BytesIO(data))
            info=tarfile.TarInfo('Dockerfile'); data=recipe.encode(); info.size=len(data)
            tar.addfile(info,io.BytesIO(data))
            if extra:
                info=tarfile.TarInfo('../escape'); info.size=1; tar.addfile(info,io.BytesIO(b'x'))
    create()
    image.verify_context_archive(archive,root,recipe)
    for options in ({'changed':True},{'extra':True},{'link':True},{'duplicate':True},{'missing':True}):
        create(**options)
        with pytest.raises(ValueError):
            image.verify_context_archive(archive,root,recipe)
