#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""過去の版の復元。

設計上の原則は 3 つある。

1. **既定では元のファイルを上書きしない。**
   復元先は ``notes.20260919T1901.md`` のような兄弟ファイルにする
   (KDE の dolphin-btrfs-snapshots と同じ流儀)。履歴ツールで最悪の事故は
   「戻したつもりが、まだ必要だった現在の内容を消していた」であり、
   それを既定動作から構造的に排除する。``in_place`` を明示した場合だけ上書きし、
   そのときも現在の内容を自動で退避する。

2. **コピーではなく reflink (``FICLONE`` ioctl) を第一手段にする。**
   同一 btrfs 内ならエクステントを共有するだけなので、ファイルサイズに関わらず
   一瞬で終わり、追加の容量も消費しない。別ファイルシステムを指定された場合などは
   通常のコピーに落とすが、**どちらで行ったかは必ず結果に残す**
   (容量が倍増したのかどうかは利用者にとって意味が違うため)。

3. **書き込みは一時ファイル + ``os.replace`` で原子的に行う。**
   上書き中に中断しても、中途半端な内容のファイルが残らないようにする。
"""

from __future__ import annotations

import datetime
import fcntl
import os
import shutil
import stat
from typing import NamedTuple, Optional

from .. import i18n

# FICLONE = _IOW(0x94, 9, int)。エクステントを共有する形でファイル全体を複製する。
# btrfs / XFS (reflink 有効時) などで使える。同一ファイルシステム内であることが条件。
FICLONE = 0x40049409

# 兄弟ファイル名に埋め込む日時の書式 (表示と同じくローカル時刻で埋める)
TIMESTAMP_FORMAT = '%Y%m%dT%H%M%S'

# 1 つのファイル名に使えるバイト数の上限 (Linux の NAME_MAX)
NAME_MAX = 255

# 上書き前の退避ファイルに付けるラベル
BACKUP_LABEL = 'before-restore'


class RestorePlan(NamedTuple):
    """実行前に確定させた復元の計画。

    実行と計画を分けているのは、``--dry-run`` と JSON 出力で
    「何が起きるのか」を副作用なしに提示できるようにするため。
    """

    source: str
    """復元元 (スナップショット内の実パス)"""

    destination: str
    """復元先の実パス"""

    in_place: bool
    """現在のファイルを上書きするか"""

    backup: Optional[str]
    """上書き前に現在の内容を退避する先。退避しない場合は None"""

    is_symlink: bool
    """復元元がシンボリックリンクそのものか"""

    size: Optional[int]
    """復元元のバイト数 (シンボリックリンクならリンク文字列長)"""

    overwrite: bool = True
    """復元先にある既存のファイルを置き換えてよいか。

    計画を立てた時点で復元先に何も無ければ False になる。実行までの間に別のものが
    現れていた場合、それは計画のときに誰も見ていない内容なので、消さずに断る。
    """


class RestoreResult(NamedTuple):
    """復元の実行結果。"""

    plan: RestorePlan
    """実行した計画"""

    method: str
    """実際の複製方法 (``reflink`` / ``copy`` / ``symlink`` / ``dry-run``)"""

    dry_run: bool
    """実際には何も書き込んでいないか"""


def _stamp(moment: Optional[datetime.datetime] = None) -> str:
    """日時を兄弟ファイル名用の文字列にする。

    UTC のまま埋めると利用者が自分のファイル名を読めないので、
    表示系と同じくローカル時刻に直してから整形する。
    """
    moment = moment or datetime.datetime.now(datetime.timezone.utc)
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.strftime(TIMESTAMP_FORMAT)


def _fit(root: str, tail: str) -> str:
    """``root + tail`` が名前の長さの上限に収まるよう、``root`` の末尾を削る。

    上限は **文字数ではなくバイト数** なので、日本語のファイル名は 80 文字ほどで届く。
    文字の途中では切らない。
    """
    # 連番 (-1, -2, ...) が付く余地も残しておく
    limit = NAME_MAX - len(os.fsencode(tail)) - 8
    while len(root) > 1 and len(os.fsencode(root)) > limit:
        root = root[:-1]
    return root


def sibling_path(path: str, moment: Optional[datetime.datetime] = None,
                 label: Optional[str] = None) -> str:
    """``path`` の隣に作る、衝突しないファイル名を返す。

    拡張子は末尾に残す (``notes.md`` → ``notes.20260919T1901.md``)。
    エディタやビューアが拡張子で種別を判断するため、
    末尾に日時を付けて ``notes.md.20260919T1901`` にすると開けなくなることがある。
    """
    directory, name = os.path.split(path)
    root, ext = os.path.splitext(name)
    parts = [label] if label else []
    parts.append(_stamp(moment))
    tail = '.' + '.'.join(parts)
    base = _fit(root, tail + ext) + tail

    candidate = os.path.join(directory, base + ext)
    counter = 1
    # 同じ秒に 2 回復元した場合などに備えて連番で回避する
    while os.path.lexists(candidate):
        candidate = os.path.join(directory, '{0}-{1}{2}'.format(base, counter, ext))
        counter += 1
    return candidate


def _temporary_path(destination: str) -> str:
    """``destination`` と同じディレクトリに作る一時ファイルのパス。

    ``os.replace`` で原子的に差し替えるには、同じファイルシステム上
    (= 同じディレクトリ) に置く必要がある。元の名前は含めない。含めると、
    長い名前のファイルだけ上限を超えて復元できなくなる。
    """
    directory = os.path.dirname(destination)
    counter = 0
    while True:
        suffix = '' if counter == 0 else '-{0}'.format(counter)
        candidate = os.path.join(
            directory, '.btrfs-timeline.{0}{1}.tmp'.format(os.getpid(), suffix))
        if not os.path.lexists(candidate):
            return candidate
        counter += 1


def _clone_contents(source: str, descriptor: int) -> str:
    """通常ファイルの内容を、開いてある空のファイルに複製し、使った方法を返す。

    まず ``FICLONE`` を試し、失敗した場合だけ通常のコピーに落とす。
    失敗の理由は様々 (別ファイルシステム=EXDEV、reflink 非対応=EOPNOTSUPP、
    カーネルが古い=EINVAL 等) だが、いずれも「コピーすれば達成できる」点では同じなので
    まとめて拾う。
    """
    with os.fdopen(descriptor, 'wb', closefd=False) as dst, open(source, 'rb') as src:
        try:
            fcntl.ioctl(dst.fileno(), FICLONE, src.fileno())
            return 'reflink'
        except OSError:
            # FICLONE が失敗した時点では何も書かれていないはずだが、
            # 中途半端な状態から書き足さないよう明示的に空に戻してからコピーする
            dst.seek(0)
            dst.truncate(0)
            shutil.copyfileobj(src, dst)
            return 'copy'


def _copy_metadata(source: str, descriptor: int) -> None:
    """パーミッションと mtime を、root なら所有者も、復元元から引き継ぐ。

    mtime を引き継ぐのは意図的である。復元後のライブファイルは
    「その版と同じ内容」なのだから、履歴上も同じ版として畳まれるのが正しい
    (この履歴ツールは mtime + size で版を判定している)。

    所有者を変えるには root が必要なので、非特権では引き継がない (復元した人の
    ものになる)。root のときに引き継がないと、``sudo`` で上書き復元した利用者の
    ファイルが root のものになり、本人が書き込めなくなる。

    所有者が変わるときは setuid / setgid を落とす (``cp -p`` と同じ)。残すと、
    利用者のプログラムが **復元した人の setuid** になってしまう。

    パスではなく、作ったときから開いているファイルに対して行う。復元先の
    ディレクトリは利用者のもので、root で動いている間に一時ファイルをリンクに
    すり替えられると、無関係なファイルの所有者やパーミッションを変えてしまう。
    """
    info = os.lstat(source)
    if os.geteuid() == 0:
        try:
            # setuid が落ちるので、chmod より先に行う
            os.chown(descriptor, info.st_uid, info.st_gid)
        except OSError:
            # コンテナの中や FAT など、変えられない場合は下で setuid を落とす
            pass
    made = os.stat(descriptor)
    mode = stat.S_IMODE(info.st_mode)
    if made.st_uid != info.st_uid:
        mode &= ~stat.S_ISUID
    if made.st_gid != info.st_gid:
        mode &= ~stat.S_ISGID
    os.chmod(descriptor, mode)
    # 秒の浮動小数点を経由すると、ナノ秒の桁が落ちて元の mtime と一致しなくなる
    os.utime(descriptor, ns=(info.st_atime_ns, info.st_mtime_ns))


def _sync_directory(path: str) -> None:
    """``path`` の中での作成と改名を、ディスクに書き込ませる。

    できなくても失敗にはしない。この時点でファイルは既に置き終わっており、
    ディレクトリの fsync を受け付けないファイルシステムもあるため。
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _require_regular(path: str) -> None:
    """通常のファイルでなければ断る。FIFO を開くと書き手を待って止まる。"""
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise OSError(i18n.translate('error.not-a-regular-file', path=path))


def _move_without_overwriting(temporary: str, destination: str) -> None:
    """``destination`` が空いているときだけ、``temporary`` をそこへ移す。

    ``os.replace`` は既存のファイルを黙って消す。ハードリンクの作成は、相手が
    存在すれば必ず失敗するので、確認と作成の間に割り込まれる隙が無い。
    """
    try:
        os.link(temporary, destination, follow_symlinks=False)
    except OSError:
        if os.path.lexists(destination):
            raise FileExistsError(i18n.translate('error.destination-exists', path=destination))
        # FAT などハードリンクを持たないファイルシステム。直前の確認で代える
        os.replace(temporary, destination)
        return
    os.unlink(temporary)


def clone_file(source: str, destination: str, overwrite: bool = True) -> str:
    """``source`` を ``destination`` に複製し、使った方法を返す。

    シンボリックリンクはリンクとして作り直す。**リンクを辿ってはいけない。**
    スナップショット内の絶対シンボリックリンクを辿ると、過去の版を復元したつもりで
    現在のファイルの内容を書き込むことになる。

    Raises:
        FileExistsError: ``overwrite`` が False で、``destination`` が既に在る。
        OSError: ``source`` が通常のファイルでもリンクでもない。
    """
    temporary = _temporary_path(destination)
    try:
        if os.path.islink(source):
            os.symlink(os.readlink(source), temporary)
            if os.geteuid() == 0:
                info = os.lstat(source)
                try:
                    os.lchown(temporary, info.st_uid, info.st_gid)
                except OSError:
                    pass
            method = 'symlink'
        else:
            _require_regular(source)
            # 最初は本人だけが読める形で作る。パーミッションを移すのはコピーの後なので、
            # 既定の 0644 で作ると、0600 のファイルがその間だけ他人から読めてしまう
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
            try:
                method = _clone_contents(source, descriptor)
                _copy_metadata(source, descriptor)
                # 置き換える前にディスクへ書き込ませる。空き不足や故障で書けない場合も、
                # 今あるファイルを失う前にここで分かる
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        if overwrite:
            os.replace(temporary, destination)
        else:
            _move_without_overwriting(temporary, destination)
    except BaseException:
        # 失敗時に一時ファイルを残さない (残ると次回の復元でゴミが見える)
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    # 上書きの前の退避は、ここまで終わってから次へ進む。そうしないと、直後に電源が
    # 落ちたとき、上書きだけが残って退避が無い状態になりうる
    _sync_directory(os.path.dirname(destination) or '.')
    return method


def plan_restore(target: str, source: str,
                 moment: Optional[datetime.datetime] = None,
                 in_place: bool = False,
                 destination: Optional[str] = None,
                 backup: bool = True,
                 overwrite: bool = False) -> RestorePlan:
    """復元の計画を組み立てる (副作用なし)。

    Args:
        target: 現在のファイルのパス。復元先の既定位置を決めるのに使う。
        source: 復元元 (スナップショット内のパス)。
        moment: 兄弟ファイル名に埋める日時。通常はその版が観測された日時。
        in_place: True なら ``target`` を上書きする。
        destination: 復元先を明示する場合に指定する。
        backup: ``in_place`` のとき、上書き前に現在の内容を退避するか。
        overwrite: ``destination`` を明示したうえで既存ファイルを上書きしてよいか。

    Raises:
        FileNotFoundError: 復元元が存在しない。
        IsADirectoryError: 復元元がディレクトリ (現時点では非対応)。
        FileExistsError: 明示した復元先が既に存在し、``overwrite`` が False。
        ValueError: 復元元と復元先が同じ。
    """
    if not os.path.lexists(source):
        raise FileNotFoundError(i18n.translate('error.source-missing', path=source))

    is_symlink = os.path.islink(source)
    if not is_symlink and os.path.isdir(source):
        raise IsADirectoryError(i18n.translate('error.source-is-directory', path=source))

    if not is_symlink:
        _require_regular(source)

    if destination is not None:
        destination = os.path.abspath(destination)
        if os.path.lexists(destination) and not overwrite:
            raise FileExistsError(i18n.translate('error.destination-exists', path=destination))
    elif in_place:
        destination = target
    else:
        destination = sibling_path(target, moment)

    if os.path.abspath(source) == destination:
        raise ValueError(i18n.translate('error.same-path', path=destination))

    parent = os.path.dirname(destination) or '.'
    if not os.path.isdir(parent):
        raise FileNotFoundError(
            i18n.translate('error.destination-directory-missing', path=parent))

    # 置き換えられるのもファイルだけ。先に断っておかないと、予行では成功と出て
    # 実行してから失敗する
    exists = os.path.lexists(destination)
    if exists and not os.path.islink(destination):
        _require_regular(destination)

    # 退避が要るのは「上書きする」かつ「上書きされる中身が実在する」ときだけ。
    # 退避先の日時は版の日時ではなく現在時刻にする (退避したのは今の内容なので)。
    backup_path = None
    if in_place and backup and exists:
        backup_path = sibling_path(destination, None, label=BACKUP_LABEL)

    size = None
    try:
        size = os.lstat(source).st_size
    except OSError:
        pass

    return RestorePlan(
        source=source, destination=destination, in_place=bool(in_place),
        backup=backup_path, is_symlink=is_symlink, size=size,
        overwrite=exists,
    )


def execute(plan: RestorePlan, dry_run: bool = False) -> RestoreResult:
    """計画を実行する。

    退避 → 復元の順で行う。逆にすると、退避に失敗したときには既に
    元の内容が失われている。
    """
    if dry_run:
        return RestoreResult(plan=plan, method='dry-run', dry_run=True)

    if plan.backup:
        clone_file(plan.destination, plan.backup, overwrite=False)

    method = clone_file(plan.source, plan.destination, overwrite=plan.overwrite)
    return RestoreResult(plan=plan, method=method, dry_run=False)
