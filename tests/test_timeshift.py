#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Timeshift (btrfs モード) の配置の検出のテスト。

Timeshift は、普段マウントされていない最上位 (subvolid=5) の
``timeshift-btrfs/snapshots/<日時>/<サブボリューム>`` に置く。本物の btrfs は使わず、
マウント情報と普通のディレクトリで同じ配置を模している。
"""

import datetime
import json
import os
import time

import pytest

from btrfs_timeline import cli
from btrfs_timeline.core import history, mounts, snapshots

UTC = datetime.timezone.utc
FIRST, SECOND = '2026-12-01_10-00-00', '2026-12-02_10-00-00'


def _mount(path, subvol, root=None, fs_id='0:32', device='/dev/sda2'):
    return mounts.MountPoint(mount_point=str(path), fs_type='btrfs', device=device,
                             subvol=subvol, root=root or subvol, fs_id=fs_id)


class System:
    """``/`` と ``/home`` と最上位を持つ、Timeshift を使う機械のまねごと。"""

    def __init__(self, base):
        self.top = base / 'top'
        self.home = base / 'home'
        self.store = self.top / 'timeshift-btrfs' / 'snapshots'
        self.config = base / 'timeshift.json'
        self.store.mkdir(parents=True)
        self.home.mkdir()
        self.home_mount = _mount(self.home, '/@home')
        self.mounts = [self.home_mount, _mount(self.top, '/', device='/dev/sdb1')]

    def add(self, name, files, subvol='@home', info=None):
        """スナップショットを 1 つ足す。``info`` が None なら info.json を置かない。"""
        content = self.store / name / subvol
        content.mkdir(parents=True)
        for relative, text in files.items():
            target = content / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding='utf-8')
            os.utime(target, (1000000 + len(text),) * 2)
        if info is not None:
            (self.store / name / 'info.json').write_text(
                info if isinstance(info, str) else json.dumps(info), encoding='utf-8')
        return content


@pytest.fixture
def system(tmp_path, monkeypatch):
    made = System(tmp_path)
    monkeypatch.setattr(mounts, 'read_mounts', lambda *a, **k: list(made.mounts))
    monkeypatch.setattr(snapshots, 'TIMESHIFT_CONFIG_PATH', str(made.config))
    return made


@pytest.fixture
def tokyo(monkeypatch):
    monkeypatch.setenv('TZ', 'Asia/Tokyo')
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_mountinfo_tells_which_mounts_share_a_filesystem():
    parsed = mounts.parse_mountinfo(
        '36 30 0:32 /@home /home rw - btrfs /dev/sda2 rw,subvol=/@home\n')
    assert parsed[0].fs_id == '0:32'


def test_snapshots_are_found_through_the_mounted_top_level(system):
    system.add(FIRST, {'me/a.txt': 'one'}, info={
        'created': '1764550800', 'comments': ' before upgrade ', 'type': 'btrfs'})
    found = snapshots.discover(system.home_mount)
    assert found == [snapshots.Snapshot(
        id=FIRST, root=str(system.store / FIRST / '@home'),
        taken_at=datetime.datetime.fromtimestamp(1764550800, UTC),
        description='before upgrade', layout='timeshift')]


def test_root_and_home_read_their_own_subvolume(system, tmp_path):
    system.add(FIRST, {'etc/fstab': 'root'}, subvol='@')
    system.add(FIRST, {'me/a.txt': 'home'})
    root_mount = _mount(tmp_path / 'root', '/@')
    assert [s.root for s in snapshots.discover(root_mount)] == [str(system.store / FIRST / '@')]
    assert [s.root for s in snapshots.discover(system.home_mount)] == [
        str(system.store / FIRST / '@home')]


def test_a_snapshot_without_home_is_not_a_time_when_the_file_was_missing(system):
    """@home を含むかは設定次第。含まない回を「無かった」と数えると履歴が嘘になる。"""
    system.add(FIRST, {}, subvol='@')
    system.add(SECOND, {'a.txt': 'x'})
    (system.home / 'a.txt').write_text('live', encoding='utf-8')
    versions = history.list_versions(str(system.home / 'a.txt'))
    assert [(v.exists, v.first_snapshot_id) for v in versions] == [(True, SECOND), (True, None)]


@pytest.mark.parametrize('info', [
    None, '', '{"created": ', '[]', {'created': 'x'}, {'created': None}, {'created': '0'},
    {'created': '9' * 30}, {'comments': 3},
])
def test_the_name_is_local_time_when_info_json_is_unusable(system, tokyo, info):
    system.add(FIRST, {}, info=info)
    found = snapshots.discover(system.home_mount)
    assert [(s.taken_at, s.description) for s in found] == [
        (datetime.datetime(2026, 12, 1, 1, 0, 0, tzinfo=UTC), '')]


def test_a_name_without_a_time_falls_back_to_the_directory(system):
    system.add('renamed', {})
    os.utime(system.store / 'renamed', (1000, 1000))
    assert snapshots.discover(system.home_mount)[0].taken_at == datetime.datetime.fromtimestamp(
        1000, UTC)


def test_leftovers_without_a_subvolume_are_skipped(system):
    (system.store / FIRST).mkdir()
    (system.store / FIRST / 'info.json').write_text('{}', encoding='utf-8')
    (system.store / 'stray').write_text('', encoding='utf-8')
    (system.store / SECOND).mkdir()
    os.symlink(str(system.home), system.store / SECOND / '@home')
    assert snapshots.discover(system.home_mount) == []


def test_both_layouts_share_one_time_axis(system):
    system.add(FIRST, {})
    (system.home / '.snapshots' / 'home.20261130T000000+0000').mkdir(parents=True)
    (system.home / '.snapshots' / 'home.20261205T000000+0000').mkdir()
    assert [s.layout for s in snapshots.discover(system.home_mount)] == [
        'flat', 'timeshift', 'flat']


@pytest.mark.parametrize('others', [
    [],                                                     # 最上位がマウントされていない
    [('/', '0:99')],                                        # 別の btrfs の最上位
    [('/@other', '0:32')],                                  # 最上位ではない
])
def test_unrelated_mounts_are_not_used(system, others):
    system.add(FIRST, {})
    system.mounts[1:] = [_mount(system.top, subvol, fs_id=fs_id) for subvol, fs_id in others]
    assert snapshots.discover(system.home_mount) == []


def test_a_hidden_top_level_is_not_used(system):
    system.add(FIRST, {})
    system.mounts.append(_mount(system.top, '/', fs_id='0:99'))
    assert snapshots.discover(system.home_mount) == []


def test_the_mount_timeshift_makes_for_itself_is_not_used(system, monkeypatch):
    """途中で消えるマウントを頼ると、読めなかった版が「無かった」ことになる。"""
    system.add(FIRST, {})
    monkeypatch.setattr(snapshots, 'TIMESHIFT_RUNTIME', str(system.top.parent) + '/')
    assert snapshots.discover(system.home_mount) == []


def test_two_mounts_of_the_top_level_do_not_count_twice(system):
    system.add(FIRST, {})
    system.mounts.append(_mount(system.store, '/', root=snapshots.TIMESHIFT_DIRECTORY))
    assert len(snapshots.discover(system.home_mount)) == 1


def test_a_bind_mount_of_a_folder_maps_to_that_folder(system, tmp_path):
    system.add(FIRST, {'me/a.txt': 'one'})
    outside = tmp_path / 'outside'
    outside.mkdir()
    # 当時の me は外へのリンクだった。辿ると今の内容を過去の版として見せてしまう
    os.symlink(str(outside), system.add(SECOND, {}) / 'me')
    found = snapshots.discover(_mount(tmp_path / 'bound', '/@home', root='/@home/me'))
    assert [s.root for s in found] == [str(system.store / FIRST / '@home' / 'me')]


def test_a_nested_subvolume_is_not_covered(system, tmp_path):
    """入れ子のサブボリュームは、スナップショットでは空のディレクトリになる。"""
    system.add(FIRST, {'machines/x': ''}, subvol='@')
    assert snapshots.discover(_mount(tmp_path / 'nested', '/@/machines')) == []


def test_the_running_system_after_a_timeshift_restore_is_not_its_own_past(system):
    """復元から再起動までの間、使用中のサブボリュームは置き場所の中にある。"""
    system.add(FIRST, {})
    system.add(SECOND, {})
    running = _mount(system.home, '{0}/{1}/@home'.format(snapshots.TIMESHIFT_DIRECTORY, SECOND))
    assert [s.id for s in snapshots.discover(running)] == [FIRST]


@pytest.mark.skipif(os.geteuid() == 0, reason='root は権限の制限を受けない')
@pytest.mark.parametrize('locked', ['top', 'store', 'entry'])
def test_no_permission_is_an_error_not_an_empty_list(system, locked):
    system.add(FIRST, {})
    path = {'top': system.top, 'store': system.store, 'entry': system.store / FIRST}[locked]
    path.chmod(0)
    try:
        with pytest.raises(PermissionError, match='timeshift-btrfs'):
            snapshots.discover(system.home_mount)
        # 別の配置で見えている履歴は、巻き添えにしない
        (system.home / '.snapshots' / 'home.20261130T000000').mkdir(parents=True)
        assert len(snapshots.discover(system.home_mount)) == 1
    finally:
        path.chmod(0o755)


# --------------------------------------------------------------------------
# 1 つも見つからないときの案内
# --------------------------------------------------------------------------

def test_hint_tells_to_mount_the_top_level(system, capsys):
    system.config.write_text('{"btrfs_mode" : "true"}', encoding='utf-8')
    del system.mounts[1:]
    target = str(system.home / 'a.txt')
    for command in ('history', 'snapshots', 'restore'):
        cli.main([command, target, '--lang', 'en'])
        assert 'subvolid=5 /dev/sda2 ' in capsys.readouterr().err
    for command in ('history', 'snapshots'):
        cli.main([command, target, '--json'])
        captured = capsys.readouterr()
        assert json.loads(captured.out)['hint'] == {
            'key': 'hint.timeshift-not-mounted', 'params': {'device': '/dev/sda2'}}
        assert captured.err == ''


@pytest.mark.parametrize('config', [None, '{', '{"btrfs_mode": "false"}'])
def test_no_hint_unless_timeshift_uses_btrfs(system, config):
    if config is not None:
        system.config.write_text(config, encoding='utf-8')
    del system.mounts[1:]
    assert snapshots.hint(system.home_mount) is None


def test_no_mount_hint_for_a_subvolume_timeshift_never_takes(system, tmp_path):
    system.config.write_text('{"btrfs_mode": "true"}', encoding='utf-8')
    del system.mounts[1:]
    assert snapshots.hint(_mount(tmp_path / 'log', '/@var_log')) is None


def test_hint_when_home_is_left_out(system, capsys):
    system.add(FIRST, {}, subvol='@')
    assert snapshots.hint(system.home_mount) == {
        'key': 'hint.timeshift-not-included', 'params': {'subvol': '@home'}}
    assert cli.main(['snapshots', str(system.home), '--lang', 'en']) == 0
    assert '@home' in capsys.readouterr().err


def test_no_hint_once_something_is_found(system, capsys):
    system.add(FIRST, {})
    assert cli.main(['history', str(system.home), '--json']) == 0
    assert json.loads(capsys.readouterr().out)['hint'] is None


# --------------------------------------------------------------------------
# 入口ごとの確認
# --------------------------------------------------------------------------

def test_restore_browse_and_diff_work_from_the_cli(system, capsys):
    system.add(FIRST, {'a.txt': 'old\n', 'gone.txt': 'x'})
    live = system.home / 'a.txt'
    live.write_text('live\n', encoding='utf-8')
    assert cli.main(['restore', str(live), '--snapshot', FIRST]) == 0
    assert live.read_text(encoding='utf-8') == 'live\n'
    restored = [p for p in system.home.iterdir() if p != live]
    assert [p.read_text(encoding='utf-8') for p in restored] == ['old\n']
    capsys.readouterr()
    assert cli.main(['browse', str(system.home), '--snapshot', FIRST, '--json']) == 0
    listed = json.loads(capsys.readouterr().out)['entries']
    assert {e['name']: e['exists_now'] for e in listed} == {'a.txt': True, 'gone.txt': False}
    assert cli.main(['diff', str(live), '--from', '1']) == 0
    assert '-old' in capsys.readouterr().out


def test_the_web_api_serves_them_within_root(system):
    webtest = pytest.importorskip('webtest')
    from btrfs_timeline.web import server

    system.add(FIRST, {'a.txt': 'old'})
    (system.home / 'a.txt').write_text('live', encoding='utf-8')
    app = webtest.TestApp(server.create_app(server.Settings(root=str(system.home))))
    target = str(system.home / 'a.txt')
    payload = app.get('/api/history', {'path': target}).json
    assert payload['versions'][0]['first_snapshot_id'] == FIRST
    assert payload['hint'] is None
    assert app.get('/api/preview', {'path': target, 'index': '1'}).json['text'] == 'old'
    # 最上位のマウントそのものは --root の外なので、直接は読めない
    app.get('/api/browse', {'path': str(system.store)}, status=403)

    (system.store / FIRST / '@home').rename(system.store / FIRST / '@')
    hint = app.get('/api/history', {'path': target}).json['hint']
    assert hint['key'] == 'hint.timeshift-not-included'
