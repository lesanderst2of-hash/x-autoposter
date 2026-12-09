// Offline markup contracts; existing ui.test.cjs exercises the unchanged API client.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { parseHTML } from 'linkedom';

const html = readFileSync(new URL('../assets/index.html', import.meta.url), 'utf8');
const css = readFileSync(new URL('../assets/style.css', import.meta.url), 'utf8');
const document = () => parseHTML(html).document;

test('mobile viewport accommodates safe areas without disabling user zoom', () => {
  const doc = document();
  const viewport = doc.querySelector('meta[name="viewport"]').getAttribute('content');
  assert.match(viewport, /width=device-width/);
  assert.match(viewport, /viewport-fit=cover/);
  assert.doesNotMatch(viewport, /user-scalable\s*=\s*no|maximum-scale/i);
  assert.match(css, /safe-area-inset-bottom/);
  assert.match(css, /safe-area-inset-top/);
  assert.match(css, /min-height:44px/);
  assert.match(css, /repeat\(6,minmax\(0,1fr\)\)/);
  assert.match(css, /prefers-reduced-motion/);
});

test('one navigation serves mobile and desktop without duplicated IDs or controls', () => {
  const doc = document();
  const ids = [...doc.querySelectorAll('[id]')].map(element => element.id);
  assert.equal(new Set(ids).size, ids.length);
  assert.deepEqual([...doc.querySelectorAll('.nav')].map(button => button.dataset.view),
    ['overview', 'posts', 'runs', 'trends', 'settings']);
  for (const button of doc.querySelectorAll('.nav')) {
    assert.equal(button.tagName, 'BUTTON');
    assert.equal(button.querySelector('svg').getAttribute('aria-hidden'), 'true');
    assert.ok(doc.getElementById('view-' + button.dataset.view));
  }
  assert.equal(doc.querySelectorAll('#refresh').length, 1);
  assert.equal(doc.querySelectorAll('#pause').length, 1);
  assert.equal(doc.querySelectorAll('#resume').length, 1);
  assert.equal(doc.querySelectorAll('[aria-current="page"]').length, 1);
});

test('native confirmation is closed and the actual write controls start disabled', () => {
  const doc = document();
  const gate = doc.getElementById('control-confirm');
  assert.equal(gate.tagName, 'DETAILS');
  assert.equal(gate.hasAttribute('open'), false);
  assert.equal(gate.querySelector('summary button'), null);
  for (const id of ['pause', 'resume']) {
    const button = doc.getElementById(id);
    assert.ok(gate.contains(button));
    assert.ok(button.hasAttribute('disabled'));
    assert.ok(button.classList.contains('hidden'));
    assert.match(button.textContent, /确认/);
    assert.equal(button.getAttribute('aria-describedby'), 'control-confirm-description');
  }
  assert.match(gate.textContent, /不会取消或暂停 Buffer 已排期/);
  assert.equal(doc.querySelector('form'), null);
});

test('mobile markup does not add a client, inline handler, iframe or public data copy', () => {
  const doc = document();
  assert.deepEqual([...doc.querySelectorAll('script')].map(script => script.getAttribute('src')), ['/app.js']);
  assert.equal(doc.querySelector('script').textContent.trim(), '');
  assert.equal(doc.querySelector('iframe'), null);
  assert.equal(doc.querySelector('link[rel="manifest"]'), null);
  assert.equal(doc.querySelector('input[type="password"]'), null);
  for (const node of doc.querySelectorAll('*')) {
    for (const attribute of node.attributes) assert.doesNotMatch(attribute.name, /^on/i);
  }
  assert.ok(doc.getElementById('production-app').classList.contains('hidden'));
  for (const id of ['count-ready', 'count-queued', 'count-published', 'cost-day']) {
    assert.equal(doc.getElementById(id).textContent, '—');
  }
});

test('operational links distinguish base preferences and the cloud production switch', () => {
  const doc = document();
  const settings = doc.getElementById('view-settings');
  assert.ok(settings.querySelector('a[href$="/config/settings.json"]'));
  assert.ok(settings.querySelector('a[href$="/config/production-profile.json"]'));
  assert.match(settings.textContent, /不直接修改配置/);
  assert.match(settings.textContent, /不提供离线生产数据/);
  for (const link of doc.querySelectorAll('a[target="_blank"]')) {
    assert.match(link.getAttribute('rel'), /noopener/);
    assert.match(link.getAttribute('rel'), /noreferrer/);
  }
});

test('mobile settings offer read-only hourly health and alert links', () => {
  const doc = document();
  const settings = doc.getElementById('view-settings');
  const monitor = settings.querySelector('a[href$="/actions/workflows/posting-health.yml"]');
  const alerts = settings.querySelector('a[href$="/issues"]');
  assert.ok(monitor);
  assert.ok(alerts);
  for (const link of [monitor, alerts]) {
    assert.equal(link.getAttribute('target'), '_blank');
    assert.match(link.getAttribute('rel'), /noopener/);
    assert.match(link.getAttribute('rel'), /noreferrer/);
  }
  assert.match(settings.textContent, /不能代替 X 原帖可见核验/);
});

test('keyboard users retain a skip link and readable native disclosure controls', () => {
  const doc = document();
  assert.equal(doc.querySelector('.skip-link').getAttribute('href'), '#main-content');
  assert.equal(doc.getElementById('main-content').getAttribute('tabindex'), '-1');
  assert.ok(doc.querySelector('#next-details > summary'));
  assert.match(css, /focus-visible/);
  assert.match(css, /overflow-wrap:anywhere/);
  assert.match(css, /scroll-padding-bottom/);
});


test('posting and analytics share six destinations without comment navigation',()=>{
 const home=document();const analytics=parseHTML(readFileSync(new URL('../assets/analytics.html',import.meta.url),'utf8')).document;
 assert.equal(home.querySelectorAll('.app-header nav > *').length,6);
 assert.equal(analytics.querySelectorAll('.app-header nav a').length,6);
 assert.equal(analytics.querySelector('[aria-current=page]').getAttribute('href'),'/analytics');
 for(const view of ['overview','posts','runs','trends','settings'])assert.ok(analytics.querySelector('a[href="/#'+view+'"]'));
 for(const doc of [home,analytics]){assert.equal(doc.querySelector('a[href="/discovery"]'),null);assert.ok(doc.querySelector('a[href="/analytics"]')); const ids=[...doc.querySelectorAll('[id]')].map(n=>n.id);assert.equal(ids.length,new Set(ids).size);assert.ok(doc.querySelector('link[href="/style.css"]'));}
 assert.match(home.querySelector('#view-settings').textContent,/正式定时任务运行在服务器/);assert.doesNotMatch(home.querySelector('#view-settings').textContent,/GitHub 每小时自动/);
});
