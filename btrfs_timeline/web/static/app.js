// 画面の組み立て。
//
// データの取得経路は transport.js に閉じ込めてあるので、このファイルは
// スタンドアロン版と Cockpit 版で共通に使える。ここに fetch や cockpit.spawn を
// 直接書いてはいけない。
//
// 画面の状態は 3 つしかない。
//   directory … 今どこを見ているか
//   moment    … いつの状態を見ているか (null なら現在)
//   target    … 右側に履歴を出している対象 (ファイルでもディレクトリでもよい)
// 「削除されたファイルを探す」も「ディレクトリの中身を遡る」も、この組み合わせで
// 表現できる。機能ごとにタブを増やすと、同じ操作を何通りも覚えることになる。
//
// ビルド手順を持たない方針のため、素の ES モジュールと DOM API だけで書く。

import {
  fetchConfig, fetchBrowse, fetchHistory, fetchPreview, fetchDiff, restore,
} from './transport.js';
import { translate } from './i18n.js';
import { applyPageLinks } from './pages.js';

let catalog = {};
let config = {};

let directory = null;
let moment = null;          // 表示中のスナップショット (null なら現在)
let target = null;          // 履歴を出している対象のライブパス
let targetIsDirectory = false;
let versions = [];
let hint = null;            // スナップショットが 1 つも無いときの案内 (訳文のキーと値)
let selectedVersion = null;
let previewMode = 'content';
let pendingRestore = null;

const el = (id) => document.getElementById(id);

// 表示言語と隠しファイルの扱いは「この人のこのブラウザでの見え方の好み」であって、
// サーバーが持つべき状態ではない。localStorage が使えない環境 (プライベート
// ウィンドウ、サイトデータの遮断) でも画面が壊れないよう、失敗は黙って諦める。
const STORAGE_LANGUAGE = 'btrfs-timeline.language';
const STORAGE_HIDDEN = 'btrfs-timeline.show-hidden';

const remembered = (key, fallback) => {
  try {
    const value = localStorage.getItem(key);
    return value === null ? fallback : value;
  } catch (error) {
    return fallback;
  }
};

const remember = (key, value) => {
  try {
    localStorage.setItem(key, value);
  } catch (error) {
    // 覚えられなくても、この操作自体は成立している
  }
};

// ドットファイルは既定で隠す。ホームディレクトリ直下は、そうしないと
// 実際に使うものが設定ファイルの山に埋もれてしまう。
let showHidden = remembered(STORAGE_HIDDEN, '0') === '1';
let language = remembered(STORAGE_LANGUAGE, '') || null;

// 一覧の取得は必ずここを通す。隠しファイルの設定を渡し忘れると、
// 画面のどこかだけ挙動が変わってしまう。
const listing = (path, snapshotId) => fetchBrowse(path, snapshotId, showHidden);

// CLI と同じ JSON カタログを使う。プレースホルダも同じ名前付き形式。
// 引き方の規則そのものは i18n.js にある (そこだけテストを当てられるようにするため)。
const t = (key, params) => translate(catalog, key, params);

const setStatus = (message, isError) => {
  const node = el('status');
  node.textContent = message || '';
  node.classList.toggle('error', Boolean(isError));
};

const run = async (action) => {
  try {
    setStatus(t('web.loading'));
    const result = await action();
    setStatus('');
    return result;
  } catch (error) {
    setStatus(error.message, true);
    return null;
  }
};

const formatSize = (size) => {
  if (size === null || size === undefined) return '-';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let value = size;
  for (let i = 0; i < units.length; i += 1) {
    if (value < 1024 || i === units.length - 1) {
      return i === 0 ? `${value} B` : `${value.toFixed(1)} ${units[i]}`;
    }
    value /= 1024;
  }
  return `${size} B`;
};

const formatMoment = (iso) => (iso ? new Date(iso).toLocaleString() : '-');

// ---------------------------------------------------------------------------
// 左ペイン: ある時点のファイル一覧
// ---------------------------------------------------------------------------

const renderTimeState = () => {
  const label = el('time-label');
  const reset = el('time-reset');
  if (moment) {
    label.textContent = t('web.time.at', { moment: formatMoment(moment.taken_at) });
    reset.textContent = t('web.time.reset');
    reset.hidden = false;
    document.body.classList.add('past');
  } else {
    label.textContent = t('web.live');
    reset.hidden = true;
    document.body.classList.remove('past');
  }
};

const renderBreadcrumbs = (parents) => {
  const nav = el('breadcrumbs');
  nav.replaceChildren();
  parents.forEach((path, position) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'crumb';
    button.textContent = position === 0 ? (path === '/' ? '/' : path) : path.split('/').pop();
    button.addEventListener('click', () => openDirectory(path));
    nav.append(button);
  });
};

const renderEntries = (entries) => {
  const list = el('entries');
  list.replaceChildren();
  entries.forEach((entry) => {
    const item = document.createElement('li');
    const button = document.createElement('button');
    button.type = 'button';
    button.className = entry.is_directory ? 'entry directory' : 'entry file';
    if (entry.path === target) button.classList.add('selected');
    // 現在は存在しない項目。ここに現れることが、削除されたものへの唯一の入口になる
    if (entry.exists_now === false) button.classList.add('gone');

    const name = document.createElement('span');
    name.className = 'name';
    name.textContent = entry.name + (entry.is_directory ? '/' : '');
    if (entry.is_symlink) name.classList.add('symlink');

    const note = document.createElement('span');
    note.className = 'size';
    note.textContent = entry.exists_now === false
      ? t('web.deleted')
      : (entry.is_directory ? '' : formatSize(entry.size));
    if (entry.exists_now === false) note.classList.add('deleted');

    button.append(name, note);
    button.addEventListener('click', () => {
      if (entry.is_directory) openDirectory(entry.path);
      else openFile(entry.path);
    });
    item.append(button);
    list.append(item);
  });
};

const openDirectory = async (path) => {
  const data = await run(() => listing(path, moment ? moment.id : null));
  if (!data) return;
  directory = data.path;
  moment = data.snapshot || null;
  el('path-input').value = data.path;
  renderTimeState();
  renderBreadcrumbs(data.parents);
  // ディレクトリに入ったら、そのディレクトリの履歴を右に出す。
  // btrfs はディレクトリの mtime も保存しており、項目の出入りで変化するため、
  // ファイルと同じ仕組みのまま「いつ何が増減したか」が版として出てくる。
  await loadHistory(data.path, true);
  renderEntries(data.entries);
};

const goToMoment = async (snapshotId) => {
  const data = await run(() => listing(directory, snapshotId));
  if (!data) return;
  moment = data.snapshot || null;
  renderTimeState();
  renderEntries(data.entries);
};

const backToNow = async () => {
  moment = null;
  const data = await run(() => listing(directory, null));
  if (!data) return;
  renderTimeState();
  renderEntries(data.entries);
};

// ---------------------------------------------------------------------------
// 右ペイン: 版の一覧
// ---------------------------------------------------------------------------

const stateLabel = (version) => {
  if (version.is_live) {
    return t(version.exists ? 'history.state.live' : 'history.state.live-missing');
  }
  return t(version.exists ? 'history.state.ok' : 'history.state.missing');
};

const renderVersions = () => {
  el('timeline-target').textContent = target;
  // スナップショットが 1 つも無い理由が分かっていれば、そちらを優先して出す
  el('timeline-hint').hidden = !targetIsDirectory && !hint;
  el('timeline-hint').textContent = hint ? t(hint.key, hint.params) : t('web.directory.hint');

  const head = el('versions-head');
  head.replaceChildren();
  [
    'history.column.index', 'history.column.first-seen', 'history.column.last-seen',
    'history.column.size', 'history.column.snapshots', 'history.column.state',
    'web.actions',
  ].forEach((key) => {
    const cell = document.createElement('th');
    cell.textContent = t(key);
    head.append(cell);
  });

  const body = el('versions-body');
  body.replaceChildren();
  versions.forEach((version) => {
    const row = document.createElement('tr');
    if (version.is_live) row.classList.add('live');
    if (moment && version.first_snapshot_id === moment.id) row.classList.add('current');
    [
      version.index,
      formatMoment(version.first_seen),
      formatMoment(version.last_seen),
      targetIsDirectory ? '' : formatSize(version.size),
      version.snapshot_count || '-',
      stateLabel(version),
    ].forEach((value) => {
      const cell = document.createElement('td');
      cell.textContent = value;
      row.append(cell);
    });

    const actions = document.createElement('td');
    if (version.exists) {
      if (targetIsDirectory) {
        // ディレクトリの版に対してできるのは「その時点を開く」こと。
        // 版ごとに別の意味のボタンを並べるより、1 つに絞った方が迷わない。
        if (!version.is_live) {
          const open = document.createElement('button');
          open.type = 'button';
          open.textContent = t('web.open-at');
          open.addEventListener('click', () => goToMoment(version.first_snapshot_id));
          actions.append(open);
        }
      } else {
        const preview = document.createElement('button');
        preview.type = 'button';
        preview.textContent = t('web.preview');
        preview.addEventListener('click', () => showVersion(version.index));
        actions.append(preview);

        // ライブ版を「復元」しても意味が無いので、ボタンを出さない
        if (!version.is_live && !config.read_only) {
          const button = document.createElement('button');
          button.type = 'button';
          button.className = 'danger';
          button.textContent = t('web.restore');
          button.addEventListener('click', () => askRestore(target, version));
          actions.append(button);
        }
      }
    }
    row.append(actions);
    body.append(row);
  });
};

const loadHistory = async (path, isDirectory) => {
  const data = await run(() => fetchHistory(path));
  if (!data) return;
  target = data.target;
  targetIsDirectory = Boolean(isDirectory);
  versions = data.versions;
  hint = data.hint || null;
  selectedVersion = null;
  el('preview-box').hidden = true;
  renderVersions();
};

const openFile = async (path) => {
  // 選択状態を反映するため一覧も描き直す (時点は変えない)。
  // 履歴は後に読む。先に読むと、失敗の理由が一覧の取得で消えてしまう
  const data = await run(() => listing(directory, moment ? moment.id : null));
  await loadHistory(path, false);
  if (data) renderEntries(data.entries);
};

// 版番号は古い順に振られるので、スナップショットの自動削除や追加でずれる。
// 画面を開いたままにしていると、同じ番号が別の版を指すようになる。
// 一覧に出した実体と違うものが返ってきたら、続けずに一覧を読み直す。
const reloadChangedHistory = async () => {
  await loadHistory(target, targetIsDirectory);
  setStatus(t('web.history-changed'), true);
};

// ---------------------------------------------------------------------------
// プレビューと差分 (同じ場所の表示モード切り替え)
// ---------------------------------------------------------------------------

const renderCompareOptions = () => {
  const select = el('diff-against');
  select.replaceChildren();
  versions.forEach((version) => {
    if (version.index === selectedVersion) return;
    const option = document.createElement('option');
    option.value = String(version.index);
    option.textContent = version.is_live
      ? t('web.live')
      : `#${version.index} ${formatMoment(version.first_seen)}`;
    select.append(option);
  });
  const live = versions.find((v) => v.is_live);
  if (live && live.index !== selectedVersion) select.value = String(live.index);
};

const renderModeButtons = () => {
  el('mode-content').textContent = t('web.mode.content');
  el('mode-diff').textContent = t('web.mode.diff');
  el('mode-content').classList.toggle('active', previewMode === 'content');
  el('mode-diff').classList.toggle('active', previewMode === 'diff');
  el('diff-against-label').hidden = previewMode !== 'diff';
};

const showVersion = async (index) => {
  selectedVersion = index;
  el('preview-box').hidden = false;
  el('preview-title').textContent = t('web.preview.title', { index });
  renderCompareOptions();
  renderModeButtons();
  await refreshPreview();
};

const refreshPreview = async () => {
  if (selectedVersion === null) return;
  if (previewMode === 'diff') {
    const against = el('diff-against').value;
    const data = await run(() => fetchDiff(target, selectedVersion, against));
    if (!data) return;
    const notes = [];
    if (data.identical) notes.push(t('web.diff.identical'));
    if (data.binary) notes.push(t('web.diff.binary'));
    if (data.truncated) notes.push(t('web.diff.truncated'));
    el('preview-note').textContent = notes.join(' ');
    el('preview').textContent = data.text;
    el('preview').classList.add('diff');
    return;
  }

  const shown = versions.find((version) => version.index === selectedVersion);
  const data = await run(() => fetchPreview(target, selectedVersion));
  if (!data) return;
  if (shown && data.path !== shown.path) {
    await reloadChangedHistory();
    return;
  }
  const notes = [];
  if (data.binary) notes.push(t('web.preview.binary'));
  if (data.truncated) notes.push(t('web.preview.truncated'));
  el('preview-note').textContent = notes.join(' ');
  el('preview').textContent = data.text;
  el('preview').classList.remove('diff');
};

// ---------------------------------------------------------------------------
// 復元
// ---------------------------------------------------------------------------

const describePlan = (plan) => {
  const details = el('restore-details');
  details.replaceChildren();
  [
    ['web.restore.source', plan.source],
    ['web.restore.destination', plan.destination],
    ['web.restore.backup', plan.backup || t('restore.backup.none')],
  ].forEach(([key, value]) => {
    const term = document.createElement('dt');
    term.textContent = t(key);
    const description = document.createElement('dd');
    description.textContent = value;
    description.className = 'path';
    details.append(term, description);
  });
};

// 実行前に必ず dry-run で計画を取り、どこに何を書くのかを見せてから確認を取る。
// 「押したら終わっていた」を避けるための一手間。
const askRestore = async (path, version) => {
  const { index } = version;
  const inPlace = el('in-place').checked;
  const plan = await run(() => restore({ path, index, in_place: inPlace, dry_run: true }));
  if (!plan) return;
  if (plan.source !== version.path) {
    await reloadChangedHistory();
    return;
  }
  // 上書きするかどうかも、見せた計画のとおりに固定する
  pendingRestore = { path, index, inPlace, source: plan.source };
  el('restore-title').textContent = t('web.restore.title', { index });
  describePlan(plan);
  const warning = el('restore-warning');
  warning.hidden = !inPlace;
  warning.textContent = t('web.restore.in-place-warning');
  el('restore-dialog').showModal();
};

const confirmRestore = async () => {
  if (!pendingRestore) return;
  const { path, index, inPlace, source } = pendingRestore;
  pendingRestore = null;
  // 確認の画面を開いている間にも番号はずれうる。書く直前にもう一度確かめる
  const plan = await run(() => restore({ path, index, in_place: inPlace, dry_run: true }));
  if (!plan) return;
  if (plan.source !== source) {
    await reloadChangedHistory();
    return;
  }
  const result = await run(() => restore({ path, index, in_place: inPlace, dry_run: false }));
  if (!result) return;
  await openFile(path);
  // 読み直しが status 行を消すので、結果は最後に出す
  setStatus(t('web.restore.done', {
    destination: result.destination, method: result.method,
  }));
};

// ---------------------------------------------------------------------------
// 起動
// ---------------------------------------------------------------------------

const renderLanguageOptions = () => {
  const select = el('language');
  select.replaceChildren();
  (config.languages || []).forEach((entry) => {
    const option = document.createElement('option');
    option.value = entry.code;
    // 表示名はカタログが自分の言語で持っている ("Japanese" ではなく "日本語")
    option.textContent = entry.name;
    select.append(option);
  });
  select.value = config.language;
};

const changeLanguage = async (code) => {
  const next = await run(() => fetchConfig(code));
  if (!next) return;
  config = next;
  catalog = config.catalog;
  language = config.language;
  remember(STORAGE_LANGUAGE, language);
  applyLabels();
  renderTimeState();
  // 読み込み直さずに、画面に出ているものだけ描き直す
  const data = await run(() => listing(directory, moment ? moment.id : null));
  if (data) renderEntries(data.entries);
  if (target) renderVersions();
  if (selectedVersion !== null) {
    el('preview-title').textContent = t('web.preview.title', { index: selectedVersion });
    renderCompareOptions();
    await refreshPreview();
  }
};

const toggleHidden = async (checked) => {
  showHidden = checked;
  remember(STORAGE_HIDDEN, checked ? '1' : '0');
  const data = await run(() => listing(directory, moment ? moment.id : null));
  if (data) renderEntries(data.entries);
};

const applyLabels = () => {
  document.documentElement.lang = config.language;
  el('path-input').placeholder = t('web.path-placeholder');
  el('path-go').textContent = t('web.go');
  el('browser-title').textContent = t('web.browser.title');
  applyPageLinks(t);
  el('timeline-title').textContent = t('web.timeline.title');
  el('diff-against-text').textContent = t('web.diff.against');
  el('language-text').textContent = t('web.language');
  el('hidden-text').textContent = t('web.show-hidden');
  el('in-place-text').textContent = t('web.restore.in-place');
  el('restore-cancel').textContent = t('web.restore.cancel');
  el('restore-confirm').textContent = t('web.restore.confirm');
  renderModeButtons();
  if (config.read_only) {
    el('in-place-label').hidden = true;
    setStatus(t('web.read-only'));
  }
};

const setMode = (mode) => {
  previewMode = mode;
  renderModeButtons();
  refreshPreview();
};

const start = async () => {
  config = await fetchConfig(language);
  catalog = config.catalog;
  language = config.language;
  el('show-hidden').checked = showHidden;
  renderLanguageOptions();
  applyLabels();

  el('path-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const value = el('path-input').value.trim();
    if (!value) return;
    // ディレクトリなら移動、ファイルなら履歴を出す。
    // 利用者にどちらかを選ばせる必要は無いので、開いてみて判断する。
    listing(value, moment ? moment.id : null)
      .then(() => openDirectory(value))
      .catch(() => {
        directory = value.replace(/\/[^/]*$/, '') || '/';
        openFile(value);
      });
  });

  el('time-reset').addEventListener('click', backToNow);
  el('language').addEventListener('change', (event) => changeLanguage(event.target.value));
  el('show-hidden').addEventListener('change', (event) => toggleHidden(event.target.checked));
  el('mode-content').addEventListener('click', () => setMode('content'));
  el('mode-diff').addEventListener('click', () => setMode('diff'));
  el('diff-against').addEventListener('change', refreshPreview);

  el('restore-dialog').addEventListener('close', (event) => {
    if (event.target.returnValue === 'confirm') confirmRestore();
    else pendingRestore = null;
  });

  openDirectory(config.start_path);
};

start().catch((error) => setStatus(error.message, true));
