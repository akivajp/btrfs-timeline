#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""スナップショットのレイアウト検出。

btrfs には ZFS の ``.zfs/snapshot`` のような「スナップショットが必ずここに現れる」
という規約が無く、配置は運用ツールごとにばらばらである。そのため、
**どのレイアウトを使っているかを検出する層** を独立させてある。

対応レイアウト:

- snapper     … ``<mount>/.snapshots/<番号>/snapshot`` + ``info.xml``
- 汎用 (flat) … ``<mount>/.snapshots/<名前>`` が直接スナップショットの内容を持つ
                 (btrbk / 手動運用の多くがこの形)
- timeshift   … ``<最上位>/timeshift-btrfs/snapshots/<日時>/<サブボリューム>``
                 + ``info.json``。最上位 (subvolid=5) は普段マウントされていないので、
                 利用者がマウントしている場合だけ見つかる。こちらからはマウントしない

いずれも root 権限を必要としない (ディレクトリを読むだけ)。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shlex
import stat
import xml.etree.ElementTree as ElementTree
from typing import NamedTuple, Optional

from .. import i18n
from . import mounts as mounts_module
from .mounts import MountPoint

DEFAULT_SNAPSHOT_DIRNAME = '.snapshots'

# snapper の info.xml が持つ日時の書式。タイムゾーンは付かないが **UTC** である
# (ディレクトリの mtime と比較すると分かる。ローカル時刻と誤読すると時差分ずれる)
SNAPPER_DATE_FORMAT = '%Y-%m-%d %H:%M:%S'

# btrbk 等が使う、名前の中に日時を埋め込む形式。
# ``home.20260919T1901`` (long) と ``home.20260919T190100+0900`` (long-iso)
RE_TIMESTAMP_IN_NAME = re.compile(
    r'(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})?([+-]\d{4})?')

# Timeshift (btrfs モード) の置き場所。ファイルシステムの最上位からのパス
TIMESHIFT_DIRECTORY = '/timeshift-btrfs/snapshots'

# Timeshift が動いている間だけ自分用にマウントする場所。読んでいる途中で消えると
# 「その時点には無かった」という嘘の版になり、使い続けると向こうの umount を妨げる
TIMESHIFT_RUNTIME = '/run/timeshift/'

# Timeshift が付ける名前。その機械のローカル時刻である
TIMESHIFT_NAME_FORMAT = '%Y-%m-%d_%H-%M-%S'

# Timeshift が対象にするサブボリューム (名前は固定で、変えられない)
TIMESHIFT_SUBVOLUMES = ('@', '@home')

TIMESHIFT_CONFIG_PATH = '/etc/timeshift/timeshift.json'


# btrfs のサブボリュームの最上位が必ず持つ inode 番号 (BTRFS_FIRST_FREE_OBJECTID)
SUBVOLUME_ROOT_INODE = 256


class Snapshot(NamedTuple):
    """1 つのスナップショット。"""

    id: str
    """識別子 (snapper なら番号、汎用ならディレクトリ名)"""

    root: str
    """スナップショットの内容のルートとなる実パス"""

    taken_at: Optional[datetime.datetime]
    """取得日時 (UTC, tz-aware)。判定できなければ None"""

    description: str
    """説明 (snapper の description。無ければ空文字)"""

    layout: str
    """検出したレイアウト名 (``snapper`` / ``flat`` / ``timeshift``)"""


def _parse_snapper_info(info_path: str):
    """snapper の ``info.xml`` から取得日時と説明を読む。

    読めない・壊れている場合は ``(None, '')`` を返し、呼び出し側が
    ディレクトリの mtime 等で補えるようにする。
    """
    try:
        tree = ElementTree.parse(info_path)
    except (OSError, ElementTree.ParseError):
        return None, ''
    root = tree.getroot()
    taken_at = None
    date_node = root.find('date')
    if date_node is not None and date_node.text:
        try:
            naive = datetime.datetime.strptime(date_node.text.strip(), SNAPPER_DATE_FORMAT)
            # snapper は UTC で記録するので、ここで明示的に UTC を付ける
            taken_at = naive.replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            taken_at = None
    desc_node = root.find('description')
    description = (desc_node.text or '').strip() if desc_node is not None else ''
    return taken_at, description


def _timestamp_from_name(name: str):
    """ディレクトリ名に埋め込まれた日時を取り出す (btrbk 形式等)。

    btrbk は **その機械のローカル時刻** で名前を付ける。UTC と読むと時差の分だけ
    ずれるので、時差の表記 (long-iso) があればそれに従い、無ければローカル時刻とする。
    """
    match = RE_TIMESTAMP_IN_NAME.search(name)
    if not match:
        return None
    year, month, day, hour, minute, second, offset = match.groups()
    try:
        moment = datetime.datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second or 0))
        if offset:
            moment = moment.replace(
                tzinfo=datetime.datetime.strptime(offset, '%z').tzinfo)
        return moment.astimezone(datetime.timezone.utc)
    except (ValueError, OverflowError):
        return None


def utc_from_timestamp(seconds: float) -> Optional[datetime.datetime]:
    """ファイルの時刻を UTC の datetime にする。表せない値なら None。

    btrfs の時刻は 64 ビットなので、壊れたアーカイブなどから西暦 1 万年を超える
    値が入りうる。1 つのファイルのために一覧全体を落とさない。
    """
    try:
        return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _mtime_utc(path: str):
    """ディレクトリの mtime を UTC の datetime として返す。"""
    try:
        return utc_from_timestamp(os.stat(path).st_mtime)
    except OSError:
        return None


def _read_json(path: str) -> dict:
    """JSON のオブジェクトを読む。読めない・壊れている場合は空の辞書を返す。"""
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _timeshift_time(name: str, info: dict) -> Optional[datetime.datetime]:
    """Timeshift のスナップショットの取得日時を UTC で返す。

    ``info.json`` の ``created`` (UNIX 時刻) を優先する。名前はローカル時刻なので、
    時差の違う土地へ移った後や、夏時間の切り替わりではずれる。
    """
    try:
        created = int(info.get('created', 0))
    except (TypeError, ValueError, OverflowError):
        created = 0
    if created > 0:
        taken_at = utc_from_timestamp(created)
        if taken_at is not None:
            return taken_at
    try:
        return datetime.datetime.strptime(name, TIMESHIFT_NAME_FORMAT).astimezone(
            datetime.timezone.utc)
    except (ValueError, OverflowError):
        return None


class _TimeshiftSource(NamedTuple):
    """あるマウントの内容が、Timeshift のスナップショットのどこに当たるか (内部用)。"""

    subvolume: str
    """サブボリューム名 (``@`` や ``@home``)"""

    inner: str
    """サブボリュームの途中をマウント (bind) している場合の、その中のパス"""

    own_snapshot: Optional[str]
    """今マウントしているのがスナップショット自身なら、その名前"""


def _timeshift_source(mount: MountPoint) -> Optional[_TimeshiftSource]:
    """``mount`` に対応するスナップショット内の場所を決める。対象外なら None。"""
    subvol = mount.subvol or mount.root
    parts = subvol.strip('/').split('/')
    own_snapshot = None
    # Timeshift で復元した後、再起動するまでの間は、使用中のサブボリューム自体が
    # スナップショットの場所へ移されている。今の内容を過去の版として見せない
    if '/' + '/'.join(parts[:2]) == TIMESHIFT_DIRECTORY and len(parts) == 4:
        own_snapshot = parts[2]
        parts = parts[3:]
    # Timeshift が取るのは最上位の直下にあるものだけ。その中に作られた
    # 入れ子のサブボリュームは、スナップショットでは空のディレクトリになる
    if len(parts) != 1 or not parts[0]:
        return None
    inner = os.path.relpath(mount.root, subvol)
    if inner == '..' or inner.startswith('../'):
        return None
    return _TimeshiftSource(parts[0], '' if inner == '.' else inner, own_snapshot)


def _timeshift_directories(mount: MountPoint, mounts=None) -> list:
    """``mount`` と同じ btrfs の、Timeshift の置き場所が見えるはずのパスを返す。

    ディレクトリが実在するかは確かめない。
    """
    if mount.fs_id is None:
        return []
    # 同じ場所に重ねてマウントされていれば、後に現れるものだけが見えている
    visible = {m.mount_point: m for m in
               (mounts_module.read_mounts() if mounts is None else mounts)}
    found = []
    for other in visible.values():
        if other.fs_type != 'btrfs' or other.fs_id != mount.fs_id:
            continue
        if other.mount_point.startswith(TIMESHIFT_RUNTIME):
            continue
        relative = os.path.relpath(TIMESHIFT_DIRECTORY, other.root)
        if relative != '..' and not relative.startswith('../'):
            found.append(os.path.normpath(os.path.join(other.mount_point, relative)))
    return found


def _is_real_directory(path: str) -> bool:
    """リンクではないディレクトリか。**権限不足は「無い」と区別して** 例外にする。"""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except PermissionError:
        raise
    except OSError:
        return False


def _discover_timeshift(mount: MountPoint, mounts=None) -> list:
    """Timeshift (btrfs モード) のスナップショットのうち、``mount`` を含むものを返す。

    ``@home`` を対象にするかは Timeshift の設定次第なので、含まないものは飛ばす。
    数えると「その時点には無かった」という嘘の版になる。

    Raises:
        PermissionError: 置き場所はあるが、権限が無くて 1 つも読めない。
    """
    source = _timeshift_source(mount)
    if source is None:
        return []
    denied = None
    for base in _timeshift_directories(mount, mounts):
        try:
            names = sorted(os.listdir(base))
        except PermissionError:
            denied = denied or base
            continue
        except OSError:
            continue
        found = []
        for name in names:
            if name == source.own_snapshot:
                continue
            entry_path = os.path.join(base, name)
            content = os.path.join(entry_path, source.subvolume)
            try:
                if not _is_real_directory(content):
                    continue
            except PermissionError:
                denied = denied or entry_path
                continue
            root = os.path.join(content, source.inner) if source.inner else content
            # 途中が当時はリンクだった場合、辿ると今のファイルを読みかねない
            if os.path.realpath(root) != os.path.join(
                    os.path.realpath(content), source.inner).rstrip('/'):
                continue
            # info.json は最後に書かれるので、作成が中断したものには無い。@home が別の
            # btrfs にある構成でも、そちら側には置かれない。内容はどちらも使える
            info = _read_json(os.path.join(entry_path, 'info.json'))
            comments = info.get('comments')
            found.append(Snapshot(
                id=name, root=root,
                taken_at=_timeshift_time(name, info) or _mtime_utc(entry_path),
                description=comments.strip() if isinstance(comments, str) else '',
                layout='timeshift',
            ))
        if found:
            # 最上位を 2 か所にマウントしていても、同じものを二重に数えない
            return found
    if denied:
        raise PermissionError(i18n.translate('error.permission-denied', path=denied))
    return []


def hint(mount: MountPoint, mounts=None) -> Optional[dict]:
    """スナップショットが 1 つも見つからないとき、利用者が次にすることを返す。

    Timeshift の置き場所は普段マウントされていないので、黙っていると
    「スナップショットを取っているのに 1 つも出ない」としか見えない。

    Returns:
        ``{'key': 訳文のキー, 'params': {...}}``。言えることが無ければ None。
        訳さずに返すのは、画面が自分の言語で組み立てるため。
    """
    source = _timeshift_source(mount)
    if source is None or mount.fs_id is None:
        return None
    directories = _timeshift_directories(mount, mounts)
    if not directories:
        # btrfs_mode は文字列の "true" で書かれる
        enabled = str(_read_json(TIMESHIFT_CONFIG_PATH).get('btrfs_mode')).lower() == 'true'
        if not enabled or source.subvolume not in TIMESHIFT_SUBVOLUMES:
            return None
        return {'key': 'hint.timeshift-not-mounted',
                'params': {'device': shlex.quote(mount.device)}}
    for base in directories:
        try:
            names = os.listdir(base)
        except OSError:
            continue
        if any(name != source.own_snapshot
               and os.path.isdir(os.path.join(base, name, '@')) for name in names):
            return {'key': 'hint.timeshift-not-included',
                    'params': {'subvol': source.subvolume}}
    return None


def discover(mount: MountPoint, snapshot_dirname: str = DEFAULT_SNAPSHOT_DIRNAME,
             mounts=None) -> list:
    """``mount`` の内容を含むスナップショット群を検出して返す。

    取得日時の昇順で返す (日時が不明なものは末尾)。

    Args:
        mounts: マウントの一覧。省略すると今の状態を読む。Timeshift の置き場所が
            見えるマウントを探すのに使う。

    Raises:
        PermissionError: スナップショットの置き場所を読む権限が無い。snapper は既定で
            ``.snapshots`` を root 専用にする。空として返すと「1 つも無い」に見え、
            利用者は権限が足りないことに気付けない。
    """
    snapshots = _discover_in_mount(mount, snapshot_dirname)
    try:
        snapshots += _discover_timeshift(mount, mounts)
    except PermissionError:
        # これまで見えていた履歴まで巻き添えにしない
        if not snapshots:
            raise

    # 日時不明 (None) を末尾に送りつつ昇順に並べる
    snapshots.sort(key=lambda s: (s.taken_at is None, s.taken_at or datetime.datetime.min.replace(
        tzinfo=datetime.timezone.utc)))
    return snapshots


def _is_subvolume(path: str) -> bool:
    """``path`` が btrfs のサブボリューム (スナップショットを含む) の最上位か。

    最上位の inode 番号は必ず 256 になる。スナップショットの中に写った入れ子の
    サブボリュームは空のディレクトリで、番号も違うので、取り違えない。
    """
    try:
        return os.stat(path).st_ino == SUBVOLUME_ROOT_INODE
    except OSError:
        return False


def _discover_in_mount(mount: MountPoint, snapshot_dirname: str) -> list:
    """マウントポイント直下の ``.snapshots`` にあるもの (snapper / flat) を返す。"""
    base = os.path.join(mount.mount_point, snapshot_dirname)
    if not os.path.isdir(base):
        return []

    snapshots = []
    try:
        entries = sorted(os.listdir(base))
    except PermissionError:
        raise PermissionError(i18n.translate('error.permission-denied', path=base))
    except OSError:
        return []

    for name in entries:
        entry_path = os.path.join(base, name)
        if not os.path.isdir(entry_path):
            continue

        # --- snapper レイアウト: <N>/snapshot が実体、<N>/info.xml がメタデータ
        # (snapper の名前は必ず番号。それ以外で info.xml も無ければ、たまたま
        # ``snapshot`` という名前のフォルダを持つ flat なスナップショットである。
        # ただし、それ自体がサブボリュームなら、手製のスクリプトなどが
        # ``<日付>/snapshot`` の形で取ったスナップショットである)
        nested = os.path.join(entry_path, 'snapshot')
        has_info = os.path.isfile(os.path.join(entry_path, 'info.xml'))
        if os.path.isdir(nested) and (
                name.isdigit() or has_info or _is_subvolume(nested)):
            taken_at, description = _parse_snapper_info(os.path.join(entry_path, 'info.xml'))
            if taken_at is None:
                taken_at = _mtime_utc(entry_path)
            snapshots.append(Snapshot(
                id=name, root=nested, taken_at=taken_at,
                description=description, layout='snapper',
            ))
            continue

        # 作成中や、削除が途中で終わった snapper の番号には info.xml だけが残る。
        # スナップショットとして数えると「その時点には無かった」という嘘の版が挟まる
        if name.isdigit() and has_info:
            continue

        # --- 汎用 (flat) レイアウト: ディレクトリそのものがスナップショットの内容
        taken_at = _timestamp_from_name(name) or _mtime_utc(entry_path)
        snapshots.append(Snapshot(
            id=name, root=entry_path, taken_at=taken_at,
            description='', layout='flat',
        ))
    return snapshots
