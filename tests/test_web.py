#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""スタンドアロン Web UI のテスト。

守りたいのは 2 種類ある。

- **公開契約**: API が返す JSON の形が CLI の ``--json`` と同じであること。
  食い違うと、UI コードを Cockpit 版と共有できなくなる。
- **安全側の既定**: 閉じ込めの外を読ませない、クロスサイトから復元させない、
  閲覧専用なら書かせない。どれも破れたときの被害が大きい。
"""

import ipaddress
import json
import os
import subprocess
import threading
import urllib.request
from urllib.parse import quote
from wsgiref.simple_server import make_server

import pytest

webtest = pytest.importorskip('webtest')
pytest.importorskip('bottle')

from btrfs_timeline.core import mounts as mounts_module  # noqa: E402
from btrfs_timeline.web import auth as auth_module  # noqa: E402
from btrfs_timeline.web import server as server_module  # noqa: E402
from btrfs_timeline.web.auth import Credentials  # noqa: E402

INFO_XML = '''<?xml version="1.0"?>
<snapshot><type>single</type><num>{num}</num><date>{date}</date><description></description></snapshot>
'''


def _add_snapshot(root, num, date, files):
    entry = root / '.snapshots' / str(num)
    content_root = entry / 'snapshot'
    content_root.mkdir(parents=True)
    entry.joinpath('info.xml').write_text(INFO_XML.format(num=num, date=date), encoding='utf-8')
    for rel, content in files.items():
        if content is None:
            continue
        target = content_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
        stamp = 1000000 + len(content)
        os.utime(target, (stamp, stamp))


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """``tmp_path`` を btrfs マウントに見せかけ、履歴を持つファイルを用意する。

    実際の btrfs を要求すると、この環境でしかテストできなくなってしまう。
    マウント情報の読み取りだけを差し替えれば、それ以外は本物と同じ経路を通る。
    """
    _add_snapshot(tmp_path, 1, '2026-01-01 00:00:00', {'notes.txt': 'first'})
    _add_snapshot(tmp_path, 2, '2026-02-01 00:00:00', {'notes.txt': 'second'})
    (tmp_path / 'notes.txt').write_text('live', encoding='utf-8')
    (tmp_path / 'documents').mkdir()

    fake = mounts_module.MountPoint(
        mount_point=str(tmp_path), fs_type='btrfs', device='/dev/test',
        subvol='/@home', root='/@home',
    )
    monkeypatch.setattr(mounts_module, 'read_mounts', lambda *a, **k: [fake])
    return tmp_path


def make_app(tree, **options):
    options.setdefault('root', str(tree))
    settings = server_module.Settings(**{
        k: v for k, v in options.items() if k != 'credentials'})
    return webtest.TestApp(
        server_module.create_app(settings, options.get('credentials')))


@pytest.fixture
def app(tree):
    return make_app(tree)


# --------------------------------------------------------------------------
# 画面と設定
# --------------------------------------------------------------------------

def test_index_is_served_without_server_side_rendering(app):
    """HTML はサーバーで書き換えない (Cockpit 版と同じファイルを配る)。"""
    page = app.get('/')
    assert page.status_int == 200
    assert 'btrfs-timeline' in page.text
    # サーバー側で埋め込むデータが無いことの確認
    assert '{{' not in page.text


def test_assets_are_served_at_the_root(app):
    """index.html は ./app.js を相対参照する。Cockpit 版でも同じ形になるため。"""
    for asset in ('/app.js', '/transport.js', '/i18n.js', '/style.css',
                  '/index.html', '/devices.html'):
        assert app.get(asset).status_int == 200


def test_assets_must_be_revalidated(app):
    """更新後に「新しい HTML と古い app.js」が組み合わさる事故を防ぐ。

    Cache-Control が無いと、ブラウザはナビゲーションだけ再検証してサブリソースは
    ヒューリスティックに古いまま使う。画面の要素は増えているのに何も起きない、
    という最も分かりにくい壊れ方になり、利用者にスーパーリロードを強いることになる。
    no-cache は「キャッシュするな」ではなく「使う前に必ず問い合わせろ」なので、
    変わっていなければ 304 で済む。
    """
    for asset in ('/', '/app.js', '/transport.js', '/i18n.js', '/style.css',
                  '/index.html'):
        assert app.get(asset).headers.get('Cache-Control') == 'no-cache', asset


@pytest.mark.parametrize('page', ['/', '/index.html', '/devices.html', '/static/index.html'])
def test_other_sites_cannot_frame_the_pages(app, page):
    """透明な枠に重ねて復元ボタンを押させる手口 (クリックジャッキング) を防ぐ。"""
    headers = app.get(page).headers
    assert headers['X-Frame-Options'] == 'SAMEORIGIN'
    assert headers['Content-Security-Policy'] == "frame-ancestors 'self'"


def test_config_carries_the_translation_catalog(app):
    """ブラウザは CLI と同じカタログを引く。JSON カタログにした理由そのもの。"""
    data = app.get('/api/config?lang=ja').json
    assert data['language'] == 'ja'
    assert data['catalog']['web.restore'] == '復元'
    # 言語の表示名はカタログ自身が持つ (自分の言語を自分の言葉で選べるように)
    assert {'code': 'ja', 'name': '日本語'} in data['languages']
    assert {'code': 'en', 'name': 'English'} in data['languages']


def test_english_can_be_requested_explicitly(app):
    data = app.get('/api/config?lang=en').json
    assert data['language'] == 'en'
    assert data['catalog']['web.restore'] == 'Restore'


def test_unknown_language_still_returns_a_usable_catalog(app):
    """対応していない言語を渡されても、通常の判定に落ちて画面は成立する。

    ``--lang`` と違い HTTP のクエリは誰でも好きな値を入れられるので、
    弾くのではなく無視する。
    """
    data = app.get('/api/config?lang=xx').json
    assert data['language'] in [entry['code'] for entry in data['languages']]
    assert data['catalog']['web.restore']


# --------------------------------------------------------------------------
# 閲覧
# --------------------------------------------------------------------------

def test_browse_lists_entries(app, tree):
    data = app.get('/api/browse', {'path': str(tree)}).json
    names = [e['name'] for e in data['entries']]
    assert 'notes.txt' in names
    assert data['parents'][0] == str(tree)


def test_browse_refuses_to_leave_the_root(app, tree):
    response = app.get('/api/browse', {'path': str(tree.parent)}, expect_errors=True)
    assert response.status_int == 403


def test_history_matches_the_cli_contract(app, tree):
    """版の形は CLI の ``--json`` と同じでなければならない。"""
    data = app.get('/api/history', {'path': str(tree / 'notes.txt')}).json
    assert data['target'] == str(tree / 'notes.txt')
    first = data['versions'][0]
    assert set(first) == {
        'index', 'path', 'size', 'mtime', 'exists', 'is_live',
        'first_snapshot_id', 'last_snapshot_id', 'first_seen', 'last_seen',
        'snapshot_count',
    }
    assert [v['index'] for v in data['versions']] == list(range(1, len(data['versions']) + 1))
    assert data['versions'][-1]['is_live'] is True


def test_preview_returns_the_content_of_that_version(app, tree):
    data = app.get('/api/preview', {'path': str(tree / 'notes.txt'), 'index': 1}).json
    assert data['text'] == 'first'
    assert data['binary'] is False


def test_preview_marks_binary_content(app, tree, monkeypatch):
    (tree / '.snapshots' / '1' / 'snapshot' / 'notes.txt').write_bytes(b'bin\x00ary')
    data = app.get('/api/preview', {'path': str(tree / 'notes.txt'), 'index': 1}).json
    assert data['binary'] is True
    assert data['text'] == ''


def test_preview_truncates_large_versions(tree):
    app = make_app(tree, preview_limit=4)
    data = app.get('/api/preview', {'path': str(tree / 'notes.txt'), 'index': 1}).json
    assert data['truncated'] is True
    assert data['text'] == 'firs'


@pytest.mark.parametrize('name', ['日本語 メモ.txt'.encode(), b'\x93\xfa\x96{.txt', b'a+b&c%.txt'])
def test_any_file_name_can_be_opened(tree, app, name):
    """ASCII 以外の名前も、UTF-8 でない名前も、一覧から履歴まで辿れる。

    クエリの値を bottle から受け取ったまま使うと、latin-1 として読んだ文字列に
    なっていて、**日本語のパスが全て「存在しない」になっていた。**
    """
    directory = os.fsencode(tree) + '/資料'.encode()
    past = os.fsencode(tree) + '/.snapshots/2/snapshot/資料'.encode()
    for parent, content in ((directory, b'live!'), (past, b'old')):
        os.mkdir(parent)
        with open(parent + b'/' + name, 'wb') as handle:
            handle.write(content)

    listed = app.get('/api/browse?path=' + quote(directory)).json['entries']
    path = os.fsencode(listed[0]['path'])
    assert path == directory + b'/' + name
    versions = app.get('/api/history?path=' + quote(path)).json['versions']
    assert versions[-1]['size'] == 5
    index = next(v['index'] for v in versions if v['exists'] and not v['is_live'])
    shown = app.get('/api/preview?path={0}&index={1}'.format(quote(path), index)).json
    assert shown['text'] == 'old'
    done = app.post_json('/api/restore', {'path': listed[0]['path'], 'index': index}).json
    with open(os.fsencode(done['destination']), 'rb') as handle:
        assert handle.read() == b'old'


# --------------------------------------------------------------------------
# 復元
# --------------------------------------------------------------------------

def test_dry_run_changes_nothing(app, tree):
    before = sorted(os.listdir(tree))
    data = app.post_json('/api/restore', {
        'path': str(tree / 'notes.txt'), 'index': 1, 'dry_run': True}).json
    assert data['dry_run'] is True
    assert data['method'] == 'dry-run'
    assert sorted(os.listdir(tree)) == before


def test_restore_writes_a_sibling_file_by_default(app, tree):
    data = app.post_json('/api/restore', {
        'path': str(tree / 'notes.txt'), 'index': 1}).json
    assert data['in_place'] is False
    assert data['destination'] != str(tree / 'notes.txt')
    assert open(data['destination'], encoding='utf-8').read() == 'first'
    # 現在のファイルには触れていない
    assert (tree / 'notes.txt').read_text(encoding='utf-8') == 'live'


def test_in_place_restore_keeps_a_backup(app, tree):
    data = app.post_json('/api/restore', {
        'path': str(tree / 'notes.txt'), 'index': 1, 'in_place': True}).json
    assert (tree / 'notes.txt').read_text(encoding='utf-8') == 'first'
    assert open(data['backup'], encoding='utf-8').read() == 'live'


def test_restore_refuses_a_cross_site_request(app, tree):
    """BASIC 認証はブラウザが自動送信するため、認証だけでは防げない。"""
    response = app.post_json(
        '/api/restore', {'path': str(tree / 'notes.txt'), 'index': 1},
        headers={'Origin': 'http://evil.example'}, expect_errors=True)
    assert response.status_int == 403
    assert (tree / 'notes.txt').read_text(encoding='utf-8') == 'live'


def test_restore_refuses_to_leave_the_root(app, tree):
    response = app.post_json(
        '/api/restore', {'path': str(tree.parent / 'elsewhere.txt')},
        expect_errors=True)
    assert response.status_int == 403


def test_read_only_server_refuses_to_restore(tree):
    app = make_app(tree, read_only=True)
    assert app.get('/api/config').json['read_only'] is True
    response = app.post_json(
        '/api/restore', {'path': str(tree / 'notes.txt'), 'index': 1},
        expect_errors=True)
    assert response.status_int == 403
    assert (tree / 'notes.txt').read_text(encoding='utf-8') == 'live'


def test_live_version_cannot_be_restored(app, tree):
    versions = app.get('/api/history', {'path': str(tree / 'notes.txt')}).json['versions']
    live_index = versions[-1]['index']
    response = app.post_json(
        '/api/restore', {'path': str(tree / 'notes.txt'), 'index': live_index},
        expect_errors=True)
    assert response.status_int == 404


# --------------------------------------------------------------------------
# 認証
# --------------------------------------------------------------------------

def test_authentication_is_required_when_configured(tree):
    app = make_app(tree, credentials=Credentials('admin', 'secret'))
    assert app.get('/api/config', expect_errors=True).status_int == 401
    app.authorization = ('Basic', ('admin', 'secret'))
    assert app.get('/api/config').status_int == 200


def test_wrong_password_is_refused(tree):
    app = make_app(tree, credentials=Credentials('admin', 'secret'))
    app.authorization = ('Basic', ('admin', 'wrong'))
    assert app.get('/api/config', expect_errors=True).status_int == 401


# DNS リバインディング: 攻撃者のドメイン名がこのサーバーを指すと、Origin と Host が
# 一致するので同一オリジン検証を通ってしまう。Host の名前で断る
REBOUND = {'Host': 'evil.example:8088', 'Origin': 'http://evil.example:8088'}


def test_an_unknown_domain_name_cannot_read_or_restore(app, tree):
    target = {'path': str(tree / 'notes.txt'), 'index': 1, 'in_place': True}
    for response in (
            app.get('/api/preview', target, headers=REBOUND, expect_errors=True),
            app.post_json('/api/restore', target, headers=REBOUND, expect_errors=True)):
        assert response.status_int == 403
        assert '--allowed-host' in response.json['error']
    assert (tree / 'notes.txt').read_text(encoding='utf-8') == 'live'

    page = app.get('/', headers=REBOUND, expect_errors=True)
    assert page.status_int == 403
    assert page.content_type == 'text/plain'
    assert '--allowed-host' in page.text


@pytest.mark.parametrize('host', [
    '127.0.0.1:8088', '[::1]:8088', '[::1]', '192.168.1.5', 'localhost:8088', 'LOCALHOST.',
    'nas', 'nas:8088', 'NAS.local', 'nas.lan.', 'host.docker.internal:8088',
    'nas.home.arpa', 'nas.tail1234.ts.net', '',
])
def test_names_an_attacker_cannot_point_here_work(app, host):
    assert app.get('/api/config', headers={'Host': host}).status_int == 200


def test_a_request_without_a_host_header_works(app):
    """HTTP/1.0 のクライアント。ブラウザは必ず Host を付ける。"""
    request = webtest.TestRequest.blank('/api/config')
    del request.environ['HTTP_HOST']
    assert app.do_request(request).status_int == 200


@pytest.mark.parametrize('host', [
    'evil.example', 'local.evil.example', 'evil-ts.net', 'ts.net', '127.0.0.1.evil.example',
    'localhost.evil.example:8088', 'evil.example#.local', 'x@evil.example', '[::1', ':8088',
])
def test_other_names_are_refused(app, host):
    # X-Forwarded-Host は攻撃者のページからも付けられるので、根拠にしない
    headers = {'Host': host, 'X-Forwarded-Host': 'localhost'}
    assert app.get('/api/config', headers=headers, expect_errors=True).status_int == 403


def test_a_name_given_as_allowed_works(tree):
    app = make_app(tree, allowed_hosts=['Files.example.com:443'])
    for host in ('files.example.com', 'FILES.example.com.:8443'):
        assert app.get('/api/config', headers={'Host': host}).status_int == 200
    response = app.get('/api/config', headers=REBOUND, expect_errors=True)
    assert response.status_int == 403


def test_any_name_works_with_authentication(tree):
    """ブラウザは資格情報を別のドメイン名へ送らないので、認証だけで防げる。"""
    app = make_app(tree, credentials=Credentials('admin', 'secret'))
    assert app.get('/api/config', headers=REBOUND, expect_errors=True).status_int == 401
    app.authorization = ('Basic', ('admin', 'secret'))
    assert app.get('/api/config', headers={'Host': 'files.example.com'}).status_int == 200


# --------------------------------------------------------------------------
# --trust-tailscale
# --------------------------------------------------------------------------

OWN = '100.100.1.1'
OWN_V6 = 'fd7a:115c:a1e0::1'
PEER = '100.100.2.2'
#: 範囲の中だが、tailnet には無く、戻りの経路が LAN になるアドレス
SPOOFED = '100.115.92.5'


@pytest.fixture
def tailscale(monkeypatch):
    """Tailscale のインターフェースがある機械に見せかける。"""
    own = {ipaddress.ip_address(OWN), ipaddress.ip_address(OWN_V6)}
    monkeypatch.setattr(auth_module, 'own_tailscale_addresses', lambda: own)

    def source_address_to(peer):
        if str(peer) == SPOOFED:
            return ipaddress.ip_address('192.168.1.1')
        return ipaddress.ip_address(OWN if peer.version == 4 else OWN_V6)

    monkeypatch.setattr(auth_module, 'source_address_to', source_address_to)


def connection(peer=PEER, local=OWN, **headers):
    environ = {'REMOTE_ADDR': peer, 'HTTP_HOST': OWN + ':8088', **headers}
    if local is not None:
        environ[server_module.LOCAL_ADDRESS_KEY] = local
    return environ


@pytest.mark.parametrize('peer, local, expected', [
    (PEER, OWN, True),
    ('::ffff:' + PEER, '::ffff:' + OWN, True),
    ('fd7a:115c:a1e0::2', OWN_V6, True),
    # 片方だけが Tailscale
    ('192.168.1.5', OWN, False),
    (PEER, '192.168.1.1', False),
    # 範囲のすぐ外
    ('100.63.255.255', OWN, False),
    ('100.128.0.0', OWN, False),
    ('fd7a:115c:a1e1::2', OWN_V6, False),
    # 範囲の中だが、Tailscale のインターフェースのものではない (CGNAT)
    (PEER, '100.100.9.9', False),
    # LAN の機器が、範囲の中のアドレスを名乗っている
    (SPOOFED, OWN, False),
    ('::ffff:' + SPOOFED, '::ffff:' + OWN, False),
    # この機械自身。逆プロキシが Tailscale のアドレスへ転送するとこうなる
    (OWN, OWN, False),
    ('::ffff:' + OWN, '::ffff:' + OWN, False),
    ('127.0.0.1', '127.0.0.1', False),
    ('::1', '::1', False),
    (PEER, None, False),
    (None, OWN, False),
    ('', '', False),
])
def test_what_counts_as_tailscale(tailscale, peer, local, expected):
    assert auth_module.is_via_tailscale(peer, local) is expected


def test_nothing_is_tailscale_without_its_interface(monkeypatch):
    monkeypatch.setattr(auth_module.socket, 'if_nameindex', lambda: [(1, 'lo'), (2, 'eth0')])
    assert auth_module.own_tailscale_addresses() == set()
    assert auth_module.is_via_tailscale(PEER, OWN) is False


def test_interface_addresses_are_read(monkeypatch):
    """ioctl の読み方の確認。どの機械にもある lo で代用する。"""
    monkeypatch.setattr(auth_module, 'TAILSCALE_INTERFACE_PREFIX', 'lo')
    assert ipaddress.ip_address('127.0.0.1') in auth_module.own_tailscale_addresses()


def test_the_route_to_a_peer_is_looked_up(monkeypatch):
    loopback = ipaddress.ip_address('127.0.0.1')
    assert auth_module.source_address_to(loopback) == loopback

    def no_route(*_):
        raise OSError('Network is unreachable')

    monkeypatch.setattr(auth_module.socket, 'socket', no_route)
    assert auth_module.source_address_to(loopback) is None


@pytest.mark.parametrize('host, expected', [
    ('0.0.0.0', True), ('::', True), ('', True), ('nas.example.com', True),
    (OWN, True), (OWN_V6, True),
    ('192.168.1.1', False), ('127.0.0.1', False), ('fe80::1', False),
])
def test_where_tailscale_connections_can_arrive(host, expected):
    assert auth_module.can_receive_tailscale(host) is expected


@pytest.fixture
def trusting(tree, tailscale):
    return make_app(tree, trust_tailscale=True, credentials=Credentials('admin', 'secret'))


def test_tailscale_needs_no_password_but_others_do(trusting):
    def status(**options):
        return trusting.get('/api/config', extra_environ=connection(**options),
                            expect_errors=True).status_int

    assert status() == 200
    assert status(peer='192.168.1.5', local='192.168.1.1') == 401
    assert status(peer='127.0.0.1', local='127.0.0.1') == 401
    assert status(peer=OWN) == 401
    assert status(peer=SPOOFED) == 401
    # ヘッダーは誰でも付けられる
    assert status(peer='127.0.0.1', local='127.0.0.1', HTTP_X_FORWARDED_FOR=PEER,
                  HTTP_BTRFS_TIMELINE_LOCAL_ADDRESS=OWN) == 401

    trusting.authorization = ('Basic', ('admin', 'secret'))
    assert status(peer='192.168.1.5', local='192.168.1.1') == 200


def test_tailscale_is_not_trusted_by_default(tree, tailscale):
    app = make_app(tree, credentials=Credentials('admin', 'secret'))
    assert app.get('/api/config', extra_environ=connection(),
                   expect_errors=True).status_int == 401


def test_an_unknown_name_needs_the_password_over_tailscale(trusting):
    environ = connection(HTTP_HOST='evil.example:8088')
    assert trusting.get('/api/config', extra_environ=environ,
                        expect_errors=True).status_int == 401
    trusting.authorization = ('Basic', ('admin', 'secret'))
    assert trusting.get('/api/config', extra_environ=environ).status_int == 200


def test_another_site_cannot_restore_over_tailscale(trusting, tree):
    target = {'path': str(tree / 'notes.txt'), 'index': 1, 'in_place': True}

    def status(**headers):
        return trusting.post_json('/api/restore', target, expect_errors=True,
                                  extra_environ=connection(**headers)).status_int

    assert status(HTTP_ORIGIN='http://evil.example') == 403
    assert status(HTTP_ORIGIN='null') == 403
    assert status(HTTP_ORIGIN='http://evil.example:8088',
                  HTTP_HOST='evil.example:8088') == 401
    assert (tree / 'notes.txt').read_text(encoding='utf-8') == 'live'
    assert status(HTTP_ORIGIN='http://' + OWN + ':8088') == 200


def test_without_a_password_only_tailscale_gets_in(tree, tailscale):
    app = make_app(tree, trust_tailscale=True)
    assert app.get('/api/config', extra_environ=connection()).status_int == 200
    for path in ('/', '/api/config'):
        for environ in (connection(peer='192.168.1.5', local='192.168.1.1'),
                        connection(peer='127.0.0.1', local='127.0.0.1'),
                        connection(peer=OWN)):
            response = app.get(path, extra_environ=environ, expect_errors=True)
            assert response.status_int == 403
            assert '--auth' in response.text
    response = app.get('/api/config', expect_errors=True,
                       extra_environ=connection(HTTP_HOST='evil.example'))
    assert '--allowed-host' in response.json['error']


def test_the_server_reports_the_address_it_received_on():
    """``0.0.0.0`` で待ち受けても、実際に受けたアドレスが分かること。"""
    def app(environ, start_response):
        start_response('200 OK', [('Content-Type', 'text/plain')])
        return [environ[server_module.LOCAL_ADDRESS_KEY].encode('ascii')]

    with make_server('0.0.0.0', 0, app,
                     handler_class=server_module._handler_class(quiet=True)) as running:
        thread = threading.Thread(target=running.handle_request)
        thread.start()
        with urllib.request.urlopen(
                'http://127.0.0.1:{0}/'.format(running.server_port), timeout=10) as response:
            assert response.read() == b'127.0.0.1'
        thread.join()


def test_loopback_check():
    assert server_module.is_loopback('127.0.0.1') is True
    assert server_module.is_loopback('::1') is True
    assert server_module.is_loopback('localhost') is True
    assert server_module.is_loopback('0.0.0.0') is False


def test_restoring_a_symlinked_file_does_not_replace_the_link(app, tree):
    """リンク経由で指定しても、書き込むのは実体の側。

    dotfiles をリンクで運用している環境では、リンクのまま上書きすると
    リンクが通常ファイルに置き換わって運用ごと壊れる。CLI は realpath を
    取っているので、Web だけ挙動が違ってはいけない。
    """
    link = tree / 'link-to-notes.txt'
    os.symlink(str(tree / 'notes.txt'), str(link))

    data = app.post_json('/api/restore', {
        'path': str(link), 'index': 1, 'in_place': True}).json

    assert data['destination'] == str(tree / 'notes.txt')
    assert os.path.islink(str(link)) is True
    assert (tree / 'notes.txt').read_text(encoding='utf-8') == 'first'


# --------------------------------------------------------------------------
# 過去の時点のディレクトリと差分
# --------------------------------------------------------------------------

@pytest.fixture
def deleted_tree(tree):
    """スナップショットにだけ存在するファイルを足す。"""
    snapshot_root = tree / '.snapshots' / '1' / 'snapshot'
    (snapshot_root / 'draft.txt').write_text('draft', encoding='utf-8')
    (snapshot_root / 'old-folder').mkdir()
    return tree


def test_past_listing_reveals_deleted_entries(deleted_tree):
    """現在の一覧には出ないものが、過去の時点では出る。

    削除したファイルに辿り着く経路は、実質これしかない。
    """
    app = make_app(deleted_tree)
    now = [e['name'] for e in
           app.get('/api/browse', {'path': str(deleted_tree)}).json['entries']]
    assert 'draft.txt' not in now

    past = app.get('/api/browse',
                   {'path': str(deleted_tree), 'snapshot': '1'}).json
    entries = {e['name']: e for e in past['entries']}
    assert entries['draft.txt']['exists_now'] is False
    assert entries['old-folder']['exists_now'] is False
    assert entries['notes.txt']['exists_now'] is True
    assert past['snapshot']['id'] == '1'


def test_a_deleted_file_still_has_a_history(deleted_tree):
    """過去の一覧から辿ったパスで、そのまま履歴を引ける。"""
    app = make_app(deleted_tree)
    path = str(deleted_tree / 'draft.txt')
    versions = app.get('/api/history', {'path': path}).json['versions']
    assert any(v['exists'] and not v['is_live'] for v in versions)


def test_a_deleted_file_can_be_restored(deleted_tree):
    app = make_app(deleted_tree)
    path = str(deleted_tree / 'draft.txt')
    data = app.post_json('/api/restore', {'path': path, 'index': 1}).json
    assert open(data['destination'], encoding='utf-8').read() == 'draft'


def test_unknown_snapshot_is_reported(app, tree):
    response = app.get('/api/browse', {'path': str(tree), 'snapshot': 'nope'},
                       expect_errors=True)
    assert response.status_int == 404


def test_directory_history_tracks_entries_coming_and_going(deleted_tree):
    """ディレクトリの履歴は btrfs が保つ mtime から得られる。

    ファイルの内容変更では親の mtime は動かないので、結果として
    「項目の出入りがあった時点」だけが版として出る。欲しいのはその粒度。
    """
    app = make_app(deleted_tree)
    versions = app.get('/api/history', {'path': str(deleted_tree)}).json['versions']
    assert len(versions) >= 2
    assert versions[-1]['is_live'] is True


def test_diff_against_the_current_file_by_default(app, tree):
    data = app.get('/api/diff', {'path': str(tree / 'notes.txt'), 'from': 1}).json
    assert data['identical'] is False
    assert '-first' in data['text']
    assert '+live' in data['text']


def test_diff_between_two_arbitrary_versions(app, tree):
    data = app.get('/api/diff',
                   {'path': str(tree / 'notes.txt'), 'from': 1, 'to': 2}).json
    assert data['from'] == 1 and data['to'] == 2
    assert '-first' in data['text']
    assert '+second' in data['text']


def test_diff_reports_identical_versions(app, tree):
    data = app.get('/api/diff',
                   {'path': str(tree / 'notes.txt'), 'from': 1, 'to': 1}).json
    assert data['identical'] is True
    assert data['text'] == ''


def test_diff_rejects_an_unknown_version(app, tree):
    response = app.get('/api/diff', {'path': str(tree / 'notes.txt'), 'from': 99},
                       expect_errors=True)
    assert response.status_int == 404


# --------------------------------------------------------------------------
# 隠しファイルの扱い
# --------------------------------------------------------------------------

@pytest.fixture
def dotted_tree(tree):
    """ドットファイルを、現在にもスナップショットにも置く。"""
    (tree / '.bashrc').write_text('live rc', encoding='utf-8')
    (tree / '.snapshots' / '1' / 'snapshot' / '.bashrc').write_text('old rc',
                                                                   encoding='utf-8')
    return tree


def test_hidden_entries_can_be_excluded(dotted_tree):
    """ホームディレクトリ直下が設定ファイルで埋もれるのを避けられる。"""
    app = make_app(dotted_tree)
    shown = [e['name'] for e in app.get(
        '/api/browse', {'path': str(dotted_tree)}).json['entries']]
    hidden = [e['name'] for e in app.get(
        '/api/browse', {'path': str(dotted_tree), 'show_hidden': '0'}).json['entries']]

    assert '.bashrc' in shown
    assert '.bashrc' not in hidden
    assert 'notes.txt' in hidden


def test_hidden_entries_are_excluded_in_past_listings_too(dotted_tree):
    """過去の時点でも同じ設定が効く (片方だけ効くと混乱する)。"""
    app = make_app(dotted_tree)
    hidden = [e['name'] for e in app.get(
        '/api/browse',
        {'path': str(dotted_tree), 'snapshot': '1', 'show_hidden': '0'},
    ).json['entries']]
    assert '.bashrc' not in hidden
    assert 'notes.txt' in hidden


# --------------------------------------------------------------------------
# CLI と HTTP API が同じものを返すこと
# --------------------------------------------------------------------------

def _cli_json(capsys, argv):
    """CLI をその場で走らせ、``--json`` の出力を読む。"""
    from btrfs_timeline import cli

    capsys.readouterr()
    assert cli.main(argv) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize('argv,url,params', [
    (['browse', '{root}', '--json'], '/api/browse', {'path': '{root}'}),
    (['browse', '{root}', '--snapshot', '1', '--json'],
     '/api/browse', {'path': '{root}', 'snapshot': '1'}),
    (['history', '{root}/notes.txt', '--json'],
     '/api/history', {'path': '{root}/notes.txt'}),
    (['preview', '{root}/notes.txt', '--index', '1', '--json'],
     '/api/preview', {'path': '{root}/notes.txt', 'index': 1}),
    (['diff', '{root}/notes.txt', '--from', '1', '--json'],
     '/api/diff', {'path': '{root}/notes.txt', 'from': 1}),
])
def test_cli_and_http_return_the_same_json(tree, capsys, argv, url, params):
    """同じ問いに対して、CLI と HTTP API が同じ答えを返す。

    Cockpit モジュールは HTTP を使えず CLI の ``--json`` だけを頼りにする。
    ここがずれると、**同じ画面コードが経路によって違う動きをする** ことになり、
    「フロントエンドで共有できる契約は JSON を吐く CLI」という前提が崩れる。
    """
    # CLI には閉じ込めが無いので、比較する側のサーバーも --root 無しで立てる。
    # 閉じ込めはサーバーの設定であって、返す JSON の形の違いではない。
    app = make_app(tree, root=None)
    root = str(tree)
    from_cli = _cli_json(capsys, [a.format(root=root) for a in argv])
    from_http = app.get(url, {k: (v.format(root=root) if isinstance(v, str) else v)
                              for k, v in params.items()}).json
    assert from_cli == from_http


def test_cli_and_http_agree_on_the_startup_config(app, capsys):
    """起動時の設定も同じ。Cockpit 版はこれを ``config --json`` から受け取る。"""
    from_cli = _cli_json(capsys, ['config', '--lang', 'ja', '--json'])
    from_http = app.get('/api/config?lang=ja').json
    for key in ('version', 'language', 'languages', 'catalog'):
        assert from_cli[key] == from_http[key], key


# --------------------------------------------------------------------------
# ダッシュボード
# --------------------------------------------------------------------------

def test_devices_endpoint_reports_the_command_it_ran(app):
    """裏で何が動いたかを、画面が出せるようにする。"""
    data = app.get('/api/devices').json
    assert 'filesystems' in data
    for filesystem in data['filesystems']:
        if filesystem['command']:
            assert filesystem['command']['risk'] == 'safe'
            assert 'argv' in filesystem['command']


def test_suggested_commands_are_shown_with_sudo_and_never_run(app):
    """root が要る操作は「端末で実行するもの」として示すだけ。

    このサーバーは利用者の権限で動くので、ここから実行しても失敗する。
    押しても失敗するボタンを置くより、コマンドを渡すほうが役に立つ。
    """
    for suggestion in app.get('/api/devices').json['suggestions']:
        assert suggestion['needs_root'] is True
        assert suggestion['argv'][0] == 'sudo'
        assert suggestion['command'].startswith('sudo ')
        assert suggestion['risk'] in ('caution', 'dangerous')


def test_there_is_no_endpoint_that_starts_maintenance(app, tree):
    """**変更を伴う操作の入口を作っていないこと自体を確かめる。**

    うっかり生やしたら、ここで気付けるようにしておく。
    """
    for url in ('/api/scrub/start', '/api/balance/start', '/api/devices/remove'):
        assert app.post(url, expect_errors=True).status_int in (404, 405)


def test_scrub_status_is_readable_without_root(app, tree):
    response = app.get('/api/scrub', {'path': str(tree)})
    assert response.status_int == 200
    assert response.json['command']['needs_root'] is False


def test_scrub_needs_a_path(app):
    assert app.get('/api/scrub', expect_errors=True).status_int == 400


# --------------------------------------------------------------------------
# スナップショット内のリンクを使った、閉じ込めの抜け道
# --------------------------------------------------------------------------

@pytest.fixture
def escaping(tree, tmp_path_factory):
    """過去の ``documents`` と ``notes.txt`` が、外を指すリンクだった状態。"""
    outside = tmp_path_factory.mktemp('outside')
    (outside / 'secret.txt').write_text('SECRET', encoding='utf-8')
    past = tree / '.snapshots' / '1' / 'snapshot'
    os.symlink(str(outside), past / 'documents')
    (past / 'notes.txt').unlink()
    os.symlink(str(outside / 'secret.txt'), past / 'notes.txt')
    (tree / 'documents' / 'secret.txt').write_text('live', encoding='utf-8')
    return make_app(tree)


def test_a_past_link_cannot_be_used_to_read_outside_the_root(escaping, tree):
    page = escaping.get('/api/preview', {'path': str(tree / 'notes.txt'), 'index': 1})
    assert 'SECRET' not in page.text
    page = escaping.get('/api/diff', {'path': str(tree / 'notes.txt'), 'from': 1})
    assert 'SECRET' not in page.text
    inner = str(tree / 'documents' / 'secret.txt')
    assert escaping.get('/api/history', {'path': inner}).json['versions'][0]['exists'] is False


def test_a_past_link_cannot_be_used_to_list_outside_the_root(escaping, tree):
    page = escaping.get('/api/browse', {'path': str(tree / 'documents'), 'snapshot': '1'},
                        expect_errors=True)
    assert page.status_int == 404
    assert 'secret.txt' not in page.text


@pytest.mark.parametrize('body', ['{broken', '[1]', '"text"', '{"path": 5}'])
def test_a_malformed_restore_request_is_answered_as_json(app, body):
    """画面は JSON の error を表示する。HTML の 500 では理由が分からない。"""
    page = app.post('/api/restore', body, content_type='application/json',
                    expect_errors=True)
    assert page.status_int == 400
    assert page.json['error']


def test_a_name_that_is_not_utf8_can_be_named_in_an_error(app, tree):
    page = app.post_json('/api/restore', {'path': str(tree / '\udcff')}, expect_errors=True)
    assert page.status_int == 404
    assert page.json['error']


def test_a_scrub_query_that_times_out_is_answered(app, monkeypatch):
    def slow(operation, **_kwargs):
        raise subprocess.TimeoutExpired(operation.argv, 10)

    monkeypatch.setattr(server_module.operations_module, 'run', slow)
    page = app.get('/api/scrub', {'path': '/mnt'}, expect_errors=True)
    assert page.status_int == 500
    assert page.json['error']
