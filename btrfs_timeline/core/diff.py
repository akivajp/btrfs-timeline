#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""テキストの読み出しと版どうしの差分。

「どの版に戻すか」を決めるには、中身を見るだけでは足りないことが多い。
似た内容が並んでいるときに知りたいのは **何が変わったか** であり、
それを出せるかどうかが履歴ツールの実用性を分ける。

読み出しに上限を設けているのは、巨大なファイルを丸ごとメモリに載せないため。
差分の確認に必要なのは冒頭であり、数百 MB のファイルを読み切る意味は無い。
"""

from __future__ import annotations

import difflib
import io
import os
import stat
from typing import NamedTuple, Optional

from .. import i18n

#: 1 つの版から読み出す上限。これを超える分は切り捨てて、その旨を伝える。
DEFAULT_LIMIT = 256 * 1024

#: 差分として返す行数の上限。全体が巨大に変わった場合にブラウザを詰まらせない。
DEFAULT_MAX_DIFF_LINES = 4000


class Content(NamedTuple):
    """読み出した版の中身。"""

    text: str
    """内容。バイナリなら空文字"""

    binary: bool
    """バイナリと判定されたか"""

    truncated: bool
    """上限で切り捨てたか"""

    missing: bool
    """その版にファイルが存在しなかったか"""


class Diff(NamedTuple):
    """2 つの版の差分。"""

    text: str
    """unified diff 形式の本文。差が無ければ空文字"""

    identical: bool
    """内容が同じだったか"""

    binary: bool
    """どちらかがバイナリで、差分を取れなかったか"""

    truncated: bool
    """読み出しか差分行数のどちらかで切り捨てたか"""


def is_binary(chunk: bytes) -> bool:
    """先頭を見てバイナリかどうかを判定する。

    NUL バイトが含まれていればテキストではない、という古典的な判定で十分。
    ここで厳密さを追ってもプレビューや差分の役には立たない。
    """
    return b'\x00' in chunk


def read_bytes(path: Optional[str], limit: int = DEFAULT_LIMIT):
    """版の中身を、最大 ``limit`` バイトまで読み出す。

    Returns:
        ``(内容, 切り捨てたか)``。その版にファイルが無ければ ``(None, False)``。

    Raises:
        PermissionError: 読み取り権限が無い。**「無かった」と区別する。**
            空として返すと、差分が「全行が消えた」という嘘になる。
        OSError: 通常のファイルではない (ディレクトリや FIFO など)。
    """
    if not path:
        return None, False
    try:
        if os.path.islink(path):
            # リンクは辿らない。スナップショット内の絶対リンクを開くと、今の (あるいは
            # 見せてはいけない場所の) 内容を過去の版として見せてしまう。
            # git と同じく、リンク先の文字列をこの版の内容とする
            chunk = os.fsencode(os.readlink(path))
        elif not stat.S_ISREG(os.stat(path).st_mode):
            # FIFO を開くと書き手を待って止まり、画面ごと応答しなくなる
            raise OSError(i18n.translate('error.not-a-regular-file', path=path))
        else:
            with open(path, 'rb') as handle:
                chunk = handle.read(limit + 1)
    except (FileNotFoundError, NotADirectoryError):
        return None, False
    except PermissionError:
        raise PermissionError(i18n.translate('error.permission-denied', path=path))
    return chunk[:limit], len(chunk) > limit


def read_text(path: Optional[str], limit: int = DEFAULT_LIMIT) -> Content:
    """版の中身を読み出す。

    ``path`` が None (その時点でファイルが存在しなかった版) の場合は
    「空の内容」として返す。差分を取るときに、追加・削除を素直に表現できる。
    """
    chunk, truncated = read_bytes(path, limit)
    if chunk is None:
        return Content(text='', binary=False, truncated=False, missing=True)
    if is_binary(chunk):
        return Content(text='', binary=True, truncated=truncated, missing=False)
    return Content(text=chunk.decode('utf-8', errors='replace'),
                   binary=False, truncated=truncated, missing=False)


def _lines(chunk: bytes, truncated: bool = False) -> list:
    """差分を取るために行へ分ける。

    ``str.splitlines`` は改頁や U+2028 でも切るため、1 行の途中に差分の記号が
    挟まってしまう。改行だけで分ける。読めないバイトは ``\\x82`` の形で残し、
    違うバイトは違う文字列として見えるようにする。
    """
    text = chunk.decode('utf-8', errors='backslashreplace')
    if truncated and not text.endswith('\n'):
        # 上限で切れただけの行に「末尾に改行が無い」という注記を付けない
        text += '\n'
    return io.StringIO(text, newline='\n').readlines()


def _terminated(line: str) -> str:
    """改行で終わらない行を、git と同じ注記を付けて閉じる。

    閉じないと、次の行が同じ行に繋がって ``-old+new`` と出てしまう。
    """
    if line.endswith('\n'):
        return line
    return line + '\n\\ No newline at end of file\n'


def _same_stat(before: Optional[str], after: Optional[str]) -> bool:
    """大きさと更新時刻が同じか。"""
    try:
        left, right = os.lstat(before), os.lstat(after)
    except (OSError, TypeError):
        return False
    return (left.st_size, left.st_mtime_ns) == (right.st_size, right.st_mtime_ns)


def unified(before: Optional[str], after: Optional[str],
            before_label: str = 'before', after_label: str = 'after',
            limit: int = DEFAULT_LIMIT,
            max_lines: int = DEFAULT_MAX_DIFF_LINES) -> Diff:
    """2 つの版の unified diff を作る。

    Args:
        before: 古い側のパス。存在しない版なら None。
        after: 新しい側のパス。存在しない版なら None。
        before_label: 差分ヘッダに出す古い側の名前。
        after_label: 差分ヘッダに出す新しい側の名前。
        limit: それぞれから読み出す上限バイト数。
        max_lines: 差分として返す最大行数。
    """
    left, left_truncated = read_bytes(before, limit)
    right, right_truncated = read_bytes(after, limit)
    left, right = left or b'', right or b''
    truncated = left_truncated or right_truncated

    if is_binary(left) or is_binary(right):
        return Diff(text='', identical=False, binary=True, truncated=truncated)

    # 文字列ではなくバイト列で比べる。UTF-8 でないファイルを置換文字で読むと、
    # 違う文字がどれも同じ U+FFFD になり、別の内容が「同じ」に見えてしまう
    if left == right:
        # 上限まで同じでも、その先は見ていない。更新時刻と大きさも同じときだけ
        # (この道具が版を見分けるのと同じ基準で) 同一と言う
        return Diff(text='', identical=not truncated or _same_stat(before, after),
                    binary=False, truncated=truncated)

    lines = [_terminated(line) for line in difflib.unified_diff(
        _lines(left, left_truncated), _lines(right, right_truncated),
        fromfile=before_label, tofile=after_label)]
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True

    return Diff(text=''.join(lines), identical=False, binary=False, truncated=truncated)


def label_for(path: Optional[str], fallback: str) -> str:
    """差分ヘッダ用のラベル。読みやすさのため、無ければ与えられた名前を使う。"""
    return os.path.basename(path) if path else fallback
