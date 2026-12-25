// 復元を最後まで操作して、「見せたもの」と「書いたもの」が一致するかを見る。

import './prelude.mjs';
import { byId, settle } from './dom.mjs';
import { world } from './fake-data.mjs';

const status = () => ({
  text: byId('status').textContent, error: byId('status').classList.contains('error'),
});
const actions = () => byId('versions-body').children[0].children[6].children;
const click = async (button) => { button.listeners.click(); await settle(20); };
const confirm = async () => {
  byId('restore-dialog').listeners.close({ target: { returnValue: 'confirm' } });
  await settle(20);
};

await import('./app.mjs');
await settle(20);
const file = byId('entries').children[1].children[0];
await click(file);

const result = {};

// 普通に復元する。結果の知らせが画面に残ること
await click(actions()[1]);
await confirm();
result.normal = { written: [...world.written], status: status() };

// 一覧を出した後でずれた場合
world.written.length = 0;
world.shifted = true;
await click(actions()[1]);
result.beforeDialog = { written: [...world.written], status: status() };
await click(actions()[0]);
result.preview = { status: status(), hidden: byId('preview-box').hidden };

// 確認の画面を開いている間にずれた場合
world.shifted = false;
await click(actions()[1]);
world.shifted = true;
await confirm();
result.duringDialog = { written: [...world.written], status: status() };

// 履歴が取れなかった理由が、一覧の描き直しで消えないこと
world.shifted = false;
world.historyFails = true;
await click(file);
result.historyFails = status();

console.log(JSON.stringify(result));
