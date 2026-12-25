#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI の入出力の端で起きることのテスト (引数の不足・パイプ・使用中のポート)。"""

import json
import shutil
import socket
import subprocess
import sys

import pytest

from btrfs_timeline import cli
from btrfs_timeline.core import mounts

CLI = [sys.executable, '-m', 'btrfs_timeline']


@pytest.mark.parametrize('action', ['add', 'remove', 'replace'])
def test_a_missing_device_is_a_usage_error(action, capsys):
    """デバイスを書き忘れたときに、例外の表示で終わらない。"""
    assert cli.main(['device', action, '--path', '/mnt', '--lang', 'en']) == 2
    assert 'device' in capsys.readouterr().err


def test_a_port_in_use_is_reported_not_raised():
    pytest.importorskip('bottle')
    with socket.socket() as taken:
        taken.bind(('127.0.0.1', 0))
        taken.listen()
        done = subprocess.run(
            CLI + ['serve', '--port', str(taken.getsockname()[1]), '--lang', 'en'],
            capture_output=True, text=True, timeout=30)
    assert done.returncode == 1
    assert done.stderr.startswith('error: ')


def test_a_closed_pipe_is_not_a_traceback(tmp_path):
    """``| head`` で読み手が先に閉じても、例外を表示しない。"""
    for number in range(3000):
        (tmp_path / 'file-{0:05d}'.format(number)).touch()
    process = subprocess.Popen(CLI + ['browse', str(tmp_path)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    process.stdout.readline()
    process.stdout.close()
    error = process.stderr.read()
    process.stderr.close()
    process.wait(timeout=30)
    assert error == b''


@pytest.mark.parametrize('data', ['日本語\n'.encode('shift_jis'), b'\x00\x01\xff'])
def test_preview_writes_the_original_bytes(tmp_path, monkeypatch, capfdbinary, data):
    """``preview ... > old`` で、UTF-8 でない内容やバイナリが壊れない。"""
    past = tmp_path / '.snapshots' / '1' / 'snapshot'
    past.mkdir(parents=True)
    (past / 'a.dat').write_bytes(data)
    mount = mounts.MountPoint(mount_point=str(tmp_path), fs_type='btrfs',
                              device='/dev/test', subvol='/@', root='/@')
    monkeypatch.setattr(mounts, 'read_mounts', lambda *a, **k: [mount])
    assert cli.main(['preview', str(tmp_path / 'a.dat')]) == 0
    assert capfdbinary.readouterr().out == data


def test_restore_refuses_when_the_numbers_have_shifted(tmp_path, monkeypatch, capsys):
    """番号を調べてから復元するまでに版が消えたら、別の版を書かずに止まる。"""
    for number, content in ((1, 'one'), (2, 'three'), (3, 'fifteen')):
        past = tmp_path / '.snapshots' / str(number) / 'snapshot'
        past.mkdir(parents=True)
        (past / 'a.txt').write_text(content, encoding='utf-8')
    (tmp_path / 'a.txt').write_text('live', encoding='utf-8')
    mount = mounts.MountPoint(mount_point=str(tmp_path), fs_type='btrfs',
                              device='/dev/test', subvol='/@', root='/@')
    monkeypatch.setattr(mounts, 'read_mounts', lambda *a, **k: [mount])
    target, saved = str(tmp_path / 'a.txt'), tmp_path / 'saved.txt'

    assert cli.main(['history', target, '--json']) == 0
    second = json.loads(capsys.readouterr().out)['versions'][1]
    command = ['restore', target, '--index', '2', '--expect-source', second['path'],
               '--to', str(saved), '--lang', 'en']
    assert cli.main(command) == 0
    assert saved.read_text(encoding='utf-8') == 'three'
    saved.unlink()

    shutil.rmtree(tmp_path / '.snapshots' / '1')
    assert cli.main(command) == 1
    assert not saved.exists()
    assert second['path'] in capsys.readouterr().err
