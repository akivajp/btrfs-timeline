# btrfs-timeline

btrfs のスナップショットにあるファイルの過去の版を、Mac の Time Machine のように
ブラウザで見て、選んだ版を復元するツールです。

[English README is here](README.md)

> **状態: 開発初期。** 履歴の閲覧・版のプレビュー・復元は、CLI、単独で動く Web UI、
> Cockpit モジュールのどれからでも使えます。今後の予定は[ロードマップ](#ロードマップ)にあります。

![Web UI。左がファイル一覧、右が選択したファイルの版の一覧で、各版にプレビューと復元のボタンが並んでいる](https://raw.githubusercontent.com/akivajp/btrfs-timeline/main/docs/screenshots/screenshot-history-ja.png)

この例では、1つのファイルの履歴が5行に収まっています。ファイルがまだ無かった期間、
その後の3つの版、現在のファイルです。元のスナップショットは56個ありますが、
内容が変わっていないものは1行にまとめています。

## なぜ作るのか

snapper、btrbk、Timeshift などで自動スナップショットを取っていれば、
スナップショットを取った時点のファイルは、すべて手元に残っています。
しかし、実際に1つのファイルを元に戻そうとすると、スナップショットの置き場所を調べ、
どのスナップショットに目的の版があるかを見当を付けて探し、コマンドラインで見比べる必要があります。
慣れていない人には難しい作業です。

既存のツールには、それぞれ次のような違いがあります。

| ツール | できること | 合わない点 |
| --- | --- | --- |
| [httm](https://github.com/kimono-koans/httm) | ZFS/btrfs のファイルの履歴を対話的に見られる | CLI / TUI のみ |
| Btrfs Assistant, Snapper GUI | スナップショット管理 | デスクトップアプリ。ファイル単位の履歴ではない |
| Samba `vfs_shadow_copy2` | Windows エクスプローラの「以前のバージョン」 | Windows クライアントが前提 |
| Rockstor, OpenMediaVault | btrfs 対応の本格的な NAS Web UI | NAS 専用のディストリビューション。戻せるのは共有フォルダー単位で、ファイル単位ではない |
| Cockpit `storaged` | btrfs のファイルシステム/サブボリューム作成 | スナップショットは見られない。複数台構成の btrfs も非対応 |

ブラウザでファイルを選び、過去の版を順に見ていけるツールが見当たらなかったので、作ることにしました。

## インストール

```shell
pipx install btrfs-timeline          # CLI のみ。依存パッケージ無し
pipx install 'btrfs-timeline[web]'   # スタンドアロン Web UI 付き
```

Linux と Python 3.9 以降が必要です。履歴を見るだけなら `btrfs-progs` は不要です。

## 使い方

```shell
# このファイルにはどんな版があるか
btrfs-timeline history ~/notes.md

# JSON で出力する (スクリプトや Cockpit モジュール向け)
btrfs-timeline history ~/notes.md --json

# このパスを含むスナップショットと、そのレイアウト
btrfs-timeline snapshots ~/

# このシステムの btrfs マウント一覧
btrfs-timeline mounts

# ディレクトリの内容 (Web UI も同じ API を使っている)
btrfs-timeline browse ~/Documents --json

# その時点の内容。以降に削除されたものも含まれる
btrfs-timeline browse ~/Documents --snapshot 1729

# ある版と現在の差分 / 任意の2版の差分
btrfs-timeline diff ~/notes.md --from 2
btrfs-timeline diff ~/notes.md --from 2 --to 3

# 過去の版の内容
btrfs-timeline preview ~/notes.md --index 2

# Web UI を開く
btrfs-timeline serve
```

出力例:

```
/home/akiva/.gitconfig
  # 最初の日時           最後の日時               サイズ  SNAP数 状態
  1 2024-10-02 02:00:08  2025-01-01 00:00:00           -       3 (存在しない)
  2 2025-12-01 00:00:08  2026-03-01 00:00:00       268 B       4 ok
  3 2026-04-01 00:00:00  2026-09-23 01:00:00       297 B      28 ok
  4 -                    -                         297 B       - live
```

35 個のスナップショットが、2つの版と現在のファイル、
ファイルが作られる前の期間の計4行にまとまっています。

## 復元

```shell
# スナップショット内の最新の版を、元のファイルの隣に復元する
btrfs-timeline restore ~/notes.md

# `history` の「#」列に出る版番号で指定する
btrfs-timeline restore ~/notes.md --index 2

# スクリプトでは、その版について `history --json` が返した "path" も渡す。
# 番号はスナップショットが削除されるとずれるので、ずれていれば復元せずに止まる
btrfs-timeline restore ~/notes.md --index 2 --expect-source /home/.snapshots/7/snapshot/me/notes.md

# スナップショット ID で指定することもできる
btrfs-timeline restore ~/notes.md --snapshot 10129

# 何が起きるかだけ表示し、実際には何も変更しない
btrfs-timeline restore ~/notes.md --dry-run

# 別の場所に書く / 元のファイルを上書きする (上書き時も退避は残る)
btrfs-timeline restore ~/notes.md --to /tmp/notes.old.md
btrfs-timeline restore ~/notes.md --in-place
```

復元は次のように動きます。

- **既定では何も上書きしません。** 元のファイルの隣に、
  `notes.20260401T000008.md` のような名前で復元します。古い版を戻そうとして
  現在の内容を失うことが無いようにするためです。
  上書きするのは `--in-place` を付けたときだけで、そのときも現在の内容を
  `notes.before-restore.<日時>.md` に退避します
  (退避を省くには `--no-backup` と `--force` の両方が必要です)。
- **できるときは reflink で復元します。** スナップショットとデータを共有するので、
  ファイルの大きさにかかわらずすぐに終わり、容量もほとんど増えません。
  復元先が別のファイルシステムのときは通常のコピーになります。どちらになったかは出力に表示します。
- **途中で中断しても、書きかけのファイルは復元先に残りません。** 同じディレクトリの
  一時ファイルに書いてから、`rename(2)` で差し替えます。

## Web UI

```shell
pipx install 'btrfs-timeline[web]'
btrfs-timeline serve                       # http://127.0.0.1:8088/
btrfs-timeline serve --root ~/Documents    # このディレクトリ配下だけを閲覧可能にする
btrfs-timeline serve --read-only           # 履歴の閲覧のみ。復元は無効
```

左の一覧でフォルダーを開いていき、ファイルをクリックすると、右に版の一覧が出ます。
各版の中身をプレビューで確認してから、ボタンで復元できます。
復元の前には、どこに何を書くか、現在の内容をどこに退避するかを表示して確認を取ります。

- **ディレクトリ**をクリックすると、そのディレクトリの履歴も出ます。
  版を選ぶと、左の一覧がその時点の内容に切り替わります。
- **その後に削除されたもの**は、過去の時点の一覧に取り消し線付きで出ます。
  ほかのファイルと同じように、履歴を見たり復元したりできます。
- プレビューは**差分**の表示に切り替えられます。既定では現在の内容と比べます。
  隣の選択欄で、ほかの版とも比べられます。

画面の設定は、表示言語と、隠しファイルを表示するかの2つで、ブラウザごとに記憶します。
隠しファイルは既定では表示しません。ホームディレクトリにはドットファイルが多く、
目的のファイルが見つけにくくなるためです。

既定では、同じマシンからの接続だけを受け付けます。ほかのアドレスで待ち受けるには
`--auth USER:PASSWORD` (環境変数 `BTRFS_TIMELINE_AUTH` でも可) が必要で、無ければ起動しません。
接続できる人なら誰でも、ファイルを読んだり上書きしたりできてしまうためです
(承知のうえで認証なしにする場合は `--allow-no-auth`)。
復元は `POST` のみで、`Origin` が別サイトのリクエストは拒否します。
BASIC 認証だけでは、他サイトがブラウザに代理でリクエストを送らせるのを防げないためです。

`--auth` が無いときは、知らないドメイン名で届いたリクエストも拒否します。悪意のあるサイトが
自分のドメイン名の向き先をあなたのマシンに変え、あなたのブラウザ経由でファイルを読むのを
防ぐためです (DNS リバインディング)。IP アドレス、ドットの無い名前、手元のネットワークでだけ
使われる名前 (`.local`・`.lan`・`.home`・`.corp`・`.internal`・`.home.arpa`・`.localhost`・`.test`)、
Tailscale の名前 (`.ts.net`) は、何も指定しなくても使えます。独自のドメイン名を持つ
リバースプロキシを通す場合は、`--allowed-host files.example.com` のように指定してください
(複数回指定できます)。

### Tailscale 経由なら認証なしで使う

`--trust-tailscale` を付けると、[Tailscale](https://tailscale.com/) 経由の接続には認証を求めません。
ほかの接続には、今までどおり認証を求めます。

```shell
btrfs-timeline serve --host 0.0.0.0 --auth USER:PASSWORD --trust-tailscale
btrfs-timeline serve --host 100.x.y.z --trust-tailscale   # Tailscale 専用。パスワードは使わない
```

`--auth` を付けない場合は、Tailscale 経由でない接続を全て拒否します。同じマシンからの接続も拒否します。

- **tailnet につながる全ての機器が、認証なしで使えます。** このマシンを共有した相手の機器も含みます。
  `--read-only` を付けなければ復元もできます。接続できる範囲は Tailscale の ACL で絞ってください。
- **対象は、別の機器から直接つながった場合だけです。** 同じマシンの `tailscale serve`・Funnel・
  リバースプロキシを通した接続には、認証を求めます。その先に誰がいるのか、サーバーからは
  分からないためです。tailnet の**別の機器**にあるプロキシは、その機器からの接続と区別できません。
  インターネットに公開しているプロキシから、このサーバーへ転送しないでください。
- 上で説明したドメイン名の確認は、ここでも行います。知らない名前で開くと認証を求め、
  `--auth` が無ければ拒否します。
- Tailscale のインターフェースは名前で見分けます。`tailscale` で始まる名前
  (Linux の既定は `tailscale0`) でなければ、認証を求めます。LAN などから Tailscale の
  アドレスを騙った接続を通さないよう、接続元への戻りの経路が Tailscale を通ることも確認します。

サーバーはあなたの権限で動くので、あなたが読めるものしか読めません。
root で動かす必要はありません。

## Cockpit モジュール

[Cockpit](https://cockpit-project.org/) を使っている場合は、その中で同じ画面を開けます。

```shell
btrfs-timeline cockpit install            # ~/.local/share/cockpit に設置
btrfs-timeline cockpit install --system   # /usr/share/cockpit に全ユーザー向けで設置
btrfs-timeline cockpit uninstall
```

Cockpit を開き直して、ツールの中の **ファイル履歴** を選んでください。
再起動やサービスの追加は必要ありません。メニューの名前は、Cockpit の表示言語に合わせて変わります。

`index.html`・`app.js`・`i18n.js`・`style.css` は Web UI と同じもので、
違うのは `transport.js` だけです。HTTP API の代わりに CLI を呼びます。

```js
cockpit.spawn([...COMMAND, 'history', path, '--json'])
```

履歴の閲覧と復元では、管理者の権限を求めません。閲覧に root は必要なく、
復元はログインしている利用者の権限で書き込みます。
テストでは同じ `app.js` を両方の経路で動かし、画面が一致することを検証しています。

`cockpit.spawn` はシェルの `PATH` を引き継がないため、`install` は、実行した
`btrfs-timeline` の絶対パスを記録します。`btrfs-timeline` を別の方法で入れ直したときは、
もう一度 `install` を実行してください。

## デバイス

```shell
btrfs-timeline devices
btrfs-timeline devices --json
```

各ファイルシステムがどのデバイスで構成されているか、割り当ての種類ごとの
RAID プロファイル、欠けているデバイスの有無、実行中の操作、デバイスごとの
エラーの数を表示します。エラーの数が増えているときは、ディスク・ケーブル・電源の
どれかに問題がある可能性があります。

![ダッシュボード。どのサブボリュームがどこにマウントされているか、型番と温度つきのデバイス一覧、割り当てごとのプロファイル、そしてそれを読むために実行したコマンド](https://raw.githubusercontent.com/akivajp/btrfs-timeline/main/docs/screenshots/screenshot-devices-ja.png)

root は必要ありません。一般ユーザーでも読める `/sys/fs/btrfs/` と
`btrfs device stats --format json` だけを使っています
(`btrfs filesystem show` は、ブロックデバイスを直接開くため root が必要なので使いません)。

内部で実行したコマンドは、危険度とともに表示します。

```
  実行したコマンド: btrfs --format json device stats /  [安全]
```

危険度は次の3段階です。「安全」以外の操作は、確認を取ってから実行します。

| 危険度 | 意味 |
| --- | --- |
| 安全 | 何も変えない |
| 状態を変更 | 状態を変えるが、中断・再開できる |
| 危険 | 失敗するとデータを失うことがある |

## メンテナンス

```shell
btrfs-timeline scrub status /home
btrfs-timeline scrub start /home --sudo
btrfs-timeline balance start /home --usage 20 --sudo
```

scrub は全ブロックを読んでチェックサムと照合し、壊れたブロックに別のコピーがあれば修復します。
balance はチャンクを書き直して、デバイス間の割り当てをならします。`--usage 20` を付けると、
使用率 20% 未満のチャンクだけを対象にします。使用率の低いチャンクが増えて空きが足りないときの
一般的な使い方で、全体の balance よりずっと早く終わります。

実行する前に、コマンドと危険度を表示して確認を取ります。

```
$ btrfs-timeline scrub start /home
実行するコマンド: btrfs scrub start /home
  危険度: 状態を変更 — /home の全ブロックを読み、別コピーがあるものは修復する
実行しますか? [y/N]
```

スクリプトなど、確認に答えられる端末が無いところでは実行しません（実行する場合は `--yes`）。

これらの操作には root が必要ですが、自動では権限を上げません。`sudo` を付けたコマンドを
表示して止まり、`--sudo` を指定したときだけ `sudo` で実行します。
実行するのは、確認のときに表示したコマンドそのものです。

`scrub status` は一般ユーザーでも試せますが、多くの場合は読めません。
btrfs が `/var/lib/btrfs/scrub.status.<UUID>` を root だけが読める形で書くため、
一度でも scrub をした後は `Permission denied` になります。そのときは、`sudo` を付けた
コマンドを表示します。`balance status` は常に root が必要です。

### ブラウザから

`btrfs-timeline serve` のダッシュボードのページでも、同じ情報を見られます
（履歴の画面から開けます）。エラーのあるデバイスや欠けているデバイスを目立たせ、
scrub の状態も表示します。

この画面から scrub や balance は実行できません。root が必要ですが、サーバーは利用者の権限で
動いているためです。代わりに、端末で実行するコマンドを `sudo` と危険度を付けて表示します。

### デバイスの追加・取り外し・交換

```shell
btrfs-timeline device add /dev/sdd --path /mnt --sudo
btrfs-timeline device remove /dev/sdc --path /mnt --sudo --confirm /dev/sdc
btrfs-timeline device replace /dev/sdc /dev/sdd --path /mnt --sudo --confirm /dev/sdd
```

`remove` と `replace` は、失敗するとファイルシステム全体を失うことがあるため「危険」とし、
`--yes` だけでは実行できません。対象のデバイス名を入力して確認します（GitHub でリポジトリを
削除するときと同じ方式です）。別のディスクを指定していることに気付かないまま実行するのを防ぎます。

`replace` で入力するのは、上書きされる側（新しいデバイス）の名前です。
元のデバイスの中身は新しいデバイスに移りますが、新しいデバイスにもともとあったデータは消えるためです。

`add` は「状態を変更」です。すでにファイルシステムのあるデバイスは btrfs が断るので、
打ち間違えてもデータは消えません。`--force` を付けるとその検査が無くなるため、
「危険」になり、名前の入力が必要になります。

### ダッシュボードに出る情報

ファイルシステムごとに、どのサブボリュームがどこにマウントされているか
（例: `/home` は `subvol=/@home`）と、各デバイスの型番・温度を表示します。

マウント先ごとのデバイスは表示しません。btrfs では、どのマウント先のデータも全デバイスに
分かれて置かれます。`mountinfo` に出るのはマウントのときに指定したデバイスで、
表に出すと、そのデバイスだけに載っているように読めてしまうためです。
代わりに、割り当ての表に、何台に分かれているかを出しています。

どの割り当てがどのデバイスにどれだけあるか（デバイスごとの内訳）を読むには、root が必要です。

- **Cockpit モジュール**: Cockpit で管理アクセスを有効にしていれば表示します。無効のときは、
  Cockpit のヘッダーにある切り替えを案内し、有効にすると自動で読み直します。
  モジュールが管理者の権限を使うのは、この読み取りだけです。
- **単独の Web UI**: 表示しません。ファイルを読み書きする Web サーバーを root で動かすことに
  なるためです。`btrfs device usage` のコマンドと、Cockpit モジュールを案内します。
- **CLI**: `btrfs-timeline devices --usage --sudo` で表示します。

scrub・balance・デバイスの変更は、どちらの画面からも実行できません。端末で実行してください。

温度は、root なしで hwmon から読みます（NVMe のほか、`drivetemp` を読み込んでいれば SATA も）。
高温の警告は、デバイス自身が報告する危険な温度を基準に出します。

消耗度・代替セクタ数・稼働時間を読むには、`smartctl` と root が必要です。
エラーが記録されているデバイスについてだけ、確認用の `smartctl` のコマンドを表示します。

## 設計

次の3つの形で使えるようにする計画で、どれも同じコアを使います（デスクトップ GUI は未実装です）。

```
btrfs_timeline/core/          ライブラリ: スナップショット検出・版の履歴・復元
btrfs_timeline/cli.py         全サブコマンドに --json を持つ CLI  <- 共通の窓口
btrfs_timeline/web/static/    画面: index.html + app.js + style.css
                 transport.js   <- フロントエンドごとに差し替える唯一のファイル
   |- スタンドアロン Web   core を直接 import (同一プロセス)
   |- Cockpit モジュール   cockpit.spawn([... , "--json"])
   `- デスクトップ GUI     core を import、または CLI 呼び出し
```

Cockpit モジュールにはサーバー側のプログラムがありません。静的ファイルと `manifest.json` だけで
できていて、ブラウザからコマンドを起動してシステムの情報を読みます。
そこで、共有するコアを「JSON を出力する CLI」にしました。
情報を読むコマンドと操作するコマンドにはすべて `--json` があり（`serve` と `cockpit` を除く）、その出力は公開 API として扱います。

画面はサーバーではなくブラウザ側で組み立てます。サーバーで HTML を作ると、
サーバーの無い Cockpit モジュールで使い回せないためです。
`app.js` はデータを `transport.js` 経由で受け取るので、差し替えるのはその1ファイルだけです
（Web UI は `fetch('./api/history?…')`、Cockpit は `cockpit.spawn` を使います）。
画面のほかの部分と翻訳（CLI と同じ JSON カタログ）は共通です。

次の2点は、実際に試した結果から決めました。

- **`btrfs subvolume list` は使いません。** root が必要で、一般ユーザーでは
  `Operation not permitted` になります。スナップショットの中のファイルは通常の権限で読めるので、
  `/proc/self/mountinfo` とディレクトリの走査で探し、root なしで履歴を見られるようにしました。
- **同じ内容の版は1つにまとめます。** 変更していないファイルもスナップショットの数だけ
  現れるためです（作者の環境では、35 個のスナップショットが1つの版になりました）。
  同じかどうかは mtime とサイズで判定します。ファイルが無かった期間も1つの項目として残すので、
  削除した後に作り直したファイルの履歴が、続いているように見えることはありません。

## 翻訳

メッセージは [`btrfs_timeline/locales/`](btrfs_timeline/locales/) の JSON のカタログにあります。
`en.json` が基準で、訳の無いメッセージは英語で表示するため、一部だけ訳した状態でも使えます。

```shell
btrfs-timeline history ~/notes.md --lang ja   # この実行だけ
BTRFS_TIMELINE_LANG=ja btrfs-timeline ...     # このシェルの間
```

どちらも指定しない場合は `LC_ALL` / `LC_MESSAGES` / `LANG` から決まり、
どれも該当しなければ英語になります (`LANG=C` は英語とみなします)。
翻訳するのは人が読む出力だけで、`--json` の出力はどの言語でも同じです。

Web の画面に出すメッセージは、サーバーではなくブラウザ側で訳します。サーバーの言語は
起動したときの環境で決まり、画面で選んだ言語と違うことがあるためです。

### 言語を追加するには

`en.json` を `<言語コード>.json` にコピーして値を訳すだけです
(言語コードは `de` のような ISO 639-1 か、`pt_br` のような地域別のもの。
`pt_br` のカタログが無ければ `pt` を使います)。
`language.name` には、その言語での呼び名 (`Japanese` ではなく `日本語`) を書いてください。
Web UI の言語の選択欄に出る名前です。コードの変更は必要ありません。
カタログを置くだけで、`--lang` と言語の選択欄で選べるようになります。

テスト (`pytest tests/test_i18n.py`) が次の2点を検査します。

- `en.json` のキーがすべてあり、余分なキーが無いこと
- 差し込む値の名前 (`{path}`、`{index}` など) が一致していること。文の中での順番は変えてかまいません

表の桁は端末での表示幅でそろえているので、全角文字を使っても崩れません。

gettext ではなく JSON にしているのは、Python とブラウザの両方から同じファイルを読めるようにするためです。

## 対応するスナップショットのレイアウト

| レイアウト | パスの形 | 主な出所 |
| --- | --- | --- |
| snapper | `<マウント>/.snapshots/<番号>/snapshot` + `info.xml` | snapper |
| flat | `<マウント>/.snapshots/<名前>` | btrbk, 手動運用 |
| timeshift | `<最上位>/timeshift-btrfs/snapshots/<日時>/@` (と `@home`) + `info.json` | Timeshift の BTRFS モード |

取得日時は、付属のファイル (snapper の `info.xml` はタイムゾーン表記が無いが **UTC**)、
ディレクトリ名に埋め込まれた日時 (btrbk や Timeshift の付け方に合わせ、時差の表記が
無ければローカル時刻)、ディレクトリの mtime の順で判定します。

### Timeshift

Timeshift の BTRFS スナップショットはファイルシステムの最上位にあり、そこは普段
マウントされていません。一度だけ読み取り専用でマウントすれば、すべてのコマンドと Web UI、
Cockpit モジュールが自動で見つけます。設定は不要です。

```shell
sudo mkdir -p /mnt/btrfs-top
sudo mount -o ro,nosuid,nodev,subvolid=5 "$(findmnt -nvo SOURCE /)" /mnt/btrfs-top
btrfs-timeline snapshots /
```

マウント先は、自分が入れる場所ならどこでもかまいません。再起動後も残すには、`/etc/fstab` に
次の行を足します。UUID は `/` の行と同じものです。

```
UUID=<uuid>  /mnt/btrfs-top  btrfs  ro,nosuid,nodev,subvolid=5  0  0
```

- btrfs-timeline が自分でマウントすることはありません。スナップショットが見つからず、
  Timeshift が BTRFS モードに設定されている場合は、実行するコマンドを表示します。
- `/` は `@`、`/home` は `@home` から読みます。**Timeshift は、設定で有効にしない限り `@home` を
  含めません**。`/home` のファイルについては、`@home` の無いスナップショットを飛ばします。
  ほかのサブボリュームは、Timeshift のスナップショットには入りません。
- 最上位をマウントすると、ファイルシステムの全体が、もう1か所からも見えるようになります
  (ファイルの権限は元のままです)。Timeshift のスナップショットは書き込める状態で作られるので、
  誤って変えないように読み取り専用でマウントしてください。
- `@home` が別の btrfs にある場合は、そちらの最上位もマウントしてください。
- Timeshift の RSYNC モードには対応していません。
- Linux 5.18 より前では、スナップショットが別のマウントにあるため、ここからの復元は
  reflink ではなく通常のコピーになります。

## ロードマップ

1. **ファイル履歴ブラウザ / スタンドアロン Web UI** — 実装済み
2. **Cockpit モジュール** — 実装済み。同じ CLI と同じ画面を使い、
   違うのは `transport.js` だけ
3. **ダッシュボードとデバイス管理** — 実装済み
4. **デスクトップ GUI** — 未着手

デバイスの管理は、失敗するとファイルシステムを壊すことがあり、履歴の閲覧とは危険の大きさが違います。
そのため、コードも必要な権限も分けたままにします。

## 注意点と制限

- シンボリックリンクを指定すると、現在のリンク先のファイルの履歴を表示します
  (dotfiles をリンクで管理している場合など)。スナップショットの中のリンクはたどらないので、
  現在の内容を過去の版として表示することはありません。
- 版の比較は mtime とサイズで行い、内容のハッシュは取りません
  (全ファイルの全版を読み込むことになるため)。
- 復元できるのはファイル1つずつで、ディレクトリを丸ごと戻す操作はありません。
  ある時点のディレクトリの内容を見て、その中のファイルを1つずつ復元することはできます。
- ディレクトリの版は、中の項目が追加・削除・改名されたときに分かれます。
  中のファイルを編集しただけでは分かれません (ディレクトリの mtime を見ているため)。
  編集の履歴は、ファイルの履歴で確認してください。
- 復元したファイルは、元のパーミッションと mtime を引き継ぎます。所有者を引き継ぐのは、root で
  復元したときだけです。それ以外では復元した人のものになります (所有者の変更には root が必要なため)。
  ACL と拡張属性は引き継ぎません。
- `devices` は、どの割り当てがどのデバイスにどれだけあるかを、既定では表示しません。読むのに root が必要なためです。
  `devices --usage --sudo` で表示します。
- btrfs の RAID 5/6 は、開発元が本番での利用をまだ勧めていません。

## 代替となるツール

ターミナルで使うなら、[httm](https://github.com/kimono-koans/httm) が高速で、ZFS にも対応しています。
NAS として使うなら、[Rockstor](https://rockstor.com/) や
[OpenMediaVault](https://www.openmediavault.org/) があります。

## ライセンス

MIT — [LICENSE](LICENSE) を参照してください。
