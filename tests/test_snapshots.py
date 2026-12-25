#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""スナップショットのレイアウト検出のテスト。"""

import datetime
import os
import time

import pytest

from btrfs_timeline.core import mounts, snapshots

INFO_XML = '''<?xml version="1.0"?>
<snapshot>
  <type>single</type>
  <num>{num}</num>
  <date>{date}</date>
  <description>{description}</description>
</snapshot>
'''


def _make_mount(path):
    """テスト用の MountPoint を組み立てる。"""
    return mounts.MountPoint(
        mount_point=str(path), fs_type='btrfs', device='/dev/test',
        subvol='/@home', root='/@home',
    )


def test_detects_snapper_layout(tmp_path):
    """``<N>/snapshot`` + ``info.xml`` を snapper レイアウトとして検出する。"""
    base = tmp_path / '.snapshots'
    for num, date in ((1, '2026-01-01 00:00:00'), (2, '2026-02-01 12:30:00')):
        entry = base / str(num)
        (entry / 'snapshot').mkdir(parents=True)
        (entry / 'info.xml').write_text(
            INFO_XML.format(num=num, date=date, description='timeline'), encoding='utf-8')

    found = snapshots.discover(_make_mount(tmp_path))
    assert [s.id for s in found] == ['1', '2']
    assert all(s.layout == 'snapper' for s in found)
    assert found[0].description == 'timeline'
    assert found[0].root == str(base / '1' / 'snapshot')


def test_snapper_date_is_treated_as_utc(tmp_path):
    """snapper の info.xml の日時はタイムゾーン無しで書かれるが UTC である。

    ローカル時刻として読むと時差の分だけずれるため、ここを取り違えないようにする。
    """
    entry = tmp_path / '.snapshots' / '10'
    (entry / 'snapshot').mkdir(parents=True)
    (entry / 'info.xml').write_text(
        INFO_XML.format(num=10, date='2026-09-22 16:00:00', description=''), encoding='utf-8')

    found = snapshots.discover(_make_mount(tmp_path))
    assert found[0].taken_at == datetime.datetime(
        2026, 9, 22, 16, 0, 0, tzinfo=datetime.timezone.utc)


def test_detects_flat_layout(tmp_path):
    """``<name>`` が直接内容を持つ形 (btrbk 等) も検出する。

    btrbk が名前に入れるのはローカル時刻である。
    """
    base = tmp_path / '.snapshots'
    (base / 'home.20260919T190100').mkdir(parents=True)
    found = snapshots.discover(_make_mount(tmp_path))
    assert len(found) == 1
    assert found[0].layout == 'flat'
    assert found[0].taken_at == datetime.datetime(
        2026, 9, 19, 19, 1, 0).astimezone()


def test_broken_info_xml_falls_back_to_mtime(tmp_path):
    """info.xml が壊れていても、ディレクトリの mtime で日時を補う。"""
    entry = tmp_path / '.snapshots' / '7'
    (entry / 'snapshot').mkdir(parents=True)
    (entry / 'info.xml').write_text('<not-xml', encoding='utf-8')
    found = snapshots.discover(_make_mount(tmp_path))
    assert len(found) == 1
    assert found[0].taken_at is not None


def test_missing_snapshot_dir_returns_empty(tmp_path):
    """``.snapshots`` が無ければ空を返す (例外にしない)。"""
    assert snapshots.discover(_make_mount(tmp_path)) == []


@pytest.fixture
def tokyo(monkeypatch):
    monkeypatch.setenv('TZ', 'Asia/Tokyo')
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize('name', [
    'home.20260919T1901',              # btrbk の long (既定)
    'home.20260919T1901_1',
    'home.20260919T190100+0900',       # long-iso
    'home.20260919T120100+0200',
])
def test_names_carry_local_time_or_an_offset(tmp_path, tokyo, name):
    (tmp_path / '.snapshots' / name).mkdir(parents=True)
    found = snapshots.discover(_make_mount(tmp_path))
    assert found[0].taken_at == datetime.datetime(
        2026, 9, 19, 10, 1, 0, tzinfo=datetime.timezone.utc)


def test_a_snapper_leftover_is_not_a_snapshot(tmp_path):
    """info.xml だけが残った番号を数えると、履歴に嘘の「無かった期間」が挟まる。"""
    entry = tmp_path / '.snapshots' / '3'
    entry.mkdir(parents=True)
    (entry / 'info.xml').write_text('<snapshot/>', encoding='utf-8')
    assert snapshots.discover(_make_mount(tmp_path)) == []


def test_a_flat_snapshot_may_contain_a_folder_named_snapshot(tmp_path):
    entry = tmp_path / '.snapshots' / 'home.20260919T1901'
    (entry / 'snapshot').mkdir(parents=True)
    found = snapshots.discover(_make_mount(tmp_path))
    assert [(s.layout, s.root) for s in found] == [('flat', str(entry))]


def test_a_named_directory_may_hold_the_snapshot(tmp_path, monkeypatch):
    """番号でない名前の下の ``snapshot`` も、サブボリュームなら 0.8.4 と同じく中身とみなす。"""
    nested = tmp_path / '.snapshots' / 'daily-2026-09-19' / 'snapshot'
    nested.mkdir(parents=True)
    monkeypatch.setattr(
        snapshots, 'SUBVOLUME_ROOT_INODE', nested.stat().st_ino, raising=False)
    found = snapshots.discover(_make_mount(tmp_path))
    assert [(s.id, s.root) for s in found] == [('daily-2026-09-19', str(nested))]


def test_unreadable_snapshot_directory_is_an_error(tmp_path, monkeypatch, capsys):
    """権限が無いことを「1 つも無い」と見せない (snapper の既定は root 専用)。"""
    from btrfs_timeline import cli

    (tmp_path / '.snapshots').mkdir()
    (tmp_path / 'a.txt').write_text('x', encoding='utf-8')

    def refuse(_path):
        raise PermissionError(13, 'Permission denied')

    monkeypatch.setattr(os, 'listdir', refuse)
    monkeypatch.setattr(mounts, 'read_mounts', lambda: [_make_mount(tmp_path)])
    with pytest.raises(PermissionError):
        snapshots.discover(_make_mount(tmp_path))
    monkeypatch.setattr(cli.i18n, 'available_languages', lambda: ['en', 'ja'])
    for command in ('history', 'snapshots', 'restore', 'preview', 'diff'):
        assert cli.main([command, str(tmp_path / 'a.txt'), '--lang', 'en']) == 1
        assert '.snapshots' in capsys.readouterr().err
