// データの取得経路。
//
// **Cockpit モジュールで差し替えるのはこのファイルだけ。** あちらにはサーバーが
// 無いので、fetch ではなく cockpit.spawn(["btrfs-timeline", ..., "--json"],
// {superuser: "require"}) でプロセスを起動して同じ JSON を得る。
// app.js からはどちらも同じ関数名で見えるため、画面のコードは 1 つで済む。
//
// ここで返す JSON の形は CLI の --json 出力と同じ。形が食い違うと、
// 差し替えた瞬間に画面が動かなくなる。

async function request(url, options) {
  const response = await fetch(url, options);
  let data;
  try {
    data = await response.json();
  } catch (error) {
    data = { error: response.statusText };
  }
  if (!response.ok) {
    throw new Error(data.error || response.statusText);
  }
  return data;
}

// 選ばれている言語。サーバーが訳す文 (エラーなど) をこの言語で返させる
let language = null;

// UTF-8 でない名前のバイトは、JSON の中で単独のサロゲート (\udcXX) になっている。
// URLSearchParams はそれを置換文字に変えてしまい、押しても「存在しない」になるので、
// 元のバイトの %XX に戻す。u フラグにより、絵文字などの正しい対には一致しない。
const encode = (value) => String(value)
  .split(/([\udc80-\udcff]+)/u)
  .map((part, position) => (position % 2
    ? [...part].map((ch) => `%${(ch.charCodeAt(0) - 0xdc00).toString(16)}`).join('')
    : encodeURIComponent(part)))
  .join('');

const query = (path, extra) => Object.entries({
  path, ...(extra || {}), ...(language ? { lang: language } : {}),
}).map(([name, value]) => `${name}=${encode(value)}`).join('&');

// lang を渡すと、その言語のカタログが返る (画面はこれで表示言語を切り替える)。
// どちらの経路で動いているか。画面はこれを見て、できないことの理由を説明する。
// 「権限が足りない」と「この経路では無理」は、利用者にとって別の話である。
export const FLAVOUR = 'standalone';

// スタンドアロンのサーバーは利用者の権限で動くので、昇格の手段を持たない。
// 引数は受けるが何もしない (画面が経路ごとに分岐せずに済むように)。
export const canElevate = false;

export const fetchConfig = async (lang) => {
  const config = await request(
    `./api/config${lang ? `?lang=${encodeURIComponent(lang)}` : ''}`);
  language = config.language;
  return config;
};

// snapshot を渡すと「その時点の内容」が返る。削除された項目もそこに現れる。
export const fetchBrowse = (path, snapshot, showHidden) =>
  request(`./api/browse?${query(path, {
    ...(snapshot ? { snapshot } : null),
    show_hidden: showHidden ? '1' : '0',
  })}`);

export const fetchHistory = (path) => request(`./api/history?${query(path)}`);

export const fetchDevices = () =>
  request(`./api/devices${language ? `?lang=${encodeURIComponent(language)}` : ''}`);

// この経路に権限の切り替えは無い。何も起きない口だけ揃えておく
export const onPrivilegeChange = async (_handler) => null;

export const fetchScrub = (path) => request(`./api/scrub?${query(path)}`);

export const fetchPreview = (path, index) =>
  request(`./api/preview?${query(path, { index })}`);

// to を省略すると現在のファイルと比べる。
export const fetchDiff = (path, from, to) =>
  request(`./api/diff?${query(path, { from, ...(to === '' || to === null || to === undefined ? {} : { to }) })}`);

// 復元は書き込みなので POST で送る。GET にすると、リンクを踏ませるだけで
// 実行させられてしまう。サーバー側は Origin ヘッダも検証している。
export const restore = (payload) =>
  request('./api/restore', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
