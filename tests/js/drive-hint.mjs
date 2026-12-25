// スナップショットが見つからない理由の案内が、画面に出るかを見る。

import './prelude.mjs';
import { byId, settle } from './dom.mjs';

await import('./app.mjs');
await settle(20);
const shown = () => ({
  text: byId('timeline-hint').textContent, hidden: byId('timeline-hint').hidden,
});
const directory = shown();
byId('entries').children[1].children[0].listeners.click();
await settle(20);
console.log(JSON.stringify({ directory, file: shown() }));
