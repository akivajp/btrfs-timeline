#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""コマンドラインインターフェース。

このモジュールは単なる「人間向けの入口」ではなく、
**フロントエンド間で共有される API 境界** として設計されている。

Cockpit モジュールにはサーバーサイドが存在せず、ブラウザ上の JavaScript から
``cockpit.spawn([...])`` でプロセスを起動することしかできない。
そのためコア機能を複数のフロントエンドで共有する唯一の形が
「``--json`` で機械可読な出力を返す CLI」になる。全サブコマンドが ``--json`` を持つのは
そのためであり、出力形式を変える際は Cockpit 側との互換性を意識すること。

人間向けのメッセージは全て ``i18n`` のカタログから引く。``--json`` の出力は
**言語によって変わらない** (キーも値も機械向けなので翻訳しない)。
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import re
import sys
import unicodedata
from typing import Any, Optional

from . import __version__, i18n
from .core import browse as browse_module
from .core import devices as devices_module
from .core import diff as diff_module
from .core import history as history_module
from .core import maintenance as maintenance_module
from .core import mounts as mounts_module
from .core import operations as operations_module
from .core import restore as restore_module
from .core import snapshots as snapshots_module

_ = i18n.translate

# Web UI の既定値。``web`` パッケージを import せずにヘルプへ出せるよう、ここに置く
# (bottle が入っていなくても ``--help`` は表示できなければならない)
DEFAULT_WEB_HOST = '127.0.0.1'
DEFAULT_WEB_PORT = 8088

# 履歴表の各列の幅 (端末上の表示桁数)。最後の STATE 列は行末なので幅を持たせない
HISTORY_COLUMNS = ((3, '>'), (20, '<'), (20, '<'), (10, '>'), (7, '>'))


def _display_width(text: str) -> int:
    """端末上で何桁を占めるかを返す。

    日本語などの全角文字は 1 文字で 2 桁を占めるため、``len()`` では桁揃えができない。
    ``'{0:<20}'`` のような書式指定も文字数で数えるので、翻訳した途端に表が崩れる。
    """
    return sum(2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1 for ch in text)


def _pad(text: str, width: int, align: str = '<') -> str:
    """表示桁数を基準に空白を詰める。"""
    padding = ' ' * max(0, width - _display_width(text))
    return padding + text if align == '>' else text + padding


def _row(values, columns=HISTORY_COLUMNS) -> str:
    """表の 1 行を組み立てる。最後の列は幅を指定しない (行末なので詰める必要が無い)。"""
    cells = [_pad(str(value), width, align) for value, (width, align) in zip(values, columns)]
    cells.extend(str(value) for value in values[len(columns):])
    return ' '.join(cells)


def _isoformat(value: Optional[datetime.datetime]) -> Optional[str]:
    """datetime を ISO 8601 文字列にする。None はそのまま None。"""
    return value.isoformat() if value is not None else None


def _human_size(size: Optional[int]) -> str:
    """バイト数を読みやすい単位に直す (1024 基準)。

    単位は翻訳しない。KiB / MiB は言語に依らず通用する表記であり、
    訳し分けると桁数の見積もりが狂うため。
    """
    if size is None:
        return '-'
    value = float(size)
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if value < 1024.0 or unit == 'TiB':
            return '{0:.0f} {1}'.format(value, unit) if unit == 'B' else '{0:.1f} {1}'.format(value, unit)
        value /= 1024.0
    return '{0:.1f} TiB'.format(value)


def _local(value: Optional[datetime.datetime]) -> str:
    """UTC の datetime をローカル時刻の文字列にする (表示用)。"""
    if value is None:
        return '-'
    return value.astimezone().strftime('%Y-%m-%d %H:%M:%S')


def _fail(key: str, **params) -> None:
    """エラーメッセージを標準エラー出力に書く。

    先に標準出力を掃き出すのは、リダイレクトされたときに順序が入れ替わるのを
    防ぐため。「何を実行しようとしたか」の後に理由が来ないと読めない。
    """
    sys.stdout.flush()
    print(_('error.prefix', message=_(key, **params)), file=sys.stderr)


def _print_hint(hint: Optional[dict]) -> None:
    """スナップショットが見つからない理由の案内があれば、標準エラー出力に書く。"""
    if hint:
        key, params = hint['key'], hint['params']
        sys.stdout.flush()
        print(_(key, **params), file=sys.stderr)


def version_to_dict(version: history_module.Version, index: int) -> dict:
    """``Version`` を JSON 化できる辞書にする。

    ``index`` は ``history`` が表示する版番号であり、``restore --index`` が
    受け取る値でもある。フロントエンドはこの番号をそのまま復元の指定に使える。

    この関数が公開されているのは、**JSON の形が CLI の公開契約だから**である。
    スタンドアロン Web UI も同じ形を返さなければ、Cockpit 版と UI コードを
    共有できなくなる。各フロントエンドで別々に組み立ててはいけない。
    """
    return {
        'index': index,
        'path': version.path,
        'size': version.size,
        'mtime': _isoformat(version.mtime),
        'exists': version.exists,
        'is_live': version.is_live,
        'first_snapshot_id': version.first_snapshot_id,
        'last_snapshot_id': version.last_snapshot_id,
        'first_seen': _isoformat(version.first_seen),
        'last_seen': _isoformat(version.last_seen),
        'snapshot_count': version.snapshot_count,
    }


def snapshot_to_dict(snapshot: snapshots_module.Snapshot) -> dict:
    """``Snapshot`` を JSON 化できる辞書にする (CLI の公開契約)。"""
    return {
        'id': snapshot.id, 'root': snapshot.root,
        'taken_at': _isoformat(snapshot.taken_at),
        'description': snapshot.description, 'layout': snapshot.layout,
    }


def entry_to_dict(entry: browse_module.Entry) -> dict:
    """``Entry`` を JSON 化できる辞書にする (CLI の公開契約)。"""
    return {
        'name': entry.name, 'path': entry.path,
        'is_directory': entry.is_directory, 'is_symlink': entry.is_symlink,
        'size': entry.size, 'mtime': _isoformat(entry.mtime),
        'exists_now': entry.exists_now,
    }


def config_payload(language: Optional[str] = None, read_only: bool = False,
                   root: Optional[str] = None,
                   start_path: Optional[str] = None) -> dict:
    """画面が起動時に必要とするものを 1 つにまとめて返す。

    スタンドアロン Web UI は ``/api/config`` として、Cockpit モジュールは
    ``btrfs-timeline config --json`` として、これと同じものを受け取る。
    **組み立てを 1 箇所にしておかないと、フロントエンドごとに少しずつ違うものを
    渡すことになる。** 翻訳カタログを含めているのは、ブラウザ側も CLI と同じ訳文を
    引くためで、カタログを JSON にした理由そのものでもある。
    """
    selected = i18n.detect_language(language)
    catalog = dict(i18n.load_catalog(i18n.FALLBACK_LANGUAGE))
    catalog.update(i18n.load_catalog(selected))
    return {
        'version': __version__,
        'language': selected,
        'languages': [{'code': code, 'name': name}
                      for code, name in sorted(i18n.language_names().items())],
        'catalog': catalog,
        'read_only': read_only,
        'root': root,
        'start_path': start_path or root or os.path.expanduser('~'),
    }


def _emit_json(payload: Any) -> None:
    """JSON を標準出力に書き出す (機械可読出力の唯一の経路)。"""
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    # UTF-8 でないファイル名は、Python の中では単独のサロゲートになっている。
    # そのままでは UTF-8 で書き出せないので、JSON の \\udcXX 表記にする
    # (1 つあるだけで、そのディレクトリの一覧全体が例外で落ちていた)
    text = re.sub('[\ud800-\udfff]', lambda m: '\\u{0:04x}'.format(ord(m.group())), text)
    sys.stdout.write(text + '\n')


def cmd_history(args: argparse.Namespace) -> int:
    """指定パスの版の一覧を表示する。"""
    target = os.path.abspath(args.path)
    try:
        versions = history_module.list_versions(target, include_live=not args.no_live)
    except LookupError:
        _fail('error.no-btrfs-mount', path=target)
        return 1
    except OSError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    hint = history_module.hint(target, versions)
    # 版番号は **絞り込みの前に** 振る。--omit-missing の有無で番号が動くと、
    # 表示された番号を restore --index に渡したときに別の版を指してしまう。
    numbered = list(enumerate(versions, start=1))
    if args.omit_missing:
        numbered = [(i, v) for i, v in numbered if v.exists]

    if args.json:
        _emit_json({
            'target': target,
            'versions': [version_to_dict(v, i) for i, v in numbered],
            'hint': hint,
        })
        return 0

    if not numbered:
        print(_('history.empty', path=target))
        _print_hint(hint)
        return 0

    print(target)
    print(_row([
        _('history.column.index'), _('history.column.first-seen'),
        _('history.column.last-seen'), _('history.column.size'),
        _('history.column.snapshots'), _('history.column.state'),
    ]))
    for index, version in numbered:
        if version.is_live:
            state = _('history.state.live' if version.exists else 'history.state.live-missing')
            first = last = '-'
        else:
            state = _('history.state.ok' if version.exists else 'history.state.missing')
            first = _local(version.first_seen)
            last = _local(version.last_seen)
        print(_row([
            index, first, last, _human_size(version.size),
            version.snapshot_count or '-', state,
        ]))
    _print_hint(hint)
    return 0


def _resolve_restore_source(target, args, mount, snapshot_list):
    """復元元のパスと、その版の日時・表示用ラベルを決める。

    選択そのものはコア (``history.select_version`` 等) が行う。Web UI も同じ選択を
    するため、ロジックをここに置くと二重管理になる。この関数の仕事は
    「argparse の引数を解釈し、表示用のラベルを付ける」ことだけ。

    Returns:
        ``(source, moment, label, index)``。決められない場合は
        ``(None, None, 翻訳済みの理由, None)``。``index`` は版番号
        (``--snapshot`` で指定された場合は None)。
    """
    if args.snapshot:
        snapshot = next((s for s in snapshot_list if s.id == args.snapshot), None)
        if snapshot is None:
            return None, None, _('error.snapshot-not-found', id=args.snapshot), None
        try:
            source = history_module.path_in_snapshot(snapshot, target, mount=mount)
        except FileNotFoundError as error:
            return None, None, str(error), None
        return source, snapshot.taken_at, _(
            'restore.label.snapshot', id=snapshot.id,
            moment=_local(snapshot.taken_at)), None

    versions = history_module.list_versions(target, snapshot_list=snapshot_list, mount=mount)
    try:
        index, version = history_module.select_version(versions, args.index)
    except LookupError as error:
        return None, None, str(error), None

    return version.path, version.first_seen, _(
        'restore.label.version', index=index,
        moment=_local(version.first_seen)), index


def cmd_restore(args: argparse.Namespace) -> int:
    """過去の版を復元する。既定では元のファイルを上書きしない。"""
    if args.no_backup and not args.force:
        _fail('error.no-backup-requires-force')
        return 2

    target = os.path.realpath(os.path.abspath(args.path))
    mount = mounts_module.find_containing_mount(target)
    if mount is None:
        _fail('error.no-btrfs-mount', path=target)
        return 1
    try:
        snapshot_list = snapshots_module.discover(mount)
    except OSError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    source, moment, label, index = _resolve_restore_source(
        target, args, mount, snapshot_list)
    if source is None:
        # label には翻訳済みの理由が入っている
        print(_('error.prefix', message=label), file=sys.stderr)
        if not snapshot_list:
            _print_hint(snapshots_module.hint(mount))
        return 1
    if args.expect_source and os.path.abspath(args.expect_source) != source:
        # 版番号は古い順の連番なので、確認してから今までの間にスナップショットが
        # 1 つ消えるだけでずれる。見ていた版と違うものは書かない
        _fail('error.source-changed', expected=args.expect_source, found=source)
        return 1

    try:
        plan = restore_module.plan_restore(
            target, source, moment=moment,
            in_place=args.in_place, destination=args.destination,
            backup=not args.no_backup, overwrite=args.force,
        )
        result = restore_module.execute(plan, dry_run=args.dry_run)
    except (OSError, ValueError) as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    if args.json:
        _emit_json({
            'target': target,
            'index': index,
            'source': plan.source,
            'destination': plan.destination,
            'in_place': plan.in_place,
            'backup': plan.backup,
            'is_symlink': plan.is_symlink,
            'size': plan.size,
            'method': result.method,
            'dry_run': result.dry_run,
        })
        return 0

    prefix = _('restore.dry-run-prefix') if args.dry_run else ''
    print(_('restore.source', prefix=prefix, path=plan.source))
    print(_('restore.selected', label=label))
    print(_('restore.destination', path=plan.destination))
    print(_('restore.backup', path=plan.backup or _('restore.backup.none')))
    print(_('restore.method', method=result.method))
    return 0


def cmd_snapshots(args: argparse.Namespace) -> int:
    """指定パスを含むマウントのスナップショット一覧を表示する。"""
    target = os.path.abspath(args.path)
    mount = mounts_module.find_containing_mount(target)
    if mount is None:
        _fail('error.no-btrfs-mount', path=target)
        return 1
    try:
        found = snapshots_module.discover(mount)
    except OSError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    hint = None if found else snapshots_module.hint(mount)
    if args.json:
        _emit_json({
            'mount_point': mount.mount_point,
            'subvol': mount.subvol,
            'snapshots': [snapshot_to_dict(s) for s in found],
            'hint': hint,
        })
        return 0

    print(_('snapshots.mount', mount=mount.mount_point, subvol=mount.subvol))
    print(_('snapshots.count', count=len(found)))
    for snapshot in found:
        print('  ' + _row(
            [snapshot.id, _local(snapshot.taken_at), snapshot.layout, snapshot.description],
            columns=((10, '<'), (20, '<'), (10, '<')),
        ))
    _print_hint(hint)
    return 0


def cmd_browse(args: argparse.Namespace) -> int:
    """ディレクトリの内容を表示する。

    Web UI がパスを辿るために使う API を、CLI からも同じ形で叩けるようにしてある
    (Cockpit 版はサーバーを持てないので、この ``--json`` 出力が唯一の経路になる)。
    """
    target = os.path.abspath(args.path)
    snapshot = None
    try:
        if args.snapshot:
            mount = mounts_module.find_containing_mount(target)
            if mount is None:
                print(_('error.prefix', message=_('error.no-btrfs-mount', path=target)),
                      file=sys.stderr)
                return 1
            snapshot = next((s for s in snapshots_module.discover(mount)
                             if s.id == args.snapshot), None)
            if snapshot is None:
                print(_('error.prefix',
                        message=_('error.snapshot-not-found', id=args.snapshot)),
                      file=sys.stderr)
                return 1
            entries = browse_module.list_directory_at(
                target, snapshot, mount=mount, show_hidden=not args.no_hidden)
        else:
            entries = browse_module.list_directory(target, show_hidden=not args.no_hidden)
    except OSError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    if args.json:
        _emit_json({
            'path': target,
            'parents': browse_module.parents(target),
            'entries': [entry_to_dict(e) for e in entries],
            'snapshot': snapshot_to_dict(snapshot) if snapshot else None,
        })
        return 0

    for entry in entries:
        name = entry.name + ('/' if entry.is_directory else '')
        # 現在は存在しない項目には印を付ける。過去の時点を見る意味の大半がここにある
        if not entry.exists_now:
            name += '  ' + _('browse.deleted')
        print(_row([_human_size(None if entry.is_directory else entry.size),
                    _local(entry.mtime), name],
                   columns=((10, '>'), (20, '<'))))
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    """2 つの版の差分を表示する。既定では「選んだ版 → 現在」。"""
    target = os.path.abspath(args.path)
    try:
        versions = history_module.list_versions(target)
    except LookupError:
        _fail('error.no-btrfs-mount', path=target)
        return 1
    except OSError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    numbered = list(enumerate(versions, start=1))

    def pick(index, default_live):
        """版番号から版を選ぶ。差分では live 版も比較相手にできる。"""
        if index is None:
            if default_live:
                live = [(i, v) for i, v in numbered if v.is_live]
                if live:
                    return live[-1]
            return history_module.select_version(versions, None)
        selected = [(i, v) for i, v in numbered if i == index]
        if not selected:
            raise LookupError(_('error.version-not-found', index=index))
        return selected[0]

    try:
        before_index, before = pick(args.from_index, False)
        after_index, after = pick(args.to_index, True)
    except LookupError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    try:
        result = diff_module.unified(
            before.path, after.path,
            before_label='#{0}'.format(before_index),
            after_label='#{0}'.format(after_index))
    except OSError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    if args.json:
        _emit_json({
            'path': target, 'from': before_index, 'to': after_index,
            'text': result.text, 'identical': result.identical,
            'binary': result.binary, 'truncated': result.truncated,
        })
        return 0

    if result.binary:
        print(_('diff.binary'))
        return 0
    if result.identical:
        print(_('diff.identical', before=before_index, after=after_index))
        return 0
    sys.stdout.write(result.text)
    if result.truncated:
        print(_('diff.truncated'))
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    """画面が起動時に必要とする設定を返す。

    Cockpit モジュールにはサーバーが無く、``/api/config`` を叩けない。
    そちらはこのサブコマンドを ``cockpit.spawn`` で呼ぶ。
    """
    payload = config_payload(args.lang)
    if args.json:
        _emit_json(payload)
        return 0
    print(_('config.language', language=payload['language']))
    for entry in payload['languages']:
        print('  {0:<8} {1}'.format(entry['code'], entry['name']))
    return 0


def cmd_preview(args: argparse.Namespace) -> int:
    """ある版の中身を表示する。

    「どの版に戻すか」は中身を見ないと決められないので、復元と対になる操作である。
    既定では標準出力にそのまま書くので、``btrfs-timeline preview notes.md > old.md``
    のようにも使える。
    """
    target = os.path.abspath(args.path)
    try:
        versions = history_module.list_versions(target)
        index, version = history_module.select_version(versions, args.index)
    except (LookupError, OSError) as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    try:
        chunk, _truncated = diff_module.read_bytes(version.path, args.limit)
        content = diff_module.read_text(version.path, args.limit)
    except OSError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    if args.json:
        _emit_json({
            'path': version.path, 'index': index, 'size': version.size,
            'binary': content.binary, 'truncated': content.truncated,
            'text': content.text,
        })
        return 0

    if content.binary and sys.stdout.isatty():
        print(_('preview.binary'), file=sys.stderr)
        return 1
    # リダイレクトでファイルに落とせるよう、元のバイト列のまま書く。文字列を経由すると
    # UTF-8 でないファイルが置換文字だらけになり、気付かないまま壊れたものが残る
    sys.stdout.flush()
    sys.stdout.buffer.write(chunk)
    sys.stdout.buffer.flush()
    if content.truncated:
        print(_('preview.truncated'), file=sys.stderr)
    return 0


def _operation_label(operation: Optional[str]) -> str:
    """実行中の操作の表示。カーネルは、何も動いていないときに ``none`` を返す。"""
    if operation == 'none':
        return _('devices.operation.none')
    return operation or '-'


def _risk_label(risk: str) -> str:
    """危険度の表示名。

    キーを文字列の連結で作らないのは、カタログに載っているかを機械的に
    検査できるようにするため (連結すると検査をすり抜ける)。
    """
    return _({
        operations_module.SAFE: 'risk.safe',
        operations_module.CAUTION: 'risk.caution',
        operations_module.DANGEROUS: 'risk.dangerous',
    }.get(risk, 'risk.safe'))


def _prepare(operation, use_sudo: bool):
    """実行前に、権限の都合で形を整える。

    root が要るのに root でない場合、**黙って sudo を付けたりはしない**。
    何が必要かを伝えて止まり、``--sudo`` を明示されたときだけ付ける。
    """
    if operation.needs_root and os.geteuid() != 0:
        if not use_sudo:
            return None
        return operation.with_sudo()
    return operation


def _confirm_token(operation, provided) -> bool:
    """危険な操作の合言葉を確かめる。

    **「はい」では通さない。** 打ち間違いで別のデバイスを指したまま進むのを
    防ぎたいので、失われる側の名前そのものを入力させる。
    """
    expected = operation.confirm_token
    if provided is not None:
        if provided == expected:
            return True
        _fail('error.token-mismatch')
        return False
    if not sys.stdin.isatty():
        _fail('error.needs-confirm', token=expected)
        return False
    try:
        answer = input(_('operation.confirm-token-prompt', token=expected))
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if answer.strip() == expected:
        return True
    _fail('error.token-mismatch')
    return False


def _confirm(operation, assume_yes: bool) -> bool:
    """実行してよいかを確かめる。

    **何を実行するのかを必ず先に見せる。** 安全な操作は尋ねないが、
    それ以外は尋ねる。端末でない (スクリプトから呼ばれた) 場合は、
    黙って進めずに断る — 確認を求められない場所で確認を省いてはいけない。
    """
    print(_('operation.about-to-run', command=operation.display()))
    print(_('operation.risk-line', risk=_risk_label(operation.risk),
            summary=operation.summary()))
    if operation.risk == operations_module.SAFE:
        return True
    if operation.confirm_token is not None:
        # 危険な操作。--yes では通さない (_execute が合言葉を確かめる)
        return True
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        _fail('error.needs-yes')
        return False
    try:
        answer = input(_('operation.confirm-prompt'))
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer.strip().lower() in ('y', 'yes')


def _execute(operation, args) -> int:
    """確認を取ってから実行し、終了コードを返す。

    ``--json`` では標準出力に JSON だけを書く。実行前の表示と確認は省かず、
    標準エラー出力に回す。
    """
    if args.json:
        with contextlib.redirect_stdout(sys.stderr):
            result, code = _run_confirmed(operation, args)
        if result is not None:
            payload = {'command': result.operation.to_dict(), 'ok': result.ok,
                       'raw': result.stdout}
            if not result.ok:
                payload['error'] = result.stderr.strip()
            _emit_json(payload)
        return code

    result, code = _run_confirmed(operation, args)
    if result is None:
        return code
    if result.stdout.strip():
        print(result.stdout.rstrip())
    if not result.ok:
        print(result.stderr.rstrip(), file=sys.stderr)
    return code


def _run_confirmed(operation, args):
    """確認を取り、実行する。

    Returns:
        ``(実行結果, 終了コード)``。実行しなかった場合、実行結果は None。
        理由はその場で表示してある。
    """
    prepared = _prepare(operation, getattr(args, 'sudo', False))
    if prepared is None:
        _fail('error.needs-root', command=operation.with_sudo().display())
        return None, 1
    if not _confirm(prepared, getattr(args, 'yes', False)):
        print(_('operation.cancelled'))
        return None, 1

    confirmation = None
    if prepared.confirm_token is not None:
        if not _confirm_token(prepared, getattr(args, 'confirm', None)):
            print(_('operation.cancelled'))
            return None, 1
        confirmation = prepared.confirm_token

    try:
        result = operations_module.run(prepared, confirmation=confirmation)
    except OSError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return None, 1
    return result, 0 if result.ok else 1


def _read_status(operation, args, parse, to_dict) -> int:
    """状態を読むだけの操作。確認は要らないが、コマンドは示す。"""
    prepared = _prepare(operation, getattr(args, 'sudo', False))
    if prepared is None:
        _fail('error.needs-root', command=operation.with_sudo().display())
        return 1
    try:
        result = operations_module.run(prepared)
    except OSError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1

    status = parse(result.stdout)
    if args.json:
        payload = to_dict(status)
        payload['command'] = prepared.to_dict()
        payload['ok'] = result.ok
        if not result.ok:
            payload['error'] = result.stderr.strip()
        _emit_json(payload)
        return 0 if result.ok else 1

    print(_('operation.ran', command=prepared.display(),
            risk=_risk_label(prepared.risk)))
    if not result.ok:
        print(result.stderr.rstrip(), file=sys.stderr)
        # 読むだけの操作でも権限で弾かれることがある (scrub の記録ファイルは
        # root 専用で作られる)。前もって断るより、駄目だったときに道を示す
        if os.geteuid() != 0 and not prepared.argv[0] == 'sudo':
            _fail('error.try-with-sudo', command=prepared.with_sudo().display())
        return 1
    print(status.raw.rstrip())
    return 0


def scrub_to_dict(status) -> dict:
    return {
        'state': status.state, 'running': status.running,
        'total_bytes': status.total_bytes, 'scrubbed_bytes': status.scrubbed_bytes,
        'percent': status.percent, 'duration': status.duration,
        'time_left': status.time_left, 'eta': status.eta,
        'error_summary': status.error_summary, 'has_errors': status.has_errors,
        'counters': status.counters, 'raw': status.raw,
    }


def _balance_to_dict(status) -> dict:
    return {
        'state': status.state, 'running': status.running,
        'balanced': status.balanced, 'total': status.total,
        'considered': status.considered, 'percent_left': status.percent_left,
        'raw': status.raw,
    }


def cmd_scrub(args: argparse.Namespace) -> int:
    """scrub を開始・停止・再開する、あるいは状態を見る。"""
    path = os.path.abspath(args.path)
    if args.action == 'status':
        return _read_status(maintenance_module.scrub_status_operation(path), args,
                            maintenance_module.parse_scrub_status, scrub_to_dict)

    builder = {
        'start': lambda: maintenance_module.scrub_start_operation(
            path, readonly=args.readonly),
        'cancel': lambda: maintenance_module.scrub_cancel_operation(path),
        'resume': lambda: maintenance_module.scrub_resume_operation(path),
    }[args.action]
    return _execute(builder(), args)


def cmd_balance(args: argparse.Namespace) -> int:
    """balance を開始・停止・再開する、あるいは状態を見る。"""
    path = os.path.abspath(args.path)
    if args.action == 'status':
        return _read_status(maintenance_module.balance_status_operation(path), args,
                            maintenance_module.parse_balance_status, _balance_to_dict)

    builder = {
        'start': lambda: maintenance_module.balance_start_operation(
            path, usage=args.usage),
        'cancel': lambda: maintenance_module.balance_cancel_operation(path),
        'pause': lambda: maintenance_module.balance_pause_operation(path),
        'resume': lambda: maintenance_module.balance_resume_operation(path),
    }[args.action]
    return _execute(builder(), args)


def _device_to_dict(device, usage=None) -> dict:
    """``Device`` を JSON 化できる辞書にする (CLI の公開契約)。

    ``usage`` は ``btrfs device usage`` から得た内訳。root が無ければ取れないので、
    **無い場合は None のまま**にする。空の辞書と「取れなかった」を混同しない。
    """
    return {
        'devid': device.devid, 'name': device.name, 'path': device.path,
        'size': device.size, 'missing': device.missing,
        'writeable': device.writeable, 'replace_target': device.replace_target,
        'errors': device.errors, 'has_errors': device.has_errors,
        'model': device.model,
        'temperature': device.temperature,
        'temperature_critical': device.temperature_critical,
        # 閾値はデバイス自身の申告で判断する。こちらで何度から危ないかを
        # 決めてしまうと、外れたときに警告そのものが信用されなくなる
        'usage': usage,
        'too_hot': (device.temperature is not None
                    and device.temperature_critical is not None
                    and device.temperature >= device.temperature_critical),
    }


def filesystem_to_dict(filesystem, usage=None) -> dict:
    """``Filesystem`` を JSON 化できる辞書にする (CLI の公開契約)。

    ``command`` には **実際に実行したコマンド** とその危険度が入る。
    裏で何が動いたのかを画面が隠さずに済むようにするためで、
    ここから先の「変更を伴う操作」でも同じ形を使う。
    """
    return {
        'uuid': filesystem.uuid,
        'label': filesystem.label,
        'mount_points': list(filesystem.mount_points),
        'mounts': [{'path': m.mount_point, 'subvol': m.subvol,
                    'device': m.device} for m in filesystem.mounts],
        'degraded': filesystem.degraded,
        'exclusive_operation': filesystem.exclusive_operation,
        'command': (filesystem.stats_command.to_dict()
                    if filesystem.stats_command else None),
        'devices': [_device_to_dict(d, (usage or {}).get(d.path))
                    for d in filesystem.devices],
        'allocations': [{
            'kind': a.kind, 'profile': a.profile,
            'total_bytes': a.total_bytes, 'used_bytes': a.used_bytes,
        } for a in filesystem.allocations],
    }


def cmd_devices(args: argparse.Namespace) -> int:
    """ファイルシステムとデバイスの状態を表示する。

    ``btrfs filesystem show`` は使わない (root を要求するため)。sysfs と
    ``btrfs device stats`` だけで、非特権のまま同じことを見る。
    """
    found = devices_module.discover()

    # デバイスごとの内訳は別のコマンドから来る。root が無いと割り当ての行が
    # 落ちるが、**取れなかったことを 0 と偽らずに** 空のまま返す
    usage = {}
    usage_command = None
    usage_commands = {}
    if getattr(args, 'usage', False):
        for filesystem in found:
            for mount in filesystem.mount_points[:1]:
                breakdown, usage_command = devices_module.usage_by_device(
                    mount, use_sudo=getattr(args, 'sudo', False))
                usage.update(breakdown)
                usage_commands[filesystem.uuid] = usage_command

    if args.json:
        payload = {'filesystems': [filesystem_to_dict(f, usage) for f in found]}
        if usage_command is not None:
            payload['usage_command'] = usage_command.to_dict()
        _emit_json(payload)
        return 0

    if not found:
        print(_('devices.empty'))
        return 0

    for filesystem in found:
        title = filesystem.label or filesystem.uuid
        print(title)
        for mount in filesystem.mounts:
            print(_('devices.mount-line', path=mount.mount_point,
                    subvol=mount.subvol or '-'))
        print(_('devices.state',
                state=_('devices.state.degraded' if filesystem.degraded
                        else 'devices.state.ok'),
                operation=_operation_label(filesystem.exclusive_operation)))
        if filesystem.stats_command:
            # 裏で動いたコマンドは隠さない
            print(_('devices.command-run',
                    command=filesystem.stats_command.display(),
                    risk=_risk_label(filesystem.stats_command.risk)))
        print()
        print(_row([_('devices.column.devid'), _('devices.column.device'),
                    _('devices.column.model'), _('devices.column.size'),
                    _('devices.column.temperature'), _('devices.column.state'),
                    _('devices.column.errors')],
                   columns=((5, '>'), (16, '<'), (24, '<'), (10, '>'),
                            (7, '>'), (10, '<'))))
        for device in filesystem.devices:
            if device.missing:
                state = _('devices.device.missing')
            elif not device.writeable:
                state = _('devices.device.readonly')
            elif device.replace_target:
                state = _('devices.device.replacing')
            else:
                state = _('devices.device.ok')
            errors = ' '.join(
                '{0}={1}'.format(name, value)
                for name, value in device.errors.items() if value) or '-'
            temperature = ('-' if device.temperature is None
                           else '{0:.0f}C'.format(device.temperature))
            print(_row([device.devid, device.path or '-',
                        (device.model or '-').strip(), _human_size(device.size),
                        temperature, state, errors],
                       columns=((5, '>'), (16, '<'), (24, '<'), (10, '>'),
                                (7, '>'), (10, '<'))))
        print()
        print('  ' + _row([_('devices.column.allocation'), _('devices.column.profile'),
                           _('devices.column.total'), _('devices.column.used')],
                          columns=((10, '<'), (12, '<'), (12, '>'))))
        for allocation in filesystem.allocations:
            print('  ' + _row([allocation.kind, allocation.profile or '-',
                               _human_size(allocation.total_bytes),
                               _human_size(allocation.used_bytes)],
                              columns=((10, '<'), (12, '<'), (12, '>'))))
        print()
        if getattr(args, 'usage', False):
            _print_device_usage(filesystem, usage, usage_commands.get(filesystem.uuid))
    return 0


def _print_device_usage(filesystem, usage: dict, command) -> None:
    """どの割り当てがどのデバイスにどれだけあるかを表示する (``devices --usage``)。

    root が無いと btrfs は内訳を出さない。何も無いように見せず、読めなかったことと、
    読むためのコマンドを示す。
    """
    rows = []
    for device in filesystem.devices:
        found = usage.get(device.path) or {}
        # 内訳が読めなかったデバイスは、未割り当ての量も N/A になっている
        for name, size in (found.get('allocations') or {}).items():
            rows.append((device.path, name, size))
        if found.get('unallocated') is not None:
            rows.append((device.path, _('web.column.unallocated'),
                         found['unallocated']))
    if command is not None:
        # 裏で動いたコマンドは隠さない
        print(_('devices.command-run', command=command.display(),
                risk=_risk_label(command.risk)))
    if not rows:
        print(_('devices.usage.unavailable'))
        if command is not None and command.argv[0] != 'sudo':
            print('  ' + _('error.try-with-sudo',
                           command=command.with_sudo().display()))
        print()
        return
    print('  ' + _row([_('devices.column.device'), _('devices.column.allocation'),
                       _('devices.column.total')],
                      columns=((16, '<'), (20, '<'), (12, '>'))))
    for path, name, size in rows:
        print('  ' + _row([path, name, _human_size(size)],
                          columns=((16, '<'), (20, '<'), (12, '>'))))
    print()


def cmd_device(args: argparse.Namespace) -> int:
    """デバイスを追加・取り外し・置換する。

    ロードマップで唯一「失敗するとプールごと失う」段であり、確認も一段強い。
    """
    path = os.path.abspath(args.path)

    if args.action == 'replace-status':
        operation = devices_module.replace_status_operation(path)
        return _read_status(operation, args, lambda text: _RawStatus(text),
                            lambda status: {'raw': status.raw})
    if args.action == 'replace-cancel':
        return _execute(devices_module.replace_cancel_operation(path), args)
    if not args.device:
        _fail('error.device-required')
        return 2
    if args.action == 'add':
        return _execute(
            devices_module.add_operation(args.device, path, force=args.force), args)
    if args.action == 'remove':
        return _execute(devices_module.remove_operation(args.device, path), args)

    # replace
    if not args.target:
        _fail('error.replace-needs-target')
        return 2
    return _execute(
        devices_module.replace_operation(args.device, args.target, path,
                                         force=args.force), args)


class _RawStatus:
    """解釈せずに、そのまま見せるだけの出力。

    ``btrfs replace status`` は短い進捗表示で、形も変わりうる。中途半端に
    解釈するより原文を見せるほうが確実で、利用者も自分で確かめられる。
    """

    def __init__(self, text):
        self.raw = text or ''


def cmd_cockpit(args: argparse.Namespace) -> int:
    """Cockpit モジュールを設置する / 取り除く。

    pip で入れると画面のファイルは site-packages の中にあり、Cockpit からは見えない。
    その橋渡しだけを行う。
    """
    from .cockpit import install, is_ours, target_directory, uninstall

    directory = target_directory(args.system)

    if args.action == 'path':
        print(directory)
        return 0

    if args.action == 'uninstall':
        try:
            removed = uninstall(args.system)
        except OSError as error:
            print(_('error.prefix', message=error), file=sys.stderr)
            return 1
        if removed is None:
            print(_('cockpit.not-installed', path=directory))
            return 0
        print(_('cockpit.uninstalled', path=removed))
        return 0

    try:
        installed = install(args.system)
    except OSError as error:
        print(_('error.prefix', message=error), file=sys.stderr)
        return 1
    print(_('cockpit.installed', path=installed))
    print(_('cockpit.next-step'))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    """スタンドアロンの Web UI を起動する。

    ``web`` パッケージはここで初めて import する。bottle は任意の依存なので、
    ``serve`` を使わない限り必要にならないようにしてある。
    """
    from .web import server as server_module

    return server_module.serve(
        host=args.host, port=args.port, root=args.root,
        read_only=args.read_only, auth=args.auth or os.environ.get('BTRFS_TIMELINE_AUTH'),
        allow_no_auth=args.allow_no_auth, debug=args.debug,
        allowed_hosts=args.allowed_host, trust_tailscale=args.trust_tailscale,
    )


def cmd_mounts(args: argparse.Namespace) -> int:
    """btrfs のマウント一覧を表示する。"""
    found = mounts_module.btrfs_mounts()
    if args.json:
        _emit_json({'mounts': [m._asdict() for m in found]})
        return 0
    for mount in found:
        print(_row([mount.mount_point, mount.subvol or '-', mount.device],
                   columns=((30, '<'), (20, '<'))))
    return 0


def _add_operation_options(parser: argparse.ArgumentParser) -> None:
    """状態を変える操作に共通の option。"""
    parser.add_argument('--yes', '-y', action='store_true', help=_('cli.option.yes'))
    parser.add_argument('--sudo', action='store_true', help=_('cli.option.sudo'))
    parser.add_argument('--json', action='store_true', help=_('cli.option.json'))
    _add_language_option(parser)


def _add_language_option(parser: argparse.ArgumentParser) -> None:
    """``--lang`` を追加する。

    サブコマンドにも同じ option を持たせているのは、``restore ... --lang ja`` と
    後ろに書けるようにするため。グローバル option だけにすると
    サブコマンド名より前に置かねばならず、実際には間違えやすい。
    実際の言語決定は ``preselect_language`` が argv 全体を見て行うので、
    ここで受け取った値は使わない (``choices`` による妥当性検査のためだけにある)。
    """
    parser.add_argument('--lang', metavar='CODE', choices=i18n.available_languages(),
                        help=_('cli.option.lang'))


def build_parser() -> argparse.ArgumentParser:
    """引数パーサを構築する。

    ヘルプ文もカタログから引くため、この関数を呼ぶ時点で
    ``i18n`` の言語が決まっている必要がある (``main`` が先に設定する)。
    """
    parser = argparse.ArgumentParser(prog='btrfs-timeline', description=_('cli.description'))
    parser.add_argument('--version', action='version', version='%(prog)s {0}'.format(__version__))
    _add_language_option(parser)
    subparsers = parser.add_subparsers(dest='command')

    # --- history
    history_parser = subparsers.add_parser('history', help=_('history.command'))
    history_parser.add_argument('path', help=_('history.argument.path'))
    history_parser.add_argument('--json', action='store_true', help=_('cli.option.json'))
    history_parser.add_argument('--no-live', action='store_true',
                                help=_('history.option.no-live'))
    history_parser.add_argument('--omit-missing', action='store_true',
                                help=_('history.option.omit-missing'))
    _add_language_option(history_parser)
    history_parser.set_defaults(func=cmd_history)

    # --- restore
    restore_parser = subparsers.add_parser('restore', help=_('restore.command'))
    restore_parser.add_argument('path', help=_('restore.argument.path'))
    # 版の指定方法は 2 通りあるが、同時に指定されると意味が決まらない
    selector = restore_parser.add_mutually_exclusive_group()
    selector.add_argument('--index', type=int, metavar='N', help=_('restore.option.index'))
    selector.add_argument('--snapshot', metavar='ID', help=_('restore.option.snapshot'))
    restore_parser.add_argument('--expect-source', metavar='PATH',
                                help=_('restore.option.expect-source'))
    # 復元先の指定方法も、同時に指定されると意味が決まらない
    destination_group = restore_parser.add_mutually_exclusive_group()
    destination_group.add_argument('--to', dest='destination', metavar='PATH',
                                   help=_('restore.option.to'))
    destination_group.add_argument('--in-place', action='store_true',
                                   help=_('restore.option.in-place'))
    restore_parser.add_argument('--no-backup', action='store_true',
                                help=_('restore.option.no-backup'))
    restore_parser.add_argument('--force', action='store_true', help=_('restore.option.force'))
    restore_parser.add_argument('--dry-run', action='store_true', help=_('restore.option.dry-run'))
    restore_parser.add_argument('--json', action='store_true', help=_('cli.option.json'))
    _add_language_option(restore_parser)
    restore_parser.set_defaults(func=cmd_restore)

    # --- snapshots
    snapshots_parser = subparsers.add_parser('snapshots', help=_('snapshots.command'))
    snapshots_parser.add_argument('path', nargs='?', default='.',
                                  help=_('snapshots.argument.path'))
    snapshots_parser.add_argument('--json', action='store_true', help=_('cli.option.json'))
    _add_language_option(snapshots_parser)
    snapshots_parser.set_defaults(func=cmd_snapshots)

    # --- browse
    browse_parser = subparsers.add_parser('browse', help=_('browse.command'))
    browse_parser.add_argument('path', nargs='?', default='.',
                               help=_('browse.argument.path'))
    browse_parser.add_argument('--no-hidden', action='store_true',
                               help=_('browse.option.no-hidden'))
    browse_parser.add_argument('--snapshot', metavar='ID',
                               help=_('browse.option.snapshot'))
    browse_parser.add_argument('--json', action='store_true', help=_('cli.option.json'))
    _add_language_option(browse_parser)
    browse_parser.set_defaults(func=cmd_browse)

    # --- diff
    diff_parser = subparsers.add_parser('diff', help=_('diff.command'))
    diff_parser.add_argument('path', help=_('diff.argument.path'))
    diff_parser.add_argument('--from', dest='from_index', type=int, metavar='N',
                             help=_('diff.option.from'))
    diff_parser.add_argument('--to', dest='to_index', type=int, metavar='N',
                             help=_('diff.option.to'))
    diff_parser.add_argument('--json', action='store_true', help=_('cli.option.json'))
    _add_language_option(diff_parser)
    diff_parser.set_defaults(func=cmd_diff)

    # --- preview
    preview_parser = subparsers.add_parser('preview', help=_('preview.command'))
    preview_parser.add_argument('path', help=_('preview.argument.path'))
    preview_parser.add_argument('--index', type=int, metavar='N',
                                help=_('preview.option.index'))
    preview_parser.add_argument('--limit', type=int, default=diff_module.DEFAULT_LIMIT,
                                metavar='BYTES',
                                help=_('preview.option.limit',
                                       default=diff_module.DEFAULT_LIMIT))
    preview_parser.add_argument('--json', action='store_true', help=_('cli.option.json'))
    _add_language_option(preview_parser)
    preview_parser.set_defaults(func=cmd_preview)

    # --- config
    config_parser = subparsers.add_parser('config', help=_('config.command'))
    config_parser.add_argument('--json', action='store_true', help=_('cli.option.json'))
    _add_language_option(config_parser)
    config_parser.set_defaults(func=cmd_config)

    # --- devices
    devices_parser = subparsers.add_parser('devices', help=_('devices.command'))
    devices_parser.add_argument('--usage', action='store_true',
                                help=_('devices.option.usage'))
    devices_parser.add_argument('--sudo', action='store_true', help=_('cli.option.sudo'))
    devices_parser.add_argument('--json', action='store_true', help=_('cli.option.json'))
    _add_language_option(devices_parser)
    devices_parser.set_defaults(func=cmd_devices)

    # --- scrub
    scrub_parser = subparsers.add_parser('scrub', help=_('scrub.command'))
    scrub_parser.add_argument('action', choices=('status', 'start', 'cancel', 'resume'),
                              help=_('scrub.argument.action'))
    scrub_parser.add_argument('path', help=_('scrub.argument.path'))
    scrub_parser.add_argument('--readonly', action='store_true',
                              help=_('scrub.option.readonly'))
    _add_operation_options(scrub_parser)
    scrub_parser.set_defaults(func=cmd_scrub)

    # --- balance
    balance_parser = subparsers.add_parser('balance', help=_('balance.command'))
    balance_parser.add_argument(
        'action', choices=('status', 'start', 'cancel', 'pause', 'resume'),
        help=_('balance.argument.action'))
    balance_parser.add_argument('path', help=_('balance.argument.path'))
    balance_parser.add_argument('--usage', type=int, metavar='N',
                                help=_('balance.option.usage'))
    _add_operation_options(balance_parser)
    balance_parser.set_defaults(func=cmd_balance)

    # --- device
    device_parser = subparsers.add_parser('device', help=_('device.command'))
    device_parser.add_argument(
        'action',
        choices=('add', 'remove', 'replace', 'replace-status', 'replace-cancel'),
        help=_('device.argument.action'))
    device_parser.add_argument('device', nargs='?', default=None,
                               help=_('device.argument.device'))
    device_parser.add_argument('target', nargs='?', default=None,
                               help=_('device.argument.target'))
    device_parser.add_argument('--path', required=True, metavar='PATH',
                               help=_('device.argument.path'))
    device_parser.add_argument('--force', action='store_true',
                               help=_('device.option.force'))
    device_parser.add_argument('--confirm', metavar='DEVICE',
                               help=_('device.option.confirm'))
    _add_operation_options(device_parser)
    device_parser.set_defaults(func=cmd_device)

    # --- cockpit
    cockpit_parser = subparsers.add_parser('cockpit', help=_('cockpit.command'))
    cockpit_parser.add_argument('action', choices=('install', 'uninstall', 'path'),
                                help=_('cockpit.argument.action'))
    cockpit_parser.add_argument('--system', action='store_true',
                                help=_('cockpit.option.system'))
    _add_language_option(cockpit_parser)
    cockpit_parser.set_defaults(func=cmd_cockpit)

    # --- serve
    serve_parser = subparsers.add_parser('serve', help=_('serve.command'))
    serve_parser.add_argument('--host', default=DEFAULT_WEB_HOST,
                              help=_('serve.option.host', default=DEFAULT_WEB_HOST))
    serve_parser.add_argument('--port', type=int, default=DEFAULT_WEB_PORT,
                              help=_('serve.option.port', default=DEFAULT_WEB_PORT))
    serve_parser.add_argument('--root', metavar='PATH', help=_('serve.option.root'))
    serve_parser.add_argument('--read-only', action='store_true',
                              help=_('serve.option.read-only'))
    serve_parser.add_argument('--auth', metavar='USER:PASSWORD',
                              help=_('serve.option.auth'))
    serve_parser.add_argument('--allow-no-auth', action='store_true',
                              help=_('serve.option.allow-no-auth'))
    serve_parser.add_argument('--trust-tailscale', action='store_true',
                              help=_('serve.option.trust-tailscale'))
    serve_parser.add_argument('--allowed-host', metavar='NAME', action='append', default=[],
                              help=_('serve.option.allowed-host'))
    serve_parser.add_argument('--debug', action='store_true', help=_('serve.option.debug'))
    _add_language_option(serve_parser)
    serve_parser.set_defaults(func=cmd_serve)

    # --- mounts
    mounts_parser = subparsers.add_parser('mounts', help=_('mounts.command'))
    mounts_parser.add_argument('--json', action='store_true', help=_('cli.option.json'))
    _add_language_option(mounts_parser)
    mounts_parser.set_defaults(func=cmd_mounts)

    return parser


def preselect_language(argv=None) -> Optional[str]:
    """パーサを組み立てる前に ``--lang`` だけ先読みする。

    ヘルプ文もカタログから引くため、パーサの構築時点で言語が決まっている必要がある。
    argparse に解析させてからでは間に合わないので、ここだけ手で拾う。
    値の妥当性は後で argparse の ``choices`` が確認する。
    """
    argv = sys.argv[1:] if argv is None else list(argv)
    for position, item in enumerate(argv):
        if item == '--lang' and position + 1 < len(argv):
            return argv[position + 1]
        if item.startswith('--lang='):
            return item.split('=', 1)[1]
    return None


def main(argv=None) -> int:
    """エントリポイント。"""
    for stream in (sys.stdout, sys.stderr):
        # UTF-8 でないファイル名を、ls などと同じく元のバイト列のまま書き出す
        if getattr(stream, 'errors', None) == 'strict' and hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='surrogateescape')
    i18n.set_language(i18n.detect_language(preselect_language(argv)))
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, 'func', None):
        parser.print_help()
        return 1
    try:
        code = args.func(args)
        sys.stdout.flush()
        return code
    except BrokenPipeError:
        # ``| head`` などで読み手が先に閉じた。終了時の flush でもう一度
        # 例外にならないよう、行き先を捨て場に替えてから終わる
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 1


if __name__ == '__main__':
    sys.exit(main())
