#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ファイル履歴の組み立て。

指定されたパスについて、各スナップショット内の対応するファイルを調べ、
「いつからいつまで、その内容だったか」という **版 (version) の一覧** を作る。

重複排除が必須である理由: btrfs は CoW なので、変更していないファイルでも
スナップショットの数だけ同じ内容が並ぶ。実測では 35 個のスナップショットに対して
ユニークな版が 1 つ、というのが普通に起きる。素直に列挙すると UI が使い物にならない。
"""

from __future__ import annotations

import datetime
import os
from typing import NamedTuple, Optional

from .. import i18n
from . import mounts as mounts_module
from . import snapshots as snapshots_module


class Version(NamedTuple):
    """ある期間そのファイルが取っていた内容 (1 つの版)。"""

    path: Optional[str]
    """その版を読み出せる実パス。ライブ版なら元のパス。欠損 (未作成/削除後) なら None"""

    size: Optional[int]
    """バイト数。欠損なら None"""

    mtime: Optional[datetime.datetime]
    """ファイルの更新時刻 (UTC)。欠損なら None"""

    exists: bool
    """その時点でファイルが存在したか"""

    is_live: bool
    """現在のライブファイルか"""

    first_snapshot_id: Optional[str]
    """この版を最初に含むスナップショットの ID"""

    last_snapshot_id: Optional[str]
    """この版を最後に含むスナップショットの ID"""

    first_seen: Optional[datetime.datetime]
    """この版が最初に観測されたスナップショットの取得日時 (UTC)"""

    last_seen: Optional[datetime.datetime]
    """この版が最後に観測されたスナップショットの取得日時 (UTC)"""

    snapshot_count: int
    """この版を含むスナップショットの個数"""


class _Probe(NamedTuple):
    """1 つのスナップショット内での観測結果 (内部用)。"""

    snapshot: snapshots_module.Snapshot
    path: Optional[str]
    size: Optional[int]
    mtime: Optional[datetime.datetime]
    exists: bool


def _stat_utc(path: str):
    """``(size, mtime)`` を返す。読めなければ ``(None, None)``。

    時刻だけが表せない値のときは ``(size, None)``。**存在の判定には size を使う。**

    **必ず ``os.lstat`` を使うこと。** スナップショット内のシンボリックリンクが
    絶対パス (例: ``/home/akiva/x``) を指している場合、``os.stat`` はリンクを追って
    **ライブのファイル** を読んでしまう。その結果、過去のスナップショットの行に
    現在の内容が表示され、利用者は「この時点では既にこの内容だった」と誤読する。
    履歴ツールとしては最悪の部類の誤りなので、スナップショット境界を越えない
    ``os.lstat`` で統一する。
    """
    try:
        info = os.lstat(path)
    except OSError:
        return None, None
    return info.st_size, snapshots_module.utc_from_timestamp(info.st_mtime)


def _identity(probe: _Probe):
    """版の同一性を判定するためのキー。

    httm と同じく mtime + size を使う。内容のハッシュは取らない
    (スナップショット数 × ファイルサイズ分の読み込みが発生してしまうため)。
    """
    if not probe.exists:
        return None
    return (probe.size, probe.mtime)


def _inside(path: str, root: str) -> bool:
    """解決済みのパスどうしで、``path`` が ``root`` の内側かを判定する。"""
    return path == root or path.startswith(root.rstrip('/') + '/')


def locate(snapshot, relative: str, mount, root: Optional[str] = None,
           follow_last: bool = False) -> Optional[str]:
    """マウントからの相対パスに対応する、スナップショット内のパスを返す。

    今はディレクトリである場所が、過去には **シンボリックリンクだった** ことがある。
    そのまま連結すると OS がリンクを辿り、絶対リンクならライブのファイルを
    「過去の版」として読んでしまう。``--root`` の外を読む抜け道にもなる。
    途中のリンクがスナップショットの外 (``root`` があればそれに対応する範囲の外) に
    出る場合は、その時点にそのファイルは無かったものとして None を返す。

    Args:
        root: 閉じ込め先 (ライブ側のパス)。
        follow_last: 最後の要素もリンクとして解決して判定するか。
            ディレクトリとして開くときに使う。
    """
    if not relative:
        return snapshot.root
    candidate = os.path.join(snapshot.root, relative)
    base = os.path.realpath(snapshot.root)
    if follow_last:
        resolved = os.path.realpath(candidate)
    else:
        parent, name = os.path.split(candidate)
        resolved = os.path.join(os.path.realpath(parent), name)
    if not _inside(resolved, base):
        return None
    if root:
        live = os.path.normpath(
            os.path.join(mount.mount_point, os.path.relpath(resolved, base)))
        if not _inside(live, os.path.realpath(root)):
            return None
    return candidate


def probe_snapshots(target: str, snapshot_list=None, mount=None,
                    root: Optional[str] = None):
    """各スナップショット内での ``target`` の状態を、古い順に観測して返す。"""
    mount = mount or mounts_module.find_containing_mount(target)
    if mount is None:
        raise LookupError(i18n.translate('error.no-btrfs-mount', path=target))

    if snapshot_list is None:
        snapshot_list = snapshots_module.discover(mount)

    relative = mounts_module.relative_to_mount(target, mount)
    probes = []
    for snapshot in snapshot_list:
        candidate = locate(snapshot, relative, mount, root=root)
        size, mtime = _stat_utc(candidate) if candidate else (None, None)
        exists = size is not None
        probes.append(_Probe(
            snapshot=snapshot,
            path=candidate if exists else None,
            size=size, mtime=mtime, exists=exists,
        ))
    return probes


def list_versions(target: str, include_live: bool = True, snapshot_list=None, mount=None,
                  root: Optional[str] = None) -> list:
    """``target`` の版の一覧を、古い順に返す。

    連続する同一内容 (mtime + size が同じ) は 1 つの版に畳み、
    その版がいつからいつまで観測されたかを保持する。
    「存在しなかった期間」も 1 つの版 (``exists=False``) として残す。
    これが無いと、削除されて復活したファイルの履歴が繋がって見えてしまう。

    ``root`` は閉じ込め先。スナップショット内のリンクがそこから出る版は、
    存在しなかったものとして扱う (``locate`` を参照)。
    """
    probes = probe_snapshots(target, snapshot_list=snapshot_list, mount=mount, root=root)

    versions = []
    for probe in probes:
        key = _identity(probe)
        if versions and versions[-1][0] == key:
            # 直前と同じ内容なので、区間を伸ばすだけ
            versions[-1][1].append(probe)
            continue
        versions.append((key, [probe]))

    result = []
    for _key, group in versions:
        head = group[0]
        result.append(Version(
            path=head.path,
            size=head.size,
            mtime=head.mtime,
            exists=head.exists,
            is_live=False,
            first_snapshot_id=head.snapshot.id,
            last_snapshot_id=group[-1].snapshot.id,
            first_seen=head.snapshot.taken_at,
            last_seen=group[-1].snapshot.taken_at,
            snapshot_count=len(group),
        ))

    if include_live:
        # スナップショット側は realpath で解決した実体を辿っているので、
        # ライブ版も同じ実体を見なければ「最新版と現在」を比較できなくなる
        # (リンク自体を lstat すると、リンク先パスの文字列長がサイズとして出てしまう)
        resolved = os.path.realpath(target)
        size, mtime = _stat_utc(resolved)
        exists = size is not None
        # ライブ版が最新の版と同一内容でも、行としては必ず残す
        # (「今のファイルはこの版と同じ」と示せる方が UI として分かりやすい)
        result.append(Version(
            path=resolved if exists else None,
            size=size, mtime=mtime, exists=exists, is_live=True,
            first_snapshot_id=None, last_snapshot_id=None,
            first_seen=None, last_seen=None,
            snapshot_count=0,
        ))

    return result


def hint(target: str, versions) -> Optional[dict]:
    """スナップショットが 1 つも無かったときに、利用者への案内を返す。

    形は ``snapshots.hint`` を参照。1 つでも見つかっていれば None。
    """
    if any(not v.is_live for v in versions):
        return None
    mount = mounts_module.find_containing_mount(target)
    return snapshots_module.hint(mount) if mount is not None else None


def path_in_snapshot(snapshot, target: str, mount=None, root: Optional[str] = None,
                     follow_last: bool = False) -> str:
    """``target`` に対応する、スナップショット内のパスを返す。

    CLI と Web UI の両方が必要とするため、コアに置いてある。

    Raises:
        FileNotFoundError: 途中のリンクが外に出るため、その時点の内容と言えない。
    """
    mount = mount or mounts_module.find_containing_mount(target)
    if mount is None:
        raise LookupError(i18n.translate('error.no-btrfs-mount', path=target))
    relative = mounts_module.relative_to_mount(target, mount)
    located = locate(snapshot, relative, mount, root=root, follow_last=follow_last)
    if located is None:
        raise FileNotFoundError(i18n.translate(
            'error.not-in-snapshot', path=target, id=snapshot.id))
    return located


def select_version(versions, index: Optional[int] = None):
    """版の一覧から、復元元にできる版を 1 つ選ぶ。

    ``index`` は ``history`` が表示する 1 始まりの版番号。省略した場合は
    「存在する最新のスナップショット版」= 直前の内容を選ぶ。
    履歴を見ずに実行されても意図と一致する可能性が最も高い選択だからである。

    Returns:
        ``(版番号, Version)``

    Raises:
        LookupError: 選べない場合。メッセージは翻訳済みで、そのまま表示してよい。
    """
    numbered = list(enumerate(versions, start=1))

    if index is None:
        candidates = [(i, v) for i, v in numbered if not v.is_live and v.exists]
        if not candidates:
            raise LookupError(i18n.translate('error.not-in-snapshots'))
        return candidates[-1]

    selected = [(i, v) for i, v in numbered if i == index]
    if not selected:
        raise LookupError(i18n.translate('error.version-not-found', index=index))
    number, version = selected[0]
    if version.is_live:
        raise LookupError(i18n.translate('error.live-not-restorable'))
    if not version.exists:
        raise LookupError(i18n.translate('error.version-missing', index=number))
    return number, version
