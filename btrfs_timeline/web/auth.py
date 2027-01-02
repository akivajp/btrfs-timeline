#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""アクセス制御 (BASIC 認証・同一オリジン検証・ホスト名の確認)。

BASIC 認証の資格情報はブラウザが自動で送るため、**認証だけではクロスサイトからの
書き込みを防げない**。悪意のあるページが ``fetch('http://localhost:8088/api/restore')``
を仕込めば、ブラウザは資格情報を付けて送ってしまう。そのため復元のような
書き込み系のエンドポイントでは ``Origin`` ヘッダによる同一オリジン検証を併用する。

認証が無いときは、同一オリジン検証も破られる。悪意のあるサイトが自分のドメイン名の
向き先をこのサーバーに変えると (DNS リバインディング)、そのページは **同じオリジンの
ページになる** ためである。このとき ``Host`` には攻撃者のドメイン名が入るので、
誰でも登録できる名前で届いたリクエストを断って防ぐ。

``--trust-tailscale`` では、Tailscale 経由の接続に限って認証を省く。認証を省いた
リクエストは上と同じ状態になるので、こちらでも ``Host`` を確認する。
"""

from __future__ import annotations

import base64
import functools
import hmac
import ipaddress
import socket
import struct
from typing import Callable, Iterable, Optional, Set, Union
from urllib.parse import urlsplit

from .. import i18n

#: 攻撃者が自分のサーバーへ向けてから、向き先を変えることのできない名前の末尾。
#: ``ts.net`` 以外は公開の DNS に存在しない。``ts.net`` (Tailscale) は誰でも名前を
#: 取れるが、向き先のアドレスは Tailscale が決めるため、リバインディングには使えない。
LOCAL_SUFFIXES = (
    '.localhost', '.local', '.internal', '.home.arpa', '.lan', '.home', '.corp',
    '.test', '.ts.net',
)

#: Tailscale が機器に割り当てるアドレスの範囲。
TAILSCALE_NETWORKS = (
    ipaddress.ip_network('100.64.0.0/10'),
    ipaddress.ip_network('fd7a:115c:a1e0::/48'),
)

#: Tailscale のインターフェースの名前の先頭。Linux の既定は ``tailscale0``。
TAILSCALE_INTERFACE_PREFIX = 'tailscale'

#: インターフェースの IPv4 アドレスを調べる ioctl の番号 (``linux/sockios.h``)。
SIOCGIFADDR = 0x8915

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


class Credentials:
    """BASIC 認証の資格情報。"""

    def __init__(self, user: str, password: str) -> None:
        self.user = user
        self.password = password

    @classmethod
    def parse(cls, spec: str) -> 'Credentials':
        """``user:password`` 形式の文字列を解析する。

        パスワードに ``:`` を含めてよいよう、最初の ``:`` だけで分割する。

        Raises:
            ValueError: 形式が不正、またはどちらかが空。
        """
        if ':' not in spec:
            raise ValueError(i18n.translate('error.auth-format'))
        user, password = spec.split(':', 1)
        if not user or not password:
            raise ValueError(i18n.translate('error.auth-format'))
        return cls(user, password)

    def verify(self, user: Optional[str], password: Optional[str]) -> bool:
        """資格情報が一致するかを検証する。

        タイミング攻撃を避けるため ``hmac.compare_digest`` を使い、
        短絡評価で「ユーザー名だけ合っている」ことが分からないよう両方を必ず評価する。
        """
        if user is None or password is None:
            return False
        user_ok = hmac.compare_digest(user.encode('utf-8'), self.user.encode('utf-8'))
        password_ok = hmac.compare_digest(password.encode('utf-8'),
                                          self.password.encode('utf-8'))
        return user_ok and password_ok


def parse_basic_header(value: Optional[str]):
    """``Authorization: Basic ...`` を ``(user, password)`` に分解する。

    解析できなければ ``(None, None)``。bottle の ``request.auth`` とほぼ同じだが、
    テストから直接呼べるよう独立させてある。
    """
    if not value or not value.lower().startswith('basic '):
        return None, None
    try:
        decoded = base64.b64decode(value.split(' ', 1)[1]).decode('utf-8')
    except (ValueError, UnicodeDecodeError):
        return None, None
    if ':' not in decoded:
        return None, None
    user, password = decoded.split(':', 1)
    return user, password


def is_same_origin(origin: Optional[str], host: Optional[str]) -> bool:
    """``Origin`` ヘッダが自ホストと一致するかを判定する。

    ``Origin`` が無い場合は、ブラウザ以外からのリクエスト (curl など) とみなして
    許可する。ブラウザはクロスオリジンの書き込みには必ず ``Origin`` を付けるため、
    「無い＝クロスサイトではない」と判断してよい。
    """
    if not origin:
        return True
    if not host:
        return False
    return urlsplit(origin).netloc == host


def parse_host_name(host: str) -> str:
    """``Host`` ヘッダやオプションの値から、比較に使うホスト名を取り出す。

    ポート・IPv6 の角括弧・末尾のドットを除き、小文字にする。

    Raises:
        ValueError: ホスト名として読めない (URL を渡した場合など)。
    """
    if any(char in host for char in '/?#@\\') or host != host.strip():
        raise ValueError(host)
    name = (urlsplit('//' + host).hostname or '').rstrip('.')
    if not name:
        raise ValueError(host)
    return name


def is_trusted_host(host: Optional[str], allowed_names: Iterable[str] = ()) -> bool:
    """``Host`` ヘッダが、DNS リバインディングでは現れない名前かを判定する。

    攻撃には「攻撃者が向き先を決められるドメイン名」が必要なので、IP アドレス・
    ドットの無い名前・:data:`LOCAL_SUFFIXES` の名前は安全とみなす。

    ``Host`` が無い場合は、ブラウザ以外からのリクエスト (HTTP/1.0 など) とみなして
    許可する。``X-Forwarded-Host`` は見ない。攻撃者のページからも付けられるため。

    Args:
        host: ``Host`` ヘッダの値。
        allowed_names: 追加で許す名前 (:func:`parse_host_name` を通したもの)。
    """
    if not host:
        return True
    try:
        name = parse_host_name(host)
    except ValueError:
        return False
    if '.' not in name or name.endswith(LOCAL_SUFFIXES) or name in allowed_names:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _parse_address(value: Optional[str]) -> Optional[IPAddress]:
    """IP アドレスを読む。IPv4 射影アドレス (``::ffff:100.x.y.z``) は IPv4 に直す。

    ``::`` で待ち受けると、IPv4 の接続がこの形で届く。読めなければ None。
    """
    try:
        address = ipaddress.ip_address(value or '')
    except ValueError:
        return None
    return getattr(address, 'ipv4_mapped', None) or address


def own_tailscale_addresses() -> Set[IPAddress]:
    """この機械の Tailscale のインターフェースに付いているアドレスを返す。

    標準ライブラリだけで、外部のコマンドを呼ばずに調べる。リクエストのたびに
    呼んでも負担にならず、Tailscale を後から起動した場合にも対応できる。
    調べられない環境では空を返すので、呼び出し側は認証を省かない。
    """
    found: Set[IPAddress] = set()
    try:
        import fcntl
        names = [name for _, name in socket.if_nameindex()
                 if name.startswith(TAILSCALE_INTERFACE_PREFIX)]
    except (ImportError, AttributeError, OSError):
        return found
    if not names:
        return found

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as query:
        for name in names:
            try:
                reply = fcntl.ioctl(query.fileno(), SIOCGIFADDR,
                                    struct.pack('256s', name.encode('utf-8')))
            except OSError:
                continue  # IPv4 のアドレスが無い
            found.add(ipaddress.IPv4Address(reply[20:24]))
    try:
        with open('/proc/net/if_inet6', encoding='ascii') as lines:
            for line in lines:
                fields = line.split()
                if fields and fields[-1] in names:
                    found.add(ipaddress.IPv6Address(bytes.fromhex(fields[0])))
    except (OSError, ValueError):
        pass  # IPv6 が無効
    return found


def can_receive_tailscale(host: str) -> bool:
    """``host`` で待ち受けたとき、Tailscale 経由の接続が届きうるかを判定する。

    届かないと言い切れるのは、全てのアドレス (``0.0.0.0``・``::``) でも Tailscale の
    範囲でもない IP アドレスだけ。名前は、どのアドレスになるか分からないので真を返す。
    """
    address = _parse_address(host)
    return (address is None or address.is_unspecified
            or any(address in network for network in TAILSCALE_NETWORKS))


def source_address_to(peer: IPAddress) -> Optional[IPAddress]:
    """``peer`` へ送るときに、この機械が使う送信元のアドレスを返す。

    UDP の ``connect`` は経路を調べるだけで、パケットを送らない。経路が無ければ None。
    """
    family = socket.AF_INET if peer.version == 4 else socket.AF_INET6
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as query:
            query.connect((str(peer), 9))  # ポートは何でもよい (0 以外)
            return _parse_address(query.getsockname()[0])
    except OSError:
        return None


def is_via_tailscale(peer: Optional[str], local: Optional[str]) -> bool:
    """接続が、tailnet の別の機器から直接届いたものかを判定する。

    接続元だけを見ると間違える。``100.64.0.0/10`` は通信事業者の CGNAT にも使われ、
    その網の他人が同じ範囲のアドレスで接続してくることがある。そこで次を全て求める。

    - 両端のアドレスが Tailscale の範囲にある
    - 受けた側のアドレスが、この機械の Tailscale のインターフェースのものである
      (回線側に CGNAT のアドレスが付いている場合を除く)
    - 接続元がこの機械自身ではない。同じ機械の逆プロキシや ``tailscale serve`` が
      Tailscale のアドレスへ転送すると、接続元もこの機械のアドレスになる。Funnel は
      インターネット全体に開くので、これを信用すると誰でも認証なしで入れてしまう
    - 接続元への戻りの経路が Tailscale を通る。Linux は、Tailscale のアドレス宛ての
      パケットを LAN や回線側で受けても受け付けるので、上の条件だけでは、接続元を範囲内の
      アドレスにした隣の機器も通ってしまう。tailnet の機器のアドレスを騙られた場合は、
      応答が Tailscale へ出ていき相手に届かないので、接続が成立しない

    ``127.0.0.1`` への転送は、範囲の外なので同じく対象外になる。``X-Forwarded-For``
    などのヘッダーは誰でも付けられるため、判定に使わない。

    Args:
        peer: 接続元のアドレス。
        local: 接続を受けた側のアドレス (``getsockname``)。分からなければ None。
    """
    peer_address = _parse_address(peer)
    local_address = _parse_address(local)
    if peer_address is None or local_address is None:
        return False
    for address in (peer_address, local_address):
        if not any(address in network for network in TAILSCALE_NETWORKS):
            return False
    own = own_tailscale_addresses()
    return (local_address in own and peer_address not in own
            and source_address_to(peer_address) in own)


def make_auth_plugin(credentials: Optional[Credentials], bottle_module,
                     skip: Callable[[], bool] = lambda: False):
    """BASIC 認証を要求する bottle プラグインを作る。

    ``credentials`` が None なら素通しする (ループバック限定で使う場合)。
    ``skip`` が真を返すリクエストには認証を求めない。
    """
    def plugin(callback):
        @functools.wraps(callback)
        def wrapper(*args, **kwargs):
            if credentials is not None and not skip():
                user, password = parse_basic_header(
                    bottle_module.request.get_header('Authorization'))
                if not credentials.verify(user, password):
                    raise bottle_module.HTTPResponse(
                        status=401,
                        headers={'WWW-Authenticate': 'Basic realm="btrfs-timeline"'},
                        body=i18n.translate('error.unauthorized'),
                    )
            return callback(*args, **kwargs)
        return wrapper

    plugin.name = 'btrfs-timeline-auth'
    plugin.api = 2
    return plugin
